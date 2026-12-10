"""Persistent notices. Unknown sends never become retryable; only explicit failure can retry."""
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, uuid4, uuid5
import time
from sqlalchemy import and_, or_, select, update
from sqlalchemy.exc import IntegrityError
from app.models import Batch, Item, WorkerLease, Execution
from app.models.notifications import Notice
from app.adapters.dingtalk import DingTalkClient
from app.adapters.dingtalk_directory import resolve_salesperson_userid
from app.services.store import stamp, utcnow, BEIJING
from app.services.operation_alerts import operation_card, watch_operations


NOTICE_ITEM_STATES = ('待处理', '待核验', '已提价', '已核验', '不调价')


def _coord():
    from app.models.coordination import UserAccount
    from app.services.coordination import resolve_ownership
    return UserAccount, resolve_ownership


def _active(session, user_id, *, role=None):
    if user_id == 'admin':
        return role is None
    UserAccount,_ = _coord()
    user=session.get(UserAccount,user_id)
    return bool(user and user.active and (role is None or user.role == role))


def notice_visible(session, actor, notice):
    if actor.role == 'admin':
        return True
    if notice.recipient_id != actor.id or not notice.item_ids:
        return False
    from app.services.coordination import can_access
    keys = session.scalars(select(Item.key).where(Item.id.in_(notice.item_ids))).all()
    return len(keys) == len(notice.item_ids) and all(can_access(session, actor, key) for key in keys)


def _items(session,notice):
    return [session.get(Item,item_id) for item_id in notice.item_ids]


def _warnings(item):
    trace=(item.decision or {}).get('trace', {})
    return trace.get('warnings', []) if trace.get('warning_codes') else []


def _warning_notice(notice):
    return notice.summary.get('kind') == 'warning'


def _operation_notice(notice):
    return notice.batch_id is None and notice.summary.get('kind') == 'operation'


def _admin_alert(notice):
    return _warning_notice(notice) or _operation_notice(notice)


def _recipient_items(session, notice):
    if _warning_notice(notice):
        return [item for item in _items(session,notice) if item and _warnings(item)] if notice.recipient_id == 'admin' else []

    role = 'manager' if notice.parent_id else None
    if not _active(session, notice.recipient_id, role=role):
        return []
    _,resolve=_coord()
    current=[]
    for item in _items(session,notice):
        if item is None:
            continue
        ownership=resolve(session,item.key)
        if notice.parent_id:
            # 主管降权或负责人停用时，网页权限与外部卡片的范围同步收紧。
            if (item.status not in {'待处理','待核验'} or not ownership
                    or not _active(session, ownership.owner_id)):
                continue
            expected=ownership.supervisor_id
        else:
            expected=ownership.owner_id if ownership and _active(session,ownership.owner_id) else 'admin'
        if expected == notice.recipient_id:
            current.append(item)
    return current


def _salesperson_items(session, notice, items, user):
    # 网页归属先授权；ERP 留存销售员与当前负责人不同的单条不向该负责人投递。
    UserAccount, resolve = _coord()
    current = []
    for item in items:
        department = ((item.decision or {}).get('trace') or {}).get('erp_department')
        if department is not None:
            seller = department.get('salesperson')
            if not isinstance(seller, str) or not seller.strip():
                continue
        else:
            batch = session.get(Batch, item.batch_id)
            seller = ((batch.snapshot or {}).get('source_versions') or {}).get('erp_roster_salesperson')
        seller = seller.strip() if isinstance(seller, str) else ''
        owner = user
        if seller and notice.parent_id:
            ownership = resolve(session, item.key)
            owner = session.get(UserAccount, ownership.owner_id) if ownership else None
        if seller and (not owner or not owner.active or owner.display_name.strip() != seller):
            continue
        current.append(item)
    return current


def _summary(items, escalation=False):
    counts=dict(Counter(i.status for i in items))
    exceptions=sum(i.status in {'待处理','待核验'} for i in items)
    return {'total':len(items),'exceptions':exceptions,'statuses':counts,
            'title':('异常超过24小时未确认' if escalation else '亏损提价处理结果'),
            'unassigned':False}


