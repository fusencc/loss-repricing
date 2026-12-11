"""轻量级提价日志只读投影索引：将 1.4GB JSON 大表的摘要与销售员分页查询降至毫秒级。

设计原则：
1. 独立 SQLite 文件（runtime/records-index.sqlite3），绝不修改主库 schema，不阻塞 worker 写入。
2. 只存展示/筛选/过程合并所需的扁平字段并建立复合 B-Tree 索引；完整详情仍按主键从主库回读 10~30 行。
3. 每次查询先做毫秒级水位校验并增量同步新增/更新行；主库若为内存库或索引不可用则自动透明回退。
"""
from collections import Counter
from contextlib import closing
from datetime import datetime
from itertools import groupby
import json
import logging
from pathlib import Path
import sqlite3
from threading import Lock
from time import monotonic
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from sqlalchemy import func, select, text
from app.models import Batch, Execution, Item, Ownership, UserAccount

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 2
SYNC_COOLDOWN_SECONDS = 5.0
_SYNC_LOCKS: dict[str, Lock] = {}
_SYNC_LOCKS_GUARD = Lock()
_LAST_SYNC_AT: dict[str, float] = {}


def _lock_for(path: Path) -> Lock:
    key = str(path)
    with _SYNC_LOCKS_GUARD:
        lock = _SYNC_LOCKS.get(key)
        if lock is None:
            lock = Lock()
            _SYNC_LOCKS[key] = lock
        return lock


def _source_db_path(session) -> Path | None:
    bind = session.get_bind()
    if bind is None or bind.dialect.name != 'sqlite':
        return None
    db = getattr(bind.url, 'database', None)
    if not db or db == ':memory:' or db.startswith('file:'):
        return None
    path = Path(db)
    return path if path.exists() else None


def _index_path(source_path: Path) -> Path:
    return source_path.with_name(source_path.stem + '.records-index.sqlite3')


