#!/usr/bin/env python3
"""Run the ERP void-order timing and exclusion check outside the repricing workflow."""
import argparse
from collections import Counter
import csv
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import re
from time import monotonic
from uuid import uuid4
import warnings

import httpx
from openpyxl import load_workbook

from benchmark_erp_department_capture import (
    BLOCKED, ERP_DEPARTMENTS, EXPORT, ROOT, TASKS, CaptureError, Erp,
    Reporter, load_config, safe_error, save_json,
)

CHINA = timezone(timedelta(hours=8))
ORDER = '订单编号'
TRADE = '交易号'
FIELDS = (ORDER, TRADE, '作废时间', '订单状态', '集团', '部门', '平台')
DEPARTMENTS = {'one': ERP_DEPARTMENTS[0], 'five': ERP_DEPARTMENTS[1],
               'twelve': ERP_DEPARTMENTS[2], 'twenty-two': ERP_DEPARTMENTS[3]}


def xlsx_rows(path, sheet=None, required_column=None):
    with warnings.catch_warnings():
        warnings.filterwarnings('ignore', message='Workbook contains no default style.*')
        book = load_workbook(path, read_only=True, data_only=True)
    try:
        tab = book[sheet] if sheet else book.active
        tab.reset_dimensions()
        rows = iter(tab.values)
        headers = next((row for row in rows if (required_column in row if required_column
                                                else any(value is not None for value in row))), ())
        yield headers
        for row in rows:
            if any(value is not None for value in row):
                yield dict(zip(headers, row))
    finally:
        book.close()


def order_text(value):
    # Do not recover a platform or ERP order ID from a numeric Excel cell.
    return value.strip().lstrip("'").strip() if isinstance(value, str) else ''


def validate_export(path, day, bloc, department, tiktok):
    rows = xlsx_rows(path)
    try:
        missing = set(FIELDS) - set(next(rows))
        if missing:
            raise CaptureError('工作簿缺少列：' + '、'.join(sorted(missing)))
        orders = {}
        rejected = Counter()
        rejected_rows = []
        duplicates = 0
        for number, row in enumerate(rows, 2):
            order = order_text(row[ORDER])
            value = row['作废时间']
            cancel_day = str(value)[:10]
            reasons = []
            if not order:
                reasons.append('订单编号缺失或为数值')
            if row['订单状态'] != '作废':
                reasons.append('订单状态不符')
            if cancel_day != day.isoformat():
                reasons.append('作废日期不符')
            if row['集团'] != bloc:
                reasons.append('集团不符')
            if department and str(row['部门']).casefold() != department.casefold():
                reasons.append('部门不符')
            if tiktok and str(row['平台']).casefold() != 'tiktok':
                reasons.append('平台不符')
            if reasons:
                rejected.update(reasons)
                rejected_rows.append({'row': number, ORDER: order, 'reason': '、'.join(reasons)})
                continue
            duplicates += order in orders
            orders[order] = {field: row[field] for field in FIELDS}
            orders[order].update({ORDER: order, TRADE: order_text(row[TRADE]), '作废时间': str(value)})
        return orders, {'rows': len(orders) + len(rejected_rows) + duplicates,
                        'unique_orders': len(orders), 'duplicate_rows': duplicates,
                        'rejected_counts': dict(rejected), 'rejected_rows': rejected_rows,
                        'department_counts': dict(Counter(str(r['部门'] or '未分配') for r in orders.values())),
                        'platform_counts': dict(Counter(str(r['平台']) for r in orders.values()))}
    finally:
        rows.close()


def filters(day, cfg, department, tiktok):
    start = end = day.isoformat()
    listing = {'status': 8, 'blocs': cfg['bloc'], 'time': 'r.cancel_time',
               'starttime': start, 'endtime': end, 'page': 1, 'limit': 20}
    export = {'status': 8, 'bloc': cfg['bloc'], 'timeType': 'cancelTime',
              'startTime': start, 'endTime': end}
    if department:
        listing['departments'] = export['department'] = department
    if tiktok:
        listing['ptid'] = export['platformId'] = cfg['platform_id']
    return listing, export


def task_list(erp):
    data = erp.post(TASKS, {'pageNum': 1, 'pageSize': 100, 'source': 'orderList'})
    records = data.get('records') if isinstance(data, dict) else data
    if not isinstance(records, list):
        raise CaptureError('ERP 下载中心返回格式异常')
    return records


