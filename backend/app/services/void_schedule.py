"""作废轮使用北京时间的固定截止点，补跑沿用任务原定的窗口。"""
from datetime import date, datetime, time, timedelta
import json
from pathlib import Path

from sqlalchemy import select

from app.adapters.base import SourceUnavailable
from app.models import Job
from app.services.erp_capture_store import load_capture, write_json

from app.services.store import BEIJING

VOID_HOURS = (11, 18)


def void_job_key(day, hour):
    return f'daily-void:{day}:{hour:02d}00'


def void_window(day: date, hour: int) -> tuple[datetime, datetime]:
    noon, evening = VOID_HOURS
    end = datetime.combine(day, time(hour), BEIJING)
    if hour == noon:
        return datetime.combine(day - timedelta(days=1), time(evening), BEIJING), end
    return datetime.combine(day, time(noon), BEIJING), end


def _orders_file(runtime_dir, job):
    return Path(runtime_dir) / 'erp-round-orders' / f'{job.id}.json'


def _observed_orders(runtime_dir, job):
    path = _orders_file(runtime_dir, job)
    if path.is_file():
        return set(json.loads(path.read_bytes()))
    capture_id = job.payload.get('group_capture_id')
    if capture_id:
        groups = load_capture(runtime_dir, capture_id)['groups']
        return {order for group in groups
                for field in ('candidate_order_ids', 'deduped_blocked_order_ids', 'excluded_candidate_order_ids')
                for order in group.get(field, ())}
    return None


def record_round_orders(runtime_dir, job, order_ids):
    """同一轮重采时，较早一次已经见过的订单仍属于这一轮。"""
    seen = _observed_orders(runtime_dir, job) or set()
    seen.update(order_ids)
    write_json(_orders_file(runtime_dir, job), sorted(seen))


def earlier_round_orders(factory, runtime_dir, day, hour):
    keys = [f'daily:{day}', *(void_job_key(day, h) for h in VOID_HOURS if h < hour)]
    with factory() as session:
        jobs = session.scalars(select(Job).where(Job.dedupe_key.in_(keys))).all()
    seen = set()
    for job in jobs:
        orders = _observed_orders(runtime_dir, job)
        if orders is not None:
            seen.update(orders)
        elif job.state in ('queued', 'running'):
            raise SourceUnavailable('较早轮次的订单名单尚未采集，稍后按订单号去重')
    return seen
