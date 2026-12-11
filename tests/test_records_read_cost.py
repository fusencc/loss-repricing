import sqlite3
from pathlib import Path
from runpy import run_path

from fastapi.testclient import TestClient
from sqlalchemy import event

from app.models import Batch, Item
from app.services.records import department_records
from test_records_api import client


def test_only_selected_department_materializes_full_item_details(client):
    loaded = []
    def track(item, context):
        loaded.append(item.id)
    event.listen(Item, 'load', track)
    try:
        with client.app.state.factory() as session:
            data = department_records(session, 'department:Tiktok一部')
    finally:
        event.remove(Item, 'load', track)
    assert [row['id'] for row in data['items']] == ['i3', 'i0']
    assert set(loaded) == {'i0', 'i3'}
    assert next(d for d in data['departments'] if d['name'] == 'Tiktok五部')['total'] == 1


def test_capture_timestamp_reads_index_without_opening_finance_archive(client, tmp_path):
    capture_id = 'erp-capture-20261127T010000000000Z-' + 'a' * 32
    timestamp = '2026-11-27T01:00:00+00:00'
    with sqlite3.connect(tmp_path / 'erp-clean.sqlite3') as db:
        db.execute('CREATE TABLE captures (capture_id TEXT PRIMARY KEY, queried_at TEXT)')
        db.execute('INSERT INTO captures VALUES (?, ?)', (capture_id, timestamp))
    with client.app.state.factory.begin() as session:
        batch = session.get(Batch, 'b0')
        batch.mode = 'live'
        batch.run_key = f'erp-roster:history:测试员:{batch.business_date}'
        batch.snapshot = {
            'source_versions': {'erp_capture_id': capture_id,
                'erp_roster_salesperson': '测试员', 'erp_roster_department': 'Tiktok一部'},
            'erp_roster_filter_log': {'capture_id': capture_id,
                'salesperson': '测试员', 'department': 'Tiktok一部'},
        }
        session.get(Item, 'i0').status = '不调价'
    with client.app.state.factory() as session:
        data = department_records(session, 'department:Tiktok一部', runtime_dir=tmp_path)
    assert next(row for row in data['items'] if row['id'] == 'i0')['display_time'] == timestamp
    assert not (tmp_path / 'source-captures').exists()


def test_unchanged_database_does_not_rebuild_view_after_thirty_seconds(client, tmp_path, monkeypatch):
    module = run_path(str(Path(__file__).resolve().parents[1] / 'deploy/serve-records-live.py'))
    calls = []
    original = module['department_records']
    def counted(*args, **kwargs):
        calls.append(True)
        return original(*args, **kwargs)
    module['create_records_app'].__globals__['department_records'] = counted
    clock = [100.0]
    monkeypatch.setattr('time.monotonic', lambda: clock[0])
    app = module['create_records_app'](tmp_path / 'records.db', tmp_path / 'bindings.json', config=client.app.state.config)
    with TestClient(app) as standalone:
        standalone.cookies.update(client.cookies)
        first = standalone.get('/api/records').json()
        clock[0] += 31
        assert standalone.get('/api/records').json() == first
        assert len(calls) == 1
        with client.app.state.factory.begin() as session:
            session.get(Batch, 'b0').mode = 'live'
        clock[0] += 6
        assert standalone.get('/api/records').json()['total'] == 1
        assert len(calls) == 2


