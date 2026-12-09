#!/usr/bin/env python3
'''按北京时间创建日期，下载销售系统四部门的「调价格」操作日志。'''
import argparse
from datetime import date, datetime, time
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile, mkdtemp
from time import monotonic, sleep
from urllib.parse import urlsplit
from zipfile import BadZipFile, ZipFile
from zoneinfo import ZoneInfo

import httpx
from pydantic import ValidationError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'backend'))

from app.adapters.base import SourceUnavailable  # noqa: E402
from app.adapters.erp_bulk_capture import ERP_DEPARTMENTS  # noqa: E402
from app.adapters.sales_auth import ORIGIN, SalesAuth  # noqa: E402
from app.adapters.sales_batch_export import TASKS  # noqa: E402
from app.adapters.transport_privacy import private_request  # noqa: E402
from app.config import Settings  # noqa: E402

EXPORT = '/Api/api-tiktok-sales/operationLog/export'
BEIJING = ZoneInfo('Asia/Shanghai')
TASK_FAILURES = {2: '失败', 4: '取消中', 5: '已取消'}
ERRORS = (SourceUnavailable, httpx.HTTPError, ValueError, OSError)


def filters_for(department, through):
    return {
        'departmentName': department.upper(),
        'type': 2,
        'createTimeStart': through.strftime('%Y-%m-%d 00:00:00'),
        'createTimeEnd': through.strftime('%Y-%m-%d %H:%M:%S'),
    }


def post(client, auth, path, body):
    response = client.post(ORIGIN + path, json=body, headers=auth.collection_headers())
    auth.observe_collection_response(response)
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict) or payload.get('resp_code') != 0:
        raise ValueError('销售系统未受理请求')
    return payload.get('datas')


def tasks(client, auth):
    result = post(client, auth, TASKS, {'page': 1, 'limit': 100})
    if not isinstance(result, dict) or not isinstance(result.get('data'), list):
        raise ValueError('导出任务列表格式异常')
    return [row for row in result['data'] if isinstance(row, dict)
            and row.get('taskType') == 4 and row.get('id')]


def matches_filters(condition, filters):
    # 销售系统会补入部门成员 ID，其余非空筛选项必须与本次提交一致。
    if not isinstance(condition, dict):
        return False
    return all(condition.get(key) == value for key, value in filters.items()) and all(
        key in filters or key in ('userIds', 'deptUserIds') or value in (None, '', [])
        for key, value in condition.items()
    )


def download(client, auth, url, destination):
    location = urlsplit(url or '')
    if ((location.scheme, location.hostname, location.port) != ('http', '121.46.237.218', 19110)
            or location.username is not None or location.password is not None):
        raise ValueError('下载地址与销售系统文件服务不匹配')

    auth.wait_for_request()
    with NamedTemporaryFile(dir=destination.parent, suffix='.part', delete=False) as temporary:
        draft = Path(temporary.name)
    try:
        with client.stream('GET', url, follow_redirects=False) as response:
            response.raise_for_status()
            with draft.open('wb') as output:
                for chunk in response.iter_bytes():
                    output.write(chunk)
        with draft.open('rb') as output:
            signature = output.read(8)
        if signature == bytes.fromhex('d0cf11e0a1b11ae1'):
            extension = '.xls'
        elif signature.startswith(b'PK'):
            with ZipFile(draft) as archive:
                extension = '.xlsx' if 'xl/workbook.xml' in archive.namelist() else '.zip'
        else:
            raise ValueError('销售系统返回的文件不是 Excel 或 ZIP')
        target = destination.with_suffix(extension)
        draft.replace(target)
        return target
    except BadZipFile:
        raise ValueError('销售系统返回的压缩文件不完整') from None
    finally:
        draft.unlink(missing_ok=True)


def error_text(error):
    if isinstance(error, httpx.HTTPStatusError):
        return f'HTTP {error.response.status_code}'
    if isinstance(error, httpx.RequestError):
        return type(error).__name__
    return str(error)


