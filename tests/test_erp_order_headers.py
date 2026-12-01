import json
from pathlib import Path
import httpx
import pytest
from app.config import Settings


def run(tmp_path, mode='valid'):
    from app.adapters.erp_order_headers import capture_order_headers
    def handler(request):
        if request.url.path=='/newIp/system/login':
            return httpx.Response(200,json={'code':200,'data':{'accessToken':'SECRET'}})
        body=json.loads(request.content)
        assert body['filter1']=='r.orderid' and body['filter1value']=='O1\nO2'
        assert 'manyStatus' not in body and 'starttime' not in body
        rows=[{'orderid':i,'shopid':'STABLE','shopname':'SHOPPH','platform':'Tiktok',
               'orderNum':1,'sellNum':1,'customerEmail':'DO-NOT-ARCHIVE'} for i in ('O1','O2')]
        if mode=='wrong': rows[1]['orderid']='OUTSIDE'
        if mode=='missing': rows.pop()
        if mode=='duplicate': rows.append(dict(rows[1]))
        return httpx.Response(200,json={'code':0,'data':{'records':rows,'total':99 if mode=='total' else len(rows)}})
    settings=Settings(_env_file=None,runtime_dir=tmp_path,erp_username='U',erp_password='P')
    capture={'capture_id':'C1','synthetic':True,'sample_only':False,
             'groups':[{'candidate_order_ids':['O2','O1']}]}
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        return capture_order_headers(settings,capture,client=client)