def notice_batch_mode(session, notice):
    return session.scalar(select(Batch.mode).where(Batch.id == notice.batch_id))


def _notice_category(item):
    if item.status in {'已提价', '已核验'}:
        return '已提价'
    if item.status == '不调价':
        return '不调价'
    return '待处理'


def _markdown_text(value):
    # 商品标识和原因属于来源文本，不能让其中的 Markdown 变成链接或格式指令。
    value=' '.join(str(value or '未提供').split())
    return ''.join('\\'+char if char in '\\[]()*_`<>#' else char for char in value)


def _card_text(summary, items, *, fallback_time=None, records_url=''):
    if summary.get('kind') == 'warning':
        details=[]
        for index,item in enumerate(items,1):
            details.append(f"{index}. SKU：{_markdown_text(item.key.get('sku'))} · 站点：{_markdown_text(item.key.get('site'))} · 店铺：{_markdown_text(item.key.get('shop_id'))}\n\n"
                           + '   告警：' + '；'.join(_markdown_text(w) for w in _warnings(item)))
        return '**亏损提价告警**\n\n' + '\n\n'.join(details)
    # 仅渲染发送前按当前收件人权限检查过的 items；明细不暴露其他销售员商品。
    # 时间是这些记录的最近处理时间（北京时间），不以重发时间冒充处理时间。
    processed_at=max((datetime.fromisoformat(item.updated_at) for item in items),
                     default=datetime.fromisoformat(fallback_time) if fallback_time else None)
    if processed_at is None:
        raise ValueError('通知缺少记录处理时间')
    processed_at=processed_at.astimezone(BEIJING)
    counts=Counter(_notice_category(item) for item in items)
    breakdown=' · '.join(f'{label} {counts[label]}' for label in ('待处理','已提价','不调价'))
    manual=[item for item in items if _notice_category(item)=='待处理']
    details=[]
    for index,item in enumerate(manual,1):
        key=item.key
        details.append(f"{index}. SKU：{_markdown_text(key.get('sku'))} · 站点：{_markdown_text(key.get('site'))} · 店铺：{_markdown_text(key.get('shop_id'))}\n\n"
                       f"   原因：{_markdown_text(item.reason)}")
    link = ''
    if records_url:
        try:
            target = urlsplit(records_url)
            if (target.scheme == 'https' and target.hostname and target.username is None
                    and target.password is None and not target.query and not target.fragment):
                link = f'\n\n[查询提价数据下载]({target.geturl()})'
        except ValueError:
            pass
    return (f"**{summary['title']}**\n\n"
            f"**{processed_at:%Y-%m-%d %H:%M:%S}** · 共处理**{len(items)}**条\n\n"
            f"{breakdown}\n\n待处理的明细：\n\n"
            + ('\n\n'.join(details) if details else '无')
            + link)


def enqueue_batch_notices(factory, batch_id, *, existing_only=False):
    with factory.begin() as session:
        return write_batch_notices(session, batch_id, existing_only=existing_only)


def _account_notice_groups(session, batch_id):
    from app.models.coordination import Ownership
    from app.services.coordination import ownership_scopes

    # 通知汇总只用身份与状态，避免每次回查重复载入整批价格计算证据。
    items = session.execute(
        select(Item.id, Item.key, Item.status).where(Item.batch_id == batch_id)
    )
    items_with_scopes = [(item, ownership_scopes(item.key)) for item in items]
    scopes = sorted({scope for _, pair in items_with_scopes for scope in pair})
    owners = {}
    # 按当前批次的目标与店铺范围分段读取，避免每个商品重复查询归属。
    for start in range(0, len(scopes), 500):
        chunk = scopes[start:start + 500]
        owners.update((row.scope_key, row.owner_id) for row in session.scalars(
            select(Ownership).where(Ownership.scope_key.in_(chunk))
        ))
    active = {owner_id for owner_id in set(owners.values()) if _active(session, owner_id)}
    groups = defaultdict(list)
    unassigned = set()
    for item, (target_scope, shop_scope) in items_with_scopes:
        owner_id = owners.get(target_scope, owners.get(shop_scope))
        recipient = owner_id if owner_id in active else "admin"
        groups[recipient].append(item)
        if owner_id is None:
            unassigned.add(recipient)

    for recipient, items in groups.items():
        yield f'batch:{batch_id}:{recipient}', recipient, items, {'unassigned': recipient in unassigned}


