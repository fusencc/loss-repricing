"""销售记录页的只读投影；不调用采集、调价或通知，不返回原始证据。"""
from collections import Counter
import logging
import sqlite3
from contextlib import closing
from pathlib import Path
from functools import lru_cache
from types import SimpleNamespace
from app.config import get_settings

logger = logging.getLogger(__name__)
from decimal import Decimal, InvalidOperation
from datetime import datetime
from zoneinfo import ZoneInfo
from sqlalchemy import or_, select, tuple_
from app.models import Batch, Item, Execution, Ownership, Setting, UserAccount
from app.services.coordination import ownership_scopes
from app.services.decimal_display import format_decimal

HISTORY_KEY_FIELDS = ('platform', 'shop_id', 'site', 'product_id', 'item_id')
KEY_FIELDS = (*HISTORY_KEY_FIELDS, 'sku', 'warehouse')
HISTORY_TARGET_CHUNK = 150
SALES_ALIASES_SETTING_KEY = 'sales_erp_aliases'


def normalize_sales_aliases(raw) -> dict[str, list[str]]:
    """规范化显式销售姓名别名映射：{账号ID或销售系统姓名: [关联ERP姓名, ...]}。"""
    if not isinstance(raw, dict):
        return {}
    result: dict[str, list[str]] = {}
    for key, values in raw.items():
        if not isinstance(key, str) or not key.strip():
            continue
        k = key.strip()
        items = [values] if isinstance(values, str) else (list(values) if isinstance(values, (list, tuple, set)) else [])
        cleaned: list[str] = []
        seen = set()
        for value in items:
            if isinstance(value, str):
                text = value.strip()
                if text and text not in seen:
                    seen.add(text)
                    cleaned.append(text)
        if cleaned:
            result[k] = cleaned
    return result


def load_sales_aliases(session, config_aliases=None) -> dict[str, list[str]]:
    merged = normalize_sales_aliases(config_aliases)
    row = session.get(Setting, SALES_ALIASES_SETTING_KEY)
    if row and isinstance(row.value, dict):
        for key, values in normalize_sales_aliases(row.value).items():
            merged[key] = values
    return merged


def actor_erp_names(actor, aliases=None) -> set[str]:
    names: set[str] = set()
    display = (getattr(actor, 'display_name', None) or '').strip()
    if display:
        names.add(display)
    if aliases:
        for key in (getattr(actor, 'id', None), getattr(actor, 'username', None), display):
            if key and key in aliases:
                for alias in aliases[key]:
                    if isinstance(alias, str) and alias.strip():
                        names.add(alias.strip())
    return names


def display_text(value):
    return value if isinstance(value, str) and value.strip() else None


def record_display_time(item, evidence):
    # 已绑定本次执行的成功调价日志 completeTime 是北京时间任务完成时间，不能使用核验时间或提交意图时间代替。
    log = (evidence.get('price_record') or {}).get('operation_log') or {}
    value = display_text(log.get('completeTime')) if log.get('status') == 2 else None
    if value:
        try:
            parsed = datetime.fromisoformat(value)
            return (parsed if parsed.tzinfo else parsed.replace(tzinfo=ZoneInfo('Asia/Shanghai'))).isoformat()
        except ValueError:
            pass
    # 无可靠上传完成时间时取相同完整商品键的在线部门来源采集时间；冲突或缺失不猜测。
    rows = ((item.decision or {}).get('trace') or {}).get('online_rows') or []
    times = {display_text(row.get('observed_at')) for row in rows
             if all((row.get('key') or {}).get(k) == item.key.get(k) for k in KEY_FIELDS)}
    return next(iter(times)) if len(times) == 1 and None not in times else None


def roster_record_source(batch):
    """仅已绑定业务日及销售员的真实名单批次使用其留存归属。"""
    source = (batch.snapshot or {}).get('source_versions') or {}
    seller = display_text(source.get('erp_roster_salesperson'))
    if (batch.mode == 'live' and seller and batch.run_key.startswith('erp-roster:')
            and batch.run_key.endswith(f':{seller}:{batch.business_date}')):
        return source
    return {}


def record_department(item, batch):
    """名单使用已校验批次部门；其他记录按完整在线商品键关联销售来源部门。

    online_rows 是领域引擎为所有判定保留的规范快照，部门源于销售父商品 department。
    普通记录同商品多行有空值或矛盾时保留未知，不借主管/操作人推断归属。
    """
    # 名单及库存补算的部门来自本批经校验的 ERP 范围；部分成功回读重建了在线快照，
    # 未携带费用部门，不应因此把已有明确批次归属的成功记录隐藏到未知部门。
    department = ((item.decision or {}).get('trace', {}).get('erp_department') or {}).get('department')
    if department and batch.mode == 'live' and batch.run_key.startswith('erp-department:'):
        return department
    roster_department = display_text(roster_record_source(batch).get('erp_roster_department'))
    if roster_department:
        return ('Tiktok' + roster_department[6:] if roster_department[:6].lower() == 'tiktok'
                else roster_department)
    identity = tuple(item.key.get(k) for k in KEY_FIELDS)
    trace = (item.decision or {}).get('trace') or {}
    departments = [display_text((row.get('profit_check') or {}).get('department'))
        for row in trace.get('online_rows', [])
        if tuple((row.get('key') or {}).get(k) for k in KEY_FIELDS) == identity]
    unique = set(departments)
    name = departments[0] if departments and len(unique) == 1 and None not in unique else None
    # 销售来源部门前缀实际为 TIKTOK；界面统一显示 Tiktok，不改变归属。
    return 'Tiktok' + name[6:] if name and name[:6].lower() == 'tiktok' else name