def test_cached_view_stays_responsive_during_another_refresh(client, tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    module = run_path(str(Path(__file__).resolve().parents[1] / 'deploy/serve-records-live.py'))
    clock = [100.0]
    monkeypatch.setattr('time.monotonic', lambda: clock[0])
    original = module['department_records']
    entered, release = Event(), Event()
    def slow(session, department, **kwargs):
        if department == 'department:Tiktok五部':
            entered.set()
            assert release.wait(10)
        return original(session, department, **kwargs)
    module['create_records_app'].__globals__['department_records'] = slow
    app = module['create_records_app'](tmp_path / 'records.db', tmp_path / 'bindings.json', config=client.app.state.config)
    with TestClient(app) as standalone, ThreadPoolExecutor(max_workers=2) as pool:
        standalone.cookies.update(client.cookies)
        first = standalone.get('/api/records').json()
        clock[0] += 6
        pending = pool.submit(standalone.get, '/api/records?department=department:Tiktok五部')
        try:
            assert entered.wait(5)
            cached = pool.submit(standalone.get, '/api/records')
            assert cached.result(timeout=2).json() == first
        finally:
            release.set()
            pending.result(timeout=5)


def test_continuous_commits_are_coalesced_for_five_seconds(client, tmp_path, monkeypatch):
    module = run_path(str(Path(__file__).resolve().parents[1] / 'deploy/serve-records-live.py'))
    clock = [100.0]
    monkeypatch.setattr('time.monotonic', lambda: clock[0])
    app = module['create_records_app'](tmp_path / 'records.db', tmp_path / 'bindings.json', config=client.app.state.config)
    with TestClient(app) as standalone:
        standalone.cookies.update(client.cookies)
        first = standalone.get('/api/records').json()
        with client.app.state.factory.begin() as session:
            session.get(Batch, 'b0').mode = 'live'
        clock[0] += 1
        assert standalone.get('/api/records').json() == first
        clock[0] += 4
        assert standalone.get('/api/records').json()['total'] == 1


def test_dated_detail_sql_excludes_historical_execution_projection(client, monkeypatch):
    from app.models import Execution
    from test_records_api import key
    with client.app.state.factory.begin() as session:
        for index in range(140):
            ident = f'history-{index}'
            session.add(Item(id=ident, batch_id='b0', variant_id=ident, key=key(0),
                status='待处理', phase='done', reason='历史',
                decision={'trace': {'online_rows': [{'key': key(0),
                    'profit_check': {'department': 'Tiktok一部'}}]}},
                updated_at='2025-10-31T02:00:00Z'))
            session.flush()
            session.add(Execution(id=ident, item_id=ident, variant_id=ident, state='verified',
                request={}, response={}, evidence={}, created_at='2025-10-31T02:00:00Z',
                updated_at='2025-10-31T02:00:00Z'))
    with client.app.state.factory() as session:
        execute = session.execute
        projected = []
        statements = []
        classified, batches = [], []
        def track(statement, *args, **kwargs):
            result = execute(statement, *args, **kwargs)
            if 'request_current_actual' in str(statement):
                statements.append(str(statement))
                rows = result.all()
                projected.extend(row.id for row in rows)
                return rows
            if ' AS online_rows' in str(statement) or ' AS source_versions' in str(statement):
                rows = result.all()
                target = classified if ' AS online_rows' in str(statement) else batches
                target.extend(row.id for row in rows)
                return rows
            return result
        monkeypatch.setattr(session, 'execute', track)
        params = dict(seller='seller:seller-1', start='2026-11-17', end='2026-11-17')
        data = department_records(session, 'department:Tiktok一部', **params)
        assert len(classified) == 144 and len(batches) == 4
        classified.clear(); batches.clear(); projected.clear()
        popup = department_records(session, 'department:Tiktok一部', view='seller', limit=10, **params)
        assert classified == ['i3'] and batches == ['b3']
        assert popup['items'][0]['historical_success_count'] == 0  # unrelated historical successes do not count
        assert [{k: v for k, v in row.items() if k != 'historical_success_count'} for row in popup['items']] == data['items']
        assert popup['total'] == data['total']
    assert projected == ['i3']
    assert 'batches.business_date >=' in statements[0]
    assert 'batches.business_date <=' in statements[0]
    assert [row['id'] for row in data['items']] == ['i3']
    assert next(row for row in data['departments'] if row['name'] == 'Tiktok五部')['total'] == 1


def test_empty_dated_detail_preserves_historical_department_and_scope_issues(client):
    with client.app.state.factory.begin() as session:
        batch = session.get(Batch, 'b0')
        batch.mode = 'live'
        batch.run_key = f'erp-roster:history:旧销售:{batch.business_date}'
        batch.snapshot = {'source_versions': {'erp_roster_salesperson': '旧销售',
            'erp_roster_department': '历史部门'}, 'erp_roster_filter_log': {
                'capture_complete': False, 'department': '历史部门',
                'salesperson': '旧销售', 'capture_id': 'incomplete'}}
    with client.app.state.factory() as session:
        data = department_records(session, 'department:历史部门', start='2026-12-01', end='2026-12-01')
        fixed = department_records(session, 'department:Tiktok十二部', start='2026-12-01', end='2026-12-01')
    assert data['items'] == [] and data['total'] == 0
    assert data['scope_issues'][0]['salesperson'] == '旧销售'
    assert fixed['items'] == []
