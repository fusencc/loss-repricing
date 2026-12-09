"""部门日志实时只读投影：仅读取已提交事务，不触发采集、上传或核验。"""
import asyncio
import json

from fastapi import HTTPException
from fastapi.responses import StreamingResponse

from app.services.records import department_records


from datetime import datetime
from threading import Lock
from time import monotonic
from zoneinfo import ZoneInfo

from sqlalchemy import text

POLL_SECONDS = 5
CACHE_SECONDS = 60
MAX_CACHE_ENTRIES = 32
_CACHE_GENERATION = 0
_CACHE_GEN_LOCK = Lock()


def invalidate_records_cache():
    global _CACHE_GENERATION
    with _CACHE_GEN_LOCK:
        _CACHE_GENERATION += 1


def _actor_cache_key(actor):
    if actor is None or actor.role == 'admin':
        return ('admin',)
    return (actor.role, actor.id, actor.username, (actor.display_name or '').strip())


def _db_stamp(session):
    today = datetime.now(ZoneInfo('Asia/Shanghai')).date().isoformat()
    gen = _CACHE_GENERATION
    try:
        if session.bind is not None and session.bind.dialect.name == 'sqlite':
            row = session.execute(text('PRAGMA data_version')).fetchone()
            if row is not None:
                return ('sqlite', row[0], gen, today)
    except Exception:
        pass
    return None


def records_payload(factory, department, *, runtime_dir=None, view='summary', actor=None,
                    sales_user_ids=None, aliases=None, display_after=None, mode=None):
    if not hasattr(factory, '_records_cache'):
        factory._records_cache = {}
        factory._records_lock = Lock()
        factory._records_compute_lock = Lock()
    key = (department, view, mode, display_after, _actor_cache_key(actor))
    with factory._records_lock:
        entry = factory._records_cache.get(key)
    now = monotonic()
    if entry and CACHE_SECONDS > 0 and now - entry[1] < CACHE_SECONDS and entry[3] == _CACHE_GENERATION:
        return entry[2]
    # 全局最多只允许一个并发重算，避免大库多部门并发扫描打满内存与磁盘 IO；
    # 若当前键已有缓存且锁忙，直接返回现有快照不阻塞。
    acquired = factory._records_compute_lock.acquire(blocking=entry is None or entry[3] != _CACHE_GENERATION)
    if not acquired:
        return entry[2]
    try:
        with factory._records_lock:
            entry = factory._records_cache.get(key)
        now = monotonic()
        if entry and CACHE_SECONDS > 0 and now - entry[1] < CACHE_SECONDS and entry[3] == _CACHE_GENERATION:
            return entry[2]
        with factory() as session:
            stamp = _db_stamp(session)
            if entry and CACHE_SECONDS > 0 and stamp is not None and entry[0] == stamp and entry[3] == _CACHE_GENERATION:
                with factory._records_lock:
                    factory._records_cache[key] = (stamp, now, entry[2], _CACHE_GENERATION)
                return entry[2]
            result = encode_records(department_records(
                session, department, mode=mode, runtime_dir=runtime_dir,
                view=view, actor=actor, sales_user_ids=sales_user_ids,
                aliases=aliases, display_after=display_after,
            ))
        with factory._records_lock:
            if len(factory._records_cache) >= MAX_CACHE_ENTRIES and key not in factory._records_cache:
                oldest = next(iter(factory._records_cache))
                factory._records_cache.pop(oldest, None)
            factory._records_cache[key] = (stamp, monotonic(), result, _CACHE_GENERATION)
        return result
    finally:
        factory._records_compute_lock.release()


def encode_records(data):
    return json.dumps(data, ensure_ascii=False, separators=(',', ':'))


async def stream_response(request, read_payload):
    try:
        initial = await asyncio.to_thread(read_payload)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from None
    return StreamingResponse(record_events(request, read_payload, initial),
                             media_type='text/event-stream',
                             headers={'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no'})


async def record_events(request, read_payload, initial):
    """推送完整已保存视图；重连重新读取，不依赖进程内事件或 worker 同进程。"""
    previous = initial
    yield f'data: {initial}\n\n'
    while not await request.is_disconnected():
        await asyncio.sleep(POLL_SECONDS)
        if await request.is_disconnected():
            return
        # 同步数据库查询移入线程，不占用 API 事件循环；断连取消由流响应处理。
        try:
            current = await asyncio.to_thread(read_payload)
        except HTTPException as exc:
            if exc.status_code == 401:
                return
            raise
        if current != previous:
            previous = current
            yield f'data: {current}\n\n'
        else:
            # 心跳不刷新业务状态，也不把受理/模拟结果改成已生效。
            yield ': keepalive\n\n'