def record_erp_owner(item, batch):
    department = (item.decision or {}).get('trace', {}).get('erp_department') or {}
    if batch.mode == 'live' and batch.run_key.startswith('erp-department:') and department:
        seller = display_text(department.get('salesperson'))
        return {'id': f'erp:{seller}', 'name': seller} if seller else {'id': None, 'name': '待分配'}
    # 名单批次保存了本次经校验的 ERP 销售员。普通提价和库存补算按同一个名字归档。
    roster_seller = display_text(roster_record_source(batch).get('erp_roster_salesperson'))
    if roster_seller:
        return {'id': f'erp:{roster_seller}', 'name': roster_seller}
    return None


def record_seller(item, batch, ownerships, names):
    erp_owner = record_erp_owner(item, batch)
    if erp_owner is not None:
        return erp_owner
    # 与现有权限规则共用 scope 顺序：目标级优先，其次店铺/站点；这里只展示，不改变授权。
    owner = next((ownerships[s] for s in ownership_scopes(item.key) if s in ownerships), None)
    if owner is None:
        return {'id': None, 'name': '待分配'}
    name = '管理员' if owner.owner_id == 'admin' else names.get(owner.owner_id)
    return {'id': owner.owner_id, 'name': name} if name else {'id': None, 'name': '待分配'}


def visible_record_owner(actor, item, batch, ownerships, names, active_ids, sales_user_ids, *, allowed_erp_names=None):
    erp_owner = record_erp_owner(item, batch)
    erp_seller = erp_owner['name'] if erp_owner and erp_owner['id'] else None
    return visible_saved_record_owner(
        actor, item.key, erp_seller, ownerships, names, active_ids, sales_user_ids,
        allowed_erp_names=allowed_erp_names,
    )


def visible_saved_record_owner(actor, item_key, erp_seller, ownerships, names, active_ids, sales_user_ids,
                               *, allowed_erp_names=None):
    # 已明确分配的商品优先；历史 ERP 记录按显式姓名/别名（及可选 ID 映射）匹配，不截断后缀模糊匹配。
    assignment = next((ownerships[key] for key in ownership_scopes(item_key) if key in ownerships), None)
    if assignment:
        if assignment.owner_id != 'admin' and assignment.owner_id not in active_ids:
            return None
        if assignment.owner_id == actor.id or (actor.role == 'manager' and assignment.supervisor_id == actor.id):
            return {'id': assignment.owner_id, 'name': names.get(assignment.owner_id, '管理员')}
        return None
    if not erp_seller:
        return None
    erp_name = erp_seller.strip()
    allowed = allowed_erp_names if allowed_erp_names is not None else actor_erp_names(actor)
    ids = sales_user_ids or {}
    external_id = ids.get(erp_seller) or ids.get(erp_name)
    # 显式账号映射优先，避免同名 SSO 账号凭显示名读到别人的历史。
    matches = (actor.username == 'sales-sso:' + external_id
               if external_id and actor.username.startswith('sales-sso:') else erp_name in allowed)
    return {'id': f'erp:{erp_seller}', 'name': erp_seller} if matches else None


# 展示名按用户口径：② 补亏损、③ 利润校验。③ 相对②的增加额即在线利润校正额，单列展示。
STAGE_LABELS = (
    ('original', '① 原实际营销价'),
    ('loss', '② 补亏损'),
    ('break_even', '③ 利润校验'),
)


def _decimal(value):
    """读取已保存的十进制文本；空值或非法文本返回 None，不猜默认值。"""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return Decimal(value)
    except InvalidOperation:
        return None


