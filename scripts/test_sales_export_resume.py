#!/usr/bin/env python3
"""用续跑 ZIP 抽测两个部门的销售商品查询；不算价、不提交调价。"""
import argparse
from contextlib import contextmanager
from itertools import islice
import json
from pathlib import Path
import re
import sys
from tempfile import mkdtemp
from time import monotonic
from urllib.parse import quote
from zipfile import BadZipFile, ZipFile

import httpx
from pydantic import ValidationError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'backend'))
from app.adapters.base import SourceUnavailable  # noqa: E402
from app.adapters.erp_export_mapping import _xlsx_rows  # noqa: E402
from app.adapters.normalization import money  # noqa: E402
from app.adapters.sales_auth import ORIGIN, SalesAuth  # noqa: E402
from app.adapters.sales_batch_controls import _parent_batch  # noqa: E402
from app.adapters.sales_batch_export import COLUMNS, EXPORT, TASKS, _export_file  # noqa: E402
from app.adapters.sales_capture import VARIANTS  # noqa: E402
from app.adapters.sales_read import retry_sales_read  # noqa: E402
from app.adapters.transport_privacy import private_request  # noqa: E402
from app.config import Settings  # noqa: E402

DEPARTMENTS = ('一部', '五部')
READ_ERRORS = (SourceUnavailable, httpx.HTTPError, ValueError, TypeError, KeyError)


def load_samples(path, limit):
    with ZipFile(path) as archive:
        samples = []
        for name in DEPARTMENTS:
            manifest = json.loads(archive.read(f'{name}/销售导出分批.json'))
            batch = min(manifest['batches'], key=lambda row: row['number'])
            ids = list(dict.fromkeys(batch['productIdStr'].split()))[:limit]
            if not ids:
                raise ValueError('首批没有产品 ID')
            samples.append({'name': name, 'department': manifest['department'], 'source_batch': batch['number'],
                            'bloc': batch['blocNames'][0], 'ids': ids})
    return samples


