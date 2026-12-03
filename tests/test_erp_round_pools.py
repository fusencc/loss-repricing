"""离线覆盖双时段的真实采集、订单财务归属和统一算价路径。"""
from datetime import datetime, timezone
from decimal import Decimal
import json

import pytest

from app.adapters import erp_bulk_capture as bulk
from app.adapters.erp_order_loss import prepare_order_losses
from app.adapters.erp_pricing import prepare_pricing
from app.adapters.live_online_preparation import prepare_online_states
from app.adapters.sales_batch_export import select_export_candidates
from app.config import Settings
from app.domain.engine import evaluate
from app.services.erp_department_capture import department_captures
from scripts.verify_erp_replay import check_originals
from test_erp_bulk_capture import xlsx
from test_erp_order_loss import inputs
from test_live_online_preparation import sources


class ExportSession:
    def __init__(self, finance, lists=None):
        self.finance, self.lists = finance, lists
        self.calls, self.batches = [], []

    def post(self, path, body, **kwargs):
        self.calls.append((path, body))
        if path == bulk.ORDER_EXPORT:
            self.batches.append(body['orderIdList'])
            return f'下载任务【{len(self.batches)}】'
        if path == bulk.TASKS:
            return [dict(source='orderList', fileName=str(n), id=n, status='success', downloadUrl=str(n))
                    for n in range(1, len(self.batches) + 1)]
        ids = self.lists[path, body['status']]
        if path == bulk.BLOCKED_LIST:
            return {'total': len(ids), 'records': [dict(orderid=i, jzfh='1', status=body['status'], platform='TikTok') for i in ids]}
        assert path == bulk.LOSS_EXPORT
        return xlsx(['订单编号', '平台', '集团', '订单状态'], [[i, 'Tiktok', 'GROUP', bulk.STATUS_LABELS[body['status']]] for i in ids])

    def download(self, number):
        orders = self.batches[int(number) - 1]
        headers = list(self.finance[orders[0]])
        return xlsx(headers, [[self.finance[i][h] for h in headers] for i in orders])


@pytest.mark.parametrize('margin,eligible', [('-0.01', True), ('0.00', False), ('0.01', False)])
def test_void_order_finance_through_pricing_and_72h_protection(tmp_path, monkeypatch, margin, eligible):
    template, native, catalog = inputs()
    order = 'O1'
    fields = dict(template['groups'][0]['rows'][0]['fields'], 订单状态='作废', 毛利='10', 修正毛利='10', 修正一次毛利=margin)
    session = ExportSession({order: fields})
    clock = datetime(2026, 11, 11, 1, tzinfo=timezone.utc)
    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return clock.astimezone(tz)
    monkeypatch.setattr(bulk, 'datetime', Clock)
    settings = Settings(_env_file=None, runtime_dir=tmp_path, erp_capture_bloc='GROUP')
    capture = bulk.capture_erp_bulk(settings, void_order_ids=[order, order, 'sample'], excluded_order_ids=['sample'],
                                    web_session=(session.post, session.download))
    assert [p for p, _ in session.calls] == [bulk.ORDER_EXPORT, bulk.TASKS]
    group, = capture['groups']
    assert group['source'] == 'void' and group['status'] == 8 and group['rows'][0]['current_status_matches_source']
    assert session.batches == [[order]] and capture['capture_complete']
    capture.update(capture_id='C1', synthetic=True)
    assert select_export_candidates(capture, {order}) == ({order: ('P1',)} if eligible else {})
    _, targets, controls = sources()
    controls['platform']['records'][0]['company_activity_locked'] = False
    catalog['products'][0]['localMainSku'] = catalog['variants'][0]['localMainSku'] = targets[0]['main_sku']
    catalog['variants'][0]['sellerSku'] = targets[0]['key']['sku']
    prepared_order = prepare_order_losses(capture, native, catalog)
    assert prepared_order['proofs'][order]['finance_refs'] == [{'source': 'void', 'row_index': 0}]
    assert not prepared_order['issues']
    fx = {'date': '2026-11-11', 'display_units_per_cny': {'CNY': '1', 'PHP': '9.5'},
          'source_rates': {'CNY': '1', 'PHP': '0.1049'}, 'version': 'erp-current-config-usage-day-v1',
          'ref': 'FX', 'queried_at': clock.isoformat(), 'source_effective_date': None,
          'date_policy': 'current_config_on_usage_day', 'synthetic': True}
    controls['current_fx'] = fx
    for recent_count in (0, 1):
        controls['official_history']['records']['I1']['count'] = recent_count
        online = prepare_online_states(capture, targets, **controls)
        prepared = prepare_pricing(capture, current_fx=fx, order_preparation=prepared_order, online_preparation=online)
        assert prepared.report['evaluation_complete_sources'] == ['void']
        assert not prepared.report['global_issues'] and not prepared.report['issues']
        decisions = evaluate(prepared.snapshot, prepared.evaluated_at)
        if not eligible:
            assert not decisions and not prepared.snapshot.lines
            continue
        decision, = decisions
        assert decision.trace['source_rows'][0]['source'] == 'void'
        if recent_count:
            assert not decision.ready and decision.reason_code == 'recent_price_change'
        else:
            assert decision.ready and decision.upload_price == Decimal('76.29') and decision.target_actual > 0