_ERP_SELLER = Item.decision['trace']['erp_department']['salesperson'].as_string().label('salesperson')


def _department_notice_groups(session, batch_id):
    from app.models.coordination import UserAccount

    # 网页收件箱仍受商品访问权限控制。钉钉业务收件人只取本批 ERP 姓名。
    accounts = defaultdict(list)
    for ident, name in session.execute(select(UserAccount.id, UserAccount.display_name).where(UserAccount.active)):
        accounts[name.strip()].append(ident)
    groups = defaultdict(list)
    for row in session.execute(select(Item.id, Item.status, _ERP_SELLER).where(Item.batch_id == batch_id)):
        name = row.salesperson.strip() if isinstance(row.salesperson, str) else ''
        groups[name].append(row)
    for name, items in groups.items():
        viewers = accounts.get(name, ())
        inbox = viewers[0] if name and len(viewers) == 1 else 'admin'
        key = f'erp-salesperson:{batch_id}:{uuid5(NAMESPACE_URL, name).hex}'
        yield key, inbox, items, {'erp_salesperson': name, 'unassigned': not name}


def _department_notice_items(session, notice, name):
    from types import SimpleNamespace
    from app.services.records import upload_outcome
    current = []
    query = select(Item.id, Item.key, Item.status, Item.phase, Item.reason, Item.updated_at, _ERP_SELLER,
                   Execution.state, Execution.response, Execution.evidence).outerjoin(
                       Execution, Execution.item_id == Item.id).where(Item.batch_id == notice.batch_id)
    for start in range(0, len(notice.item_ids), 500):
        rows = session.execute(query.where(Item.id.in_(notice.item_ids[start:start + 500])))
        for row in rows:
            if not isinstance(row.salesperson, str) or row.salesperson.strip() != name:
                continue
            item = SimpleNamespace(id=row.id, key=row.key, status=row.status, phase=row.phase,
                                   reason=row.reason, updated_at=row.updated_at, decision={})
            execution = SimpleNamespace(state=row.state, response=row.response, evidence=row.evidence) if row.state else None
            item.status, item.reason = upload_outcome(item, execution)
            current.append(item)
    return current


def write_batch_notices(session, batch_id, *, existing_only=False, include_warnings=True):
    run_key = session.scalar(select(Batch.run_key).where(Batch.id == batch_id, Batch.mode == 'live'))
    groups = (_department_notice_groups(session, batch_id) if run_key and run_key.startswith('erp-department:')
              else _account_notice_groups(session, batch_id))
    added = 0
    for key, recipient, items, routing in groups:
        summary = dict(_summary(items), **routing)
        existing=session.scalar(select(Notice).where(Notice.dedupe_key==key).with_for_update())
        if existing:
            # Refresh web business state only. Delivery, receipt time, ack and evidence are immutable here.
            existing.recipient_id=recipient
            existing.item_ids=[i.id for i in items]
            existing.summary=summary
            continue
        if existing_only:
            # 批次取数失败期间只同步原通知页，不新增投递。
            continue
        now=stamp(utcnow())
        try:
            with session.begin_nested():
                session.add(Notice(id=str(uuid4()),dedupe_key=key,recipient_id=recipient,
                    batch_id=batch_id,item_ids=[i.id for i in items],summary=summary,
                    delivery_state='pending',created_at=now,updated_at=now))
                session.flush()
            added+=1
        except IntegrityError:
            # 只吸收确实被另一事务插入的通知。其他约束错误须回滚本次批次汇总。
            if session.scalar(select(Notice.id).where(Notice.dedupe_key == key).with_for_update()) is None:
                raise
    if not include_warnings:
        return added
    # 告警独立发给管理员，不能因商品已分配销售员而漏发；每批去重。
    warned=[item for item in session.scalars(select(Item).where(Item.batch_id==batch_id)) if _warnings(item)]
    if warned:
        key=f'warning:{batch_id}:admin'
        notice=session.scalar(select(Notice).where(Notice.dedupe_key==key).with_for_update())
        summary=dict(_summary(warned),kind='warning',title='亏损提价告警',exceptions=0)
        if notice:
            notice.item_ids=[item.id for item in warned]
            notice.summary=summary
        elif not existing_only:
            now=stamp()
            try:
                with session.begin_nested():
                    session.add(Notice(id=str(uuid4()),dedupe_key=key,recipient_id='admin',
                        batch_id=batch_id,item_ids=[item.id for item in warned],summary=summary,
                        delivery_state='pending',created_at=now,updated_at=now))
                    session.flush()
                added+=1
            except IntegrityError:
                if session.scalar(select(Notice.id).where(Notice.dedupe_key==key)) is None:
                    raise
    return added


