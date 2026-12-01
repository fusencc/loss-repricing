import pytest

from app.adapters.sales_batch_export import select_export_candidates


def test_export_polling_waits_180_seconds_without_resubmitting(monkeypatch):
    from types import SimpleNamespace

    import httpx

    from app.adapters import sales_batch_export as sales

    elapsed = [0]
    submissions, queries = [], []
    monkeypatch.setattr(sales, 'monotonic', lambda: elapsed[0])
    monkeypatch.setattr(sales, 'sleep', lambda seconds: elapsed.__setitem__(0, elapsed[0] + seconds))

    def route(request):
        if request.url.path == sales.EXPORT:
            submissions.append(elapsed[0])
            return httpx.Response(200, json={'resp_code': 0, 'datas': {'id': '1'}})
        assert request.url.path == sales.TASKS
        queries.append(elapsed[0])
        return httpx.Response(200, json={'resp_code': 0, 'datas': {'data': []}})

    auth = SimpleNamespace(collection_headers=lambda: {})
    with httpx.Client(transport=httpx.MockTransport(route)) as client:
        with pytest.raises(ValueError, match='sales_export_timeout'):
            sales._export_file(client, auth, ['12345678901'], '样例集团')

    assert elapsed[0] == 180
    assert queries == [0, *range(0, 181, 5)]
    assert submissions == [0]


def test_select_export_candidates_deduplicates_and_rejects_mixed_margin():
    def row(order, amount, product):
        return {'orderid': order, 'fields': {'修正一次毛利': amount, 'item ID': product}}
    capture = {'groups': [
        {'source': 'loss_allocatable', 'candidate_order_ids': ['one', 'two', 'three'], 'rows': [
            row('one', '-1', '12345678901'), row('two', '1', '12345678902'),
            row('three', '-2', '12345678903')]},
        {'source': 'blocked_allocatable', 'candidate_order_ids': ['one', 'three'], 'rows': [
            row('one', '-1', '12345678901'), row('three', '2', '12345678903')]},
    ]}
    assert select_export_candidates(capture, {'one', 'two', 'three'}) == {'one': ('12345678901',)}


def test_export_download_verifies_coverage_and_uses_original_headers(tmp_path):
    from io import BytesIO

    import httpx
    import pytest
    from openpyxl import Workbook

    from app.adapters.sales_batch_export import COLUMNS, EXPORT, TASKS, _export_file
    from app.adapters.sales_auth import SalesAuth
    from app.config import Settings

    first, second = '1234567890123456701', '1234567890123456702'
    book = Workbook()
    sheet = book.active
    sheet.append(COLUMNS)
    for product in (first, second):
        row = {'产品ID': product, '集团': '集团二部', '商品ID': product + '0', 'VAT费率': 7.5}
        sheet.append([row.get(column) for column in COLUMNS])
    buffer = BytesIO()
    book.save(buffer)
    book.close()

    calls = []
    def route(request):
        path = request.url.path
        calls.append(path)
        if path.endswith('/token'):
            return httpx.Response(200, json={'access_token':'test-token','expires_in':3600})
        if path == EXPORT:
            import json
            body = json.loads(request.content)
            assert body['productIdStr'].split()[0] == first
            assert {'折扣', '海外仓库存', 'erp成本价', '包装重量'} <= set(body['exportField'])
            return httpx.Response(200, json={'resp_code': 0, 'datas': None})
        if path == TASKS:
            data = [] if calls.count(TASKS) % 2 else [
                {'id': '1', 'taskType': 1, 'status': 3, 'excelUrl': 'http://121.46.237.218:19110/export.xlsx'}]
            return httpx.Response(200, json={'resp_code': 0, 'datas': {'data': data}})
        assert 'Authorization' not in request.headers
        return httpx.Response(200, content=buffer.getvalue())

    with httpx.Client(transport=httpx.MockTransport(route)) as client:
        auth = SalesAuth(Settings(_env_file=None,vendor_username='U',vendor_password='P',
                                  sales_request_interval_seconds=0),client)
        _, task_id, rows = _export_file(client, auth, [first, second], '集团二部')
        assert task_id == '1'
        assert [row['商品ID'] for _, row in rows] == [first + '0', second + '0']
        assert rows[0][1]['VAT费率'] == 7.5
        with pytest.raises(ValueError, match='sales_export_outside_request'):
            _export_file(client, auth, [first, '1234567890123456703'], '集团二部')