def test_morning_filters_both_loss_groups_without_second_finance_observation(tmp_path):
    excluded = ['sample']
    lists = {(bulk.BLOCKED_LIST, 4): ['b4', *excluded], (bulk.BLOCKED_LIST, 3): ['b3', *excluded],
             (bulk.LOSS_EXPORT, 4): ['b3', 'same-sku-4', *excluded],
             (bulk.LOSS_EXPORT, 3): ['b4', 'same-sku-3', *excluded]}
    dept = bulk.ERP_DEPARTMENTS[0]
    finance = {order: {'订单编号': order, '订单状态': label, '平台': 'Tiktok', '集团': 'GROUP', '部门': dept,
                       '店铺': 'SHOPPH', '毛利': '1', '修正毛利': '1', '修正一次毛利': '-1.01', '商品SKU列表': 'S1x1'}
               for order, label in [('b4', '可配货'), ('b3', '待处理'), ('same-sku-4', '可配货'), ('same-sku-3', '待处理')]}
    session = ExportSession(finance, lists)

    capture = bulk.capture_erp_bulk(Settings(_env_file=None, runtime_dir=tmp_path, erp_capture_bloc='GROUP'),
                                    excluded_order_ids=excluded, dedupe_blocked=True,
                                    web_session=(session.post, session.download))
    assert [(p, b['status']) for p, b in session.calls[:4]] == list(lists)
    assert session.batches == [['b4'], ['b3'], ['same-sku-4'], ['same-sku-3']]
    assert all(group['excluded_candidate_order_ids'] == ['sample'] for group in capture['groups'])
    assert capture['capture_complete'] and not check_originals(capture)['failures']
    children, unknown = department_captures(dict(capture, capture_id='parent', tk_sample_order_ids=['sample']), [dept])
    child = children[dept]
    assert not unknown
    assert child['observed_sources']['b4'] == ['blocked_allocatable', 'loss_pending']
    assert child['observed_sources']['b3'] == ['blocked_pending', 'loss_allocatable']
    preview = prepare_pricing(dict(child, capture_id='child')).report
    assert preview['evaluation_complete_sources'] == list(bulk.SOURCES)
    assert not any(issue['code'] == 'missing_order_finance' for issue in preview['issues'])
    assert [r['source'] for r in preview['references']['order_finance']['b4']] == ['blocked_allocatable']


def test_empty_void_list_never_fetches_regular_pools(tmp_path):
    session = ExportSession({})
    capture = bulk.capture_erp_bulk(Settings(_env_file=None, runtime_dir=tmp_path), void_order_ids=[],
                                    web_session=(session.post, session.download))
    assert capture['capture_complete'] and not session.calls
    assert [g['source'] for g in capture['groups']] == ['void']


