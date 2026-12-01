"""Read-only diagnostics for sale queries. All external requests use MockTransport."""
from contextlib import nullcontext
import json
from io import BytesIO
from pathlib import Path
from time import time_ns

import httpx
from openpyxl import Workbook

from app.adapters import current_pricing_fees as fees, sales_batch_export as export
from app.adapters import sales_batch_controls as batch, sales_platform_capture as platform
from app.adapters import official_price_logs as history
from app.adapters.sales_auth import LOGIN_PATH, SalesAuth
from app.config import Settings
from app.domain.types import VariantKey
from app.services import erp_workflow as workflow
from test_daily_sales_fees import fixtures as fee_rows
from test_sales_batch_controls import controls, parent_rows
from test_sales_capture import capture as manual_capture, settings as manual_settings, transport as manual_transport


def log(hypothesis, location, message, **data):
    # region agent log
    with Path('/home/developer/projects/loss-repricing/.cursor/debug-ace261.log').open('a', encoding='utf-8') as file:
        file.write(json.dumps({'sessionId': 'ace261', 'runId': 'local-mock', 'hypothesisId': hypothesis,
                               'location': location, 'message': message, 'data': data,
                               'timestamp': time_ns() // 1_000_000}, ensure_ascii=False) + '\n')
    # endregion


def config(tmp_path):
    return Settings(_env_file=None, runtime_dir=tmp_path, erp_capture_bloc='GROUP', vendor_username='test',
                    vendor_password='test', sales_request_interval_seconds=0, live_submit_enabled=False)


def login():
    return httpx.Response(200, json={'access_token': 'mock-token', 'expires_in': 3600})


def client(route):
    return httpx.Client(transport=httpx.MockTransport(
        lambda request: login() if request.url.path == LOGIN_PATH else route(request)))


def test_department_queue(tmp_path, monkeypatch):
    trace = []
    departments = ('A', 'B', 'C')
    monkeypatch.setattr(workflow, 'ERP_DEPARTMENTS', departments)
    monkeypatch.setattr(workflow, 'refresh_daily_fees', lambda *a, **kw: None)
    monkeypatch.setattr(workflow, '_capture_round_fx', lambda *a: None)
    monkeypatch.setattr(workflow, '_session', lambda *a: nullcontext())
    monkeypatch.setattr(workflow, 'capture_erp_bulk', lambda *a, **kw: {'groups': [], 'capture_complete': True})
    monkeypatch.setattr(workflow, 'capture_tk_sample_orders', lambda *a, **k: nullcontext(([], [])))
    monkeypatch.setattr(workflow, 'save_capture', lambda _, data: {'capture_id': 'synthetic', **data})
    monkeypatch.setattr(workflow, 'department_captures', lambda *_: ({d: {'department': d, 'capture_complete': True,
        'cleaning_status': 'saved'} for d in departments}, {}))
    monkeypatch.setattr(workflow, '_capture_erp_sources', lambda *_: ({}, {}))
    def collect(_, capture, **kwargs):
        name = capture['department']
        trace.append([name, 'start'])
        try:
            if name == 'B':
                from app.adapters.base import SourceUnavailable
                raise SourceUnavailable('mock department failure')
            return lambda: {'status': 'completed', 'ready_prices': 1}
        finally:
            trace.append([name, 'end'])
    monkeypatch.setattr(workflow, '_prepare_evaluation', collect)
    result = workflow.run_workflow(config(tmp_path), departments_to_collect=departments)
    # region agent log
    log('A', 'erp_workflow.run_workflow', 'department queue', trace=trace,
        statuses=[r['status'] for r in result['departments']], ready=result['ready_prices'])
    # endregion


def test_daily_retry_scope(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    from types import SimpleNamespace

    from app.models import Job
    from app.services import scheduled_departments, execution, erp_department_pricing
    from app.services.store import enqueue
    from app.worker import Worker
    from test_worker import setup

    engine, factory, service = setup(tmp_path)
    service.config, service.factory, service.adapter = config(tmp_path), factory, SimpleNamespace(mode='live')
    attempts, executed = [], []
    departments = ('A', 'B')
    def collect(_, *, on_department, departments_to_collect=None):
        plans = departments if departments_to_collect is None else departments_to_collect
        attempts.append(list(plans))
        results = []
        for department in plans:
            status = 'failed' if department == 'A' and len(attempts) == 1 else 'completed'
            scope = {'department': department, 'status': status}
            results.append(scope)
            on_department(scope)
        return {'departments': results, 'group_capture_id': 'mock'}
    monkeypatch.setattr(scheduled_departments, 'run_workflow', collect)
    monkeypatch.setattr(erp_department_pricing, 'load_department_batch', lambda _, day, scope: scope['department'])
    def execute(_, name):
        executed.append(name)
        return 'mock-' + name
    monkeypatch.setattr(execution, 'PricingService', lambda *_: SimpleNamespace(run_department_batch=execute, close=lambda: None))
    day = '2026-11-27'
    now = datetime(2026, 11, 27, 4, tzinfo=timezone.utc).timestamp()
    job_id = enqueue(factory, 'run', {'date': day}, 'daily:' + day)
    try:
        worker = Worker(factory, service)
        monkeypatch.setattr(worker, '_alert', lambda *_a, **_k: None)
        monkeypatch.setattr(worker, '_archive_enabled', lambda _: False)
        worker.tick(now)
        with factory() as session:
            job = session.get(Job, job_id)
            first_state, wait_s = job.state, round(job.lease_until - now)
        worker.tick(now + 301)
        with factory() as session:
            state = session.get(Job, job_id).state
    finally:
        engine.dispose()
    # region agent log
    log('A', 'scheduled_departments.run_daily_departments/worker._run_job', 'scheduled collection retry scope',
        attempts=attempts, first_state=first_state, wait_s=wait_s, final_state=state,
        completed_batch_callbacks=sorted(executed))
    # endregion


def test_export_task_retry_and_matching(tmp_path, monkeypatch):
    product = '1234567890123456701'
    for mode in ('task_list_503', 'create_timeout', 'multiple_new_tasks', 'known_task_id'):
        calls = {'list': 0, 'create': 0, 'download': 0}
        clock = [0]
        monkeypatch.setattr(export, 'monotonic', lambda: clock[0])
        monkeypatch.setattr(export, 'sleep', lambda seconds: clock.__setitem__(0, clock[0] + seconds))
        def route(request):
            if request.url.path == export.TASKS:
                calls['list'] += 1
                if mode == 'task_list_503':
                    return httpx.Response(503)
                if not calls['create']:
                    rows = []
                else:
                    rows = [{'id': n, 'taskType': 1, 'status': 3,
                             'excelUrl': 'http://121.46.237.218:19110/mock.xlsx'} for n in ('1', '2')]
                return httpx.Response(200, json={'resp_code': 0, 'datas': {'data': rows}})
            if request.url.path == export.EXPORT:
                calls['create'] += 1
                if mode == 'create_timeout':
                    raise httpx.ReadTimeout('mock timeout')
                return httpx.Response(200, json={'resp_code': 0, 'datas': {'id': '1'} if mode == 'known_task_id' else None})
            assert request.url.path == '/mock.xlsx'
            calls['download'] += 1
            return httpx.Response(200, content=workbook((product,)))
        state = {}
        with client(route) as mock:
            try:
                _, _, rows = export._export_file(mock, SalesAuth(config(tmp_path), mock), [product], 'GROUP',
                                                 checkpoint=lambda step: state.update(step))
                outcome = f'rows:{len(rows)}'
            except (httpx.HTTPError, ValueError) as error:
                outcome = str(error) if type(error) is ValueError else type(error).__name__
        # region agent log
        log('B', 'sales_batch_export._export_file', 'export tracking and retries', scenario=mode, calls=calls,
            virtual_wait_s=clock[0], state=state.get('state'), outcome=outcome)
        # endregion


def workbook(products):
    book = Workbook()
    book.active.append(export.COLUMNS)
    for product in products:
        row = {'集团': 'GROUP', '店铺名称': 'SHOPPH', '产品ID': product, '商品ID': 'I' + product,
               '站点': 'PH', '本地主sku': 'MAIN', '本地子sku': 'LOCAL', '平台子sku': 'SKU'}
        book.active.append([row.get(column) for column in export.COLUMNS])
    buf = BytesIO()
    book.save(buf)
    book.close()
    return buf.getvalue()


def test_query_failure_propagation(tmp_path, monkeypatch):
    from app.adapters import sales_read
    monkeypatch.setattr(sales_read, 'sleep', lambda _: None)
    key = VariantKey(platform='TikTok', site='PH', shop_id='shop', product_id='P', item_id='IP', sku='SKU', warehouse='W')
    for endpoint, status in [('rates', 429), ('history', 403), ('history', 503)]:
        seen = []
        item = '1234567890123456701'
        def route(request):
            path = request.url.path
            if path == export.TASKS:
                seen.append('task_list')
                return httpx.Response(200, json={'resp_code': 0, 'datas': {'data': [
                    {'id': '1', 'taskType': 1, 'status': 3, 'excelUrl': 'http://121.46.237.218:19110/mock.xlsx'}]}})
            if path == export.EXPORT:
                seen.append('create_export')
                return httpx.Response(200, json={'resp_code': 0, 'datas': {'id': '1'}})
            if path == '/mock.xlsx':
                seen.append('download')
                return httpx.Response(200, content=workbook((item,)))
            if path == export.CURRENCY_RATES:
                seen.append('rates')
                return httpx.Response(status, json=[]) if endpoint == 'rates' else httpx.Response(200, json=[])
            if path == history.COUNT_PATH:
                seen.append('history')
                return httpx.Response(status)
            assert path == platform.ACTIVITY_PATH
            seen.append('parents')
            rows = [{'productId': item, 'shopName': 'SHOPPH', 'bloc': 'GROUP', 'shopId': 'shop'}]
            return httpx.Response(200, json={'code': 0, 'count': 1, 'data': rows})
        settings = config(tmp_path)
        capture = {'capture_id': 'mock', 'synthetic': True, 'groups': []}
        with client(route) as mock:
            auth = SalesAuth(settings, mock)
            sales = export.capture_sales_batch(settings, capture, {'order': [item]},
                {'order': {'erp_shop': 'SHOPPH', 'shop_id': 'shop'}}, client=mock, auth=auth)
            protected = history.capture_recent_price_changes(settings, [key], client=mock, auth=auth)
            controls_result = batch.capture_batch_controls(settings, capture,
                [{'erp_shop': 'SHOPPH', 'product_id': item, 'item_id': 'I' + item}], sales=sales, client=mock, auth=auth)
        # region agent log
        log('C', 'sales_auth.collection_headers', 'shared department query state', scenario=endpoint,
            injected_status=status, requests=seen, sales_rows=len(sales['variants']),
            history_queries=len(protected['queries']), parent_http_calls=seen.count('parents'),
            stopped=auth.stopped_http_status, control_records=len(controls_result['records']))
        # endregion


def test_row_and_pagination_isolation(tmp_path):
    from app.adapters.sales_capture import capture_sales_sources
    item = '1234567890123456701'
    try:
        rows = export._parse_export(workbook((item, 'not-requested')), {item}, 'GROUP')
        export_outcome = len(rows)
    except ValueError as error:
        export_outcome = str(error)
    with httpx.Client(transport=manual_transport(drift=True)) as mock:
        manual = capture_sales_sources(manual_settings(tmp_path), manual_capture(), client=mock, page_size=1)

    data = fee_rows()
    data['departments'] = [dict(data['departments'][0], id=i) for i in range(101)]
    fee_pages = []
    def fee_route(request):
        name = {fees.OVERSEAS: 'overseas', fees.PUBLIC: 'public', fees.DEPARTMENT: 'departments',
                fees.LOGISTICS: 'logistics', fees.SHOPS: 'shops'}[request.url.path]
        rows = data[name]
        if name == 'shops':
            return httpx.Response(200, json={'resp_code': 0, 'datas': rows})
        page = json.loads(request.content)['page']
        value = {'code': 0, 'count': len(rows), 'data': rows[(page - 1) * 100:page * 100]}
        if name == 'departments':
            if page == 2:
                value['count'] += 1
            fee_pages.append([page, value['count'], len(value['data'])])
        if name not in ('overseas', 'public'):
            value = {'resp_code': 0, 'datas': value}
        return httpx.Response(200, json=value)
    with client(fee_route) as mock:
        daily = fees.refresh_daily_fees(config(tmp_path), client=mock, synthetic=True)
    # region agent log
    log('D', 'sales_batch_export._parse_export/current_pricing_fees._collect/sales_capture.pages',
        'row and pagination isolation', export_outcome=export_outcome,
        manual_http_pages=[f['http_status'] for f in manual['files'] if f['stage'] == 'product'],
        manual_products=len(manual['products']), manual_issues=[i['code'] for i in manual['issues']],
        fee_pages=fee_pages, fee_rows={name: len(rows) for name, rows in daily['raw'].items()})
    # endregion


def test_partial_parent_results(tmp_path, monkeypatch):
    from app.adapters import sales_read
    monkeypatch.setattr(sales_read, 'sleep', lambda _: None)
    products = [f'P{i:03d}' for i in range(101)]
    trace = []
    def route(request):
        body = json.loads(request.content)
        ids, page = body['productIdStr'].split(), body['page']
        trace.append([ids[0], page])
        if ids[0] == 'P050' and page == 2:
            return httpx.Response(503)
        rows = parent_rows(ids)
        if ids[0] == 'P050':
            rows += parent_rows(ids, 'OTHER')
        return httpx.Response(200, json={'code': 0, 'count': len(rows) + (len(rows) == 100), 'data': rows})
    result = controls(tmp_path, products, route)
    # region agent log
    log('E', 'sales_batch_controls.capture_batch_controls', 'failed later page and next batch',
        calls=trace, records=len(result['records']), issues=len(result['issues']),
        next_batch_retained=any(row['product_id'] == products[-1] for row in result['records']))
    # endregion
