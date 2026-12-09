from collections import Counter
from itertools import islice
from datetime import datetime
from typing import Literal
from uuid import uuid4
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, func
from app.models import Batch, Item, Execution, Job, Protection, Audit, WorkerLease
from app.db import transaction
from app.services.store import settings_value, update_settings, enqueue, utcnow, stamp, BEIJING, current_items
from app.services.store import ERP_RECONCILIATION_PREFIX, is_erp_reconciliation
from app.api.auth import (
    COOKIE, REMEMBERED_SESSION_MAX_AGE, SESSION_MAX_AGE, limit_login, make_session,
    password_matches, require_admin, require_user, sync_sales_user,
)
from app.adapters.sales_auth import SalesAuthUnavailable, SalesCredentialsInvalid, authenticate_sales_user
from app.services.coordination import can_access, verify_password, principal, ownership_scopes
from app.models.coordination import Ownership, UserAccount
from app.api.coordination import can_view_item, item_collaboration
from dataclasses import asdict

router = APIRouter(prefix="/api")
login_router = APIRouter()
secured = APIRouter(dependencies=[Depends(require_user)])


class Login(BaseModel):
    username: str = Field(max_length=100)
    password: str = Field(max_length=256)
    remember_me: bool = False


class Changes(BaseModel):
    model_config = ConfigDict(extra="forbid")
    paused: bool | None = None
    paused_sites: list[Literal["MY", "PH", "SG", "TH", "VN"]] | None = None
    pilot_shops: list[str] | None = Field(default=None, max_length=1000)
    autonomous_enabled: bool | None = None
    site_enabled: list[Literal["MY", "PH", "SG", "TH", "VN"]] | None = None
    schedule_enabled: bool | None = None


class Protect(BaseModel):
    shop_id: str = Field(min_length=1, max_length=100)
    site: Literal["MY", "PH", "SG", "TH", "VN"]
    main_sku: str = Field(min_length=1, max_length=100)
    reason: str = Field(min_length=1, max_length=500)


class Reevaluate(BaseModel):
    note: str = Field(default="", max_length=500)


def columns(row):
    return {c.name: getattr(row, c.name) for c in row.__table__.columns}


def batch_view(batch):
    value = {k: v for k, v in columns(batch).items() if k not in {"snapshot", "run_key"}}
    if is_erp_reconciliation(batch):
        value["erp_reconciliation"] = batch.snapshot["erp_reconciliation"]
    return value


def item_view(session, item, actor=None):
    value = columns(item)
    from app.domain.types import VariantKey, VariantReference
    value["target_id"] = VariantKey.model_validate(item.key).target_identity()
    decision = value["decision"] or {}
    trace = decision.get("trace") or {}
    if actor and actor.role != "admin" and (issues := trace.get("source_issues")):
        scoped_issues = []
        for issue in issues:
            issue_key = issue.get("key")
            if issue_key and VariantReference.model_validate(issue_key).target_identity() == value["target_id"]:
                scoped_issues.append(issue)
            else:
                # 同主 SKU 或同明细的关联记录可能归其他销售，只展示来源和序号。
                scoped_issues.append({field: issue[field] for field in ("source", "record_number", "relation") if field in issue})
        value["decision"] = {**decision, "trace": {**trace, "source_issues": scoped_issues}}
    execution = session.scalar(select(Execution).where(Execution.item_id == item.id))
    value["execution"] = columns(execution) if execution else None
    value["evidence"] = execution.evidence if execution else {}
    batch_key = session.scalar(select(Batch.run_key).where(Batch.id == item.batch_id))
    if batch_key.startswith(ERP_RECONCILIATION_PREFIX):
        value["read_only"] = True
    elif actor:
        value.update(item_collaboration(session,item,actor))
    return value


def consistent_main_sku(item):
    rows=item.decision.get('trace',{}).get('online_rows',[])
    if not rows or any(not isinstance(r,dict) or r.get('key')!=item.key for r in rows):return None
    values={r.get('main_sku') for r in rows}
    return next(iter(values)) if len(values)==1 else None


def visible_batch(session,batch,actor):
    return actor.role == "admin" or (
        not is_erp_reconciliation(batch)
        and any(can_access(session,actor,i.key) for i in session.scalars(select(Item).where(Item.batch_id==batch.id)))
    )

def scoped_batch(session,batch,actor):
    value=batch_view(batch)
    if actor.role!="admin":
        rows=[i for i in session.scalars(select(Item).where(Item.batch_id==batch.id)) if can_access(session,actor,i.key)]
        value['summary']=dict(Counter(i.status for i in rows));value['error']=None
    elif source_issues := batch.snapshot.get("source_issues"):
        value["source_issue_count"] = len(source_issues)
    return value

