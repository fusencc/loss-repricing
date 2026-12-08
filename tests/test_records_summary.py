"""首页摘要、按需详情及完整日期导出的隔离回归。"""
from datetime import datetime
from zoneinfo import ZoneInfo
from sqlalchemy import event

from app.models import Batch, Item, Execution, UserAccount
from app.services.records import department_records
from test_records_api import client


def test_summary_projects_at_most_one_success_per_seller_and_directory_no_details(client):
    with client.app.state.factory.begin() as session:
        # 较新待处理不能覆盖旧的已提价；历史人员仍在目录中。
        session.get(Item, 'i3').status = '待处理'
        session.get(Item, 'i0').status = '已提价'
    loaded = []
    def track(item, context):
        loaded.append(item.id)
    event.listen(Item, 'load', track)
    try:
        with client.app.state.factory() as session:
            directory = department_records(session, 'department:Tiktok一部', view='directory')
        assert loaded == []
        assert directory['sellers']
        with client.app.state.factory() as session:
            summary = department_records(session, 'department:Tiktok一部', view='summary')
        latest = [s['latestPriced'] for s in summary['sellers'] if s['latestPriced']]
        assert len(loaded) == len(latest)
        assert len(latest) <= len(summary['sellers'])
        assert 'items' not in summary
        with client.app.state.factory() as session:
            full = department_records(session, 'department:Tiktok一部')
        for group in summary['sellers']:
            rows = [r for r in full['items'] if ('seller:' + r['seller']['id'] if r['seller']['id'] else 'unassigned') == group['id']]
            assert group['total'] == len(rows)
            priced = [r for r in rows if r['status'] == '已提价']
            assert group['latestPriced'] == (priced[0] if priced else None)
    finally:
        event.remove(Item, 'load', track)


def test_date_export_retains_all_selected_rows_and_old_sellers(client):
    today = datetime.now(ZoneInfo('Asia/Shanghai')).date().isoformat()
    with client.app.state.factory.begin() as session:
        session.get(Batch, 'b0').business_date = today
    with client.app.state.factory() as session:
        full = department_records(session, 'department:Tiktok一部')
        summary = department_records(session, 'department:Tiktok一部', view='summary')
        for group in summary['sellers']:
            expected = [r for r in full['items'] if
                ('seller:' + r['seller']['id'] if r['seller']['id'] else 'unassigned') == group['id']
                and r['business_date'] == today]
            result = department_records(session, 'department:Tiktok一部', seller=group['id'], start=today, end=today)
            assert result['items'] == expected
            assert sum(group['counts'].values()) == len(expected)
        historical = department_records(session, 'department:Tiktok一部', start='1900-01-01', end='2999-12-31')
        assert historical['items'] == full['items']
    assert summary['today_total'] == sum(sum(g['counts'].values()) for g in summary['sellers'])


def test_directory_refresh_reads_updated_names(client):
    with client.app.state.factory() as session:
        first = department_records(session, 'department:Tiktok一部', view='directory')
    with client.app.state.factory.begin() as session:
        for user in session.query(UserAccount).all():
            user.display_name = '更新姓名-' + user.id
    with client.app.state.factory() as session:
        updated = department_records(session, 'department:Tiktok一部', view='directory')
    assigned = [g for g in updated['sellers'] if g['assigned']]
    assert assigned
    assert any(g['name'].startswith('更新姓名-') for g in assigned)
    assert first['sellers'] != updated['sellers']


def test_merged_summary_counts_and_latest_success_match_detail(client):
    today = datetime.now(ZoneInfo('Asia/Shanghai')).date().isoformat()
    with client.app.state.factory.begin() as session:
        session.get(Batch, 'b0').business_date = today
        item = session.get(Item, 'i0')
        for ident, status, stamp in [('success', '待核验', '02'), ('new-pending', '待处理', '03')]:
            session.add(Item(id=ident, batch_id=item.batch_id, variant_id=ident, key=item.key,
                status=status, phase='done', reason=ident, decision=item.decision,
                updated_at=f'{today}T{stamp}:00:00+00:00'))
        session.flush()
        session.add(Execution(id='accepted', item_id='success', variant_id='success', state='accepted',
            request=item.decision, response={'status': 'accepted'}, evidence={},
            created_at=f'{today}T02:00:00+00:00', updated_at=f'{today}T02:00:00+00:00'))
    with client.app.state.factory() as session:
        summary = department_records(session, 'department:Tiktok一部', view='summary')
        full = department_records(session, 'department:Tiktok一部')
        group = summary['sellers'][0]
        assert group['latestPriced']['id'] == 'success'
        assert group['latestPriced']['process'] == next(r for r in full['items'] if r['id'] == 'success')['process']
        assert 'i0' not in {r['id'] for r in full['items']}
        assert summary['total'] == full['total'] == group['total'] == 3
        assert summary['counts'] == group['counts'] == {'已提价': 1, '待处理': 1, '不调价': 0}
        assert summary['today_total'] == 2
        detail = department_records(session, 'department:Tiktok一部', seller=group['id'], start=today, end=today)
        assert {r['id'] for r in detail['items']} == {'success', 'new-pending'}
        empty = department_records(session, 'department:Tiktok十二部', view='summary')
        assert empty['counts'] == {'已提价': 0, '待处理': 0, '不调价': 0}
        assert empty['sellers'] == []


def test_standalone_summary_cache_rolls_over_at_beijing_midnight(client, tmp_path, monkeypatch):
    from pathlib import Path
    from runpy import run_path
    from fastapi.testclient import TestClient
    from types import SimpleNamespace

    module = run_path(str(Path(__file__).resolve().parents[1] / 'deploy/serve-records-live.py'))
    clock = [100.0]
    day = ['2026-11-17']
    monkeypatch.setattr('time.monotonic', lambda: clock[0])
    fake_date = SimpleNamespace(now=lambda zone: datetime.fromisoformat(day[0] + 'T00:00:00+08:00'))
    module['create_records_app'].__globals__['datetime'] = fake_date
    monkeypatch.setattr('app.services.records.datetime', fake_date)
    with client.app.state.factory.begin() as session:
        session.get(Batch, 'b3').mode = 'live'
    app = module['create_records_app'](tmp_path / 'records.db', tmp_path / 'bindings.json', config=client.app.state.config)
    with TestClient(app) as standalone:
        standalone.cookies.update(client.cookies)
        before = standalone.get('/api/records/summary').json()
        assert before['today_total'] == 1
        day[0] = '2026-11-18'
        clock[0] += 6
        after = standalone.get('/api/records/summary').json()
        assert after['today_total'] == 0
        assert after['business_date'] == '2026-11-18'
        assert after['total'] == before['total']