def _escalate(factory):
    from app.models.coordination import Ownership
    _,resolve=_coord()
    now=utcnow()
    with factory.begin() as session:
        if session.scalar(select(Ownership.id).where(Ownership.supervisor_id.is_not(None)).limit(1)) is None:
            return
        originals=session.scalars(select(Notice).where(Notice.parent_id.is_(None),Notice.ack_at.is_(None),
                                                       Notice.escalated_at.is_(None))).all()
        for notice in originals:
            if _admin_alert(notice):
                continue
            if now-datetime.fromisoformat(notice.created_at)<timedelta(hours=24):
                continue
            if not notice.item_ids:
                continue
            groups=defaultdict(list)
            for start in range(0, len(notice.item_ids), 500):
                chunk = notice.item_ids[start:start + 500]
                rows = session.execute(
                    select(Item.id, Item.key, Item.status).where(
                        Item.id.in_(chunk), Item.status.in_(['待处理', '待核验'])
                    )
                )
                for item in rows:
                    ownership=resolve(session,item.key)
                    # Never guess supervisor or reuse an ownership snapshot after transfer.
                    if (ownership and ownership.owner_id==notice.recipient_id and ownership.supervisor_id
                            and _active(session, ownership.owner_id)
                            and _active(session, ownership.supervisor_id, role='manager')):
                        groups[ownership.supervisor_id].append(item)
            if not groups:
                continue
            for supervisor,items in groups.items():
                key=f'escalation:{notice.id}:{supervisor}'
                if not session.scalar(select(Notice.id).where(Notice.dedupe_key==key)):
                    try:
                        with session.begin_nested():
                            session.add(Notice(id=str(uuid4()),dedupe_key=key,recipient_id=supervisor,
                                batch_id=notice.batch_id,item_ids=[i.id for i in items],summary=_summary(items,True),
                                delivery_state='pending',parent_id=notice.id,created_at=stamp(now),updated_at=stamp(now)))
                            session.flush()
                    except IntegrityError:
                        pass
            notice.escalated_at=stamp(now)


def notification_status(factory,config):
    configured=all(getattr(config,k,'') for k in ('ding_client_id','ding_client_secret'))
    with factory() as session:
        counts=dict(Counter(session.scalars(select(Notice.delivery_state))))
    return {'mode':'live','enabled':bool(getattr(config,'ding_enabled',False)),
            'configured':bool(configured),'synthetic':False,'counts':counts,
            'message':('机器人真实通知已启用' if configured and getattr(config,'ding_enabled',False) else
                       '真实通知需启用并完成应用配置')}


DISPATCH_LEASE = 'notification_dispatch'
LEASE_SECONDS = 120


def _acquire_dispatch(factory,owner):
    now=time.time()
    with factory.begin() as session:
        if session.get(WorkerLease,DISPATCH_LEASE) is None:
            try:
                with session.begin_nested():
                    session.add(WorkerLease(name=DISPATCH_LEASE,owner=owner,expires=0,heartbeat=stamp()))
                    session.flush()
            except IntegrityError:
                pass
        claimed=session.execute(update(WorkerLease).where(WorkerLease.name==DISPATCH_LEASE,
            WorkerLease.expires<=now).values(owner=owner,expires=now+LEASE_SECONDS,heartbeat=stamp()))
        return claimed.rowcount==1


