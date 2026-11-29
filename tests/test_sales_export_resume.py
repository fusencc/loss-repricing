import json
from io import BytesIO
from zipfile import ZipFile

import httpx
from openpyxl import Workbook

from app.adapters.sales_auth import LOGIN_PATH, SalesAuth
from app.adapters.sales_batch_export import COLUMNS, EXPORT, TASKS
from app.adapters.sales_capture import PRODUCTS, VARIANTS
from app.config import Settings
from scripts import test_sales_export_resume as cli

A, B, C = (f'123456789012345670{i}' for i in range(1, 4))
BLOC = '样例集团'
SHOP = '样例店铺'


def archive_samples(tmp_path, capsys):
    path = tmp_path / 'sample.zip'
    first_products = {'一部': (A, B), '五部': (C, B)}
    with ZipFile(path, 'w') as archive:
        for name in (*cli.DEPARTMENTS, '二十二部'):
            ids = first_products.get(name, (A,))
            manifest = {'department': 'Tiktok' + name, 'batches': [
                {'number': 2, 'blocNames': [BLOC], 'productIdStr': A},
                {'number': 1, 'blocNames': [BLOC], 'productIdStr': ' '.join(ids)},
            ]}
            archive.writestr(f'{name}/销售导出分批.json', json.dumps(manifest))
    assert cli.main([str(path), '--products', '1']) == 0
    assert '只查看抽样范围' in capsys.readouterr().out
    samples = cli.load_samples(path, 1)
    assert [(s['name'], s['source_batch'], s['ids']) for s in samples] == [('一部', 1, [A]), ('五部', 1, [C])]
    return samples


def export_file(product, *, stock):
    book = Workbook()
    sheet = book.active
    sheet.append(COLUMNS)
    row = {'集团': BLOC, '产品ID': product, '店铺名称': SHOP, '海外仓库存': stock}
    sheet.append([row.get(col) for col in COLUMNS])
    buffer = BytesIO()
    book.save(buffer)
    book.close()
    return buffer.getvalue()


def capture(samples, tmp_path, route):
    settings = Settings(_env_file=None, vendor_username='user', vendor_password='password',
                        sales_request_interval_seconds=0)
    report = {'departments': []}
    with httpx.Client(transport=httpx.MockTransport(route)) as client:
        cli.capture_samples(samples, client, SalesAuth(settings, client), tmp_path, report)
    return report['departments']


def test_two_departments_only_query_product_data_in_sequence(tmp_path, capsys):
    samples = archive_samples(tmp_path, capsys)
    submissions, sequence = [], []

    def route(request):
        path = request.url.path
        if path == LOGIN_PATH:
            return httpx.Response(200, json={'access_token': 'mock-token', 'expires_in': 3600})
        if path == PRODUCTS:
            body = json.loads(request.content)
            product = body['productIdStr']
            sequence.append(('parent', product))
            assert body['blocNames'] == [BLOC]
            return httpx.Response(200, json={'code': 0, 'count': 1, 'data': [
                {'productId': product, 'shopName': SHOP, 'bloc': BLOC, 'productStatus': 4}]})
        if path == EXPORT:
            product = json.loads(request.content)['productIdStr']
            sequence.append(('export', product))
            submissions.append(product)
            return httpx.Response(200, json={'resp_code': 0, 'datas': {'id': product}})
        if path == TASKS:
            return httpx.Response(200, json={'resp_code': 0, 'datas': {'data': [
                {'id': product, 'taskType': 1, 'status': 3,
                 'excelUrl': f'http://121.46.237.218:19110/{product}.xlsx'} for product in submissions]}})
        if path.startswith(VARIANTS):
            body = json.loads(request.content)
            sequence.append(('warehouse', body['productId']))
            assert body == {'shopName': SHOP, 'productId': A}
            return httpx.Response(200, json={'resp_code': 0, 'datas': [body]})
        assert request.method == 'GET' and path in (f'/{A}.xlsx', f'/{C}.xlsx')
        product = path[1:-5]
        sequence.append(('download', product))
        return httpx.Response(200, content=export_file(product, stock=2 if product == A else 0))

    first, second = capture(samples, tmp_path, route)
    assert sequence == [('parent', A), ('export', A), ('download', A), ('warehouse', A),
                        ('parent', C), ('export', C), ('download', C)]
    assert first['warehouse_details']['read'] == 1 and second['warehouse_details']['status'] == 'not_needed'
    assert [row['sku_export']['rows'] for row in (first, second)] == [1, 1]
    assert (tmp_path / '一部' / 'parents-00001-1.json').is_file()
    assert (tmp_path / '一部' / 'warehouse-001.json').is_file()
    assert (tmp_path / '五部' / 'sub-skus.xlsx').is_file()
    assert [event['stage'] for event in first['sku_export']['http_events']] == [
        'task_list', 'submit', 'task_list', 'download']
    assert first['sku_export']['http_events'][-1]['http_status'] == 200
    assert first['sku_export']['phase_seconds']['download_and_parse'] >= 0
    assert 'excelUrl' not in (tmp_path / 'result.json').read_text(encoding='utf-8')

    capsys.readouterr()
    assert cli.main(['--inspect', str(tmp_path), '--rows', '0']) == 0
    output = capsys.readouterr().out
    assert '下载与解析' in output and '已从本地 Excel 读出 1 个商品、1 行' in output
    assert '"productStatus": 4' in output and '"海外仓库存": 2' in output
    assert 'warehouse-001.json｜业务码 0' in output
    assert str(A) in output and str(C) in output
    assert 'http://' not in output and 'mock-token' not in output


def test_unknown_export_keeps_next_parent_read_without_submitting_another_task(tmp_path, capsys):
    samples = archive_samples(tmp_path, capsys)
    sequence = []

    def route(request):
        path = request.url.path
        if path == LOGIN_PATH:
            return httpx.Response(200, json={'access_token': 'mock-token', 'expires_in': 3600})
        if path == TASKS:
            return httpx.Response(200, json={'resp_code': 0, 'datas': {'data': []}})
        body = json.loads(request.content)
        sequence.append((path, body['productIdStr']))
        if path == PRODUCTS:
            return httpx.Response(200, json={'code': 0, 'count': 0, 'data': []})
        assert path == EXPORT
        raise httpx.ReadTimeout('mock timeout')

    first, second = capture(samples, tmp_path, route)
    assert sequence == [(PRODUCTS, A), (EXPORT, A), (PRODUCTS, C)]
    assert first['issues'][0]['task_stage'] == 'submit'
    assert first['warehouse_details']['status'] == 'not_checked'
    assert second['sku_export']['reason'] == 'previous_export_not_confirmed_finished'
