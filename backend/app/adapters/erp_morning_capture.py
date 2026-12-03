"""早班按创建日下载两份单产品订单原表，直接消费原表财务。"""
from collections import Counter, defaultdict
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
import re
from time import monotonic

import httpx

from app.adapters.base import SourceUnavailable
from app.adapters.erp_web import error_evidence
from app.adapters.erp_bulk_capture import BUSINESS_FIELDS, ORDER_EXPORT, _save_xlsx, _workbook, finance_batch_scope
from app.adapters.erp_order_headers import _wait_sample_export
from app.adapters.erp_pricing import MORNING_VERSION, MORNING_FILTERS, candidate_margin_limit


def capture_morning(settings, created_day, directory, web_session, samples, *, progress=None, on_candidate_orders=None):
    post, download = web_session
    groups, pending = [], {}
    seen, conflicts = set(), set()
    counts = defaultdict(Counter)
    samples = set(samples)
    start, queried = monotonic(), datetime.now(timezone.utc).isoformat()
    for source, flag in MORNING_FILTERS.items():
        filters = {'orderOptimizeList': ['few', flag], 'platformId': settings.erp_capture_platform_id,
                   'timeType': 'createTime', 'startTime': str(created_day), 'endTime': str(created_day)}
        group = dict(source=source, kind=source.split('_')[0], status=None, filters=filters,
                     finance_bloc=settings.erp_capture_bloc, list_complete=False, stage='submitting', error=None,
                     files=[], rows=[], candidate_order_ids=[], batches=[], excluded_candidate_order_ids=[],
                     rejected_rows=[])
        groups.append(group)
        try:
            receipt = post(ORDER_EXPORT, filters)
            match = re.search(r'下载任务【([^】]+)】', receipt or '')
            if not match:
                raise SourceUnavailable('ERP 未返回单产品订单导出任务名')
            pending[source] = match[1]
        except (SourceUnavailable, httpx.HTTPError, ValueError) as error:
            group.update(stage='failed', **error_evidence(error))

    for group in groups:
        source = group['source']
        if source not in pending:
            continue
        name = pending[source]
        rejected = group['rejected_rows']
        try:
            task = _wait_sample_export(post, name)
            if not task:
                raise SourceUnavailable(f'ERP 单产品导出失败：{name}')
            polled = datetime.now(timezone.utc).isoformat()
            content = download(task['downloadUrl'])
            group['files'].append(_save_xlsx(Path(directory), f'{source}.xlsx', content))
            downloaded = datetime.now(timezone.utc).isoformat()
            rows, columns = _workbook(content, BUSINESS_FIELDS, rejected, required_columns=(
                '修正一次毛利', '创建时间', '部门', '销售员', '店铺', '商品SKU列表', 'item ID', '订单属性', '实体仓库名称'))
        except (SourceUnavailable, httpx.HTTPError, ValueError) as error:
            group.update(stage='failed', **error_evidence(error))
            continue
        group.update(order_column_count=columns, raw_rows=len(rows) + len(rejected), stage='complete', list_complete=True)
        limit = candidate_margin_limit([source])
        for fields in rows:
            order = fields['订单编号']
            if order in seen:
                conflicts.add(order)
            seen.add(order)
            if (fields['集团'] != settings.erp_capture_bloc or str(fields['平台']).casefold() != 'tiktok'
                    or str(fields['创建时间'])[:10] != str(created_day)):
                rejected.append({'orderid': order, 'reason': '原表范围不符'})
                continue
            try:
                margin = Decimal(str(fields['修正一次毛利']))
            except InvalidOperation:
                margin = Decimal('NaN')
            if not margin.is_finite():
                rejected.append({'orderid': order, 'reason': '修正一次毛利无有效数值'})
                continue
            if margin >= limit:
                continue
            department_counts = counts[fields['部门'] or '未分配']
            department_counts[source + '_hits'] += 1
            if order in samples:
                department_counts[source + '_samples'] += 1
                group['excluded_candidate_order_ids'].append(order)
                continue
            group['rows'].append({'orderid': order, 'platform': fields['平台'],
                                  'source_status': None, 'current_status_matches_source': True, 'fields': fields})
        group['export_task'] = dict(task_name=name, task_id=task['id'], downloaded_at=downloaded,
                                    polls=[dict(queried_at=polled, status='success')])
        if progress:
            progress(f'{source}：已下载 {group["raw_rows"]} 行，累计 {monotonic()-start:.1f} 秒')
        del rows, content

    for group in groups:
        if conflicts:
            group['rows'] = [row for row in group['rows'] if row['orderid'] not in conflicts]
        ids = [row['orderid'] for row in group['rows']]
        group.update(candidate_order_ids=ids, total=len(ids), selected_orders=len(ids), fetched_rows=len(ids))
        if ids:
            group['batches'].append(dict(group['export_task'], number=1, status='complete', order_ids=ids,
                                         original_name=f"{group['source']}.xlsx",
                                         scope_check=finance_batch_scope(ids, ids)))
        for row in group['rows']:
            counts[row['fields']['部门'] or '未分配'][group['source']] += 1

    if on_candidate_orders:
        # 延续早班与作废轮的订单号去重口径，包含未达到提价门槛的已采订单。
        on_candidate_orders(seen)
    incomplete = [group['source'] for group in groups if not group['list_complete']]
    return dict(source_kind='erp_web_backend', source_version=MORNING_VERSION, acquisition_mode='bulk_download',
                synthetic=False, sample_only=False, queried_at=queried, capture_complete=not incomplete, selection_complete=not incomplete,
                pricing_ready=False, rate_limit_observed=any(g.get('error_kind') == 'rate_limited' for g in groups),
                groups=groups, details=[], not_read_groups=incomplete, observed_order_ids=sorted(seen),
                summary={'unique_orders': sum(len(g['rows']) for g in groups), 'raw_unique': len(seen),
                         'department_counts': dict(counts), 'duplicate_order_ids': sorted(conflicts),
                         'created_date': str(created_day), 'seconds': round(monotonic()-start, 2)})