def run_exports(client, auth, departments, through, directory, wait_seconds):
    previous = {row['id'] for row in tasks(client, auth)}
    pending = {}
    bound = {}
    failures = 0
    for department in departments:
        body = filters_for(department, through)
        try:
            post(client, auth, EXPORT, body)
        except ERRORS as error:
            failures += 1
            print(f'{department}｜提交未确认，未重发｜{error_text(error)}', file=sys.stderr)
            continue
        pending[department] = body
        print(f'{department}｜导出任务已受理', flush=True)

    deadline = monotonic() + wait_seconds
    while pending:
        try:
            rows = tasks(client, auth)
        except httpx.RequestError as error:
            print(f'读取导出任务暂时失败｜{error_text(error)}', file=sys.stderr)
            rows = []
        for department, body in list(pending.items()):
            if department in bound:
                matches = [row for row in rows if row['id'] == bound[department]]
            else:
                matches = [
                    row for row in rows if row['id'] not in previous
                    and matches_filters(row.get('condition'), body)
                ]
            if not matches:
                continue
            try:
                if len(matches) != 1:
                    raise ValueError('有多个新任务的筛选条件完全相同')
                task = matches[0]
                if department not in bound:
                    bound[department] = task['id']
                    print(f'{department}｜任务 {task["id"]}', flush=True)
                status = task.get('status')
                if status in TASK_FAILURES:
                    reason = task.get('failReason')
                    detail = ' '.join(reason.split())[:200] if isinstance(reason, str) else ''
                    message = f'导出任务{TASK_FAILURES[status]}'
                    raise ValueError(f'{message}｜{detail}' if detail else message)
                if status != 3 or not task.get('excelUrl'):
                    continue
                target = download(client, auth, task['excelUrl'], directory / f'{department}_调价日志')
                print(f'{department}｜已下载 {target}', flush=True)
            except ERRORS as error:
                failures += 1
                print(f'{department}｜{error_text(error)}', file=sys.stderr)
            del pending[department]
        remaining = deadline - monotonic()
        if not pending or remaining <= 0:
            break
        sleep(min(5, remaining))
    for department in pending:
        task_id = bound.get(department, '尚未匹配')
        print(f'{department}｜等待超时，任务 {task_id}，可在销售系统导出任务页查看', file=sys.stderr)
    return int(bool(failures or pending))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--date', type=date.fromisoformat, help='创建日期 YYYY-MM-DD，默认北京时间今天')
    parser.add_argument('--department', choices=ERP_DEPARTMENTS, action='append',
                        help='只导出指定部门，可重复；默认导出四个部门')
    parser.add_argument('--output', type=Path, default=Path('runtime/sales-price-log-exports'),
                        help='输出根目录，每次运行创建独立子目录')
    parser.add_argument('--wait-seconds', type=int, default=600, help='等待导出任务的秒数，默认 600')
    args = parser.parse_args(argv)
    now = datetime.now(BEIJING)
    day = args.date or now.date()
    if day > now.date() or args.wait_seconds < 1:
        parser.error('日期不能在未来，等待秒数必须大于零')
    through = now if day == now.date() else datetime.combine(day, time(23, 59, 59), BEIJING)
    departments = tuple(dict.fromkeys(args.department)) if args.department else ERP_DEPARTMENTS

    context = private_request.set(True)
    try:
        settings = Settings(_env_file=ROOT / '.env')
        with httpx.Client(timeout=60, trust_env=False, follow_redirects=False) as client:
            auth = SalesAuth(settings, client)
            if not auth.configured:
                raise ValueError('请检查本项目 .env 中的销售系统地址、用户名和密码')
            args.output.mkdir(parents=True, exist_ok=True)
            directory = Path(mkdtemp(prefix=f'{day}_', dir=args.output.resolve()))
            print(f'北京时间 {day} 00:00:00 至 {through:%H:%M:%S}｜{directory}', flush=True)
            return run_exports(client, auth, departments, through, directory, args.wait_seconds)
    except ValidationError:
        print('本项目环境配置无效，请检查 .env', file=sys.stderr)
        return 1
    except ERRORS as error:
        print(f'导出中断｜{error_text(error)}', file=sys.stderr)
        return 1
    finally:
        private_request.reset(context)


if __name__ == '__main__':
    sys.exit(main())
