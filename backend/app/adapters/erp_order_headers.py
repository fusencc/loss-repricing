"""按明确订单号读取稳定店铺归属；不按商品提示列推测缺失订单的影响范围。"""
from collections import defaultdict
from contextlib import closing, contextmanager, nullcontext
from datetime import datetime, timezone
from hashlib import sha256
from io import BytesIO
import json
from json import JSONDecodeError
import logging
import sqlite3
from pathlib import Path
import re
from uuid import uuid4
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile
import httpx
from app.adapters.base import SourceUnavailable
from openpyxl import load_workbook
from app.adapters.erp_bulk_capture import BLOCKED_LIST, EXPORT_POLL_LIMIT, ORDER_EXPORT, TASKS, _session
from app.adapters.erp_web import ErpResponseFormatError, error_evidence, retry_erp_read
from app.adapters.normalization import identity_text
from app.services.erp_capture_store import write_verified

FIELDS = ('orderid','shopid','shopname','platform','status','orderNum','sellNum')
_TRANSIENT_READ_ERRORS = (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError, httpx.DecodingError)


def candidate_order_request(capture):
    requested, issues = set(), []
    for group in capture['groups']:
        for number, value in enumerate(group['candidate_order_ids'], 1):
            try:
                requested.add(identity_text(value))
            except ValueError:
                issues.append({'code':'invalid_candidate_order_id', 'source':group.get('source'), 'row_number':number})
    return sorted(requested), issues


def _submit_sample_export(post, orders):
    response = post(ORDER_EXPORT, {'orderIdList': orders})
    match = re.search(r'下载任务【([^】]+)】', response or '')
    if not match:
        raise SourceUnavailable('ERP 未返回样品订单下载任务名')
    return match[1]


def _wait_sample_export(post, name):
    consecutive_failures = 0
    page, page_size = 1, 100
    for attempt in range(1, EXPORT_POLL_LIMIT + 1):
        try:
            data = post(TASKS, {'pageNum': page, 'pageSize': page_size, 'source': 'orderList'}, retry_read=False)
        except (*_TRANSIENT_READ_ERRORS, httpx.HTTPStatusError, JSONDecodeError, ErpResponseFormatError) as error:
            consecutive_failures += 1
            if (consecutive_failures == 3 or attempt == EXPORT_POLL_LIMIT
                    or (isinstance(error, httpx.HTTPStatusError) and not error.response.is_server_error)):
                raise
            continue
        consecutive_failures = 0
        tasks = data['records'] if isinstance(data, dict) else data
        task = next((row for row in tasks if row['fileName'] == name
                     and row['source'] == 'orderList'), None)
        if task and task['status'] == 'success':
            return task
        if task and task['status'] in ('failed', 'failure', 'interrupted'):
            return None
        if task is None:
            page = page + 1 if len(tasks) == page_size else 1
    raise SourceUnavailable('等待 ERP 样品订单下载超时')


def _read_sample_workbook(get, archive):
    def read():
        archive['attempts'] += 1
        content = get()
        load_workbook(BytesIO(content), read_only=True).close()
        return content

    return retry_erp_read(read, retry_errors=(*_TRANSIENT_READ_ERRORS, BadZipFile, ParseError, EOFError, KeyError))


def _sample_ids(settings, post):
    filters = {'ptid': settings.erp_capture_platform_id, 'blocs': settings.erp_capture_bloc,
               'sampleOrder': '1', 'limit': 999}
    samples = set()
    page = 1
    while True:
        data = post(BLOCKED_LIST, dict(filters, page=page))
        samples.update(row['orderid'] for row in data['records']
                       if isinstance(row, dict) and isinstance(row.get('orderid'), str) and row['orderid'].strip())
        if page >= data['pages']:
            break
        page += 1

    return sorted(samples)


def _round_sample_ids(settings, day, post, on_warning):
    try:
        ids = _sample_ids(settings, post)
        reason = None if ids else 'empty'
    except Exception:
        ids, reason = [], 'failed'

    scope = [settings.environment, settings.adapter_mode, settings.erp_capture_bloc, settings.erp_capture_platform_id]
    directory = Path(settings.runtime_dir) / 'tk-samples' / sha256(json.dumps(scope).encode()).hexdigest()
    reused = None
    try:
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        with closing(sqlite3.connect(directory / 'daily.sqlite3', timeout=30)) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS samples (day TEXT PRIMARY KEY, ids TEXT NOT NULL, reason TEXT)')
            if reason is None:
                db.execute('INSERT OR REPLACE INTO samples(day, ids) VALUES (?, ?)', (str(day), json.dumps(ids)))
            else:
                row = db.execute('SELECT day, ids FROM samples WHERE day <= ? AND reason IS NULL '
                                 'ORDER BY day DESC LIMIT 1', (str(day),)).fetchone()
                if row:
                    reused, ids = row[0], json.loads(row[1])
    except (OSError, sqlite3.Error) as error:
        logging.getLogger(__name__).warning('TK 样品历史名单读写失败：%s', type(error).__name__)

    if reason and on_warning:
        try:
            on_warning(reason, reused)
        except Exception:
            logging.getLogger(__name__).warning('TK 样品名单告警未入队，继续使用已选名单')
    return ids, reason is None


