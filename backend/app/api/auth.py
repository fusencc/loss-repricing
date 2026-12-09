"""HttpOnly签名会话；本地用户每次读取版本以即时撤销。"""
import base64
import hashlib
import hmac
import json
import time
from threading import Lock
from uuid import uuid4
from fastapi import HTTPException, Request
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from app.db import transaction
from app.models.coordination import UserAccount
from app.services.coordination import Principal, principal
from app.services.store import stamp
COOKIE='lr_session'
SESSION_MAX_AGE = 8 * 60 * 60
REMEMBERED_SESSION_MAX_AGE = 14 * 24 * 60 * 60

class LoginAttempts:
    def __init__(self):
        self.lock = Lock()
        self.by_address = {}
        self.last_cleanup = time.monotonic()

    def reserve(self, address):
        with self.lock:
            now = time.monotonic()
            cutoff = now - 300
            if self.last_cleanup <= cutoff:
                self.by_address = {k: v for k, v in self.by_address.items() if v and v[-1] > cutoff}
                self.last_cleanup = now
            recent = [t for t in self.by_address.get(address, ()) if t > cutoff]
            if len(recent) >= 10:
                raise HTTPException(429, "尝试次数过多，请5分钟后再试")
            self.by_address[address] = recent + [now]
            return now

    def release(self, address, attempt):
        with self.lock:
            recent = self.by_address.get(address, [])
            if attempt in recent:
                recent.remove(attempt)
            if not recent:
                self.by_address.pop(address, None)


def limit_login(request: Request):
    address = request.client.host if request.client else 'local'
    attempts = request.app.state.login_attempts
    attempt = attempts.reserve(address)
    try:
        yield
    except HTTPException as exc:
        if exc.status_code != 401:
            attempts.release(address, attempt)
        raise
    except Exception:
        attempts.release(address, attempt)
        raise
    else:
        attempts.release(address, attempt)


def make_session(username, secret, user_id=None, version=None, *, max_age=SESSION_MAX_AGE):
    value = {'u': username, 'exp': int(time.time()) + max_age}
    if user_id is not None: value.update(id=user_id,v=version)
    payload=base64.urlsafe_b64encode(json.dumps(value).encode()).decode()
    return payload+'.'+hmac.new(secret.encode(),payload.encode(),hashlib.sha256).hexdigest()

def read_principal(request: Request, session):
    config=request.app.state.config
    try:
        payload,signature=request.cookies.get(COOKIE,'').rsplit('.',1)
        if not hmac.compare_digest(signature,hmac.new(config.session_secret.encode(),payload.encode(),hashlib.sha256).hexdigest()): raise ValueError()
        value=json.loads(base64.urlsafe_b64decode(payload))
        if value['exp']<=time.time(): raise ValueError()
        if value['u']==config.admin_username and value.get('id','admin')=='admin':
            return Principal('admin',config.admin_username,'管理员','admin',True)
        row=session.get(UserAccount,value.get('id'))
        if not row or not row.active or row.username!=value['u'] or row.session_version!=value.get('v'): raise ValueError()
        if row.username.startswith('sales-sso:'):
            admin_names = {n.strip() for n in config.sales_admin_names if isinstance(n, str) and n.strip()}
            is_admin = (
                row.username.removeprefix('sales-sso:') in config.sales_admin_ids
                or (row.display_name or '').strip() in admin_names
            )
            return Principal(row.id, row.username, row.display_name, 'admin' if is_admin else 'sales', is_admin)
        return principal(row)
    except (ValueError,KeyError,TypeError): raise HTTPException(401,'请先登录') from None

def require_user(request: Request):
    with request.app.state.factory() as session:
        return read_principal(request, session)


def require_admin(request:Request):
    actor=require_user(request)
    if actor.role!='admin': raise HTTPException(403,'仅管理员可操作')
    return actor.username

def password_matches(provided,expected):
    return bool(expected) and hmac.compare_digest(hashlib.sha256(provided.encode()).digest(),hashlib.sha256(expected.encode()).digest())


def sync_sales_user(factory, profile, *, admin_ids=(), admin_names=()):
    """按销售系统人员 ID 自动同步本地账号，不存储销售系统密码；白名单人员为管理员，其余为销售员。"""
    canonical = f"sales-sso:{profile.sales_user_id}"
    admin_name_set = {n.strip() for n in admin_names if isinstance(n, str) and n.strip()}
    is_admin = (
        profile.sales_user_id in admin_ids
        or (profile.display_name or "").strip() in admin_name_set
        or (profile.sales_username or "").strip() in admin_name_set
    )
    target_role = "admin" if is_admin else "sales"
    target_can_correct = is_admin
    try:
        with transaction(factory) as session:
            user = session.scalar(select(UserAccount).where(UserAccount.username == canonical))
            if user is not None:
                if not user.active:
                    raise HTTPException(401, "账号已停用")
                changed = False
                if user.display_name != profile.display_name:
                    user.display_name = profile.display_name
                    changed = True
                if user.role != target_role:
                    user.role = target_role
                    changed = True
                if user.can_correct != target_can_correct:
                    user.can_correct = target_can_correct
                    changed = True
                if changed:
                    user.updated_at = stamp()
                    session.flush()
                return user.id, user.username, user.session_version, principal(user)
            now = stamp()
            row_id = canonical if len(canonical) <= 36 and session.get(UserAccount, canonical) is None else str(uuid4())
            user = UserAccount(
                id=row_id,
                username=canonical,
                display_name=profile.display_name,
                role=target_role,
                can_correct=target_can_correct,
                active=True,
                password_hash="",
                session_version=1,
                created_at=now,
                updated_at=now,
            )
            session.add(user)
            session.flush()
            return user.id, user.username, user.session_version, principal(user)
    except IntegrityError:
        with factory() as session:
            user = session.scalar(select(UserAccount).where(UserAccount.username == canonical))
            if not user or not user.active:
                raise HTTPException(401, "账号已停用") from None
            return user.id, user.username, user.session_version, principal(user)