@pytest.mark.parametrize('first_rate_status', [200, 503])
def test_partial_export_keeps_variants_and_reports_only_missing_shop_product_pairs(tmp_path, first_rate_status):
    from io import BytesIO

    import httpx
    from openpyxl import Workbook

    from app.adapters import sales_batch_export as sales
    from app.config import Settings

    found, missing = '1234567890123456701', '1234567890123456702'
    book = Workbook()
    sheet = book.active
    sheet.append(sales.COLUMNS)
    sheet.append(['集团二部' if col == '集团' else None for col in sales.COLUMNS])
    for sku in ('A', 'B'):
        row = {'集团': '集团二部', '店铺名称': 'SHOPPH', '站点': 'PH', '产品ID': found,
               '本地主sku': 'MAIN', '本地子sku': sku, '平台子sku': sku, '商品ID': 'I' + sku}
        sheet.append([row.get(column) for column in sales.COLUMNS])
    buffer = BytesIO()
    book.save(buffer)
    book.close()

    calls = []

    def route(request):
        path = request.url.path
        calls.append(path)
        if path.endswith('/token'):
            return httpx.Response(200, json={'access_token': 'test', 'expires_in': 3600})
        if path == sales.EXPORT:
            return httpx.Response(200, json={'resp_code': 0, 'datas': {'id': '1'}})
        if path == sales.TASKS:
            tasks = [{'id': '1', 'taskType': 1, 'status': 3, 'excelUrl': 'http://121.46.237.218:19110/export.xlsx'}]
            return httpx.Response(200, json={'resp_code': 0, 'datas': {'data': tasks}})
        if path == sales.CURRENCY_RATES:
            if calls.count(path) == 1 and first_rate_status == 503:
                return httpx.Response(503)
            return httpx.Response(200, json=[{'id': '1', 'name': 'CNY', 'rate': '1'},
                                             {'id': '2', 'name': 'PHP', 'rate': '0.12'}])
        assert path == '/export.xlsx'
        return httpx.Response(200, content=buffer.getvalue())

    settings = Settings(_env_file=None, runtime_dir=tmp_path, vendor_username='u', vendor_password='p',
                        sales_request_interval_seconds=0)
    candidates = {'O1': [found], 'O2': [missing], 'O3': [found]}
    scopes = {order: {'erp_shop': shop, 'shop_id': shop + '-id'} for order, shop in
              [('O1', 'SHOPPH'), ('O2', 'SHOPPH'), ('O3', 'OTHERPH')]}
    with httpx.Client(transport=httpx.MockTransport(route)) as client:
        result = sales.capture_sales_batch(settings, {'capture_id': 'test', 'groups': []}, candidates, scopes, client=client)
    assert [(v['shopName'], v['productId'], v['localSellerSku'], v['sellerSkuId']) for v in result['variants']] == [
        ('SHOPPH', found, 'A', 'IA'), ('SHOPPH', found, 'B', 'IB')]
    assert {row['name']: row['rate'] for row in result['currency_rates']} == {'CNY': '1', 'PHP': '0.12'}
    assert calls.count(sales.EXPORT) == calls.count('/export.xlsx') == 1
    assert calls.count(sales.CURRENCY_RATES) == (2 if first_rate_status == 503 else 1)
    assert not result['acquisition_complete']
    assert result['issues'] == [
        {'code': 'sales_export_shop_product_missing', 'product_id': found, 'shop': 'OTHERPH'},
        {'code': 'sales_export_shop_product_missing', 'product_id': missing, 'shop': 'SHOPPH'}]


def test_official_history_filters_candidates_before_online_preparation(monkeypatch):
    from types import SimpleNamespace

    from app.services import erp_workflow

    def target(item_id):
        return {'key': {'platform': 'TikTok', 'shop_id': 'shop', 'site': 'PH',
                        'product_id': 'parent', 'item_id': item_id,
                        'sku': item_id + '-sku', 'warehouse': 'warehouse'}}

    protected, allowed = target('protected'), target('allowed')
    calls = []

    def recent(settings, keys, **kwargs):
        calls.append('official-history')
        assert [key.item_id for key in keys] == ['protected', 'allowed']
        return 'official-source'

    monkeypatch.setattr(erp_workflow, 'capture_recent_price_changes', recent)
    monkeypatch.setattr(erp_workflow, 'recent_price_log_for',
                        lambda _, key: SimpleNamespace(count=int(key.item_id == 'protected')))
    source, eligible, filtered = erp_workflow.filter_candidate_history({}, [protected, allowed])
    assert source == 'official-source'
    assert calls == ['official-history']
    assert eligible == [allowed]
    assert [row['status'] for row in filtered] == ['history_protected', 'passed']