def test_explicit_order_headers_archive_stable_owners_without_private_fields(tmp_path, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(Path, 'read_bytes', lambda *_: pytest.fail('订单归属不应回读文件计算哈希'))
        result=run(tmp_path)
    assert len(result['files']) == 1 and 'sha256' not in result['files'][0]
    assert result['acquisition_complete'] and set(result['orders']) == {'O1', 'O2'}
    assert result['orders']['O1']['shopid']=='STABLE'
    assert json.loads(Path(result['artifact_file']).read_text())==result
    assert all('DO-NOT-ARCHIVE' not in p.read_text() for p in tmp_path.rglob('*.json'))


@pytest.mark.parametrize('mode',['wrong','missing','duplicate'])
def test_only_unverified_orders_are_excluded_from_headers(tmp_path,mode):
    result=run(tmp_path,mode)
    assert not result['acquisition_complete']
    assert result['issues'] == [{'code':'order_header_unverified','order_ids':['O2']}]
    assert set(result['orders']) == {'O1'}


def test_header_total_changes_do_not_drop_verified_orders(tmp_path):
    result=run(tmp_path,'total')
    assert result['acquisition_complete']
    assert set(result['orders']) == {'O1', 'O2'}


@pytest.mark.parametrize('failure', ['rate', 'forbidden'])
def test_header_failed_batch_only_skips_current_orders(tmp_path, failure):
    from app.adapters.erp_order_headers import capture_order_headers
    calls = []

    def handler(request):
        if request.url.path.endswith('/login'):
            return httpx.Response(200, json={'code': 200, 'data': {'accessToken': 'TOKEN'}})
        order = json.loads(request.content)['filter1value']
        calls.append(order)
        if order == 'O2':
            return httpx.Response(403) if failure == 'forbidden' else httpx.Response(200, json={'code': 500003})
        row = {'orderid': order, 'shopid': 'SHOP', 'shopname': 'SHOPPH', 'platform': 'Tiktok'}
        return httpx.Response(200, json={'code': 0, 'data': {'records': [row], 'total': 1}})

    settings = Settings(_env_file=None, runtime_dir=tmp_path, erp_username='U', erp_password='P')
    capture = {'capture_id': 'C1', 'groups': [{'candidate_order_ids': ['O1', 'O2', 'O3']}]}
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = capture_order_headers(settings, capture, client=client, batch_size=1)
    assert calls == ['O1', 'O2', 'O3']
    assert result['rate_limit_observed'] is (failure == 'rate') and not result['acquisition_complete']
    assert set(result['orders']) == {'O1', 'O3'}
    assert [(i['order_ids'], i['error_kind']) for i in result['issues']] == [
        (['O2'], 'rate_limited' if failure == 'rate' else 'access_denied')]


def _sample_workbook(orders):
    from io import BytesIO
    from openpyxl import Workbook

    book = Workbook()
    book.active.append(['订单编号'])
    for order in orders:
        book.active.append([order])
    file = BytesIO()
    book.save(file)
    book.close()
    return file.getvalue()


def _capture_samples(tmp_path, handler):
    from app.adapters.erp_bulk_capture import _session
    from app.adapters.erp_order_headers import capture_tk_sample_orders

    def serve(request):
        if request.url.path.endswith('/login'):
            return httpx.Response(200, json={'code': 200, 'data': {'accessToken': 'test'}})
        return handler(request)

    settings = Settings(_env_file=None, runtime_dir=tmp_path, erp_username='U', erp_password='P')
    with httpx.Client(transport=httpx.MockTransport(serve)) as client, _session(settings, client) as session:
        with capture_tk_sample_orders(settings, session, tmp_path, day='2026-11-26') as captured:
            pass
        return captured


@pytest.mark.parametrize('responses,expected_status', [
    (['workbook'], 'complete'),
    (['timeout', 'partial', 'workbook'], 'complete'),
    (['timeout', 'partial', 503], 'failed'),
    ([503, 503, 503], 'failed'),
    ([403], 'failed'),
])
def test_daily_sample_ids_are_independent_of_excel(tmp_path, responses, expected_status):
    from app.adapters.erp_bulk_capture import BLOCKED_LIST, ORDER_EXPORT, TASKS

    exports = []
    pages = []
    downloads = []

    def handler(request):
        path = request.url.path
        if request.method == 'GET':
            downloads.append(path)
            result = responses[min(len(downloads), len(responses)) - 1]
            if result == 'timeout':
                raise httpx.ReadTimeout('download timed out')
            if result == 'partial':
                return httpx.Response(200, content=b'PK\x03\x04incomplete')
            if result == 'workbook':
                return httpx.Response(200, content=_sample_workbook(['O002']))
            return httpx.Response(result)
        body = json.loads(request.content)
        if path == BLOCKED_LIST:
            page = body['page']
            settings = Settings(_env_file=None)
            assert body == {'sampleOrder': '1', 'ptid': settings.erp_capture_platform_id,
                            'blocs': settings.erp_capture_bloc, 'limit': 999, 'page': page}
            pages.append(page)
            orders = [f'O{i:03d}' for i in range(101)]
            return httpx.Response(200, json={'code': 0, 'data': {
                'pages': 1, 'records': [{'orderid': order} for order in orders]}})
        if path == ORDER_EXPORT:
            exports.append(body['orderIdList'])
            return httpx.Response(200, json={'code': 200, 'data': '下载任务【样品订单表】'})
        assert path == TASKS
        return httpx.Response(200, json={'code': 200, 'data': [
            {'fileName': '样品订单表', 'source': 'orderList', 'status': 'success', 'downloadUrl': '/sample'}]})

    ids, files = _capture_samples(tmp_path, handler)
    assert ids == [f'O{i:03d}' for i in range(101)]
    assert downloads == ['/sample'] * len(responses)
    assert files[0]['attempts'] == len(downloads)
    assert files[0]['status'] == expected_status
    assert files[0]['order_count'] == 101
    if expected_status == 'failed':
        assert files[0]['filter_source'] == 'erp_sample_list'
    else:
        assert Path(files[0]['file']).is_file()
    assert pages == [1]
    assert exports == [[f'O{i:03d}' for i in range(101)]]


@pytest.mark.parametrize('fault,first_trace', [
    ('submission_timeout', ['submit']),
    ('unbound', ['submit']),
    ('pending', ['submit', 'poll', 'poll', 'poll']),
    ('query_unavailable', ['submit', 'poll', 'poll', 'poll']),
    ('query_recovers', ['submit', 'poll', 'poll', 'get']),
    ('query_resets_on_pending', ['submit'] + ['poll'] * 6 + ['get']),
    ('task_failed_once', ['submit', 'poll', 'submit', 'poll', 'get']),
    ('task_failed', ['submit', 'poll'] * 3),
])
def test_sample_export_stays_with_known_task_and_continues_other_chunks(tmp_path, monkeypatch, fault, first_trace):
    from app.adapters.erp_bulk_capture import BLOCKED_LIST, ORDER_EXPORT, TASKS

    poll_limit = 7 if fault in ('query_unavailable', 'query_resets_on_pending') else 3
    monkeypatch.setattr('app.adapters.erp_order_headers.EXPORT_POLL_LIMIT', poll_limit)
    orders = [f'O{i:04d}' for i in range(1001)]
    traces = {'first': [], 'second': []}
    from app.adapters import erp_order_headers
    wait = erp_order_headers._wait_sample_export
    polling = None

    def wait_for_chunk(post, name):
        nonlocal polling
        polling = name
        return wait(post, name)

    monkeypatch.setattr(erp_order_headers, '_wait_sample_export', wait_for_chunk)

    def handler(request):
        path = request.url.path
        if request.method == 'GET':
            chunk = path.lstrip('/')
            traces[chunk].append('get')
            return httpx.Response(200, content=_sample_workbook(['O0000' if chunk == 'first' else 'O1000']))
        body = json.loads(request.content)
        if path == BLOCKED_LIST:
            offset = (body['page'] - 1) * 100
            return httpx.Response(200, json={'code': 0, 'data': {
                'pages': 11, 'records': [{'orderid': order} for order in orders[offset:offset + 100]]}})
        if path == ORDER_EXPORT:
            chunk = 'first' if body['orderIdList'][0] == 'O0000' else 'second'
            traces[chunk].append('submit')
            if chunk == 'first' and fault == 'submission_timeout':
                raise httpx.ReadTimeout('ERP accepted the task but the response timed out')
            data = '' if chunk == 'first' and fault == 'unbound' else f'下载任务【{chunk}】'
            return httpx.Response(200, json={'code': 200, 'data': data})
        assert path == TASKS
        chunk = polling
        assert traces['second'][:1] == ['submit']
        traces[chunk].append('poll')
        polls = traces[chunk].count('poll')
        status = 'success'
        if chunk == 'first':
            if fault == 'pending':
                status = 'pending'
            if fault == 'query_unavailable':
                return httpx.Response(503)
            if fault == 'query_recovers' and polls == 1:
                raise httpx.RemoteProtocolError('incomplete response')
            if fault == 'query_resets_on_pending':
                if polls in (1, 2, 4, 5):
                    return httpx.Response(503)
                if polls == 3:
                    status = 'pending'
            if fault == 'task_failed' or (fault == 'task_failed_once' and traces[chunk].count('submit') == 1):
                status = 'failed'
        return httpx.Response(200, json={'code': 200, 'data': [
            {'fileName': chunk, 'source': 'orderList', 'status': status, 'downloadUrl': f'/{chunk}'}]})

    ids, files = _capture_samples(tmp_path, handler)
    assert ids == orders
    assert traces == {'first': first_trace, 'second': ['submit', 'poll', 'get']}
    assert files[0]['attempts'] == first_trace.count('get')
    if 'get' in first_trace:
        assert files[0]['status'] == 'complete'
    else:
        assert files[0]['status'] == 'failed' and files[0]['filter_source'] == 'erp_sample_list'
    assert files[1]['status'] == 'complete'
    assert Path(files[1]['file']).is_file()


@pytest.mark.parametrize('last_status,expected_calls', [(200, 3), (503, 3), (403, 1)])
def test_sample_retry_budget_is_per_page(tmp_path, monkeypatch, last_status, expected_calls):
    from unittest.mock import Mock
    from app.adapters.erp_bulk_capture import _session
    from app.adapters.erp_order_headers import capture_tk_sample_orders

    pages = []
    monkeypatch.setattr('app.adapters.erp_bulk_capture.sleep', lambda delay: None)

    def handler(request):
        if request.url.path.endswith('/login'):
            return httpx.Response(200, json={'code': 200, 'data': {'accessToken': 'test'}})
        page = json.loads(request.content)['page']
        pages.append(page)
        if page == 2:
            if last_status == 403:
                return httpx.Response(403)
            if pages.count(2) == 1:
                raise httpx.ReadTimeout('timeout')
            if pages.count(2) == 2:
                return httpx.Response(200, content=b'invalid json')
            if last_status == 503:
                return httpx.Response(503)
        return httpx.Response(200, json={'code': 0, 'data': {'records': [], 'pages': 2}})

    settings = Settings(_env_file=None, runtime_dir=tmp_path, erp_username='U', erp_password='P')
    warning = Mock()
    with httpx.Client(transport=httpx.MockTransport(handler)) as client, _session(settings, client) as session:
        with capture_tk_sample_orders(settings, session, tmp_path, day='2026-11-26', on_warning=warning) as captured:
            assert captured == ([], [])
    warning.assert_called_once_with('empty' if last_status == 200 else 'failed', None)
    assert pages == [1] + [2] * expected_calls


def test_sample_list_refreshes_each_run_and_falls_back_only_to_a_previous_success(tmp_path):
    from unittest.mock import Mock
    from app.adapters.erp_order_headers import _round_sample_ids

    def page(*orders):
        return {'pages': 1, 'records': [{'orderid': order} for order in orders]}

    settings = Settings(_env_file=None, runtime_dir=tmp_path)
    post = Mock(side_effect=[page('OLD'), page('NEW'), page('LATER-TODAY'), page('FUTURE'), page(),
                             dict(page('PARTIAL'), pages=2), OSError(), page(), page('RECOVERED')])
    warning = Mock(side_effect=RuntimeError('outbox unavailable'))

    def select(day):
        return _round_sample_ids(settings, day, post, warning)

    assert select('2026-11-20') == (['OLD'], True)
    assert select('2026-11-24') == (['NEW'], True)
    assert select('2026-11-24') == (['LATER-TODAY'], True)
    assert select('2026-11-28') == (['FUTURE'], True)
    warning.assert_not_called()
    assert select('2026-11-24') == (['LATER-TODAY'], False)
    warning.assert_called_with('empty', '2026-11-24')
    assert select('2026-11-25') == (['LATER-TODAY'], False)
    warning.assert_called_with('failed', '2026-11-24')
    assert select('2026-11-19') == ([], False)
    warning.assert_called_with('empty', None)
    assert select('2026-11-25') == (['RECOVERED'], True)
    assert post.call_count == 9


@pytest.mark.parametrize('change', [{'environment': 'staging'}, {'adapter_mode': 'file'}, {'erp_capture_bloc': 'Other'},
                                    {'erp_capture_platform_id': 'Other'}])
def test_sample_fallback_does_not_cross_scopes(tmp_path, change):
    from unittest.mock import Mock
    from app.adapters.erp_order_headers import _round_sample_ids

    settings = Settings(_env_file=None, runtime_dir=tmp_path)
    post = Mock(return_value={'pages': 1, 'records': [{'orderid': 'PRIVATE'}]})
    assert _round_sample_ids(settings, '2026-11-25', post, None) == (['PRIVATE'], True)
    other = settings.model_copy(update=change)
    post.return_value = {'pages': 1, 'records': []}
    warning = Mock()
    for day in ['2026-11-25', '2026-11-26', '2026-11-26']:
        assert _round_sample_ids(other, day, post, warning) == ([], False)
        warning.assert_called_with('empty', None)
    assert post.call_count == 4


def test_deferred_sample_export_finds_its_task_after_newer_finance_exports(monkeypatch):
    from app.adapters import erp_order_headers as headers

    monkeypatch.setattr(headers, 'EXPORT_POLL_LIMIT', 3)
    pages = []
    def post(path, body, **kwargs):
        pages.append(body['pageNum'])
        names = [f'finance-{n}' for n in range(100)] if body['pageNum'] == 1 else ['sample']
        return {'records': [dict(fileName=n, source='orderList', status='success', downloadUrl=n) for n in names]}

    assert headers._wait_sample_export(post, 'sample')['downloadUrl'] == 'sample'
    assert pages == [1, 2]


def test_overlapping_rounds_refresh_and_archive_their_own_sample_orders(tmp_path):
    from app.adapters.erp_bulk_capture import BLOCKED_LIST, ORDER_EXPORT, TASKS
    from app.adapters.erp_order_headers import capture_tk_sample_orders

    inbox = iter(['MORNING', 'NOON'])
    tasks = []
    downloads = []

    def post(path, body, **kwargs):
        if path == BLOCKED_LIST:
            return {'pages': 1, 'records': [{'orderid': next(inbox)}]}
        if path == ORDER_EXPORT:
            name, = body['orderIdList']
            tasks.append(name)
            return f'下载任务【{name}】'
        assert path == TASKS
        return [dict(fileName=name, source='orderList', status='success', downloadUrl=name) for name in reversed(tasks)]

    def download(name, read):
        downloads.append(name)
        return read(lambda: _sample_workbook([name]))

    settings = Settings(_env_file=None, runtime_dir=tmp_path)
    morning, noon = tmp_path / 'morning', tmp_path / 'noon'
    morning.mkdir()
    noon.mkdir()
    with capture_tk_sample_orders(settings, (post, download), morning, day='2026-11-25') as (early_ids, early):
        assert early_ids == ['MORNING'] and downloads == []
        with capture_tk_sample_orders(settings, (post, download), noon, day='2026-11-25') as (later_ids, later):
            assert later_ids == ['NOON'] and tasks == ['MORNING', 'NOON'] and downloads == []
        assert downloads == ['NOON']
    assert downloads == ['NOON', 'MORNING']
    assert all(report[0]['status'] == 'complete' for report in (early, later))
    assert Path(early[0]['file']).parent == morning and Path(later[0]['file']).parent == noon