def price_stages(decision, trace, snapshot, item_key):
    """把价格拆成「原实际营销价→只补回订单亏损→利润校验或参考价优先」三环节。

    只使用判定时保存的金额：① 为 decision.current_actual；② 优先取
    trace.online_profit.initial_target，旧判定回退到 current_actual + station_loss；
    ③ 为 decision.target_actual。折合人民币按快照汇率方向换算（cny_per_currency
    直接相乘，旧 currency_per_cny 快照相除）。任一环节缺证据即保留空值，不用
    目标价或当前价顶替，也不在前端重算。增量与涨幅均相对上一个有值的环节；
    「在线利润率导致的变动」取 trace.online_profit.correction_amount（在线利润
    校正额），仅在 ③ 利润校验行输出，缺证据时为 null 不显示。
    """
    current = _decimal(decision.get('current_actual'))
    target = _decimal(decision.get('target_actual'))
    if current is None or target is None:
        return None
    online_profit = trace.get('online_profit') or {}
    initial = _decimal(online_profit.get('initial_target'))
    station_loss = _decimal(decision.get('station_loss'))
    loss_stage = initial if initial is not None else (
        current + station_loss if station_loss is not None else None)

    currency = display_text(trace.get('station_currency'))
    if currency is None:
        # 旧判定没有顶层币种时，仅在同商品在线行币种唯一时采用，不跨商品猜。
        rows = [row for row in trace.get('online_rows') or [] if isinstance(row, dict)]
        currencies = {display_text(row.get('currency')) for row in rows
                      if all((row.get('key') or {}).get(k) == item_key.get(k) for k in KEY_FIELDS)}
        if len(currencies) == 1 and None not in currencies:
            currency = next(iter(currencies))
    snapshot = snapshot or {}
    rate = _decimal((snapshot.get('fx_rates') or {}).get(currency)) if currency else None
    fx_unit = snapshot.get('fx_rate_unit')

    def to_cny(amount):
        if amount is None or rate is None or rate <= 0:
            return None
        # 快照未标注单位的历史数据是「每1CNY可兑换的站点币」，需要相除。
        return amount * rate if fx_unit == 'cny_per_currency' else amount / rate

    values = {'original': current, 'loss': loss_stage, 'break_even': target}
    # 「在线利润率导致的变动」只在 ③ 利润校验行有值：在线利润校验要求目标价高于
    # 初步补亏价时，其差额就是保存的在线利润校正额（correction_amount）；通过校验为 0，
    # 缺证据为 None。与折合人民币列同汇率换算并同精度显示，不在前端重算。
    profit_correction = _decimal((trace.get('online_profit') or {}).get('correction_amount'))
    profit_change_cny = to_cny(profit_correction)
    rows, previous = [], None
    for key, label in STAGE_LABELS:
        if key == 'break_even' and trace.get('price_limit'):
            label = '③ 参考价优先'
        amount = values[key]
        cny = to_cny(amount)
        # 「比上一环节」严格相对表格上一行；上一环节缺失时为 —，不跨行比较制造环比。
        change_cny = to_cny(amount - previous) if amount is not None and previous is not None else None
        change_percent = (None if amount is None or previous is None or previous == 0
                          else (amount - previous) / previous * Decimal(100))
        row = {
            'key': key, 'label': label,
            'price': format_decimal(amount),
            'cny': format_decimal(cny),
            'change_cny': format_decimal(change_cny),
            'change_percent': format_decimal(change_percent),
            # ③ 行展示在线利润校正额折合人民币；缺证据为 null，显示层不推断为 0。
            'profit_change_cny': format_decimal(profit_change_cny) if key == 'break_even' else None,
        }
        if key == 'loss' and initial is not None:
            # ② 的价格是 BD 公式的首次试算输入。只展示该次判定保存的结果。
            initial_profit = _decimal(online_profit.get('initial_profit'))
            initial_margin = _decimal(online_profit.get('initial_margin'))
            if initial_profit is not None and initial_margin is not None:
                row['trial_profit'] = format_decimal(initial_profit)
                row['trial_margin_percent'] = format_decimal(initial_margin * 100)
        rows.append(row)
        previous = amount

    return {
        'currency': currency,
        'fx_rate': format_decimal(rate),
        'fx_date': display_text(snapshot.get('fx_date')),
        'rows': rows,
    }


def selected_order_first_margin(decision):
    """同一选中 ERP 订单可来自多个候选列表；一致证据只展示一次原毛利，不累加。"""
    selected_id = display_text(decision.get('selected_row_id'))
    rows = [row for row in (decision.get('trace') or {}).get('source_rows', [])
            if selected_id and row.get('row_id') == selected_id]
    if not rows:
        return None
    # 多来源重复必须仍是同一明确订单；金额、币种或订单粒度有冲突时不能挑一条显示。
    order_ids = {display_text(row.get('order_id')) for row in rows}
    if len(rows) > 1 and (len(order_ids) != 1 or None in order_ids):
        return None
    values = set()
    for row in rows:
        amount = _decimal(row.get('loss_amount'))
        currency = display_text(row.get('currency'))
        if (row.get('basis') != 'order' or row.get('fee_scope') != 'erp-corrected-first-margin-v1'
                or amount is None or not amount.is_finite() or currency is None):
            return None
        values.add((amount, currency))
    if len(values) != 1:
        return None
    # 保留首条来源的十进制文本和原币，不把订单总毛利替换为单件亏损、换汇值或在线利润。
    return {'amount': rows[0]['loss_amount'], 'currency': rows[0]['currency']}