def test_batch_prices_are_used_only_when_current_platform_confirms_them():
    from app.adapters.live_online_preparation import prepare_online_states
    from test_live_online_preparation import sources

    capture, targets, inputs = sources()
    record = inputs['platform']['records'][0]
    record['company_activity_locked'] = False
    record['current_variants'][0]['marketPrice'] = None
    record['data']['skus'][0]['price']['tax_exclusive_price'] = '55.50'
    exported = {'币种': 'PHP', '税前价': '42.99', '含vat价格': '61.49', '营销价格': '', '折扣': '', '活动类型': '',
                '7天销量': '7', '海外仓公式利润率(%)': '-14.93', '海外仓库存': '114'}
    inputs['sales'].update(source_mode='online_sku_batch_export', variants=[
        {'shopName': 'SHOPPH', 'productId': 'P1', 'sellerSkuId': 'I1',
         'batch_pricing': exported, 'export_ref': 'SALES/001.xlsx:2'}
    ])
    report = prepare_online_states(capture, targets, **inputs)
    assert report['online'][0]['state']['marketing_price'] == '61.49'
    assert report['online'][0]['state']['tax_exclusive_price'] == '42.99'
    assert not report['issues']
    exported['含vat价格'] = '60'
    report = prepare_online_states(capture, targets, **inputs)
    assert not report['online']
    assert report['issues'][0]['reason'] == '批量导出价格与当前平台快照不一致'


@pytest.mark.parametrize(("off", "compatible"), [("50", True), ("90", False)])
def test_batch_discount_matches_current_marketing_price_at_display_precision(off, compatible):
    from decimal import Decimal

    from app.adapters.live_online_preparation import prepare_online_states
    from app.domain.money import MoneyRatio
    from app.domain.types import OnlineState
    from test_live_online_preparation import sources

    capture, targets, inputs = sources()
    inputs['platform']['records'][0]['current_variants'][0]['marketPrice'] = '30.75'
    inputs['sales'].update(source_mode='online_sku_batch_export', variants=[
        {'shopName': 'SHOPPH', 'productId': 'P1', 'sellerSkuId': 'I1', 'export_ref': 'SALES/001.xlsx:2',
         'batch_pricing': {'币种': 'PHP', '含vat价格': '61.49', '营销价格': '30.75',
                           '折扣': off, '活动类型': '直接折扣', '海外仓库存': '114'}}
    ])
    result = prepare_online_states(capture, targets, **inputs)
    if compatible:
        state = OnlineState.model_validate(result['online'][0]['state'])
        assert state.actual_price_and_discount() == (Decimal('30.75'), MoneyRatio(Decimal('0.5')))
    else:
        assert not result['online']
        assert result['issues'][0]['reason'] == '批量导出营销价与 OFF 折扣不一致'


def test_direct_profit_uses_exported_erp_cost_and_grams():
    from decimal import Decimal

    from app.adapters.live_online_preparation import prepare_online_states
    from test_live_online_preparation import configure_direct, sources
    from test_sales_fee_inputs import direct_source

    capture, targets, inputs = sources()
    _, rate = direct_source()
    configure_direct(inputs['fixed_fees']['config'], rate, 'PH')
    inputs['sales']['currency_rates'][1]['rate'] = '0.1'
    variant = inputs['platform']['records'][0]['current_variants'][0]
    variant.update(overseasStockSum=0, overseasStockWarehouseInfo='[]', warehousename='WH-PH',
                   localWeight=None, costPrice=None)
    inputs['sales'].update(source_mode='online_sku_batch_export', variants=[
        {'shopName': 'SHOPPH', 'productId': 'P1', 'sellerSkuId': 'I1', 'export_ref': 'SALES/001.xlsx:2',
         'batch_pricing': {'币种': 'PHP', '含vat价格': '61.49', '营销价格': '30.745',
                           '折扣': '50', '活动类型': '直接折扣', '海外仓库存': '0',
                           'erp成本价': '2', '包装重量': '21'}}
    ])
    result = prepare_online_states(capture, targets, **inputs)
    assert not result['issues']
    state = result['online'][0]['state']
    assert state['profit_check']['mode'] == 'direct'
    assert Decimal(state['profit_check']['model']['fixed_cost']) == Decimal('5')


