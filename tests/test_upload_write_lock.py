"""离线检查部门上传等待回执时，其他商品和工作进程能否写库。

在项目根目录运行 .venv/bin/python -m pytest -q tests/test_upload_write_lock.py
"""
from time import time

import pytest
from sqlalchemy import event, select
from sqlalchemy.exc import OperationalError

from app.adapters.base import SubmitResult
from app.models import Execution, Item, VariantGuard
from app.services.price_control import observe_prices
from app.worker import Worker
from test_department_execution import department


def test_independent_writes_while_waiting_for_upload_receipt(department, monkeypatch):
    service, factory, prepared, transport, _, submitted = department
    worker = Worker(factory, service)
    assert worker.acquire(time())
    worker.heartbeat()

    with factory() as session:
        engine = session.get_bind()

    @event.listens_for(engine, 'checkout')
    def shorten_test_wait(connection, *_):
        connection.execute('PRAGMA busy_timeout=300')

    row = prepared.snapshot.online[0]
    other_key = row.key.model_copy(update={'item_id': 'another-item'})
    other_snapshot = prepared.snapshot.model_copy(update={
        'online': [row.model_copy(update={'key': other_key})],
    })
    writers = {
        'worker heartbeat': worker.heartbeat,
        'unrelated item': lambda: observe_prices(factory, other_snapshot),
    }
    results = {}
    fake_submit = transport.submit

    def wait_for_receipt(execution_id, decision):
        # 两个写入各自打开独立的数据库会话，此时模拟平台还没有返回回执。
        for name, write in writers.items():
            try:
                write()
            except OperationalError as exc:
                results[name] = str(exc.orig)
            else:
                results[name] = 'ok'
        return fake_submit(execution_id, decision)

    monkeypatch.setattr(transport, 'submit', wait_for_receipt)
    service.run_department_batch('check-upload-lock', prepared)
    assert len(submitted) == 1
    for write in writers.values():
        write()
    assert results == {name: 'ok' for name in writers}, results


@pytest.mark.parametrize('receipt', ['accepted', 'unknown', 'rejected'])
def test_late_receipt_keeps_independent_task_result(department, monkeypatch, receipt):
    service, factory, prepared, transport, _, submitted = department
    transport.outcome = 'accepted'
    confirmed = {}

    def return_after_lookup(ident, decision):
        submitted.append(ident)
        with factory() as session:
            assert session.get(Execution, ident).response['status'] == 'dispatching'
        service.reconcile(tasks_only=True)
        with factory() as session:
            current = session.get(Execution, ident)
            assert current.state == 'uploaded'
            confirmed['at'] = current.updated_at
        return SubmitResult(receipt, task_id='original-task')

    monkeypatch.setattr(transport, 'submit', return_after_lookup)
    batch_id = service.run_department_batch('late-receipt', prepared)
    service.resume_department_batch(batch_id, prepared.day)
    with factory() as session:
        current = session.scalars(select(Execution)).one()
        assert submitted == [current.id]
        assert current.state == 'uploaded' and current.updated_at == confirmed['at']
        assert current.evidence['row_status'] == 'success'
        assert current.response['status'] == 'dispatching'
        assert current.response['late_receipt']['status'] == receipt and current.task_id == 'original-task'
        assert session.get(Item, current.item_id).phase == 'uploaded'
        assert session.get(VariantGuard, current.variant_id).execution_id is None


def test_pause_during_inflight_upload_blocks_the_next_department(department, monkeypatch):
    from app.services.store import update_settings

    service, factory, prepared, transport, _, submitted = department
    fake_submit = transport.submit

    def pause_while_waiting(ident, decision):
        update_settings(factory, {'paused': True})
        return fake_submit(ident, decision)

    monkeypatch.setattr(transport, 'submit', pause_while_waiting)
    first = service.run_department_batch('inflight', prepared)
    service.resume_department_batch(first, prepared.day)
    prepared.department = 'Tiktok五部'
    second = service.run_department_batch('paused', prepared)

    with factory() as session:
        execution = session.scalars(select(Execution)).one()
        assert submitted == [execution.id] and execution.state == 'unknown'
        assert session.get(VariantGuard, execution.variant_id).execution_id == execution.id
        blocked = session.scalars(select(Item).where(Item.batch_id == second)).one()
        assert blocked.phase == 'blocked' and '暂停' in blocked.reason