def upload_outcome(item, execution):
    """记录以本条上传受理为准；价格回读保留为证据，不作为再次上传的依据。"""
    if execution is not None:
        submit = (execution.response or {}).get('status')
        if execution.state == 'failed' or submit == 'rejected' or (execution.evidence or {}).get('row_status') == 'rejected':
            return '待处理', item.reason
        if execution.state in {'submitting', 'unknown'}:
            return '待核验', '上传结果待确认，请勿重复上传'
        if execution.state in {'accepted', 'uploaded', 'verified'} or submit == 'accepted':
            return '已提价', '提价上传完成'
        if execution.state == 'mismatch':
            return '待核验', '上传结果待确认，请勿重复上传'
    elif (item.decision or {}).get('reason_code') == 'pending_submission':
        return '待核验', '已有未完成的提交，请勿重复上传'
    return item.status, item.reason


def saved_vietnam_rounding_gap(decision, trace):
    if decision.get('reason_code') != 'rounding_error':
        return None
    upload = _decimal(decision.get('upload_price'))
    amount = _decimal(trace.get('actual_price_error'))
    limit = _decimal(trace.get('allowed_error'))
    if (all(value is not None and value.is_finite() for value in (upload, amount, limit))
            and upload > 0 and amount > limit >= 0):
        return {'amount': str(amount), 'limit': str(limit)}
    return None


def public_record(item, batch, execution, department, seller):
    # 已执行记录的算价依据属于提交时保存的不可变请求，不属于后来重评的当前候选。
    # 只有完整商品键一致才使用该执行档案；回读金额仍独立取 execution.evidence。
    request = (execution.request or {}) if execution else {}
    bound_request = request.get('key') or {}
    decision = (request if bound_request and all(bound_request.get(k) == item.key.get(k) for k in KEY_FIELDS)
                else item.decision or {})
    trace = decision.get('trace') or {}
    # 人工真实执行把站点币种保存在同商品 online_rows.currency；仅使用完整键匹配且一致的来源。
    currencies = {display_text(row.get('currency')) for row in trace.get('online_rows', [])
                  if all((row.get('key') or {}).get(k) == item.key.get(k) for k in KEY_FIELDS)}
    currency = display_text(trace.get('station_currency'))
    if currency is None and len(currencies) == 1 and None not in currencies:
        currency = next(iter(currencies))
    first_margin = selected_order_first_margin(decision)
    evidence = execution.evidence or {} if execution else {}
    archive = evidence.get('price_record') or {}
    shop_name = display_text(archive.get('shop_name')) or display_text((trace.get('erp_department') or {}).get('shop_name'))
    if not shop_name and decision is request:
        authorization = (trace.get('erp_roster_upload') or {}).get('authorization') or {}
        shop_name = display_text(authorization.get('shop_name'))
    # 用户要求记录页不展示四价存档（税前价、平台回读含税价、营销价观察等）；
    # 这些证据仍完整保存在 Execution.evidence.price_record，只从页面投影移除，不删原始证据。
    # 价格变动 = 目标实际价 - 调整前实际价，与 decision 两价同币种（站点币）；
    # 任一价缺失或无效则不显示，不猜测。用 Decimal 保持与保存金额同精度，正数带 + 号由前端展示。
    price_change = None
    current, target = decision.get('current_actual'), decision.get('target_actual')
    if isinstance(current, str) and current.strip() and isinstance(target, str) and target.strip():
        try:
            price_change = str(Decimal(target) - Decimal(current))
        except InvalidOperation:
            price_change = None
    reconciliation = (batch.snapshot or {}).get('erp_reconciliation') or {}
    status, reason = upload_outcome(item, execution)
    if status == '不调价' and decision.get('reason_code') == 'recent_price_change':
        protection = trace.get('recent_price_protection') or {}
        count = protection.get('count')
        if count and 'operator' not in protection:
            reason = f'近三天存在{count}条调价日志'
    return {
        'id': item.id, 'batch_id': item.batch_id,
        'key': {field: item.key.get(field, '') for field in KEY_FIELDS},
        'seller': seller, 'department': department, 'shop_name': shop_name,
        'first_margin': first_margin,
        # 仅投影本条持久阶段与结果类型；原因仍用本条商品记录，不读取其他尝试或推断查询异常。
        'status': status, 'phase': item.phase, 'reason': reason, 'updated_at': item.updated_at,
        'display_time': record_display_time(item, evidence),
        'decision': {field: display_text(decision.get(field))
                     for field in ('current_actual', 'target_actual', 'upload_price')} | {
            'trace': {'station_currency': currency}, 'price_change': price_change,
            # 三环节价格表由后端用保存金额与当日汇率算出，前端只按行展示。
            'stages': price_stages(decision, trace, batch.snapshot, item.key) if decision else None,
            'sku_price_reference': trace.get('sku_price_reference'),
            'price_limit': trace.get('price_limit'),
            'vietnam_rounding_gap': (saved_vietnam_rounding_gap(decision, trace)
                                      if status == '待处理' and item.key.get('site') == 'VN' else None),
        } if decision else None,
        'corrected_first_margin': first_margin,
        'execution': {
            'state': execution.state, 'task_id': execution.task_id,
            'submit_status': display_text((execution.response or {}).get('status')),
            'row_status': display_text(evidence.get('row_status')),
            'uploaded_price': display_text((execution.request or {}).get('upload_price')),
            'upload_column': display_text((execution.request or {}).get('upload_column')),
            'actual_price': display_text(evidence.get('actual_price')),
            'confirmed_at': display_text(evidence.get('confirmed_at')),
            'effective_at': display_text(evidence.get('effective_at')),
            'effective_time_source': display_text(evidence.get('effective_time_source')),
            'updated_at': execution.updated_at,
        } if execution else None,
        'business_date': batch.business_date, 'mode': batch.mode,
        'synthetic': batch.mode == 'demo' or bool(reconciliation.get('synthetic')),
    }