def _finish_sample_export(post, download, path, orders, archive):
    # 只有 ERP 明确报告已绑定的任务失败，才重新提交该批。
    for attempt in range(3):
        if attempt:
            archive['task_name'] = _submit_sample_export(post, orders)
        task = _wait_sample_export(post, archive['task_name'])
        if task is not None:
            break
    else:
        raise SourceUnavailable('ERP 样品订单下载任务失败')
    content = download(task['downloadUrl'], read=lambda get: _read_sample_workbook(get, archive))
    staging = path.with_suffix('.part.xlsx')
    staging.write_bytes(content)
    staging.replace(path)
    archive.update(status='complete', file=str(path))


@contextmanager
def capture_tk_sample_orders(settings, web_session, directory, *, day, on_warning=None):
    """每轮先查样品号并提交留档任务，其他数据采完后再下载本轮 Excel。"""
    post, download = web_session
    ids, fresh = _round_sample_ids(settings, day, post, on_warning)
    exports, pending = [], []
    if fresh:
        for offset in range(0, len(ids), 1000):
            batch = ids[offset:offset + 1000]
            path = directory / f'tk-sample-orders-{offset // 1000 + 1:03d}.xlsx'
            archive = {'attempts': 0, 'order_count': len(batch)}
            exports.append(archive)
            try:
                archive.update(task_name=_submit_sample_export(post, batch), status='submitted')
                pending.append((path, batch, archive))
            except Exception as error:
                archive.update(status='failed', filter_source='erp_sample_list', **error_evidence(error))
    try:
        yield ids, exports
    finally:
        for path, batch, archive in pending:
            try:
                _finish_sample_export(post, download, path, batch, archive)
            except Exception as error:
                archive.update(status='failed', filter_source='erp_sample_list', **error_evidence(error))


def capture_order_headers(settings, capture, *, client=None, web_session=None, batch_size=1000, progress=None):
    if type(batch_size) is not int or not 1 <= batch_size <= 1000:
        raise ValueError('订单归属每批须为1至1000')
    if client is not None and web_session is not None:
        raise ValueError('共享会话不能与独立客户端混用')
    requested, issues = candidate_order_request(capture)
    source_id = 'erp-order-headers-' + uuid4().hex
    directory = Path(settings.runtime_dir) / 'erp-order-headers' / source_id
    directory.mkdir(mode=0o700, parents=True)
    result = {'schema_version':'erp-order-headers-v1','source_id':source_id,
        'erp_capture_id':capture['capture_id'],'synthetic':bool(capture.get('synthetic',False)),
        'sample_only':bool(capture.get('sample_only',False)),
        'queried_at':datetime.now(timezone.utc).isoformat(),'requested_order_ids':requested,
        'orders':{},'files':[],'issues':issues,'artifact_file':str((directory/'result.json').resolve())}
    try:
        with (nullcontext(web_session) if web_session is not None else _session(settings,client)) as session:
            post, _ = session
            for offset in range(0,len(requested),batch_size):
                batch = requested[offset:offset+batch_size]
                if progress:
                    progress(f'核对订单稳定店铺归属：{offset+1}至{offset+len(batch)}。')
                body = {'page':1,'limit':batch_size,'ptid':settings.erp_capture_platform_id,
                    'blocs':settings.erp_capture_bloc,'filter1':'r.orderid','filter1value':'\n'.join(batch)}
                try:
                    data = post(BLOCKED_LIST,body)
                    rows = data.get('records') if isinstance(data,dict) else None
                    total = data.get('total') if isinstance(data,dict) else None
                    projected = [{key:row.get(key) for key in FIELDS} for row in rows
                        if isinstance(row,dict)] if isinstance(rows,list) else []
                    path = directory / f'batch-{offset//batch_size:04d}.json'
                    # 订单列表可能包含客户资料；此来源只存业务身份白名单。
                    write_verified(path,{'request':body,'total':total,'records':projected})
                    result['files'].append({'file':str(path.resolve())})
                    if not isinstance(rows, list):
                        result['issues'].append({'code': 'order_header_response_invalid', 'order_ids': batch})
                        continue
                    requested_orders = set(batch)
                    by_order = defaultdict(list)
                    for row in projected:
                        order = row['orderid']
                        if isinstance(order, str) and order in requested_orders:
                            by_order[order].append(row)
                    verified = {}
                    for order, matches in by_order.items():
                        if len(matches) != 1:
                            continue
                        row = matches[0]
                        try:
                            identity_text(row['shopid']); identity_text(row['shopname'])
                        except ValueError:
                            continue
                        if str(row['platform']).casefold() == 'tiktok':
                            verified[order] = {**row, 'ref': f'{source_id}/{order}'}
                    result['orders'].update(verified)
                    if missing := requested_orders - verified.keys():
                        result['issues'].append({'code': 'order_header_unverified', 'order_ids': sorted(missing)})
                except (SourceUnavailable,httpx.HTTPError,ValueError,TypeError,KeyError) as error:
                    result['issues'].append({'code':'order_header_batch_unverified','order_ids':batch,
                        **error_evidence(error)})
    except (SourceUnavailable,httpx.HTTPError) as error:
        result['issues'].append({'code':'order_header_source_unavailable','order_ids':requested, **error_evidence(error)})
    result['rate_limit_observed'] = any(i.get('error_kind') == 'rate_limited' for i in result['issues'])
    result['acquisition_complete'] = set(result['orders'])==set(requested) and not result['issues']
    result['completed_at'] = datetime.now(timezone.utc).isoformat()
    write_verified(result['artifact_file'],result)
    return result