@pytest.mark.parametrize('from_saved_capture', [False, True])
def test_daily_void_finance_deduplicates_orders_seen_by_earlier_scheduled_rounds(tmp_path, monkeypatch, from_saved_capture):
    from contextlib import nullcontext
    from datetime import date, time
    from types import SimpleNamespace
    from sqlalchemy import select
    from app.models import Job
    from app.services import erp_workflow, scheduled_departments
    from app.services.store import BEIJING, update_settings
    from app.worker import Worker
    from test_worker import setup

    day = date(2026, 12, 1)
    dept = bulk.ERP_DEPARTMENTS[0]
    fields = {order: {'订单编号': order, '订单状态': '作废', '平台': 'Tiktok',
                      '集团': 'GROUP', '部门': dept, '店铺': 'SHOPPH', '毛利': '0', '修正毛利': '0',
                      '修正一次毛利': '-2' if order == 'sample' else '0', '商品SKU列表': 'same-skux1',
                      '创建时间': '2026-11-30', 'item ID': 'P1', '订单属性': '正常订单',
                      '销售员': 'A', '实体仓库名称': 'W'} for order in ('early', 'noon', 'sample', 'profitable')}

    class MorningAndVoidSession(ExportSession):
        def post(self, path, body, **kwargs):
            if path == bulk.ORDER_EXPORT and 'orderOptimizeList' in body:
                assert body['startTime'] == body['endTime'] == '2026-11-30'
                ids = ['early'] if body['orderOptimizeList'] == ['few', 'delivery3'] else ['sample']
                return super().post(path, {'orderIdList': ids})
            return super().post(path, body, **kwargs)

    erp = MorningAndVoidSession(fields)
    engine, factory, service = setup(tmp_path)
    service.config = Settings(_env_file=None, runtime_dir=tmp_path, erp_capture_bloc='GROUP')
    service.factory = factory
    service.adapter = SimpleNamespace(mode='live')
    update_settings(factory, {'schedule_enabled': True})

    def void_list(settings, window, departments, session, directory, **kwargs):
        assert window[0].isoformat() == '2026-11-30T00:00:00+08:00'
        assert window[1].isoformat() == '2026-12-01T00:00:00+08:00'
        ids = {'early', 'noon', 'sample', 'profitable'}
        return ids, {dept: {'status': 'complete', 'order_ids': sorted(ids),
                            'nonnegative_order_ids': ['profitable']}}

    monkeypatch.setattr(erp_workflow, '_session', lambda settings: nullcontext((erp.post, erp.download)))
    monkeypatch.setattr(erp_workflow, 'ERP_DEPARTMENTS', (dept,))
    monkeypatch.setattr(scheduled_departments, 'ERP_DEPARTMENTS', (dept,))
    monkeypatch.setattr(erp_workflow, 'refresh_daily_fees', lambda *a, **k: {})
    monkeypatch.setattr(erp_workflow, '_capture_erp_fx', lambda settings: None)
    monkeypatch.setattr(erp_workflow, 'capture_tk_sample_orders', lambda *a, **k: nullcontext((['sample', 'unrelated-sample'], [])))
    monkeypatch.setattr(erp_workflow, 'capture_void_departments', void_list)
    monkeypatch.setattr(erp_workflow, '_capture_erp_sources', lambda *a: (None, None))
    monkeypatch.setattr(erp_workflow, '_prepare_evaluation', lambda *a, **k: lambda: {'status': 'completed', 'ready_prices': 0})
    regular, void = Worker(factory, service), Worker(factory, service, void_lane=True)
    try:
        for worker, hour, wanted in ((regular, 5, ['early']), (void, 5, ['noon']), (void, 18, [])):
            erp.batches.clear()
            worker.tick(datetime.combine(day, time(hour), BEIJING).timestamp())
            assert erp.batches == ([['early'], ['sample']] if worker is regular else [wanted] if wanted else [])
            for manifest in (tmp_path / 'erp-workflows').glob('*/result.json'):
                summary = json.loads(manifest.read_text())
                assert summary['tk_sample_list_count'] == 2 and summary['tk_sample_orders'] == 1
            if wanted == ['noon']:
                archive, = (tmp_path / 'erp-workflows').glob('*/void-orders.json')
                assert 'profitable' in json.loads(archive.read_text())['order_ids']
            if worker is regular and from_saved_capture:
                # 已有早班可从其原始采集归档读取，即使只持有采集编号。
                path, = (tmp_path / 'erp-round-orders').glob('*.json')
                path.unlink()
        with factory() as session:
            jobs = list(session.scalars(select(Job)))
            assert len(jobs) == 2 and all(j.state == 'done' and j.batch_id is None for j in jobs)
    finally:
        engine.dispose()