def observe_task(records, report):
    matches = [row for row in records if row.get('source') == 'orderList'
               and row.get('fileName') == report['task_name']]
    if len(matches) > 1:
        raise CaptureError('下载中心出现同名任务')
    task = matches[0] if matches else {}
    if task:
        task_id = task.get('id')
        if task_id is None or report.get('task_id', task_id) != task_id:
            raise CaptureError('下载中心任务编号缺失或发生变化')
        report['task_id'] = task_id
    status = str(task.get('status') or '未出现').lower()
    seconds = round(monotonic() - report['task_submitted_clock'], 1)
    observations = report['polls']
    observations.append(dict(number=len(observations) + 1, seconds=seconds, status=status))
    return status, task.get('downloadUrl'), seconds


FAILED = {'failure', 'failed', 'interrupted', 'error'}
SUCCEEDED = {'success', 'finished', 'complete', 'completed'}


def submit_scope(erp, report, path, emit):
    report.pop('task_id', None)
    report.pop('task_name', None)
    report['polls'] = []
    with erp.stage('submit'):
        receipt = erp.post(EXPORT, report['export_filters'])
        match = re.search(r'下载任务【([^】]+)】', receipt) if isinstance(receipt, str) else None
        if not match:
            raise CaptureError('提交回执缺少任务名，无法关联下载')
        report['task_name'] = match[1]
        report['task_submitted_clock'] = monotonic()
    persist_scope(path, report)
    emit(f'{report["department"] or "集团全量"}：ERP 已接收任务 {match[1]}')


def persist_scope(path, report):
    save_json(path / 'result.json', {key: val for key, val in report.items()
                                     if key != 'task_submitted_clock'})


def collect_workbook(erp, args, report, path, address):
    if not address:
        raise CaptureError('ERP 成功任务缺少下载地址')
    with erp.stage('download'):
        workbook = path / 'ERP作废原表.xlsx'
        content = erp.download(address)
        workbook.write_bytes(content)
        report['download_bytes'] = len(content)
    with erp.stage('parse'):
        orders, info = validate_export(workbook, args.date, erp.cfg['bloc'],
                                       report['department'], args.tiktok)
    report.update(info)
    total = report.get('list_total')
    report['export_minus_list'] = len(orders) - total if total is not None else None
    report['status'] = 'partial' if info['rejected_rows'] or report['export_minus_list'] else 'complete'
    save_json(path / 'void-orders.json', list(orders.values()))
    return orders


def poll(erp, emit, max_polls, report):
    with erp.stage('wait'):
        for number in range(1, max_polls + 1):
            status, address, seconds = observe_task(task_list(erp), report)
            emit(f'轮询 {number}/{max_polls}，等待 {seconds:.1f} 秒，ERP 状态 {status}')
            if status in FAILED:
                raise CaptureError(f'ERP 明确报告导出失败（{status}）')
            if status in SUCCEEDED:
                return address
    raise CaptureError('轮询到达上限，任务最终状态未知')


def record_scope(erp, args, department, path, emit):
    path.mkdir(mode=0o700)
    started = monotonic()
    listing, export = filters(args.date, erp.cfg, department, args.tiktok)
    report = {'department': department, 'list_filters': listing, 'export_filters': export,
              'status': 'running'}
    baseline = {key: val for key, val in erp.stats.items() if key != 'stages'}
    erp.stats['stages'].clear()
    orders = None
    emit(f'开始 {department or "集团全量"}，筛选 {json.dumps(listing, ensure_ascii=False)}')
    try:
        if not args.skip_count:
            with erp.stage('count'):
                data = erp.post(BLOCKED, listing)
                if not isinstance(data, dict) or type(data.get('total')) is not int or not isinstance(data.get('records'), list):
                    raise CaptureError('ERP 作废列表缺少 total 或 records')
                report['list_total'] = data['total']
                report['list_pages'] = data.get('pages')
            emit(f'ERP 查询总单数 {report["list_total"]}，首屏 {len(data["records"])} 行')
        if args.count_only:
            report['status'] = 'counted'
            return report, orders
        submit_scope(erp, report, path, emit)
        address = poll(erp, emit, args.max_polls, report)
        orders = collect_workbook(erp, args, report, path, address)
        emit(f'下载 {report["download_bytes"]} 字节，原表 {report["rows"]} 行，唯一 {len(orders)} 单，'
             f'越界或无效 {len(report["rejected_rows"])} 行，导出与列表差 {report["export_minus_list"]}')
    except KeyboardInterrupt:
        report.update(status='interrupted', error='本地中止采集')
        raise
    except Exception as error:
        report.update(status='failed', error=safe_error(error))
        emit(f'采集失败：{report["error"]}')
    finally:
        report['elapsed_seconds'] = round(monotonic() - started, 3)
        report['phases_seconds'] = {key: round(val, 3) for key, val in erp.stats['stages'].items()}
        report['request_stats'] = {key: round(erp.stats[key] - val, 3) for key, val in baseline.items()}
        persist_scope(path, report)
        emit(f'{department or "集团全量"} 结束，状态 {report["status"]}，耗时 {report["elapsed_seconds"]:.1f} 秒，'
             f'各阶段 {report["phases_seconds"]}，请求统计 {report["request_stats"]}')
    report.pop('task_submitted_clock', None)
    return report, orders