def job_visible(session,job,actor):
    # Batch jobs can contain unrelated errors/counts. Only an explicit owned item or correction is visible.
    item_id=job.payload.get('item_id')
    if job.kind=='correction':
        from app.models.coordination import Correction
        c=session.get(Correction,job.payload.get('correction_id'))
        item_id=c.item_id if c else None
    item=session.get(Item,item_id) if item_id else None
    return bool(item and can_view_item(session,actor,item))


@router.get("/health")
def health(request: Request):
    return {"status": "ok", "mode": request.app.state.config.adapter_mode}


@login_router.post("/auth/login", dependencies=[Depends(limit_login)])
def login(body: Login, request: Request, response: Response):
    config = request.app.state.config
    username = body.username.strip()
    if not username or not body.password:
        raise HTTPException(401, "账号或密码不正确")
    max_age = REMEMBERED_SESSION_MAX_AGE if body.remember_me else SESSION_MAX_AGE
    token = None
    result = None
    if username == config.admin_username:
        if not password_matches(body.password, config.admin_password):
            raise HTTPException(401, "账号或密码不正确")
        token = make_session(username, config.session_secret, max_age=max_age)
        result = {"id": "admin", "username": username, "display_name": "管理员", "role": "admin", "can_correct": True}
    else:
        with request.app.state.factory() as session:
            user = session.scalar(select(UserAccount).where(UserAccount.username == username))
            if user is not None:
                if not user.active:
                    raise HTTPException(401, "账号或密码不正确")
                if user.password_hash and not user.username.startswith('sales-sso:'):
                    if not verify_password(body.password, user.password_hash):
                        raise HTTPException(401, "账号或密码不正确")
                    token = make_session(user.username, config.session_secret, user.id, user.session_version, max_age=max_age)
                    result = asdict(principal(user))
    if token is None:
        try:
            login_origin = config.sales_login_origin or config.vendor_api_url
            profile = authenticate_sales_user(login_origin, username, body.password)
        except SalesCredentialsInvalid:
            raise HTTPException(401, "账号或密码不正确") from None
        except SalesAuthUnavailable:
            raise HTTPException(503, "销售系统登录验证暂不可用，请稍后重试") from None
        user_id, canonical_username, session_version, actor = sync_sales_user(
            request.app.state.factory, profile,
            admin_ids=config.sales_admin_ids,
            admin_names=config.sales_admin_names,
        )
        token = make_session(canonical_username, config.session_secret, user_id, session_version, max_age=max_age)
        result = asdict(actor)
    response.set_cookie(COOKIE, token, httponly=True, secure=config.secure_cookie, samesite="strict", max_age=max_age, path="/")
    return result



@login_router.get("/auth/me")
def me(user=Depends(require_user)):
    return asdict(user)


@login_router.post("/auth/logout", dependencies=[Depends(require_user)])
def logout(response: Response):
    response.delete_cookie(COOKIE, path="/")
    return {"ok": True}


def _visible_key_filter(session, actor):
    if actor.role == 'admin':
        return lambda key: True
    # 目标级归属优先于店铺级归属，包括已转交给其他人的目标。
    owners = {o.scope_key: o for o in session.scalars(select(Ownership))}
    active = set(session.scalars(select(UserAccount.id).where(UserAccount.active))) | {'admin'}
    allowed = {scope for scope, o in owners.items() if o.owner_id in active and
               (o.owner_id == actor.id or (actor.role == 'manager' and o.supervisor_id == actor.id))}
    if not allowed:
        return None

    def visible(key):
        return next((s for s in ownership_scopes(key) if s in owners), None) in allowed

    return visible


@secured.get("/overview")
def overview(request: Request, actor=Depends(require_user)):
    state = request.app.state
    with state.factory() as session:
        counts = {name: 0 for name in ["不调价", "待处理", "待核验", "已核验", "已提价"]}
        if actor.role == "admin":
            visible_batch_ids = set(session.scalars(select(Batch.id).where(
                ~Batch.run_key.startswith(ERP_RECONCILIATION_PREFIX))))
            counts.update(Counter(row.status for row in current_items(session)))
        else:
            visible = _visible_key_filter(session, actor)
            visible_batch_ids = set()
            if visible is not None:
                keys = select(Item.batch_id, Item.key).join(Batch).where(
                    ~Batch.run_key.startswith(ERP_RECONCILIATION_PREFIX))
                visible_batch_ids = {row.batch_id for row in session.execute(keys).yield_per(500)
                                     if visible(row.key)}
                counts.update(Counter(row.status for row in current_items(session) if visible(row.key)))
        latest = session.scalar(select(Batch).where(Batch.id.in_(visible_batch_ids)).order_by(Batch.created_at.desc()).limit(1)) if visible_batch_ids else None
        worker = session.get(WorkerLease, "worker")
        today = utcnow().astimezone(BEIJING)
        delayed = today.hour >= 11 and (latest is None or latest.business_date != today.date().isoformat())
        return {"mode": state.config.adapter_mode, "counts": counts, "batch_count": len(visible_batch_ids),
                "latest_batch": scoped_batch(session,latest,actor) if latest else None, "worker": columns(worker) if worker and actor.role=="admin" else {"heartbeat": None, "last_error": None},
                "settings": settings_value(state.factory) if actor.role=="admin" else {}, "readiness": {**state.adapter.readiness(), "live_enabled": state.config.live_submit_enabled} if actor.role=="admin" else {},
                "delayed": delayed}


