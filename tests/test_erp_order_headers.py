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


@pytest.mark.parametrize('last_status,expected_calls', [(200, 3), (503, 3), (403, 1)])
def test_sample_retry_budget_is_per_page(tmp_path, monkeypatch, last_status, expected_calls):
    from app.adapters.erp_bulk_capture import _session
    from app.adapters.erp_order_headers import SampleListUnavailable, read_tk_sample_list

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
    with httpx.Client(transport=httpx.MockTransport(handler)) as client, _session(settings, client) as session:
        with pytest.raises(SampleListUnavailable) as failure:
            read_tk_sample_list(settings, session[0])
    assert failure.value.reason == ('empty' if last_status == 200 else 'failed')
    assert pages == [1] + [2] * expected_calls


def test_sample_list_refreshes_each_run_and_never_uses_legacy_history(tmp_path):
    from hashlib import sha256
    import sqlite3
    from unittest.mock import Mock
    from app.adapters.erp_order_headers import SampleListUnavailable, read_tk_sample_list

    def page(*orders, pages=1):
        return {'pages': pages, 'records': [{'orderid': order} for order in orders]}

    settings = Settings(_env_file=None, runtime_dir=tmp_path)
    scope = [settings.environment, settings.adapter_mode, settings.erp_capture_bloc, settings.erp_capture_platform_id]
    legacy = tmp_path / 'tk-samples' / sha256(json.dumps(scope).encode()).hexdigest() / 'daily.sqlite3'
    legacy.parent.mkdir(parents=True)
    with sqlite3.connect(legacy) as db:
        db.execute('CREATE TABLE samples (day TEXT PRIMARY KEY, ids TEXT NOT NULL, reason TEXT)')
        db.execute('INSERT INTO samples(day, ids) VALUES (?, ?)', ('2026-11-25', '["OLD"]'))
    previous = legacy.read_bytes()
    post = Mock(side_effect=[page('FRESH'), page(), page('PARTIAL', pages=2), OSError(), page('RECOVERED')])

    assert read_tk_sample_list(settings, post) == ['FRESH']
    for reason in ('empty', 'failed'):
        with pytest.raises(SampleListUnavailable) as failure:
            read_tk_sample_list(settings, post)
        assert failure.value.reason == reason
    assert read_tk_sample_list(settings, post) == ['RECOVERED']
    assert post.call_count == 5
    assert legacy.read_bytes() == previous


def test_order_export_finds_its_task_after_newer_finance_exports(monkeypatch):
    from app.adapters import erp_order_headers as headers

    monkeypatch.setattr(headers, 'EXPORT_POLL_LIMIT', 3)
    pages = []
    def post(path, body, **kwargs):
        pages.append(body['pageNum'])
        names = [f'finance-{n}' for n in range(100)] if body['pageNum'] == 1 else ['sample']
        return {'records': [dict(fileName=n, source='orderList', status='success', downloadUrl=n) for n in names]}

    assert headers.wait_order_export(post, 'sample')['downloadUrl'] == 'sample'
    assert pages == [1, 2]