def overlap_exports(erp, args, scopes, folder, result, emit):
    pending = {}
    sources = {}
    started = monotonic()

    def finish(key, report):
        report['elapsed_seconds'] = round(monotonic() - started, 3)
        persist_scope(folder / key, report)
        save_json(folder / 'summary.json', {**result, 'scopes': {
            scope: {field: value for field, value in item.items() if field != 'task_submitted_clock'}
            for scope, item in result['scopes'].items()
        }})
        emit(f'{report["department"]}：{report["status"]}，{report.get("unique_orders", 0)} 单，'
             f'从本轮开始 {report["elapsed_seconds"]:.1f} 秒 {report.get("error", "")}')

    for key in scopes:
        department = DEPARTMENTS.get(key)
        _, export = filters(args.date, erp.cfg, department, args.tiktok)
        report = {'department': department, 'export_filters': export, 'status': 'running',
                  'failed_attempts': []}
        result['scopes'][key] = report
        path = folder / key
        path.mkdir(mode=0o700)
        try:
            submit_scope(erp, report, path, emit)
        except Exception as error:
            report.update(status='submission_unconfirmed', error=safe_error(error))
            finish(key, report)
        else:
            report['submitted_seconds'] = round(monotonic() - started, 3)
            pending[key] = report

    while pending:
        records = task_list(erp)
        for key, report in list(pending.items()):
            path = folder / key
            try:
                status, address, seconds = observe_task(records, report)
                emit(f'{report["department"]}：任务 {report["task_name"]} 等待 {seconds:.1f} 秒，ERP 状态 {status}')
                if status in FAILED and not report['failed_attempts']:
                    report['failed_attempts'].append({
                        'task_name': report['task_name'], 'task_id': report.get('task_id'),
                        'polls': report['polls'], 'status': status,
                    })
                    submit_scope(erp, report, path, emit)
                    continue
                if status in FAILED:
                    raise CaptureError(f'ERP 明确报告导出失败（{status}）')
                if status in SUCCEEDED:
                    sources[key] = collect_workbook(erp, args, report, path, address)
                elif len(report['polls']) >= args.max_polls:
                    report.update(status='pending', error='轮询到达上限，ERP 任务最终状态未知')
                else:
                    persist_scope(path, report)
                    continue
            except Exception as error:
                report.update(status='failed', error=safe_error(error))
            del pending[key]
            finish(key, report)
    for report in result['scopes'].values():
        report.pop('task_submitted_clock', None)
    result['request_stats'] = erp.stats
    return sources

def read_candidates(path, sheet, column):
    if path.suffix.lower() == '.json':
        data = json.loads(path.read_text(encoding='utf-8-sig'))
        return [({**row} if isinstance(row, dict) else {column: row}) for row in (
            [{column: order, '来源': group.get('source'), '部门': data.get('department')}
             for group in data['groups'] for order in group['candidate_order_ids']]
            if isinstance(data, dict) else data
        )]
    if path.suffix.lower() == '.csv':
        with path.open(encoding='utf-8-sig', newline='') as stream:
            reader = csv.DictReader(stream)
            if column not in (reader.fieldnames or ()):
                raise CaptureError(f'{path.name} 缺少列 {column}')
            return list(reader)
    rows = xlsx_rows(path, sheet, required_column=column)
    try:
        if column not in next(rows):
            raise CaptureError(f'{path.name} 缺少列 {column}')
        return [{key: value.isoformat() if isinstance(value, date) else value
                 for key, value in row.items()} for row in rows]
    finally:
        rows.close()