@secured.get("/batches")
def batches(request: Request, actor=Depends(require_user)):
    with request.app.state.factory() as session:
        return [scoped_batch(session,b,actor) for b in session.scalars(select(Batch).order_by(Batch.created_at.desc())) if visible_batch(session,b,actor)][:200]


@secured.post("/batches/run", dependencies=[Depends(require_admin)])
def run(request: Request):
    return {"job_id": enqueue(request.app.state.factory, "run", {})}


@secured.get("/batches/{batch_id}")
def batch_detail(batch_id: str, request: Request, actor=Depends(require_user)):
    with request.app.state.factory() as session:
        batch = session.get(Batch, batch_id)
        if not batch or not visible_batch(session,batch,actor):
            raise HTTPException(404, "批次不存在")
        return {**scoped_batch(session,batch,actor), "items": [item_view(session,i,actor) for i in session.scalars(select(Item).where(Item.batch_id==batch_id)) if can_access(session,actor,i.key)]}


@secured.get("/batches/{batch_id}/source-issues", dependencies=[Depends(require_admin)])
def batch_source_issues(batch_id: str, request: Request,
                        offset: int = Query(0, ge=0), limit: int = Query(25, ge=1, le=100)):
    with request.app.state.factory() as session:
        batch = session.get(Batch, batch_id)
        if batch is None:
            raise HTTPException(404, "批次不存在")
        issues = batch.snapshot.get("source_issues", [])
        return {"total": len(issues), "items": issues[offset:offset + limit]}


def _records_scope(config):
    display_after = config.records_display_after.strip() or None
    mode = 'live' if display_after and config.adapter_mode == 'live' else None
    return display_after, mode


@secured.get("/records/stream")
async def records_stream(request: Request, department: str | None = Query(None, max_length=200)):
    """按当前登录身份隔离的实时只读推送；管理员看全部，销售仅看本人负责记录。"""
    from app.services.records_stream import records_payload, stream_response
    factory = request.app.state.factory
    config = request.app.state.config
    display_after, mode = _records_scope(config)
    return await stream_response(request, lambda: records_payload(
        factory, department, runtime_dir=config.runtime_dir, actor=require_user(request),
        sales_user_ids=config.sales_user_ids, aliases=config.sales_erp_aliases,
        display_after=display_after, mode=mode,
    ))


@secured.get('/records/summary')
def records_summary(request: Request, department: str | None = None, view: str = 'summary', actor=Depends(require_user)):
    from fastapi.responses import Response
    from app.services.records_stream import records_payload
    config = request.app.state.config
    display_after, mode = _records_scope(config)
    try:
        payload = records_payload(
            request.app.state.factory,
            department,
            runtime_dir=config.runtime_dir,
            view='directory' if view == 'directory' else 'summary',
            actor=actor, sales_user_ids=config.sales_user_ids,
            aliases=config.sales_erp_aliases,
            display_after=display_after, mode=mode,
        )
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from None
    return Response(payload, media_type='application/json')


@secured.get("/records")
def records(request: Request, department: str | None = Query(None, max_length=200),
            seller: str | None = None, start: str | None = None, end: str | None = None,
            limit: int | None = None, offset: int = 0, keyword: str = '', status: str | None = None,
            view: str = 'detail', actor=Depends(require_user)):
    """按当前登录身份隔离的部门日志，仅投影保存数据；管理员看全部，销售仅看本人负责记录。"""
    from app.services.records import department_records
    config = request.app.state.config
    display_after, mode = _records_scope(config)
    with request.app.state.factory() as session:
        try:
            return department_records(
                session, department, mode=mode, runtime_dir=config.runtime_dir,
                seller=seller, start=start, end=end, limit=limit, offset=offset,
                keyword=keyword, status=status, view='seller' if view == 'seller' else 'detail',
                actor=actor, sales_user_ids=config.sales_user_ids,
                aliases=config.sales_erp_aliases, display_after=display_after,
            )
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from None

