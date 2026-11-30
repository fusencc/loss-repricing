"""Collect the previous business day's void orders from ERP's download center."""
import json
from pathlib import Path
import re

import httpx

from app.adapters.base import SourceUnavailable
from app.adapters.erp_bulk_capture import EXPORT_POLL_LIMIT, ORDER_EXPORT, TASKS, _scope, _workbook
from app.adapters.erp_web import error_evidence
from app.services.erp_capture_store import write_json

FIELDS = ('订单编号', '订单状态', '平台', '集团', '部门', '作废时间')
FAILED = {'failure', 'failed', 'interrupted'}


def capture_void_departments(settings, day, departments, web_session, directory, *, progress=None):
    post, download = web_session
    folder = Path(directory) / day.isoformat()
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    emit = progress or (lambda _: None)
    reports, pending = {}, {}
    orders = set()

    def save(dept, report):
        write_json(folder / f'{dept}.json', report)

    def collect(dept, report, content=None):
        path = folder / f'{dept}.xlsx'
        fresh = content is not None
        if not fresh:
            content = path.read_bytes()
        rejected = []
        rows, _ = _workbook(content, FIELDS, rejected, required_columns=('作废时间', '部门'))
        _scope(rows, settings.erp_capture_bloc, expected_status='作废', department=dept, excluded_rows=rejected)
        if rejected or any(str(row.get('作废时间'))[:10] != day.isoformat() for row in rows):
            raise SourceUnavailable('ERP 作废原表包含无效订单或超出指定范围')
        ids = {row['订单编号'].strip() for row in rows}
        if fresh:
            staging = path.with_suffix('.part.xlsx')
            staging.write_bytes(content)
            staging.replace(path)
        report.update(status='complete', orders=len(ids), file=str(path), error=None, error_kind=None)
        save(dept, report)
        orders.update(ids)
        emit(f'{dept} 作废名单已就绪，{len(ids)} 单。')

    def submit(dept, report):
        report.update(status='submission_unconfirmed', task_name=None, task_id=None)
        save(dept, report)
        data = post(ORDER_EXPORT, {'status': 8, 'bloc': settings.erp_capture_bloc,
                                  'platformId': settings.erp_capture_platform_id,
                                  'department': dept, 'timeType': 'cancelTime',
                                  'startTime': day.isoformat(), 'endTime': day.isoformat()})
        match = re.search(r'下载任务【([^】]+)】', data) if isinstance(data, str) else None
        if not match:
            raise SourceUnavailable('ERP 未返回可关联的作废下载任务名')
        report.update(status='pending', task_name=match[1], error=None, error_kind=None)
        save(dept, report)
        emit(f'{dept} 作废导出已提交。')

    errors = (SourceUnavailable, httpx.HTTPError, ValueError, TypeError, OSError, KeyError)
    for dept in departments:
        path = folder / f'{dept}.json'
        report = json.loads(path.read_bytes()) if path.is_file() else {}
        reports[dept] = report
        try:
            if report.get('status') == 'complete':
                collect(dept, report)
            elif report.get('status') == 'submission_unconfirmed':
                continue
            else:
                if report.get('status') != 'pending':
                    submit(dept, report)
                pending[dept] = report
        except errors as error:
            report.update(error_evidence(error))
            if report.get('status') == 'complete':
                report['status'] = 'failed'
            save(dept, report)

    retried = set()
    for attempt in range(1, EXPORT_POLL_LIMIT + 1):
        if not pending:
            break
        try:
            data = post(TASKS, {'pageNum': 1, 'pageSize': 100, 'source': 'orderList'})
            rows = data.get('records') if isinstance(data, dict) else data
            if not isinstance(rows, list):
                raise SourceUnavailable('ERP 下载中心返回格式无效')
        except errors as error:
            for dept, report in pending.items():
                report.update(error_evidence(error))
                save(dept, report)
            break
        emit(f'查询 ERP 作废下载任务，第 {attempt} 次，待处理 {len(pending)} 个部门。')
        for dept, report in list(pending.items()):
            try:
                matches = [row for row in rows if isinstance(row, dict) and row.get('source') == 'orderList'
                           and row.get('fileName') == report['task_name']]
                if not matches:
                    continue
                task = matches[0]
                task_id = task.get('id')
                if len(matches) != 1 or task_id is None or report.get('task_id') not in (None, task_id):
                    raise SourceUnavailable('ERP 作废下载任务无法唯一关联')
                if report.get('task_id') is None:
                    report['task_id'] = task_id
                    save(dept, report)
                status = task.get('status')
                if status == 'success':
                    collect(dept, report, download(task.get('downloadUrl')))
                elif status in FAILED:
                    report.update(status='failed', error='ERP 明确报告作废导出失败')
                    save(dept, report)
                    if dept not in retried:
                        retried.add(dept)
                        submit(dept, report)
                        continue
                else:
                    continue
            except errors as error:
                report.update(error_evidence(error))
                save(dept, report)
            pending.pop(dept)
    return orders, reports