def _renew_dispatch(factory,owner):
    now=time.time()
    with factory.begin() as session:
        changed=session.execute(update(WorkerLease).where(WorkerLease.name==DISPATCH_LEASE,
            WorkerLease.owner==owner,WorkerLease.expires>now).values(expires=now+LEASE_SECONDS,heartbeat=stamp()))
        return changed.rowcount==1


def dispatch_notices(factory,config, *, notice_ids=None):
    owner=str(uuid4())
    if not _acquire_dispatch(factory,owner):
        return dict(notification_status(factory,config),busy=True)
    try:
        return _dispatch_notices(factory,config,owner, notice_ids=notice_ids)
    finally:
        with factory.begin() as session:
            session.execute(update(WorkerLease).where(WorkerLease.name==DISPATCH_LEASE,
                WorkerLease.owner==owner).values(expires=0,heartbeat=stamp()))


def _dispatch_notices(factory,config,owner, *, notice_ids=None):
    # This transition is durable before a new HTTP send; prior process may have submitted.
    with factory.begin() as session:
        session.execute(update(Notice).where(Notice.delivery_state=='sending').values(
            delivery_state='unknown',last_error='发送过程中断，结果未知，禁止自动重发',updated_at=stamp(utcnow())))
    live_operations = getattr(config, 'adapter_mode', 'live') == 'live'
    if live_operations:
        watch_operations(factory, utcnow())
    _escalate(factory)
    state=notification_status(factory,config)
    # 关闭钉钉投递时仍要清理已失去归属的待发通知，避免旧负责人积压。
    client = DingTalkClient(config) if state['enabled'] and state['configured'] else None
    try:
        with factory() as session:
            eligible = Batch.mode == 'live'
            if live_operations:
                eligible = or_(eligible, and_(Notice.batch_id.is_(None), Notice.recipient_id == 'admin',
                                              Notice.summary['kind'].as_string() == 'operation'))
            ids=list(session.scalars(select(Notice.id).outerjoin(Batch, Batch.id == Notice.batch_id).where(
                eligible, Notice.synthetic.is_(False), Notice.delivery_state.in_(['pending','accepted','delivered']),
                Notice.id.in_(notice_ids) if notice_ids is not None else True)
                .order_by(Notice.created_at, Notice.id)))
        for notice_id in ids:
            if not _renew_dispatch(factory,owner):
                break
            with factory.begin() as session:
                notice=session.get(Notice,notice_id)
                if notice.delivery_state in {'accepted','delivered'}:
                    if client is None or notice.synthetic or not notice.task_id or not notice.recipient_userid:
                        continue
                    # Result endpoint retains evidence for only 24h. Keep acceptance, never resend.
                    if utcnow()-datetime.fromisoformat(notice.updated_at)>timedelta(hours=24):
                        continue
                    queries=[e for e in (notice.delivery_evidence or []) if e.get('operation')=='query']
                    delays=(15,60,300,900,3600)
                    if queries:
                        last=datetime.fromisoformat(queries[-1]['at'])
                        if (utcnow()-last).total_seconds() < delays[min(len(queries)-1,len(delays)-1)]:
                            continue
                    query=(notice.task_id,notice.recipient_userid)
                    send=None
                else:
                    previous = notice.delivery_evidence[-1] if notice.delivery_evidence else {}
                    if previous.get('retry_scheduled'):
                        elapsed = (utcnow() - datetime.fromisoformat(previous['at'])).total_seconds()
                        if elapsed < previous['retry_after_seconds']:
                            continue
                    operation = _operation_notice(notice)
                    admin_alert = _admin_alert(notice)
                    may_send = client is not None and (admin_alert or utcnow().astimezone(BEIJING).hour >= 8)
                    name = notice.summary.get('erp_salesperson')
                    if 'erp_salesperson' in notice.summary:
                        if not name:
                            notice.last_error = '本批 ERP 记录没有销售员姓名，未发送'
                            continue
                        if not may_send:
                            continue
                        current = _department_notice_items(session, notice, name)
                        if not current:
                            notice.delivery_state = 'cancelled'
                            notice.last_error = '本批已无此销售员的记录'
                            notice.updated_at = stamp()
                            continue
                        if any(item.phase in {'proposed', 'submitting'} for item in current):
                            continue  # 只等待本人的上传，不等待独立结果核验。
                        notice.item_ids = [item.id for item in current]
                        notice.summary = dict(_summary(current), erp_salesperson=name)
                    elif not operation:
                        current = _recipient_items(session,notice)
                        if not current:
                            notice.delivery_state='cancelled'
                            notice.last_error='已无当前有权查看的条目，通知已取消'
                            notice.updated_at=stamp()
                            continue
                        UserAccount, resolve = _coord()
                        user = session.get(UserAccount, notice.recipient_id) if notice.recipient_id != 'admin' else None
                        if user and user.active:
                            name = user.display_name.strip()
                        if not _warning_notice(notice):
                            current = _salesperson_items(session, notice, current, user)
                            if not current:
                                notice.last_error = 'ERP销售员未确定或与当前负责人姓名不一致，未发送'
                                continue
                        notice.item_ids=[i.id for i in current]
                        notice.summary=(dict(_summary(current),kind='warning',title='亏损提价告警',exceptions=0)
                                        if _warning_notice(notice) else _summary(current,bool(notice.parent_id)))
                        notice.summary=dict(notice.summary, unassigned=any(resolve(session,i.key) is None for i in current))
                    if not may_send:
                        # 非告警的早间通知留在持久队列，回执查询照常进行。
                        continue
                    if admin_alert:
                        userid = getattr(config, 'ding_alert_userid', '')
                        error = '管理员告警未配置钉钉userid，未发送'
                    elif name:
                        recipient = resolve_salesperson_userid(config, name)
                        userid, error = recipient.get('userid'), recipient.get('error')
                    else:
                        userid, error = None, '负责人缺少已确认的启用账号姓名，未发送'
                    if not userid:
                        notice.last_error=error
                        continue
                    claimed=session.execute(update(Notice).where(Notice.id==notice_id,Notice.delivery_state=='pending').values(
                        delivery_state='sending',recipient_userid=userid,updated_at=stamp(utcnow())))
                    if claimed.rowcount != 1:
                        continue
                    notice.recipient_userid=userid
                    summary=notice.summary
                    text = operation_card(summary) if operation else _card_text(summary, current, records_url=config.public_base_url)
                    notice.delivery_evidence=list(notice.delivery_evidence or []) + [{
                        'operation':'send_intent','summary':dict(summary),'item_ids':list(notice.item_ids),
                        'title':summary['title'],'markdown':text,'at':stamp(utcnow())}]
                    send = (userid, summary['title'], text, '')
                    query=None
            # `sending` committed before crossing the external side-effect boundary.
            result=client.send_notice(*send) if send else client.query_notice(*query)
            with factory.begin() as session:
                notice=session.get(Notice,notice_id)
                notice.delivery_state=result['state']
                now = utcnow()
                history = notice.delivery_evidence or []
                outcome = dict(result, operation='send' if send else 'query', at=stamp(now))
                # 仅首次发送明确未受理时自动补一次。既有发送记录也覆盖人工重试。
                if send and 'retry_after_seconds' in result and not any(e.get('operation') == 'send' for e in history):
                    outcome['retry_scheduled'] = True
                    notice.delivery_state = 'pending'
                notice.delivery_evidence = [*history, outcome]
                if result.get('task_id'):
                    notice.task_id=result['task_id']
                if result.get('request_id') and (send or not notice.request_id):
                    notice.request_id=result['request_id']
                notice.last_error=result.get('error')
                # Keep accepted timestamp fixed so polling cannot prolong the 24h retention window.
                if send:
                    notice.updated_at=stamp(now)
    finally:
        if client:
            client.close()
    return notification_status(factory,config)