def combine_pricing_process(items):
    """同日同完整目标、同方案的准备/失败尝试归入唯一成功结果，不合并多次成功调价。"""
    groups = {}
    for item in items:
        decision = item.get('decision') or {}
        identity = (item['business_date'], item['mode'],
                    *(item['key'].get(k) for k in KEY_FIELDS),
                    *(decision.get(k) for k in ('current_actual', 'target_actual', 'upload_price')))
        groups.setdefault(identity, []).append(item)
    hidden = set()
    for group in groups.values():
        successes = [i for i in group if i.get('execution') and (
            i['execution']['state'] not in {'failed', 'unknown', 'submitting'}
            and i['execution'].get('row_status') != 'rejected'
            and i['execution'].get('submit_status') != 'rejected'
            and (i.get('status') == '已提价' or i['execution']['state'] in {'accepted', 'uploaded', 'verified'}
                 or i['execution'].get('submit_status') == 'accepted'))]
        if len(successes) != 1:
            continue
        final = successes[0]
        attempts = [i for i in group if i is final or (
            i['updated_at'] <= final['updated_at'] and
            (i.get('execution') is None or i['execution']['state'] == 'failed'))]
        if len(attempts) < 2:
            continue
        final['process'] = [{'id': i['id'], 'updated_at': i['updated_at'],
                             'stage': '提价成功' if i is final else '提交失败' if i.get('execution') else '准备提价',
                             'reason': i['reason']} for i in reversed(attempts)]
        hidden.update(i['id'] for i in attempts if i is not final)
    return [i for i in items if i['id'] not in hidden]


def record_status_for_display(status, state=None, submit_status=None, row_status=None):
    if state in {'failed', 'unknown', 'submitting'} or row_status == 'rejected' or submit_status == 'rejected':
        return '待处理'
    if status == '已提价' or state in {'accepted', 'uploaded', 'verified'} or submit_status == 'accepted':
        return '已提价'
    return '不调价' if status == '不调价' else '待处理'


def display_status(record):
    return record_status_for_display(record['status'], **(record.get('execution') or {}))


def history_item_identity(key):
    # 与执行保护使用的稳定目标身份一致；不把缺少身份字段的记录归到同一组。
    identity = tuple(key.get(field) for field in HISTORY_KEY_FIELDS)
    return identity if all(display_text(value) is not None for value in identity) else None


def _saved_repricing_counts(session, page, batch_scope, is_visible):
    """仅查当前页目标的历史状态和授权字段，不回读完整历史日志。"""
    targets = sorted({identity for record in page if (identity := history_item_identity(record['key']))})
    counts = Counter()
    if not targets:
        return counts
    submit_status = Execution.response['status'].as_string()
    row_status = Execution.evidence['row_status'].as_string()
    identity = tuple_(*(Item.key[field].as_string() for field in HISTORY_KEY_FIELDS))
    query = (select(Item.key, Item.status, Execution.state,
                    submit_status.label('submit_status'), row_status.label('row_status'))
             .join(Batch, Item.batch_id == Batch.id)
             .outerjoin(Execution, Execution.item_id == Item.id)
             .where(*batch_scope, or_(Item.status == '已提价',
                 Execution.state.in_(('accepted', 'uploaded', 'verified')), submit_status == 'accepted')))
    if is_visible is not None:
        query = query.add_columns(Batch.mode, Batch.run_key,
            Batch.snapshot['source_versions'].label('history_source_versions'),
            Item.decision['trace']['erp_department'].label('history_erp_department'))
    for i in range(0, len(targets), HISTORY_TARGET_CHUNK):
        chunk = targets[i:i + HISTORY_TARGET_CHUNK]
        for row in session.execute(query.where(identity.in_(chunk))).yield_per(500):
            if record_status_for_display(row.status, row.state, row.submit_status, row.row_status) != '已提价':
                continue
            target = history_item_identity(row.key)
            if target is not None and (is_visible is None or is_visible(row)):
                counts[target] += 1
    return counts