def save(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def elapsed(started):
    return round(monotonic() - started, 2)


def failure(error, auth):
    status = error.response.status_code if isinstance(error, httpx.HTTPStatusError) else auth.stopped_http_status
    reason = str(error) if isinstance(error, ValueError) else ''
    return {'reason': reason if re.fullmatch(r'(sales_export|warehouse)_[a-z_]+', reason) else type(error).__name__,
            'http_status': status, 'business_code': getattr(error, 'business_code', None)}


@contextmanager
def trace_export(client, started, progress):
    events = []

    def on_request(request):
        stage = {EXPORT: 'submit', TASKS: 'task_list'}.get(request.url.path)
        if request.method == 'GET':
            stage = 'download'
        if stage:
            events.append({'stage': stage, 'start_seconds': elapsed(started)})

    def on_response(response):
        if response.request.method == 'GET' or response.request.url.path in (EXPORT, TASKS):
            event = events[-1]
            event.update(http_status=response.status_code, headers_at_seconds=elapsed(started))
            progress(f"    {event['stage']}：HTTP {response.status_code}，"
                     f"从导出开始计 {event['headers_at_seconds']:.2f} 秒收到响应头。")

    client.event_hooks['request'].append(on_request)
    client.event_hooks['response'].append(on_response)
    try:
        yield events
    finally:
        client.event_hooks['request'].remove(on_request)
        client.event_hooks['response'].remove(on_response)


def print_rows(rows, fields, count, progress):
    for row in islice(rows, count or None):
        selected = {key: row[key] for key in fields if key in row}
        warehouses = selected.get('overseasStockWarehouseInfo')
        if isinstance(warehouses, str) and warehouses:
            try:
                selected['overseasStockWarehouseInfo'] = json.loads(warehouses)
            except ValueError:
                pass
        progress('    ' + json.dumps(selected, ensure_ascii=False, default=str))


def inspect_run(folder, count, progress=print):
    report = json.loads((folder / 'result.json').read_text(encoding='utf-8'))
    for department in report['departments']:
        work = folder / department['department'].removeprefix('Tiktok')
        progress(f"{department['department']}｜请求 {department['requested_products']} 个父商品，"
                 f"用时 {department.get('seconds', '未知')} 秒。")
        for file in sorted(work.glob('parents-*.json')):
            data = json.loads(file.read_text(encoding='utf-8'))
            rows = data.get('data') or []
            progress(f"  {file.name}｜业务码 {data.get('code')}，本页 {len(rows)} 行，总数 {data.get('count')}。")
            print_rows(rows, ('productId', 'shopName', 'department', 'departmentName', 'productStatus',
                              'localMainSku', 'categoryId', 'platformCategoryId', 'productName'), count, progress)
        task_file, xlsx = work / 'export-task.json', work / 'sub-skus.xlsx'
        if task_file.is_file():
            task = json.loads(task_file.read_text(encoding='utf-8'))
            progress(f"  导出任务 {task.get('task_id')}｜状态 {task.get('state')}，"
                     f"读取异常记录 {len(task.get('read_failures', []))} 条。")
        phases = department.get('sku_export', {}).get('phase_seconds')
        if phases:
            progress(f"    受理后到开始下载 {phases['accepted_to_download']:.2f} 秒，"
                     f"下载与解析 {phases['download_and_parse']:.2f} 秒。")
        if xlsx.is_file():
            content = xlsx.read_bytes()
            rows = [row for _, row in _xlsx_rows(content, COLUMNS, '销售子SKU导出')]
            products = {row['产品ID'] for row in rows if row['产品ID']}
            progress(f'  {xlsx.name}｜已从本地 Excel 读出 {len(products)} 个商品、{len(rows)} 行，{len(content)} 字节。')
            progress('    Excel 列：' + '、'.join(COLUMNS))
            print_rows(rows, ('产品ID', '商品ID', '店铺名称', '站点', '币种', '本地子sku', '含vat价格',
                              '营销价格', '折扣', '7天销量', '海外仓库存', '海外仓仓库', 'erp成本价', '包装重量'), count, progress)
        else:
            progress('  本地没有 sub-skus.xlsx。')
        for file in sorted(work.glob('warehouse-*.json')):
            data = json.loads(file.read_text(encoding='utf-8'))
            rows = data.get('datas') or []
            progress(f"  {file.name}｜业务码 {data.get('resp_code')}，返回 {len(rows)} 个规格。")
            fields = ('productId', 'shopName', 'sellerSkuId', 'localSellerSku', 'overseasStockSum',
                      'overseasStockWarehouseInfo')
            print_rows(rows, fields, count, progress)
        for issue in department['issues']:
            progress(f"  问题：{issue.get('stage')} / {issue.get('reason')} / HTTP {issue.get('http_status')}。")


def capture_samples(samples, client, auth, folder, report, progress=print):
    new_export_allowed = True
    access_unavailable = False
    for sample in samples:
        started = monotonic()
        ids, bloc = sample['ids'], sample['bloc']
        work = folder / sample['name']
        work.mkdir()
        result = {'department': sample['department'], 'source_batch': sample['source_batch'],
                  'requested_products': len(ids), 'folder': str(work), 'issues': []}
        report['departments'].append(result)
        progress(f"{sample['department']}：取原包第 {sample['source_batch']} 批的 {len(ids)} 个商品。")

        def issue(stage, error, **scope):
            nonlocal access_unavailable
            detail = failure(error, auth)
            result['issues'].append({'stage': stage, **detail, **scope})
            access_unavailable |= isinstance(error, SourceUnavailable) or auth.stopped_http_status is not None
            progress(f"  {stage}：{detail['reason']}，HTTP {detail['http_status'] or '无状态码'}。")
            return detail['reason']

        def read(path, body, filename):
            request_started = monotonic()
            response = retry_sales_read(lambda: client.post(
                ORIGIN + path, json=body, headers=auth.collection_headers(), timeout=60, follow_redirects=False))
            auth.observe_collection_response(response)
            progress(f'    {filename}：HTTP {response.status_code}，{elapsed(request_started):.2f} 秒。')
            response.raise_for_status()
            (work / filename).write_bytes(response.content)
            value = response.json()
            if isinstance(value, dict):
                rows = value.get('data' if 'page' in body else 'datas')
                progress(f"    {filename}：业务码 {value.get('code', value.get('resp_code'))}，"
                         f"返回 {len(rows) if isinstance(rows, list) else '未知'} 行，已保存原件。")
            return value, None

        if access_unavailable:
            result['status'] = 'not_attempted'
            continue

        tick = monotonic()
        try:
            parents = _parent_batch(read, ids, 1, bloc)
            found = {product for _, product in parents}
            result['parent'] = {'products': len(found), 'shop_product_pairs': len(parents),
                                'missing_products': [product for product in ids if product not in found],
                                'seconds': elapsed(tick)}
            progress(f"  父商品列表：返回 {len(found)}/{len(ids)} 个商品，{result['parent']['seconds']:.2f} 秒。")
        except READ_ERRORS as error:
            issue('parent', error)

        rows = []
        task = {}
        submission_attempted = False
        if access_unavailable or not new_export_allowed:
            result['sku_export'] = {'status': 'skipped', 'reason': 'sales_access_unavailable' if access_unavailable
                                    else 'previous_export_not_confirmed_finished'}
            progress(f"  子 SKU 导出未发起：{result['sku_export']['reason']}。")
        else:
            tick = monotonic()
            milestones = {}

            def checkpoint(state):
                nonlocal submission_attempted
                submission_attempted |= state['state'] == 'submitting'
                task.update(state)
                save(work / 'export-task.json', task)
                name = state['state']
                if name not in milestones:
                    milestones[name] = elapsed(tick)
                    progress(f"    任务状态 {name}：{milestones[name]:.2f} 秒，任务号 {state.get('task_id') or '未绑定'}。")

            progress('  子 SKU 批量导出：提交导出任务，等待文件。')
            events = []
            try:
                with trace_export(client, tick, progress) as events:
                    content, task_id, rows = _export_file(client, auth, ids, bloc, checkpoint=checkpoint)
                (work / 'sub-skus.xlsx').write_bytes(content)
                found = {row['产品ID'] for _, row in rows}
                result['sku_export'] = {'status': 'exported', 'task_id': str(task_id), 'products': len(found),
                                        'missing_products': [product for product in ids if product not in found],
                                        'rows': len(rows), 'bytes': len(content), 'file': 'sub-skus.xlsx',
                                        'seconds': elapsed(tick)}
                download_at = next(event['start_seconds'] for event in events if event['stage'] == 'download')
                phases = {'accepted_to_download': round(download_at - milestones['accepted'], 2),
                          'download_and_parse': round(milestones['downloaded'] - download_at, 2)}
                result['sku_export']['phase_seconds'] = phases
                progress(f"    受理后到开始下载 {phases['accepted_to_download']:.2f} 秒，"
                         f"下载与解析 {phases['download_and_parse']:.2f} 秒。")
                progress(f"  子 SKU 导出：{len(found)}/{len(ids)} 个商品，{len(rows)} 行，"
                         f"{result['sku_export']['seconds']:.2f} 秒，已保存 sub-skus.xlsx（{len(content)} 字节）。")
            except READ_ERRORS as error:
                reason = issue('sku_export', error, task_stage=task.get('stage', 'task_query'), task_id=task.get('task_id'))
                result['sku_export'] = {'status': 'unverified', 'seconds': elapsed(tick)}
                if submission_attempted and task.get('stage') != 'download':
                    # 提交后未确认任务结束时，不再创建下一批异步任务。
                    new_export_allowed = reason == 'sales_export_task_failed'
            result['sku_export'].update(http_events=events, milestones_seconds=milestones)

        tick = monotonic()
        overseas = set()
        for _, row in rows:
            stock = row['海外仓库存']
            if stock in (None, ''):
                continue
            try:
                if money(str(stock) if type(stock) is float else stock) > 0 and row['店铺名称']:
                    overseas.add((row['店铺名称'], row['产品ID']))
            except (ValueError, ArithmeticError):
                result['issues'].append({'stage': 'warehouse', 'reason': 'invalid_overseas_stock',
                                         'product_id': row['产品ID']})
        variants = {'needed': len(overseas), 'attempted': 0, 'read': 0, 'rows': 0}
        result['warehouse_details'] = variants
        for number, (shop, product) in enumerate(sorted(overseas), start=1):
            if access_unavailable:
                break
            variants['attempted'] += 1
            try:
                path = VARIANTS + quote(shop, safe='') + '/' + quote(product, safe='')
                value, _ = read(path, {'shopName': shop, 'productId': product}, f'warehouse-{number:03d}.json')
                data = value.get('datas') if isinstance(value, dict) else None
                if not isinstance(data, list) or value.get('resp_code') != 0:
                    raise ValueError('warehouse_business_failed')
                variants['read'] += 1
                variants['rows'] += sum(row.get('shopName') == shop and row.get('productId') == product
                                        for row in data if isinstance(row, dict))
            except READ_ERRORS as error:
                issue('warehouse', error, product_id=product)
        variants['seconds'] = elapsed(tick)
        if not rows:
            variants['status'] = 'not_checked'
            progress('  海外仓分仓明细：未取得子 SKU 导出，暂无法判断哪些商品需要补查。')
        else:
            variants['status'] = ('not_needed' if not overseas else
                                  'complete' if variants['read'] == len(overseas) else 'partial')
            progress(f"  海外仓分仓明细：{variants['read']}/{variants['needed']} 个店铺商品，{variants['seconds']:.2f} 秒。")
        result['seconds'] = elapsed(started)
        progress(f"{sample['department']}合计 {result['seconds']:.2f} 秒。")
        save(folder / 'result.json', report)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('zip', type=Path, nargs='?', help='原始续跑 ZIP，无需解压')
    parser.add_argument('--products', type=int, default=10, help='每部门取首批前 N 个产品，默认 10（1 至 50）')
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--run', action='store_true', help='连接销售系统，执行列表查询及创建导出任务')
    modes.add_argument('--inspect', type=Path, metavar='结果目录', help='在终端查看已保存的数据，不连接销售系统')
    parser.add_argument('--rows', type=int, default=2, help='离线查看时每个文件展示前 N 行，0 表示全部')
    parser.add_argument('--env-file', type=Path, default=ROOT / '.env', help='本项目自己的销售系统配置')
    parser.add_argument('--output', type=Path, default=ROOT / 'runtime' / 'sales-export-tests')
    args = parser.parse_args(argv)
    if args.inspect is not None:
        if args.zip is not None or args.rows < 0:
            parser.error('--inspect 不需要 ZIP，--rows 必须为非负整数')
        try:
            inspect_run(args.inspect, args.rows)
        except (OSError, ValueError, KeyError) as error:
            parser.exit(2, f'无法完整读取本地采集文件：{type(error).__name__}。请检查结果目录和文件。\n')
        return 0
    if args.zip is None:
        parser.error('请提供原始 ZIP，或用 --inspect 指定已有结果目录')
    if not 1 <= args.products <= 50:
        parser.error('--products 必须在 1 至 50 之间')
    try:
        samples = load_samples(args.zip, args.products)
    except (OSError, BadZipFile, ValueError, KeyError, TypeError):
        parser.exit(2, '无法读取 ZIP 中一部或五部的首批清单。\n')
    for sample in samples:
        print(f"{sample['department']}：从原包第 {sample['source_batch']} 批取 {len(sample['ids'])} 个商品。", flush=True)
    if not args.run:
        print('当前只查看抽样范围。加 --run 才连接销售系统。', flush=True)
        return 0

    try:
        settings = Settings(_env_file=args.env_file)
    except ValidationError:
        parser.exit(2, '项目环境配置无效；未连接销售系统。\n')
    def progress(message):
        print(message, flush=True)

    with httpx.Client(timeout=30, trust_env=False, follow_redirects=False) as client:
        auth = SalesAuth(settings, client)
        if not auth.configured:
            parser.exit(2, '请检查本项目的 LR_VENDOR_USERNAME、LR_VENDOR_PASSWORD 和 LR_VENDOR_API_URL。\n')
        args.output.mkdir(mode=0o700, parents=True, exist_ok=True)
        folder = Path(mkdtemp(prefix='sample-', dir=args.output.resolve()))
        progress(f'本次结果目录：{folder}')
        report = {'departments': []}
        started = monotonic()
        token = private_request.set(True)
        try:
            capture_samples(samples, client, auth, folder, report, progress)
        finally:
            private_request.reset(token)
            report.update(seconds=elapsed(started), stopped_http_status=auth.stopped_http_status)
            save(folder / 'result.json', report)
        progress(f"总耗时 {report['seconds']:.2f} 秒；报告：{folder / 'result.json'}")
        return int(any(row['issues'] or row.get('sku_export', {}).get('status') != 'exported'
                       or row.get('parent', {}).get('missing_products') or row['sku_export']['missing_products']
                       for row in report['departments']))


if __name__ == '__main__':
    sys.exit(main())
