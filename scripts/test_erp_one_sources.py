#!/usr/bin/env python3
"""按北京时间创建日期下载 Tiktok 一部全量订单及其中禁发订单的 ERP 原始 Excel。"""
import argparse
from datetime import date, datetime, timedelta
from pathlib import Path
import re
from time import monotonic
from types import SimpleNamespace
from uuid import uuid4

from pydantic import SecretStr

from benchmark_erp_department_capture import CaptureError, ROOT, Reporter, load_config, save_json
from benchmark_erp_void_orders import CHINA, order_text, xlsx_rows
from app.adapters.erp_bulk_capture import BLOCKED_LIST, ORDER_EXPORT, _session
from app.adapters.erp_order_headers import _wait_sample_export

DEPARTMENT = 'Tiktok一部'
BATCH_SIZE = 1000


def fetch_book(post, download, filters, path, day, bloc):
    receipt = post(ORDER_EXPORT, filters)
    match = re.search(r'下载任务【([^】]+)】', receipt) if isinstance(receipt, str) else None
    if not match:
        raise CaptureError('ERP 未返回导出任务名')
    task = _wait_sample_export(post, match[1])
    if not task or not task.get('downloadUrl'):
        raise CaptureError('ERP 导出失败或缺少下载地址')
    staging = path.with_suffix('.part.xlsx')
    staging.write_bytes(download(task['downloadUrl']))
    rows = xlsx_rows(staging)
    ids = set()
    try:
        if not {'订单编号', '部门', '集团', '平台', '创建时间'} <= set(next(rows)):
            raise CaptureError('原表缺少订单号或范围字段')
        for number, row in enumerate(rows, 2):
            order = order_text(row['订单编号'])
            if (not order or row['集团'] != bloc or str(row['部门']).casefold() != DEPARTMENT.casefold()
                    or str(row['平台']).casefold() != 'tiktok' or str(row['创建时间'])[:10] != str(day)):
                raise CaptureError(f'{path.name} 第 {number} 行订单号或范围异常')
            ids.add(order)
    finally:
        rows.close()
    if 'orderIdList' in filters and ids != set(filters['orderIdList']):
        raise CaptureError('禁发原表与请求单号不一致，保留 .part.xlsx 供检查')
    staging.replace(path)
    return ids


def capture(post, download, cfg, day, folder, report, emit):
    def run_book(filters, name):
        started = monotonic()
        emit(f'正在导出 {name}')
        ids = fetch_book(post, download, filters, folder / name, day, cfg['bloc'])
        seconds = round(monotonic() - started, 2)
        report['files'].append(dict(file=name, orders=len(ids), seconds=seconds))
        emit(f'{name} 已保存，{len(ids)} 个订单，{seconds} 秒')
        return ids

    full = sorted(run_book(dict(platformId=cfg['platform_id'], bloc=cfg['bloc'], department=DEPARTMENT,
                                timeType='createTime', startTime=str(day), endTime=str(day)), '全量.xlsx'))
    report['full_orders'] = len(full)
    blocked = []
    started = monotonic()
    for offset in range(0, len(full), BATCH_SIZE):
        batch = full[offset:offset + BATCH_SIZE]
        data = post(BLOCKED_LIST, dict(page=1, limit=BATCH_SIZE, ptid=cfg['platform_id'],
                    blocs=cfg['bloc'], departments=DEPARTMENT, jzfh='1', filter1='r.orderid',
                    filter1value='\n'.join(batch)))
        records = data.get('records') if isinstance(data, dict) else None
        if not isinstance(records, list) or data.get('total') != len(records) or len(records) > len(batch):
            raise CaptureError(f'第 {offset // BATCH_SIZE + 1} 批订单列表数量与原表不符')
        seen = set()
        for row in records:
            order = row['orderid']
            flag = str(row.get('jzfh'))
            if flag != '1' or str(row.get('platform')).casefold() != 'tiktok':
                raise CaptureError('订单列表禁发标记或平台无效')
            seen.add(order)

        if len(seen) != len(records) or not seen.issubset(batch):
            raise CaptureError('订单列表返回的单号与全量原表不符')
        blocked.extend(sorted(seen))
        emit(f'已核对 {offset + len(batch)}/{len(full)} 单，累计禁发 {len(blocked)} 单')
    report.update(blocked_orders=len(blocked), lookup_seconds=round(monotonic() - started, 2))
    for offset in range(0, len(blocked), BATCH_SIZE):
        run_book({'orderIdList': blocked[offset:offset + BATCH_SIZE]}, f'禁发-{offset // BATCH_SIZE + 1:03d}.xlsx')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--date', type=date.fromisoformat, default=datetime.now(CHINA).date() - timedelta(days=1),
                        help='订单创建日期 YYYY-MM-DD，默认北京时间昨天')
    parser.add_argument('--output', type=Path, default=ROOT / 'output', help='结果父目录')
    args = parser.parse_args()
    cfg = load_config()
    if not cfg['username'] or not cfg['password']:
        parser.error('项目 .env 缺少 LR_ERP_USERNAME 或 LR_ERP_PASSWORD')
    settings = SimpleNamespace(erp_username=cfg['username'], erp_password=SecretStr(cfg['password']),
                               erp_capture_request_interval_seconds=cfg['interval'])
    folder = args.output.resolve() / f'erp-one-{args.date}-{uuid4().hex[:8]}'
    folder.mkdir(parents=True, mode=0o700)
    emit = Reporter(folder).emit
    emit(f'{DEPARTMENT}，创建日期 {args.date}，输出目录 {folder}')
    report = dict(date=str(args.date), department=DEPARTMENT, files=[], status='running')
    started = monotonic()
    try:
        with _session(settings) as (post, download):
            capture(post, download, cfg, args.date, folder, report, emit)
        report['status'] = 'complete'
    except (Exception, KeyboardInterrupt) as exc:
        report.update(status='failed', error=str(exc) if isinstance(exc, CaptureError) else type(exc).__name__)
        emit(f'失败：{report["error"]}')
    finally:
        report['elapsed_seconds'] = round(monotonic() - started, 2)
        save_json(folder / 'summary.json', report)
    return int(report['status'] != 'complete')


if __name__ == '__main__':
    raise SystemExit(main())