@secured.get("/items")
def items(request: Request, status: list[str] | None = Query(default=None), batch_id: str | None = None, actor=Depends(require_user)):
    selected = {value for value in status or () if value}
    with request.app.state.factory() as session:
        if batch_id:
            query = select(Item).where(Item.batch_id == batch_id).order_by(Item.updated_at.desc(), Item.id.desc())
            if selected:
                query = query.where(Item.status.in_(selected))
            rows = session.scalars(query).yield_per(100)
        else:
            permitted = _visible_key_filter(session, actor)
            if permitted is None:
                return []
            rows = (row for row in current_items(session) if not selected or row.status in selected)
            visible = (row.id for row in rows if permitted(row.key))
            return [item_view(session, session.get(Item, item_id), actor)
                    for item_id in islice(visible, 1000)]
        visible = (row for row in rows if can_view_item(session, actor, row))
        return [item_view(session, row, actor) for row in islice(visible, 1000)]


@secured.get("/items/{item_id}")
def item_detail(item_id: str, request: Request, actor=Depends(require_user)):
    with request.app.state.factory() as session:
        item = session.get(Item, item_id)
        if not item or not can_view_item(session,actor,item):
            raise HTTPException(404, "记录不存在")
        return item_view(session,item,actor)


@secured.post("/items/{item_id}/reevaluate", dependencies=[Depends(require_admin)])
def reevaluate(item_id: str, request: Request, body: Reevaluate = Reevaluate()):
    with transaction(request.app.state.factory) as session:
        item = session.get(Item, item_id)
        if not item:
            raise HTTPException(404, "记录不存在")
        if is_erp_reconciliation(session.get(Batch, item.batch_id)):
            raise HTTPException(409, "文件对账批次仅供查阅，请从来源生成新报告")
        session.add(Audit(id=str(uuid4()), action="item.reevaluate", actor=request.app.state.config.admin_username,
            detail={"item_id": item_id, "note": body.note}, created_at=stamp()))
    return {"job_id": enqueue(request.app.state.factory, "run", {"item_id": item_id})}


@secured.post("/reconcile", dependencies=[Depends(require_admin)])
def reconcile(request: Request):
    return {"job_id": enqueue(request.app.state.factory, "reconcile", {})}


@secured.get("/jobs/{job_id}")
def job_detail(job_id: str, request: Request, actor=Depends(require_user)):
    with request.app.state.factory() as session:
        job = session.get(Job, job_id)
        if not job or (actor.role!="admin" and not job_visible(session,job,actor)):
            raise HTTPException(404, "任务不存在")
        result = {k: v for k, v in columns(job).items() if k not in {"owner", "dedupe_key", "payload"}}
        if actor.role == "admin" and "department_batches" in job.payload:
            result["department_batches"] = job.payload["department_batches"]
        return result


@secured.get("/settings", dependencies=[Depends(require_admin)])
def get_runtime_settings(request: Request):
    return settings_value(request.app.state.factory)


@secured.patch("/settings", dependencies=[Depends(require_admin)])
def patch_settings(body: Changes, request: Request):
    changes = body.model_dump(exclude_unset=True, exclude_none=True)
    if "pilot_shops" in changes:
        changes["pilot_shops"] = sorted({s.strip() for s in changes["pilot_shops"] if s.strip()})
    if request.app.state.config.adapter_mode == "live" and changes.get("autonomous_enabled"):
        if not request.app.state.config.live_submit_enabled:
            raise HTTPException(409, "请先在正式服务中开启真实提交开关")
    return update_settings(request.app.state.factory, changes)


@secured.get("/protections")
def get_protections(request: Request, actor=Depends(require_user)):
    with request.app.state.factory() as session:
        return [columns(p) for p in session.scalars(select(Protection).where(Protection.active.is_(True)).order_by(Protection.created_at.desc())) if actor.role=="admin" or any(i.key.get("shop_id")==p.shop_id and i.key.get("site")==p.site and consistent_main_sku(i)==p.main_sku and can_view_item(session,actor,i) for i in session.scalars(select(Item)))]


@secured.post("/protections", dependencies=[Depends(require_admin)])
def add_protection(body: Protect, request: Request):
    with transaction(request.app.state.factory) as session:
        p = Protection(id=str(uuid4()), **body.model_dump(), active=True, created_at=stamp())
        session.add(p)
    return columns(p)


@secured.delete("/protections/{protection_id}", dependencies=[Depends(require_admin)])
def remove_protection(protection_id: str, request: Request):
    with transaction(request.app.state.factory) as session:
        protection = session.get(Protection, protection_id)
        if not protection:
            raise HTTPException(404, "保护记录不存在")
        protection.active = False
    return {"ok": True}


@secured.get("/contracts", dependencies=[Depends(require_admin)])
def contracts(request: Request):
    return {"mode": request.app.state.config.adapter_mode, **request.app.state.adapter.readiness()}


router.include_router(login_router)
router.include_router(secured)