@pytest.mark.parametrize(('corrected_margin', 'selected'), [('-1', True), ('0', False), ('1', False), (None, False)])
def test_candidates_use_erp_corrected_first_margin_even_when_other_profit_fields_disagree(corrected_margin, selected):
    fields = {'修正一次毛利': corrected_margin, '一次毛利': '10' if selected else '-10',
              '毛利': '10' if selected else '-10', '修正毛利': '10' if selected else '-10',
              'item ID': '12345678901'}
    capture = {'groups': [{'source': 'blocked_pending', 'rows': [{'orderid': 'O1', 'fields': fields}]}]}
    result = select_export_candidates(capture, {'O1'})
    assert result == ({'O1': ('12345678901',)} if selected else {})


@pytest.mark.parametrize('source', ['loss_allocatable', 'loss_pending', 'blocked_allocatable', 'blocked_pending', 'void'])
def test_export_candidate_strict_order_margin(source):
    amounts = ['-1.01', '-1', '-0.01', '0']
    rows = [{'orderid': amount, 'fields': {'修正一次毛利': amount, 'item ID': '12345678901'}}
            for amount in amounts]
    capture = {'groups': [{'source': source, 'rows': rows}]}
    expected = amounts[:1] if source.startswith('loss_') else amounts[:3]
    assert set(select_export_candidates(capture, amounts)) == set(expected)

def test_bound_export_does_not_delay_next_submission_or_retry_other_files(tmp_path, monkeypatch):
    from pathlib import Path
    from io import BytesIO
    import json
    import httpx
    from openpyxl import Workbook
    from app.adapters import sales_batch_export as sales
    from app.config import Settings

    monkeypatch.setattr(sales, 'BATCH_SIZE', 1)
    monkeypatch.setattr(sales, 'sleep', lambda _: None)
    submitted, downloads = [], []

    def route(request):
        path = request.url.path
        if path.endswith('/token'):
            return httpx.Response(200, json={'access_token': 'mock', 'expires_in': 3600})
        if path == sales.EXPORT:
            submitted.append(json.loads(request.content)['productIdStr'])
            return httpx.Response(200, json={'resp_code': 0, 'datas': None})
        if path == sales.TASKS:
            rows = [{'id': p, 'taskType': 1, 'status': 3 if len(submitted) == 3 else 1,
                     'excelUrl': f'http://121.46.237.218:19110/{p}'} for p in submitted]
            return httpx.Response(200, json={'resp_code': 0, 'datas': {'data': rows}})
        if path == sales.CURRENCY_RATES:
            return httpx.Response(200, json=[])
        product = path.lstrip('/')
        downloads.append(product)
        if product == 'B' and downloads.count('B') == 1:
            raise httpx.ReadTimeout('temporary', request=request)
        book = Workbook()
        sheet = book.active
        sheet.append(sales.COLUMNS)
        row = dict(zip(('集团', '站点', '店铺名称', '产品ID', '商品ID', '本地主sku', '本地子sku', '平台子sku'),
                       ('集团二部', 'PH', 'SHOP', product, product, product, product, product)))
        sheet.append([row.get(k) for k in sales.COLUMNS])
        data = BytesIO()
        book.save(data)
        book.close()
        return httpx.Response(200, content=data.getvalue())

    settings = Settings(_env_file=None, runtime_dir=tmp_path, vendor_username='u', vendor_password='p',
                        sales_request_interval_seconds=0)
    with httpx.Client(transport=httpx.MockTransport(route)) as client:
        result = sales.capture_sales_batch(settings, {'capture_id': 'test', 'groups': []},
            {p: [p] for p in 'ABC'}, {p: {'erp_shop': 'SHOP', 'shop_id': 'shop'} for p in 'ABC'}, client=client)
    assert submitted == list('ABC')
    assert downloads == list('CABB')
    assert {v['productId'] for v in result['variants']} == set('ABC')
    assert not result['issues']
    checkpoints = [json.loads(Path(name).read_text()) for name in result['export_tasks']]
    assert [(v['task_id'], v['state']) for v in checkpoints] == [(p, 'downloaded') for p in 'ABC']