def reconcile(rows, column, order_map, path, *, prefix, by_trade=False):
    void = ({trade for row in order_map.values() if (trade := row[TRADE])}
            if by_trade else set(order_map))
    excluded, remaining, invalid = [], [], []
    for row in rows:
        identity = order_text(row.get(column))
        if not identity:
            invalid.append(row)
        elif identity in void:
            excluded.append(row)
        else:
            remaining.append(row)
    def identifiers(entries):
        return {order_text(row[column]) for row in entries}

    counts = {'input_rows': len(rows), 'unique_input_ids': len(identifiers(excluded + remaining)),
              'matched_rows': len(excluded), 'matched_unique_ids': len(identifiers(excluded)),
              'remaining_rows': len(remaining), 'remaining_unique_ids': len(identifiers(remaining)),
              'invalid_id_rows': len(invalid), 'match_key': TRADE if by_trade else ORDER}
    departments = {}
    for label, entries in (('matched_rows', excluded), ('remaining_rows', remaining),
                           ('invalid_id_rows', invalid)):
        for row in entries:
            if isinstance(department := row.get('部门'), str) and department:
                breakdown = departments.setdefault(department, {'matched_rows': 0, 'remaining_rows': 0,
                                                                  'invalid_id_rows': 0})
                breakdown[label] += 1
    if departments:
        counts['by_department'] = departments
    save_json(path / f'{prefix}-matched.json', excluded)
    save_json(path / f'{prefix}-remaining.json', remaining)
    save_json(path / f'{prefix}-invalid-id.json', invalid)
    with (path / f'{prefix}-matches.csv').open('w', encoding='utf-8-sig', newline='') as stream:
        writer = csv.writer(stream)
        writer.writerow(['匹配标识', '原因'])
        writer.writerows((identity, '命中 ERP 指定日作废名单') for identity in sorted(identifiers(excluded)))
    return counts