def _open_index(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), timeout=30)
    conn.execute('PRAGMA journal_mode=WAL')
    conn.execute('PRAGMA synchronous=NORMAL')
    conn.execute('PRAGMA temp_store=MEMORY')
    conn.execute('PRAGMA cache_size=-16000')
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS record_rows (
            item_id TEXT PRIMARY KEY,
            batch_id TEXT NOT NULL,
            batch_created_at TEXT NOT NULL,
            business_date TEXT NOT NULL,
            mode TEXT NOT NULL,
            department TEXT,
            erp_seller TEXT,
            status TEXT NOT NULL,
            reason TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            shop_name TEXT,
            platform TEXT NOT NULL,
            shop_id TEXT NOT NULL,
            site TEXT NOT NULL,
            product_id TEXT NOT NULL,
            item_key_id TEXT NOT NULL,
            sku TEXT NOT NULL,
            warehouse TEXT NOT NULL,
            current_actual TEXT,
            target_actual TEXT,
            upload_price TEXT,
            exec_state TEXT,
            submit_status TEXT,
            row_status TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_rr_dept_seller_date
            ON record_rows (department, erp_seller, business_date, updated_at DESC, item_id DESC);
        CREATE INDEX IF NOT EXISTS idx_rr_dept_date_upd
            ON record_rows (department, business_date, updated_at DESC, item_id DESC);
        CREATE INDEX IF NOT EXISTS idx_rr_mode_created
            ON record_rows (mode, batch_created_at);
        CREATE INDEX IF NOT EXISTS idx_rr_history_target
            ON record_rows (platform, shop_id, site, product_id, item_key_id);
    """)
    return conn


def _get_meta(conn: sqlite3.Connection) -> dict[str, str]:
    return dict(conn.execute('SELECT key, value FROM meta').fetchall())


def _set_meta(conn: sqlite3.Connection, values: dict[str, str]):
    conn.executemany(
        'INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)',
        list(values.items()),
    )


def _display_text(value):
    return value if isinstance(value, str) and value.strip() else None


def _extract_row_tuple(row, batch, record_department, upload_outcome, KEY_FIELDS):
    decision = {k: row._mapping[k] for k in ('current_actual', 'target_actual', 'upload_price', 'reason_code')}
    scope = SimpleNamespace(
        key=row.key,
        decision=decision | {'trace': {'erp_department': row.erp_department, 'online_rows': row.online_rows or []}},
        status=row.status,
        reason=row.reason,
    )
    dept = record_department(scope, batch)
    # ERP 归属直接固化，Ownership 归属保留 NULL 以便查询时实时读取最新 Ownership/UserAccount。
    erp_dept = row.erp_department or {}
    erp_seller = None
    if batch.mode == 'live' and batch.run_key.startswith('erp-department:') and erp_dept:
        erp_seller = _display_text(erp_dept.get('salesperson'))
    else:
        src = (batch.snapshot or {}).get('source_versions') or {}
        roster_seller = _display_text(src.get('erp_roster_salesperson'))
        if (batch.mode == 'live' and roster_seller and batch.run_key.startswith('erp-roster:')
                and batch.run_key.endswith(f':{roster_seller}:{batch.business_date}')):
            erp_seller = roster_seller

    execution = (
        SimpleNamespace(state=row.state, response={'status': row.submit_status}, evidence={'row_status': row.row_status})
        if row.state else None
    )
    record_status, reason = upload_outcome(scope, execution)
    shop_name = _display_text(row.archive_shop_name) or _display_text(erp_dept.get('shop_name'))
    if row.request_key and all(row.request_key.get(k) == row.key.get(k) for k in KEY_FIELDS):
        decision = {k: row._mapping['request_' + k] for k in ('current_actual', 'target_actual', 'upload_price')}
        shop_name = (
            _display_text(row.archive_shop_name)
            or _display_text(row.request_shop_name)
            or _display_text(row.authorized_shop_name)
        )
    key = row.key or {}
    return (
        row.id,
        row.batch_id,
        batch.created_at,
        batch.business_date,
        batch.mode,
        dept,
        erp_seller,
        record_status,
        reason or '',
        row.updated_at,
        shop_name,
        str(key.get('platform') or ''),
        str(key.get('shop_id') or ''),
        str(key.get('site') or ''),
        str(key.get('product_id') or ''),
        str(key.get('item_id') or ''),
        str(key.get('sku') or ''),
        str(key.get('warehouse') or ''),
        _display_text(decision.get('current_actual')),
        _display_text(decision.get('target_actual')),
        _display_text(decision.get('upload_price')),
        row.state,
        row.submit_status,
        row.row_status,
    )


def _sync_index(session, index_path: Path, record_department, upload_outcome, KEY_FIELDS, *, force_check=False):
    """按水位毫秒级校验并增量同步主库变更到轻量级只读索引。"""
    key = str(index_path)
    if not force_check and index_path.exists():
        last = _LAST_SYNC_AT.get(key)
        if last is not None and monotonic() - last < SYNC_COOLDOWN_SECONDS:
            return
    with _lock_for(index_path):
        if not force_check and index_path.exists():
            last = _LAST_SYNC_AT.get(key)
            if last is not None and monotonic() - last < SYNC_COOLDOWN_SECONDS:
                return
        item_count, max_item_upd = session.execute(
            select(func.count(Item.id), func.max(Item.updated_at))
        ).one()
        exec_count, max_exec_upd = session.execute(
            select(func.count(Execution.id), func.max(Execution.updated_at))
        ).one()
        batch_count = session.scalar(select(func.count(Batch.id))) or 0

        cur_meta = {
            'schema_version': str(SCHEMA_VERSION),
            'item_count': str(item_count or 0),
            'max_item_upd': str(max_item_upd or ''),
            'exec_count': str(exec_count or 0),
            'max_exec_upd': str(max_exec_upd or ''),
            'batch_count': str(batch_count),
        }
        with closing(_open_index(index_path)) as conn:
            saved = _get_meta(conn)
            if all(saved.get(k) == v for k, v in cur_meta.items()):
                _LAST_SYNC_AT[key] = monotonic()
                return

            full_rebuild = (
                saved.get('schema_version') != str(SCHEMA_VERSION)
                or int(saved.get('item_count') or 0) > (item_count or 0)
                or int(saved.get('exec_count') or 0) > (exec_count or 0)
                or int(saved.get('batch_count') or 0) > batch_count
                or not saved.get('max_item_upd')
            )

            fields = ('source_versions', 'erp_roster_filter_log', 'erp_reconciliation')
            b_rows = session.execute(
                select(Batch.id, Batch.run_key, Batch.business_date, Batch.mode, Batch.created_at,
                       *(Batch.snapshot[k].label(k) for k in fields))
            ).all()
            batches = {
                r.id: SimpleNamespace(
                    id=r.id, run_key=r.run_key, business_date=r.business_date,
                    mode=r.mode, created_at=r.created_at,
                    snapshot={k: r._mapping[k] for k in fields},
                )
                for r in b_rows
            }

            q = (
                select(
                    Item.id, Item.batch_id, Item.key, Item.status, Item.reason, Item.updated_at,
                    Item.decision['trace']['erp_department'].label('erp_department'),
                    Item.decision['trace']['online_rows'].label('online_rows'),
                    *(Item.decision[k].label(k) for k in ('current_actual', 'target_actual', 'upload_price', 'reason_code')),
                    Execution.state,
                    Execution.response['status'].label('submit_status'),
                    Execution.evidence['row_status'].label('row_status'),
                    Execution.evidence['price_record']['shop_name'].label('archive_shop_name'),
                    Execution.request['trace']['erp_department']['shop_name'].label('request_shop_name'),
                    Execution.request['trace']['erp_roster_upload']['authorization']['shop_name'].label('authorized_shop_name'),
                    Execution.request['key'].label('request_key'),
                    *(Execution.request[k].label('request_' + k) for k in ('current_actual', 'target_actual', 'upload_price')),
                )
                .join(Batch, Item.batch_id == Batch.id)
                .outerjoin(Execution, Execution.item_id == Item.id)
            )
            if full_rebuild:
                conn.execute('DELETE FROM record_rows')
            else:
                prev_item_upd = saved.get('max_item_upd', '')
                prev_exec_upd = saved.get('max_exec_upd', '')
                conds = []
                if prev_item_upd:
                    conds.append(Item.updated_at >= prev_item_upd)
                if prev_exec_upd:
                    conds.append(Execution.updated_at >= prev_exec_upd)
                if conds:
                    from sqlalchemy import or_
                    q = q.where(or_(*conds))

            insert_sql = """
                INSERT OR REPLACE INTO record_rows (
                    item_id, batch_id, batch_created_at, business_date, mode, department,
                    erp_seller, status, reason, updated_at, shop_name,
                    platform, shop_id, site, product_id, item_key_id, sku, warehouse,
                    current_actual, target_actual, upload_price,
                    exec_state, submit_status, row_status
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """
            # 分批流式写入，避免全表常驻 Python 内存。
            chunk = []
            for row in session.execute(q).yield_per(1000):
                batch = batches.get(row.batch_id)
                if batch is None:
                    continue
                chunk.append(_extract_row_tuple(row, batch, record_department, upload_outcome, KEY_FIELDS))
                if len(chunk) >= 1000:
                    conn.executemany(insert_sql, chunk)
                    chunk.clear()
            if chunk:
                conn.executemany(insert_sql, chunk)
            _set_meta(conn, cur_meta)
            conn.commit()
            _LAST_SYNC_AT[key] = monotonic()


def _indexed_repricing_counts(conn, page, scope, params, is_visible):
    from app.services.records import HISTORY_TARGET_CHUNK, history_item_identity, record_status_for_display

    targets = sorted({identity for record in page if (identity := history_item_identity(record['key']))})
    counts = Counter()
    scope_sql = ''.join(f' AND {condition}' for condition in scope)
    for i in range(0, len(targets), HISTORY_TARGET_CHUNK):
        chunk = targets[i:i + HISTORY_TARGET_CHUNK]
        placeholders = ','.join('(?,?,?,?,?)' for _ in chunk)
        # 先遍历本页目标，通过复合索引查找其历史，不扫描全部历史记录。
        rows = conn.execute(f"""
            WITH page_targets(p, sh, s, pr, it) AS (VALUES {placeholders})
            SELECT platform, shop_id, site, product_id, item_key_id, sku, warehouse, erp_seller,
                   status, exec_state, submit_status, row_status
            FROM page_targets CROSS JOIN record_rows INDEXED BY idx_rr_history_target
            WHERE platform = p AND shop_id = sh AND site = s AND product_id = pr AND item_key_id = it
              AND (status = '已提价' OR exec_state IN ('accepted', 'uploaded', 'verified') OR submit_status = 'accepted')
              {scope_sql}
        """, [value for target in chunk for value in target] + params)
        for row in rows:
            if record_status_for_display(*row[8:]) == '已提价' and (is_visible is None or is_visible(row)):
                counts[row[:5]] += 1
    return counts


def query_indexed_records(
    session,
    department=None,
    *,
    mode=None,
    runtime_dir=None,
    view='detail',
    seller=None,
    start=None,
    end=None,
    limit=None,
    offset=0,
    keyword='',
    status=None,
    actor=None,
    sales_user_ids=None,
    aliases=None,
    display_after=None,
    force_index=False,
):
    """使用轻量级扁平索引执行部门摘要、销售员分页与详情查询；不可用时返回 None 走原路径。"""
    source_path = _source_db_path(session)
    if source_path is None:
        return None
    if not force_index:
        try:
            if source_path.stat().st_size < 2 * 1024 * 1024:
                return None
        except OSError:
            return None

    from app.services.records import (
        KEY_FIELDS,
        actor_erp_names,
        combine_pricing_process,
        display_status,
        display_text,
        history_item_identity,
        load_sales_aliases,
        public_record,
        record_department,
        roster_record_source,
        upload_outcome,
        visible_saved_record_owner,
    )
    from app.services.coordination import ownership_scopes

    index_path = _index_path(source_path)
    try:
        _sync_index(session, index_path, record_department, upload_outcome, KEY_FIELDS, force_check=force_index)
    except Exception as exc:
        logger.warning('只读索引同步失败，回退常规查询：%s', type(exc).__name__)
        return None

    ownerships = {row.scope_key: row for row in session.scalars(select(Ownership))}
    users = session.execute(select(UserAccount.id, UserAccount.display_name, UserAccount.active)).all()
    names = {uid: name for uid, name, _ in users}
    active_ids = {uid for uid, _, active in users if active}
    sales_user_ids = sales_user_ids or {}
    restricted = actor is not None and actor.role != 'admin'
    allowed_erp_names = (
        actor_erp_names(actor, load_sales_aliases(session, aliases)) if restricted else None
    )
    def resolve_owner(erp_seller, key_dict):
        if restricted:
            return visible_saved_record_owner(actor, key_dict, erp_seller, ownerships, names, active_ids,
                                             sales_user_ids, allowed_erp_names=allowed_erp_names)
        if erp_seller:
            return {'id': f'erp:{erp_seller}', 'name': erp_seller}
        own = next((ownerships[s] for s in ownership_scopes(key_dict) if s in ownerships), None)
        if own is None:
            return {'id': None, 'name': '待分配'}
        name = '管理员' if own.owner_id == 'admin' else names.get(own.owner_id)
        return {'id': own.owner_id, 'name': name} if name else {'id': None, 'name': '待分配'}

    base_where = []
    base_params = []
    if mode is not None:
        base_where.append('mode = ?')
        base_params.append(mode)
    if display_after:
        base_where.append('batch_created_at >= ?')
        base_params.append(display_after)

    # 历史沿用模式和系统展示边界，但不沿用当前部门、销售员或日期筛选。
    history_scope, history_params = list(base_where), list(base_params)
    # 非管理员且无 Ownership 分配时，先按可能匹配的 ERP 销售员缩小 SQL 范围。
    has_own_scope = restricted and any(
        (o.owner_id == actor.id or (actor.role == 'manager' and o.supervisor_id == actor.id))
        for o in ownerships.values()
    )
    if restricted and not has_own_scope:
        sso_names = {name for name, ext_id in sales_user_ids.items()
                     if ext_id and actor.username == 'sales-sso:' + ext_id}
        candidates = allowed_erp_names | sso_names
        if not candidates:
            base_where.append('1 = 0')
        else:
            ph = ','.join('?' for _ in candidates)
            base_where.append(f'erp_seller IN ({ph})')
            base_params.extend(sorted(candidates))

    summary_view = view in {'summary', 'directory'}
    today = datetime.now(ZoneInfo('Asia/Shanghai')).date().isoformat()
    sellers = {}
    newest = {}
    latest_priced = {}

    def order_key(record):
        return record['updated_at'], record['business_date'], record['id']

    def count_summary(record):
        owner = record['seller']
        ident = 'seller:' + owner['id'] if owner['id'] is not None else 'unassigned'
        group = sellers.setdefault(ident, {
            'id': ident, 'name': owner['name'], 'assigned': owner['id'] is not None,
            'total': 0, 'counts': {'已提价': 0, '待处理': 0, '不调价': 0}, 'latestPriced': None,
        })
        group['total'] += 1
        order = order_key(record)
        if ident not in newest or order > newest[ident]:
            newest[ident] = order
        status = display_status(record)
        if record['business_date'] == today:
            group['counts'][status] += 1
        if view == 'summary' and status == '已提价':
            previous = latest_priced.get(ident)
            if previous is None or order > order_key(previous):
                latest_priced[ident] = record
                group['latestPriced'] = record['id']

    history_counts = Counter()
    with closing(_open_index(index_path)) as conn:
        departments = []
        selected = department
        if view != 'seller':
            where_sql = (' WHERE ' + ' AND '.join(base_where)) if base_where else ''
            if restricted and ownerships:
                # Ownership 可能覆盖 ERP 归属，目录计数也要先验证每条记录的权限。
                counts = Counter()
                for r in conn.execute(
                    f'SELECT department, erp_seller, platform, shop_id, site, product_id, item_key_id, sku, warehouse FROM record_rows{where_sql}',
                    base_params,
                ):
                    k = {'platform': r[2], 'shop_id': r[3], 'site': r[4], 'product_id': r[5], 'item_id': r[6], 'sku': r[7], 'warehouse': r[8]}
                    if resolve_owner(r[1], k) is not None:
                        counts[r[0]] += 1
            else:
                counts = Counter(dict(conn.execute(
                    f'SELECT department, COUNT(*) FROM record_rows{where_sql} GROUP BY department',
                    base_params,
                ).fetchall()))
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

        row_where = list(base_where)
        row_params = list(base_params)
        if selected == 'unassigned':
            row_where.append('department IS NULL')
        elif selected is not None and selected.startswith('department:'):
            row_where.append('department = ?')
            row_params.append(selected[len('department:'):])
        if view in {'seller', 'detail'}:
            if start is not None:
                row_where.append('business_date >= ?')
                row_params.append(start)
            if end is not None:
                row_where.append('business_date <= ?')
                row_params.append(end)
        # 销售员弹窗直接把 seller=seller:erp:XXX 下推到 B-Tree 索引！
        if view == 'seller' and seller and seller.startswith('seller:erp:'):
            row_where.append('erp_seller = ?')
            row_params.append(seller[len('seller:erp:'):])

        where_sql = (' WHERE ' + ' AND '.join(row_where)) if row_where else ''
        raw_rows = conn.execute(
            f"""
            SELECT item_id, batch_id, business_date, mode, department, erp_seller,
                   status, reason, updated_at, shop_name,
                   platform, shop_id, site, product_id, item_key_id, sku, warehouse,
                   current_actual, target_actual, upload_price,
                   exec_state, submit_status, row_status
            FROM record_rows{where_sql}
            ORDER BY business_date DESC, updated_at DESC, item_id DESC
            """,
            row_params,
        )

        merged = []
        # 同一调价过程只能跨尝试，不能跨业务日。每次只解码一天的候选。
        for _, day_rows in groupby(raw_rows, key=lambda row: row[2]):
            lightweight_list = []
            for r in day_rows:
                key_dict = {
                    'platform': r[10], 'shop_id': r[11], 'site': r[12],
                    'product_id': r[13], 'item_id': r[14], 'sku': r[15], 'warehouse': r[16],
                }
                owner = resolve_owner(r[5], key_dict)
                if owner is None:
                    continue
                lightweight_list.append({
                    'id': r[0],
                    'batch_id': r[1],
                    'department': r[4],
                    'key': key_dict,
                    'shop_name': r[9],
                    'seller': owner,
                    'business_date': r[2],
                    'mode': r[3],
                    'status': r[6],
                    'reason': r[7],
                    'updated_at': r[8],
                    'decision': {'current_actual': r[17], 'target_actual': r[18], 'upload_price': r[19]},
                    'execution': {'state': r[20], 'submit_status': r[21], 'row_status': r[22]} if r[20] else None,
                })

            for record in combine_pricing_process(lightweight_list):
                if summary_view:
                    count_summary(record)
                else:
                    merged.append(record)
        if not summary_view:
            merged.sort(key=order_key, reverse=True)
            merged_by_id = {record['id']: record for record in merged}
            scoped = [
                r for r in merged
                if (seller is None or ('seller:' + r['seller']['id'] if r['seller']['id'] is not None else 'unassigned') == seller)
                and (start is None or r['business_date'] >= start)
                and (end is None or r['business_date'] <= end)
            ]
            scope_counts = dict.fromkeys(('已提价', '待处理', '不调价'), 0) | dict(Counter(display_status(r) for r in scoped))
            scope_shops = len({(r['key'].get('platform'), r['key'].get('shop_id')) for r in scoped})
            query_text = keyword.strip().lower()
            matched = [
                r for r in scoped
                if (status is None or status == '全部' or display_status(r) == status)
                and (not query_text or query_text in '\n'.join(str(v) for v in (
                    r['key'].get('sku'), r['key'].get('product_id'), r['key'].get('item_id'),
                    r.get('shop_name'), r['key'].get('shop_id')) if v).lower())
            ]
            matched_total = len(matched)
            page = matched[offset:offset + limit] if limit is not None else matched
            wanted_ids = [r['id'] for r in page]
            if view == 'seller':
                def history_visible(row):
                    return resolve_owner(row[7], dict(zip(KEY_FIELDS, row[:7]))) is not None

                history_counts = _indexed_repricing_counts(conn, page, history_scope, history_params,
                                                          history_visible if restricted else None)
    if summary_view:
        sellers = {ident: sellers[ident] for ident in sorted(sellers, key=newest.get, reverse=True)}
        merged_by_id = {record['id']: record for record in latest_priced.values()}
        wanted_ids = list(merged_by_id)

    # 只从主库按主键回读当前页的 10~30 条完整 Item / Batch / Execution！
    items = []
    if wanted_ids:
        details = {}
        executions = {}
        for i in range(0, len(wanted_ids), 500):
            chunk_ids = wanted_ids[i:i + 500]
            details.update((item.id, item) for item in session.scalars(select(Item).where(Item.id.in_(chunk_ids))))
            executions.update((e.item_id, e) for e in session.scalars(select(Execution).where(Execution.item_id.in_(chunk_ids))))
        needed_batch_ids = {details[iid].batch_id for iid in wanted_ids if iid in details}
        b_fields = ('source_versions', 'erp_roster_filter_log', 'erp_reconciliation', 'fx_rates', 'fx_date', 'fx_rate_unit')
        batches_map = {
            r.id: SimpleNamespace(
                id=r.id, run_key=r.run_key, business_date=r.business_date,
                mode=r.mode, snapshot={k: r._mapping[k] for k in b_fields},
            )
            for r in session.execute(
                select(Batch.id, Batch.run_key, Batch.business_date, Batch.mode,
                       *(Batch.snapshot[k].label(k) for k in b_fields))
                .where(Batch.id.in_(needed_batch_ids))
            )
        }
        from functools import lru_cache
        from app.config import get_settings

        @lru_cache(maxsize=None)
        def capture_time(batch_id):
            batch = batches_map[batch_id]
            source = (batch.snapshot or {}).get('erp_roster_filter_log') or {}
            versions = roster_record_source(batch)
            capture_id = source.get('capture_id')
            if not capture_id or capture_id != versions.get('erp_capture_id'):
                return None
            try:
                root = runtime_dir if runtime_dir is not None else get_settings().runtime_dir
                path = (Path(root) / 'erp-clean.sqlite3').resolve()
                with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
                    row = db.execute('SELECT queried_at FROM captures WHERE capture_id = ?', (capture_id,)).fetchone()
                value = display_text(row[0]) if row else None
                if value and datetime.fromisoformat(value.replace('Z', '+00:00')).tzinfo:
                    return value
            except (OSError, sqlite3.Error, ValueError, TypeError):
                pass
            return None

        for iid in wanted_ids:
            item = details.get(iid)
            if item is None:
                continue
            batch = batches_map[item.batch_id]
            source = merged_by_id[iid]
            record = public_record(item, batch, executions.get(iid), source['department'], source['seller'])
            if view == 'seller':
                target = history_item_identity(record['key'])
                record['historical_success_count'] = history_counts[target] if target is not None else None
            if merged_by_id[iid].get('process'):
                record['process'] = merged_by_id[iid]['process']
            if record['display_time'] is None and item.status == '不调价':
                record['display_time'] = capture_time(batch.id)
            items.append(record)

    if view in {'summary', 'directory'}:
        full = {item['id']: item for item in items}
        for group in sellers.values():
            group['latestPriced'] = full.get(group['latestPriced'])
        counts = {status: sum(g['counts'][status] for g in sellers.values())
                  for status in ('已提价', '待处理', '不调价')}
        active = [g for g in sellers.values() if any(g['counts'].values())]
        return {
            'department': selected, 'departments': departments, 'sellers': list(sellers.values()),
            'total': sum(g['total'] for g in sellers.values()), 'today_total': sum(counts.values()),
            'today_sellers': sum(g['assigned'] for g in active), 'counts': counts,
            'unassigned_today': any(not g['assigned'] for g in active),
            'business_date': today, 'updated_at': max((k[0] for k in newest.values()), default=None),
        }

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
    scope_issues = []
    q_issues = select(Batch.business_date, Batch.run_key, Batch.snapshot['erp_roster_filter_log'].label('log')).where(
        Batch.run_key.startswith('erp-roster:')
    )
    if mode is not None:
        q_issues = q_issues.where(Batch.mode == mode)
    if display_after:
        q_issues = q_issues.where(Batch.created_at >= display_after)
    for b_date, run_key, source in session.execute(q_issues):
        if ':history:' not in run_key or not isinstance(source, dict):
            continue
        if source.get('capture_complete') is False and 'department:' + source.get('department', '') == selected:
            if restricted:
                sp = (source.get('salesperson') or '').strip()
                ext_id = sales_user_ids.get(sp)
                if sp not in (allowed_erp_names or set()) and (not ext_id or actor.username != 'sales-sso:' + ext_id):
                    continue
            scope_issues.append({
                'salesperson': source['salesperson'], 'department': source['department'],
                'business_date': b_date, 'capture_id': source['capture_id'],
                'reason': '采集未完成，三天调价保护数量无法确认',
            })
    return result | {'scope_issues': scope_issues, 'departments': departments}