@pytest.mark.parametrize(('original_delay', 'second_batch', 'replacement_delay', 'expected'), [
    (68, False, None, ['A1']),
    (195, True, None, ['B1', 'A1']),
    (195, False, 120, ['A1']),
    (None, False, 25, ['A2']),
    (None, False, None, []),
])
def test_department_tail_recovery(tmp_path, monkeypatch, original_delay, second_batch,
                                  replacement_delay, expected):
    import json
    from pathlib import Path
    from types import SimpleNamespace

    import httpx
    from app.adapters import sales_batch_export as sales

    clock = [0]
    starts, downloads = {}, []
    def advance(seconds):
        clock[0] += seconds

    monkeypatch.setattr(sales, 'BATCH_SIZE', 1)
    monkeypatch.setattr(sales, 'sleep', advance)
    monkeypatch.setattr(sales, 'monotonic', lambda: clock[0])
    products = 'AB' if second_batch else 'A'
    delays = {'A1': original_delay, 'B1': 175, 'A2': replacement_delay}

    def route(request):
        path = request.url.path
        if path == sales.EXPORT:
            product = json.loads(request.content)['productIdStr']
            if product == 'B':
                advance(30)
            key = product + ('2' if product + '1' in starts else '1')
            assert key not in starts
            starts[key] = clock[0]
            return httpx.Response(200, json={'resp_code': 0, 'datas': None})
        if path == sales.TASKS:
            rows = []
            for key, start in starts.items():
                ready = delays[key] is not None and clock[0] >= start + delays[key]
                rows.append({'id': key, 'taskType': 1, 'status': 3 if ready else 1,
                             'excelUrl': 'http://121.46.237.218:19110/' + key})
            return httpx.Response(200, json={'resp_code': 0, 'datas': {'data': rows}})
        if path == sales.CURRENCY_RATES:
            return httpx.Response(200, json=[])
        key = path.lstrip('/')
        downloads.append(key)
        return httpx.Response(200, content=key.encode())

    def parse(content, ids, bloc):
        product = content.decode()[0]
        assert set(ids) == {product}
        return [(2, {'集团': bloc, '站点': 'PH', '店铺名称': 'SHOPPH', '产品ID': product,
                     '商品ID': product, '本地主sku': product, '本地子sku': product, '平台子sku': product})]

    monkeypatch.setattr(sales, '_parse_export', parse)
    settings = SimpleNamespace(vendor_api_url=sales.ORIGIN, runtime_dir=tmp_path, erp_capture_bloc='G')
    auth = SimpleNamespace(stopped_http_status=None, collection_headers=lambda: {}, wait_for_request=lambda: None)
    with httpx.Client(transport=httpx.MockTransport(route)) as client:
        result = sales.capture_sales_batch(settings, {'capture_id': 'test', 'groups': []},
            {p: [p] for p in products}, {p: {'erp_shop': 'SHOPPH', 'shop_id': '1'} for p in products},
            client=client, auth=auth)
    assert downloads == expected
    assert [v['productId'] for v in result['variants']] == [key[0] for key in expected]
    assert [v['reason'] for v in result['issues']] == ([] if expected else ['sales_export_timeout'])
    if second_batch or original_delay == 68:
        assert 'A2' not in starts
    else:
        assert starts['A2'] >= 180
        checkpoint = json.loads(Path(result['export_tasks'][0]).read_text())
        assert checkpoint['original_task_id'] == 'A1'
        assert checkpoint['replacement_task_id'] == 'A2'


def test_failed_tail_lookup_does_not_recreate_export(monkeypatch):
    from types import SimpleNamespace
    import httpx
    from app.adapters import sales_batch_export as sales

    clock = [0]
    submissions = []
    monkeypatch.setattr(sales, 'monotonic', lambda: clock[0])
    def route(request):
        if request.url.path == sales.EXPORT:
            submissions.append(clock[0])
            return httpx.Response(200, json={'resp_code': 0, 'datas': {'id': 'original'}})
        assert request.url.path == sales.TASKS
        if clock[0] > 180:
            return httpx.Response(403)
        rows = [{'id': 'original', 'taskType': 1, 'status': 1}] if submissions else []
        return httpx.Response(200, json={'resp_code': 0, 'datas': {'data': rows}})

    auth = SimpleNamespace(collection_headers=lambda: {}, observe_collection_response=lambda r: None)
    with httpx.Client(transport=httpx.MockTransport(route)) as client:
        steps = sales._export_steps(client, auth, ['A'], 'G', defer_timeout=True)
        assert next(steps) is None
        clock[0] = 180
        assert next(steps) is sales._DEPARTMENT_RECHECK
        clock[0] = 181
        with pytest.raises(httpx.HTTPStatusError):
            next(steps)
    assert submissions == [0]