def department_records(session, department=None, *, mode=None, runtime_dir=None,
                       view='detail', seller=None, start=None, end=None, bindings=(),
                       limit=None, offset=0, keyword='', status=None, actor=None,
                       sales_user_ids=None, aliases=None, display_after=None):
    """保存记录先按过程合并；详情可分页，完整导出不传 limit。"""
    if not bindings:
        from app.services.records_index import query_indexed_records
        indexed = query_indexed_records(
            session, department, mode=mode, runtime_dir=runtime_dir,
            view=view, seller=seller, start=start, end=end,
            limit=limit, offset=offset, keyword=keyword, status=status,
            actor=actor, sales_user_ids=sales_user_ids, aliases=aliases,
            display_after=display_after,
        )
        if indexed is not None:
            return indexed
    # A batch snapshot can contain thousands of products. Read its display fields
    # once per batch instead of decoding the whole snapshot once per item.
    fields = ('source_versions', 'erp_roster_filter_log', 'erp_reconciliation',
              'fx_rates', 'fx_date', 'fx_rate_unit')
    query = select(Batch.id, Batch.run_key, Batch.business_date, Batch.mode,
                   *(Batch.snapshot[key].label(key) for key in fields))
    batch_scope = [Batch.mode == mode] if mode is not None else []
    if display_after:
        batch_scope.append(Batch.created_at >= display_after)
    dates = []
    if start is not None:
        dates.append(Batch.business_date >= start)
    if end is not None:
        dates.append(Batch.business_date <= end)
    # 弹窗不消费历史部门目录，批次与商品归属只投影所选日期。
    directory_scope = [*batch_scope, *dates] if view == 'seller' else batch_scope
    query = query.where(*directory_scope)
    batches = {
        row.id: SimpleNamespace(id=row.id, run_key=row.run_key, business_date=row.business_date,
                                mode=row.mode, snapshot={key: row._mapping[key] for key in fields})
        for row in session.execute(query)
    }
    ownerships = {row.scope_key: row for row in session.scalars(select(Ownership))}
    users = session.execute(select(UserAccount.id, UserAccount.display_name, UserAccount.active)).all()
    names = {uid: name for uid, name, _ in users}
    active_ids = {uid for uid, _, active in users if active}
    sales_user_ids = sales_user_ids or {}
    visible_owners = {}
    restricted = actor is not None and actor.role != 'admin'
    allowed_erp_names = (
        actor_erp_names(actor, load_sales_aliases(session, aliases)) if restricted else None
    )
    # 历史记录可能依赖商品在线快照来判断部门。
    item_query = (select(Item.id, Batch.id.label('batch_id'), Item.key,
                        Item.decision['trace']['erp_department'].label('erp_department'),
                        Item.decision['trace']['online_rows'].label('online_rows'))
                  .join(Batch, Item.batch_id == Batch.id)
                  .order_by(Item.updated_at.desc(), Batch.business_date.desc(), Item.id.desc()))
    item_query = item_query.where(*directory_scope)
    rows = []
    for row in session.execute(item_query):
        batch = batches.get(row.batch_id)
        if batch is None:
            continue
        scope = SimpleNamespace(key=row.key, decision={'trace': {
            'erp_department': row.erp_department, 'online_rows': row.online_rows or []}})
        if restricted:
            owner = visible_record_owner(
                actor, scope, batch, ownerships, names, active_ids, sales_user_ids,
                allowed_erp_names=allowed_erp_names,
            )
            if owner is None:
                continue
            visible_owners[row.id] = owner
        rows.append((row.id, batch, record_department(scope, batch)))
    departments = []
    selected = department
    if view != 'seller':
        counts = Counter(row[2] for row in rows)
        fixed_names = ['Tiktok一部', 'Tiktok五部', 'Tiktok十二部', 'Tiktok二十二部']
        names_in_records = sorted(name for name in counts if name is not None and name not in fixed_names)
        departments = [{'id': 'department:' + name, 'name': name, 'total': counts[name]}
                       for name in fixed_names + names_in_records]
        if None in counts:
            departments.append({'id': 'unassigned', 'name': '待确认部门', 'total': counts[None]})
        if department is not None and department not in {d['id'] for d in departments}:
            raise ValueError('所选部门不存在或已没有记录，请重新打开页面选择部门')
        if department is not None:
            selected = department
        elif restricted:
            selected = next((d['id'] for d in departments if d['total'] > 0), departments[0]['id'])
        else:
            selected = departments[0]['id']
    selected_rows = [row for row in rows if ('department:' + row[2] if row[2] is not None else 'unassigned') == selected]
    # 统计和过程合并只读取归属、状态及方案键；完整金额证据只为首页最新成功行或所选详情读取。
    light_query = (select(Item.id, Item.batch_id, Item.key, Item.status, Item.reason,
        Item.updated_at, Item.decision['trace']['erp_department'].label('erp_department'),
        *(Item.decision[k].label(k) for k in ('current_actual', 'target_actual', 'upload_price', 'reason_code')),
        Execution.state, Execution.response['status'].label('submit_status'),
        Execution.evidence['row_status'].label('row_status'),
        Execution.evidence['price_record']['shop_name'].label('archive_shop_name'),
        Execution.request['trace']['erp_department']['shop_name'].label('request_shop_name'),
        Execution.request['trace']['erp_roster_upload']['authorization']['shop_name'].label('authorized_shop_name'),
        Execution.request['key'].label('request_key'),
        *(Execution.request[k].label('request_' + k) for k in ('current_actual', 'target_actual', 'upload_price')))
        .outerjoin(Execution, Execution.item_id == Item.id))
    # 详情按业务日先在 SQL 缩小商品和执行读取；历史归属扫描仅用于保留部门目录。
    # 摘要/目录仍读历史状态，保留历史人员、最新成功记录和原有统计口径。
    if view == 'detail':
        light_query = light_query.where(Item.batch_id.in_(select(Batch.id).where(*batch_scope, *dates)))
    elif batch_scope:
        light_query = light_query.where(Item.batch_id.in_(select(Batch.id).where(*batch_scope)))
    lightweight = {}
    selected_ids = {row[0] for row in selected_rows}
    selected_batch_ids = {row[1].id for row in selected_rows}
    if not selected_ids:
        light_rows = ()
    elif view == 'seller' or restricted:
        # 同部门同日的尝试仍需先合并；其他部门不必解码执行证据。
        ids = list(selected_ids)
        light_rows = (row for i in range(0, len(ids), 500)
                      for row in session.execute(light_query.where(Item.id.in_(ids[i:i + 500]))))
    else:
        light_rows = (
            row for row in session.execute(light_query.where(Item.batch_id.in_(selected_batch_ids)))
            if row.id in selected_ids
        )
    for row in light_rows:
        batch = batches[row.batch_id]
        decision = {k: row._mapping[k] for k in ('current_actual', 'target_actual', 'upload_price', 'reason_code')}
        scope = SimpleNamespace(key=row.key, decision=decision | {'trace': {'erp_department': row.erp_department}},
                                status=row.status, reason=row.reason)
        owner = visible_owners.get(row.id) or record_seller(scope, batch, ownerships, names)
        if not restricted and not (owner['id'] or '').startswith('erp:'):
            owner = next((b['seller'] for b in bindings if b['key'] == row.key), owner)
        execution = (SimpleNamespace(state=row.state, response={'status': row.submit_status},
                       evidence={'row_status': row.row_status}) if row.state else None)
        record_status, reason = upload_outcome(scope, execution)
        shop_name = display_text(row.archive_shop_name) or display_text((row.erp_department or {}).get('shop_name'))
        if row.request_key and all(row.request_key.get(k) == row.key.get(k) for k in KEY_FIELDS):
            decision = {k: row._mapping['request_' + k] for k in ('current_actual', 'target_actual', 'upload_price')}
            shop_name = display_text(row.archive_shop_name) or display_text(row.request_shop_name) or display_text(row.authorized_shop_name)
        lightweight[row.id] = {'id': row.id, 'key': row.key, 'shop_name': shop_name, 'seller': owner, 'business_date': batch.business_date,
            'mode': batch.mode, 'status': record_status, 'reason': reason, 'updated_at': row.updated_at,
            'decision': decision, 'execution': {'state': row.state, 'submit_status': row.submit_status,
                'row_status': row.row_status} if execution else None}
    merged = combine_pricing_process([lightweight[ident] for ident, _, _ in selected_rows if ident in lightweight])
    today = datetime.now(ZoneInfo('Asia/Shanghai')).date().isoformat()
    history_counts = Counter()
    if view in {'summary', 'directory'}:
        sellers = {}
        for record in merged:
            owner = record['seller']
            ident = 'seller:' + owner['id'] if owner['id'] is not None else 'unassigned'
            group = sellers.setdefault(ident, {'id': ident, 'name': owner['name'], 'assigned': owner['id'] is not None,
                'total': 0, 'counts': {'已提价': 0, '待处理': 0, '不调价': 0}, 'latestPriced': None})
            group['total'] += 1
            record_status = display_status(record)
            if record['business_date'] == today:
                group['counts'][record_status] += 1
            if record_status == '已提价' and group['latestPriced'] is None:
                group['latestPriced'] = record['id']
        wanted = {g['latestPriced'] for g in sellers.values()} if view == 'summary' else set()
    else:
        scoped = [r for r in merged if
            (seller is None or ('seller:' + r['seller']['id'] if r['seller']['id'] is not None else 'unassigned') == seller)
            and (start is None or r['business_date'] >= start) and (end is None or r['business_date'] <= end)]
        scope_counts = dict.fromkeys(('已提价', '待处理', '不调价'), 0) | dict(Counter(display_status(r) for r in scoped))
        scope_shops = len({(r['key'].get('platform'), r['key'].get('shop_id')) for r in scoped})
        query_text = keyword.strip().lower()
        matched = [r for r in scoped if (status is None or status == '全部' or display_status(r) == status)
                   and (not query_text or query_text in '\n'.join(str(v) for v in (
                       r['key'].get('sku'), r['key'].get('product_id'), r['key'].get('item_id'),
                       r.get('shop_name'), r['key'].get('shop_id')) if v).lower())]
        matched_total = len(matched)
        page = matched[offset:offset + limit] if limit is not None else matched
        wanted = {r['id'] for r in page}
        if view == 'seller':
            def history_visible(row):
                batch = SimpleNamespace(mode=row.mode, run_key=row.run_key,
                    snapshot={'source_versions': row.history_source_versions})
                item = SimpleNamespace(key=row.key, decision={'trace': {'erp_department': row.history_erp_department}})
                return visible_record_owner(actor, item, batch, ownerships, names, active_ids, sales_user_ids,
                                            allowed_erp_names=allowed_erp_names) is not None

            history_counts = _saved_repricing_counts(session, page, batch_scope, history_visible if restricted else None)
    selected_rows = [row for row in selected_rows if row[0] in wanted]
    details = {}
    for chunk_start in range(0, len(selected_rows), 500):
        ids = [row[0] for row in selected_rows[chunk_start:chunk_start + 500]]
        details.update((item.id, item) for item in session.scalars(select(Item).where(Item.id.in_(ids))))
    chosen = [(details[ident], batch, dept) for ident, batch, dept in selected_rows if ident in details]
    @lru_cache(maxsize=None)
    def capture_time(batch_id):
        batch = batches[batch_id]
        source = (batch.snapshot or {}).get('erp_roster_filter_log') or {}
        versions = roster_record_source(batch)
        capture_id = source.get('capture_id')
        if not capture_id or capture_id != versions.get('erp_capture_id'):
            return None
        try:
            # 清洗索引已按 capture_id 留存原始 queried_at，无需解压整批财务归档。
            root = runtime_dir if runtime_dir is not None else get_settings().runtime_dir
            path = (Path(root) / 'erp-clean.sqlite3').resolve()
            with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
                row = db.execute('SELECT queried_at FROM captures WHERE capture_id = ?',
                                 (capture_id,)).fetchone()
            value = display_text(row[0]) if row else None
            if value and datetime.fromisoformat(value.replace('Z', '+00:00')).tzinfo:
                return value
        except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
            logger.warning('采集时间读取失败，时间显示为空：%s', type(exc).__name__)
        return None

    projected = []
    executions = {}
    for chunk_start in range(0, len(chosen), 500):
        ids = [row[0].id for row in chosen[chunk_start:chunk_start + 500]]
        executions.update((e.item_id, e) for e in session.scalars(
            select(Execution).where(Execution.item_id.in_(ids))))
    for item, batch, dept in chosen:
        execution = executions.get(item.id)
        record = public_record(item, batch, execution, dept, lightweight[item.id]['seller'])
        if view == 'seller':
            target = history_item_identity(record['key'])
            record['historical_success_count'] = history_counts[target] if target is not None else None
        if lightweight[item.id].get('process'):
            record['process'] = lightweight[item.id]['process']
        # 名单保护记录仅关联其本人同部门采集归档的 queried_at；不使用入库时间冒充采集时间。
        if record['display_time'] is None and item.status == '不调价':
            record['display_time'] = capture_time(batch.id)
        projected.append(record)
    items = projected
    if view in {'summary', 'directory'}:
        full = {item['id']: item for item in items}
        for group in sellers.values():
            group['latestPriced'] = full.get(group['latestPriced'])
        today_records = [r for r in merged if r['business_date'] == today]
        return {'department': selected, 'departments': departments, 'sellers': list(sellers.values()),
            'total': len(merged), 'today_total': len(today_records),
            'today_sellers': len({r['seller']['id'] for r in today_records if r['seller']['id'] is not None}),
            'counts': dict.fromkeys(('已提价', '待处理', '不调价'), 0) | dict(Counter(display_status(r) for r in today_records)),
            'unassigned_today': any(r['seller']['id'] is None for r in today_records),
            'business_date': today, 'updated_at': max((r['updated_at'] for r in merged), default=None)}
    result = {
        'department': selected, 'total': len(scoped),
        'counts': dict(Counter(r['status'] for r in scoped)), 'display_counts': scope_counts, 'shops': scope_shops,
        'matched_total': matched_total,
        'next_offset': offset + len(items) if limit is not None and offset + len(items) < matched_total else None,
        'items': items,
    }
    if view == 'seller':
        return result
    for entry in departments:
        if entry['id'] == selected:
            entry['total'] = len(scoped)
    # 无法完成采集的人员没有可信商品键，单独显示范围异常，不伪造商品或零保护数量。
    scope_issues = []
    for saved in batches.values():
        if not saved.run_key.startswith('erp-roster:') or ':history:' not in saved.run_key:
            continue
        source = (saved.snapshot or {}).get('erp_roster_filter_log') or {}
        if (source and source.get('capture_complete') is False
                and 'department:' + source['department'] == selected):
            if restricted:
                sp = (source.get('salesperson') or '').strip()
                external_id = sales_user_ids.get(sp)
                if sp not in (allowed_erp_names or set()) and (not external_id or actor.username != 'sales-sso:' + external_id):
                    continue
            scope_issues.append({'salesperson': source['salesperson'], 'department': source['department'],
                'business_date': saved.business_date, 'capture_id': source['capture_id'],
                'reason': '采集未完成，三天调价保护数量无法确认'})
    return result | {'scope_issues': scope_issues, 'departments': departments}
