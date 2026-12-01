import json

import httpx
import pytest

from app.adapters.sales_auth import LOGIN_PATH
from app.adapters.sales_batch_controls import capture_batch_controls
from app.config import Settings


def parent_rows(products, shop='SHOP'):
    return [{'shopName': shop, 'shopId': 'S', 'productId': product, 'bloc': 'B',
             'localMainSku': 'M', 'productStatus': 4} for product in products]


def controls(tmp_path, products, route, *, overseas=()):
    variants, targets = [], []
    for product in products:
        item = 'I' + product
        variants.append({
            'shopName': 'SHOP', 'shopId': 'S', 'productId': product, 'sellerSkuId': item,
            'sellerSku': item, 'localSellerSku': item,
            'batch_pricing': {'含vat价格': '100', '营销价格': '80', '折扣': '20', '活动类型': '直接折扣',
                              '币种': 'THB', '海外仓库存': '5' if product in overseas else '0',
                              'erp成本价': '3', '包装重量': '10'},
        })
        targets.append({'erp_shop': 'SHOP', 'product_id': product, 'item_id': item})
    sales = {'source_id': 'EXPORT', 'completed_at': '2026-11-27T00:00:00+00:00', 'variants': variants}
    cfg = Settings(_env_file=None, runtime_dir=tmp_path, erp_capture_bloc='B', vendor_username='u',
                   vendor_password='p', sales_request_interval_seconds=0)

    def request(req):
        if req.url.path == LOGIN_PATH:
            return httpx.Response(200, json={'access_token': 'test', 'expires_in': 3600})
        return route(req)

    with httpx.Client(transport=httpx.MockTransport(request)) as client:
        return capture_batch_controls(cfg, {'capture_id': 'C', 'synthetic': True}, targets,
                                      sales=sales, client=client)


@pytest.mark.parametrize('retry_stage', [None, 'parents', 'variants'])
def test_batch_reuses_export_and_only_fetches_overseas_details(tmp_path, retry_stage):
    calls = []

    def request(req):
        if req.url.path.endswith('/findByPage'):
            calls.append('parents')
            if retry_stage == 'parents' and calls.count('parents') == 1:
                return httpx.Response(502)
            return httpx.Response(200, json={'code': 0, 'count': 2, 'data': parent_rows(['P1', 'P2'])})
        assert req.url.path.endswith('/findProductVariants/SHOP/P2')
        calls.append('variants')
        if retry_stage == 'variants' and calls.count('variants') == 1:
            raise httpx.ReadTimeout('cost read timed out')
        return httpx.Response(200, json={'resp_code': 0, 'datas': [
            {'shopName': 'SHOP', 'productId': 'P2', 'sellerSkuId': 'IP2', 'overseasStockWarehouseInfo': '[]'}]})

    result = controls(tmp_path, ['P1', 'P2'], request, overseas=['P2'])
    assert [row['product_id'] for row in result['records']] == ['P1', 'P2']
    assert not result['issues']
    assert calls.count('parents') == (2 if retry_stage == 'parents' else 1)
    assert calls.count('variants') == (2 if retry_stage == 'variants' else 1)
    direct = result['records'][0]
    assert direct['current_variants'][0]['priceIncludeVat'] == '100'
    assert direct['current_variants'][0]['costPrice'] == '3'
    assert 'status_info' not in direct['data']['skus'][0]
    assert result['source_mode'] == 'sales_batch_export_with_parent_list'


@pytest.mark.parametrize('status', [503, 403, 429])
def test_incomplete_parent_batch_keeps_confirmed_batches(tmp_path, status, monkeypatch):
    # Skip per-product progress file writes for this full-size batching test.
    monkeypatch.setattr('app.adapters.sales_batch_controls.write_json', lambda *args: None)
    products = [f'P{i:04d}' for i in range(2001)]
    pages = []

    def request(req):
        assert req.url.path.endswith('/findByPage')
        body = json.loads(req.content)
        batch = body['productIdStr'].split()
        page = body['page']
        assert body['limit'] == 1000
        pages.append((batch[0], len(batch), page))
        if batch[0] == 'P1000':
            if page == 2:
                return httpx.Response(status)
            return httpx.Response(200, json={'code': 0, 'count': 1001, 'data': parent_rows(batch)})
        return httpx.Response(200, json={'code': 0, 'count': len(batch), 'data': parent_rows(batch)})

    result = controls(tmp_path, products, request)
    expected = products[:1000] + (['P2000'] if status == 503 else [])
    assert [row['product_id'] for row in result['records']] == expected
    assert {issue['product_id'] for issue in result['issues']} == set(products) - set(expected)
    assert not result['acquisition_complete']
    expected_pages = [('P0000', 1000, 1), ('P1000', 1000, 1), ('P1000', 1000, 2)]
    if status == 503:
        expected_pages += [('P1000', 1000, 2), ('P2000', 1, 1)]
    assert pages == expected_pages


@pytest.mark.parametrize('status', [503, 401])
def test_failed_overseas_details_keep_independent_products(tmp_path, status):
    detail_calls = []

    def request(req):
        if req.url.path.endswith('/findByPage'):
            return httpx.Response(200, json={'code': 0, 'count': 3, 'data': parent_rows(['A', 'B', 'C'])})
        product = json.loads(req.content)['productId']
        detail_calls.append(product)
        if product == 'A':
            return httpx.Response(status)
        return httpx.Response(200, json={'resp_code': 0, 'datas': [
            {'shopName': 'SHOP', 'productId': 'C', 'sellerSkuId': 'IC', 'overseasStockWarehouseInfo': '[]'}]})

    result = controls(tmp_path, ['A', 'B', 'C'], request, overseas=['A', 'C'])
    if status == 503:
        assert [row['product_id'] for row in result['records']] == ['B', 'C']
        assert [issue['product_id'] for issue in result['issues']] == ['A']
        assert detail_calls == ['A', 'A', 'C']
    else:
        assert [row['product_id'] for row in result['records']] == ['B']
        assert [issue['product_id'] for issue in result['issues']] == ['A', 'C']
        assert detail_calls == ['A']