def lookup_erp(erp, args, rows, column, folder, emit, *, by_trade):
    """Check only the supplied identifiers without asking ERP to export the day."""
    ids = sorted({order for row in rows if (order := order_text(row.get(column)))})
    lookup_key = 'tradeid' if by_trade else 'orderid'
    queries, orders = [], {}
    report = {'input_unique_ids': len(ids), 'checked_unique_ids': 0, 'queries': queries}
    listing, _ = filters(args.date, erp.cfg, None, args.tiktok)
    for start in range(0, len(ids), 1000):
        batch = ids[start:start + 1000]
        batch_ids = set(batch)
        query_started = monotonic()
        query = {'number': len(queries) + 1, 'requested': len(batch), 'pages': 0}
        queries.append(query)
        hits = {}
        body = dict(listing, filter1=f'r.{lookup_key}', filter1value='\n'.join(batch), limit=1000)
        emit(f'{column}核查第 {query["number"]} 批，查询 {len(batch)} 个标识')
        try:
            while True:
                data = erp.post(BLOCKED, body)
                records, total = data.get('records'), data.get('total')
                if not isinstance(records, list) or type(total) is not int or total < 0:
                    raise CaptureError('候选查询返回异常分页')
                query['pages'] += 1
                for row in records:
                    order = order_text(row.get('orderid'))
                    trade = order_text(row.get('tradeid'))
                    if (not order or (trade if by_trade else order) not in batch_ids
                            or str(row.get('status')) != '8'
                            or str(row.get('cancelTime'))[:10] != args.date.isoformat()
                            or (args.tiktok and str(row.get('platform')).casefold() != 'tiktok')):
                        raise CaptureError('ERP 返回了身份、状态、日期或平台越界的候选')
                    hits[order] = {ORDER: order, TRADE: trade,
                                   '作废时间': row['cancelTime'], '平台': row.get('platform')}
                if body['page'] * body['limit'] >= total:
                    if len(hits) != total:
                        raise CaptureError('ERP 候选列表分页与总数不一致')
                    break
                body['page'] += 1
            report['checked_unique_ids'] += len(batch)
        except Exception as error:
            query['error'] = safe_error(error)
            query['unverified_ids'] = batch
        orders.update(hits)
        matches = len({row[TRADE] for row in hits.values()}) if by_trade else len(hits)
        query.update(matched_ids=matches, seconds=round(monotonic() - query_started, 3))
        emit(f'{column}核查第 {query["number"]} 批：{matches} 个标识命中，{query["seconds"]:.1f} 秒，'
             f'{query.get("error", "完成")}')
        save_json(folder / 'lookup.json', report)
        save_json(folder / 'void-orders.json', list(orders.values()))
    report['status'] = 'complete' if report['checked_unique_ids'] == len(ids) else 'partial'
    report['matched_ids'] = len({row[TRADE] for row in orders.values()}) if by_trade else len(orders)
    save_json(folder / 'lookup.json', report)
    return report, orders

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--date', type=date.fromisoformat,
                        default=datetime.now(CHINA).date() - timedelta(days=1))
    parser.add_argument('--scope', action='append', choices=['group', 'four', *DEPARTMENTS],
                        help='可多选，串行测；默认 group。four 指现有四个提价部门')
    parser.add_argument('--tiktok', action='store_true', help='集团和部门均限定 TikTok，方便同口径比较')
    strategy = parser.add_mutually_exclusive_group()
    strategy.add_argument('--skip-count', action='store_true', help='直接提交条件导出，单独测导出耗时')
    strategy.add_argument('--lookup', action='store_true', help='按候选 ERP 订单编号或 Judy 交易号逐批查询作废状态')
    strategy.add_argument('--count-only', action='store_true', help='仅查 ERP 列表总量，不创建导出任务')
    parser.add_argument('--overlap', action='store_true', help='串行提交各部门，集中轮询并留档')
    parser.add_argument('--max-polls', type=int, default=225)
    parser.add_argument('--void-xlsx', type=Path, help='直接对账已有 ERP 作废原表')
    parser.add_argument('--candidates', type=Path, help='候选 JSON、CSV 或 XLSX')
    parser.add_argument('--candidate-sheet')
    parser.add_argument('--candidate-column', default=ORDER)
    parser.add_argument('--judy', type=Path, help='Judy 原日志，按交易号对账')
    parser.add_argument('--judy-sheet')
    parser.add_argument('--judy-column', default=TRADE)
    parser.add_argument('--output', type=Path, default=ROOT / 'output')
    args = parser.parse_args()
    if args.max_polls < 1:
        parser.error('--max-polls 必须大于零')
    if args.count_only and any((args.void_xlsx, args.candidates, args.judy)):
        parser.error('--count-only 仅执行计数')
    if args.lookup and (not (args.candidates or args.judy) or args.scope or args.void_xlsx):
        parser.error('--lookup 需要 --candidates 或 --judy，可配合 --tiktok')
    cfg = load_config()
    if not args.void_xlsx and not (cfg['username'] and cfg['password']):
        parser.error('项目 ERP 账号未配置')
    scopes = list(dict.fromkeys(key for scope in (args.scope or ['group'])
                                for key in (DEPARTMENTS if scope == 'four' else [scope])))
    if args.overlap and (not args.skip_count or len(scopes) < 2 or 'group' in scopes or args.void_xlsx):
        parser.error('--overlap 需要 --skip-count 和至少两个部门')
    folder = args.output / f'erp-void-{args.date}-{uuid4().hex[:8]}'
    folder.mkdir(mode=0o700, parents=True)
    emit = Reporter(folder).emit
    emit(f'日志与产物目录 {folder}')
    result = {'date': str(args.date), 'timezone': '+08:00', 'tiktok_only': args.tiktok, 'scopes': {}}
    sources = {}
    started = monotonic()
    try:
        if args.lookup:
            inputs = [('candidates', args.candidates, args.candidate_sheet, args.candidate_column),
                      ('judy', args.judy, args.judy_sheet, args.judy_column)]
            with httpx.Client(trust_env=False) as client:
                erp = Erp(cfg, client)
                erp.login()
                for name, path, sheet, column in inputs:
                    if path is None:
                        continue
                    source_dir = folder / name
                    source_dir.mkdir(mode=0o700)
                    rows = read_candidates(path, sheet, column)
                    by_trade = name == 'judy'
                    report, orders = lookup_erp(erp, args, rows, column, source_dir, emit, by_trade=by_trade)
                    result['scopes'][name] = report
                    unknown = {key for query in report['queries'] for key in query.get('unverified_ids', [])}
                    unverified = [row for row in rows if order_text(row.get(column)) in unknown]
                    verified = [row for row in rows if order_text(row.get(column)) not in unknown]
                    save_json(folder / f'{name}-unverified.json', unverified)
                    result[name] = reconcile(verified, column, orders, folder, prefix=name, by_trade=by_trade)
                    result[name]['unverified_unique_ids'] = len(unknown)
                    emit(f'{name} 对账 {result[name]}')
            result['reconciliation_source_partial'] = any(r['status'] != 'complete' for r in result['scopes'].values())
        elif args.void_xlsx:
            if len(scopes) != 1:
                parser.error('--void-xlsx 每次指定一个范围')
            key = scopes[0]
            orders, info = validate_export(args.void_xlsx, args.date, cfg['bloc'],
                                           DEPARTMENTS.get(key), args.tiktok)
            result['scopes'][key] = {**info, 'status': 'partial' if info['rejected_rows'] else 'complete'}
            sources[key] = orders
            save_json(folder / 'void-orders.json', list(orders.values()))
        else:
            with httpx.Client(trust_env=False) as client:
                erp = Erp(cfg, client)
                erp.login()
                result['login_seconds'] = round(erp.stats['stages']['login'], 3)
                if args.overlap:
                    result['export_mode'] = 'overlap'
                    sources = overlap_exports(erp, args, scopes, folder, result, emit)
                else:
                    for key in scopes:
                        report, orders = record_scope(erp, args, DEPARTMENTS.get(key), folder / key, emit)
                        result['scopes'][key] = report
                        if orders is not None:
                            sources[key] = orders
                        save_json(folder / 'summary.json', result)
        if all(key in sources for key in ['group', *DEPARTMENTS]):
            group = sources['group']
            by_department = [set(sources[key]) for key in DEPARTMENTS]
            union = set.union(*by_department)
            requested = {name.casefold() for name in DEPARTMENTS.values()}
            comparable = {order for order, row in group.items() if str(row['部门']).casefold() in requested}
            result['comparison'] = {
                'group_seconds': result['scopes']['group']['elapsed_seconds'],
                'four_serial_seconds': sum(result['scopes'][key]['elapsed_seconds'] for key in DEPARTMENTS),
                'group_all_unique': len(group), 'group_in_four_departments': len(comparable),
                'group_outside_four_departments': len(group) - len(comparable), 'four_union': len(union),
                'four_overlap_count': sum(map(len, by_department)) - len(union),
                'only_group': sorted(comparable - union), 'only_department': sorted(union - comparable),
                'all_scopes_complete': all(item['status'] == 'complete' for item in result['scopes'].values()),
            }
        if (args.candidates or args.judy) and not args.lookup:
            if not sources:
                raise CaptureError('没有取得可对账的作废名单')
            selected = ['group'] if 'group' in sources else list(sources)
            order_map = {order: row for key in selected for order, row in sources[key].items()}
            result['reconciliation_scope'] = selected
            result['reconciliation_source_partial'] = any(
                key not in selected or result['scopes'][key]['status'] != 'complete'
                for key in (['group'] if 'group' in scopes else scopes)
            )
            if args.candidates:
                rows = read_candidates(args.candidates, args.candidate_sheet, args.candidate_column)
                result['candidates'] = reconcile(rows, args.candidate_column, order_map, folder, prefix='candidates')
                emit(f'候选排除统计 {result["candidates"]}')
            if args.judy:
                rows = read_candidates(args.judy, args.judy_sheet, args.judy_column)
                result['judy'] = reconcile(rows, args.judy_column, order_map, folder, prefix='judy', by_trade=True)
                emit(f'Judy 交易号覆盖 {result["judy"]}')
    except (Exception, KeyboardInterrupt) as error:
        result['error'] = safe_error(error)
        emit(result['error'])
    finally:
        result['elapsed_seconds'] = round(monotonic() - started, 3)
        save_json(folder / 'summary.json', result)
        emit(f'总耗时 {result["elapsed_seconds"]:.1f} 秒，详情 {folder / "summary.json"}')
    return int('error' in result or any(r['status'] not in ('counted', 'complete') for r in result['scopes'].values()))


if __name__ == '__main__':
    raise SystemExit(main())
