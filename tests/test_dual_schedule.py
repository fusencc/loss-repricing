"""Offline replay of the live worker entry loop with a simulated Beijing clock."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta
from threading import Event
from time import monotonic
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app import worker as worker_module
from app.config import Settings
from app.models import Batch, Execution, Job, VariantGuard, WorkerLease
from app.services import erp_department_pricing, scheduled_departments
from app.services.store import (BEIJING, ERP_VOID_RUN, claim_job, department_batch_key,
                                enqueue, update_settings)
from app.worker import Worker
from test_department_execution import department  # noqa: F401
from test_department_upload_regression import offline_http  # noqa: F401
from test_worker import setup


DAY = date(2026, 12, 1)


def at(hour, minute=0):
    return datetime.combine(DAY, time(hour, minute), BEIJING).timestamp()


def test_void_worker_starts_while_regular_capture_is_still_running(tmp_path, monkeypatch):
    engine, factory, service = setup(tmp_path)
    service.factory = factory
    service.config = Settings(_env_file=None, runtime_dir=tmp_path, live_submit_enabled=False)
    service.adapter = SimpleNamespace(mode='live')
    update_settings(factory, {'schedule_enabled': True})
    department_name = 'Tiktok一部'
    started = {kind: Event() for kind in ('void', 'regular')}
    finish = Event()
    stop = Event()
    clock = [at(5, 30)]
    calls = []
    warnings = []
    # Replace only the worker's clock, not SQLAlchemy's or threading's clock.
    monkeypatch.setattr(worker_module, 'time', SimpleNamespace(time=lambda: clock[0], monotonic=monotonic))
    monkeypatch.setattr(scheduled_departments, 'ERP_DEPARTMENTS', (department_name,))
    monkeypatch.setattr(erp_department_pricing, 'load_department_batch', lambda *a: None)

    def capture(config, *, round_kind, business_date, void_directory, departments_to_collect,
                on_department, on_sample_warning, void_window=None, previous_orders=None, on_candidate_orders=None):
        assert business_date == DAY and void_directory == tmp_path / 'erp-void-exports'
        assert departments_to_collect == (department_name,)
        assert not config.live_submit_enabled
        on_candidate_orders({round_kind})
        if round_kind == 'void':
            assert previous_orders() == {'regular'}
            assert [point.isoformat() for point in void_window] == [
                '2026-11-30T11:00:00+08:00', '2026-12-01T11:00:00+08:00']
        calls.append((round_kind, clock[0]))
        on_sample_warning('empty', '2026-11-30')
        started[round_kind].set()
        assert finish.wait(10)
        on_department({'department': department_name, 'status': 'completed'})
        return {'group_capture_id': round_kind}

    def alert(session, day, reason, reused_date, job_id):
        warnings.append((day, reason, reused_date, session.get(Job, job_id).kind))
        if len(warnings) == 1:
            raise RuntimeError('synthetic outbox outage')

    monkeypatch.setattr(scheduled_departments, 'run_workflow', capture)
    monkeypatch.setattr(scheduled_departments.operation_alerts, 'enqueue_sample_alert', alert, raising=False)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            running = pool.submit(Worker(factory, service).run_forever, 0.01, stop=stop)
            try:
                assert started['regular'].wait(5)
                assert not started['void'].is_set()
                clock[0] = at(11)
                assert started['void'].wait(5)
                with factory() as session:
                    jobs = list(session.scalars(select(Job)))
                    assert {j.dedupe_key for j in jobs} == {f'daily:{DAY}', f'daily-void:{DAY}:1100'}
                    assert all(j.state == 'running' for j in jobs)
                    assert len({j.owner for j in jobs}) == 2
            finally:
                stop.set()
                finish.set()
            running.result(timeout=10)
        assert calls == [('regular', at(5, 30)), ('void', at(11))]
        assert warnings == [(DAY, 'empty', '2026-11-30', k) for k in ('run', ERP_VOID_RUN)]
        with factory() as session:
            jobs = list(session.scalars(select(Job)))
            assert {j.payload['group_capture_id'] for j in jobs} == {'regular', 'void'}
            assert all(j.state == 'done' and j.payload['empty_departments'] == [department_name] for j in jobs)
    finally:
        engine.dispose()


@pytest.mark.parametrize('mode,enabled,hour', [('file', True, 18), ('demo', True, 18), ('live', False, 18),
                                                ('live', True, 4), ('live', True, 10)])
def test_void_lane_only_schedules_enabled_live_rounds_from_eleven(tmp_path, mode, enabled, hour):
    engine, factory, service = setup(tmp_path)
    service.adapter = SimpleNamespace(mode=mode)
    update_settings(factory, {'schedule_enabled': enabled})
    Worker(factory, service, void_lane=True).tick(at(hour, 59))
    with factory() as session:
        assert session.scalar(select(Job.id)) is None
    engine.dispose()


def test_each_heartbeat_renews_only_its_own_job_and_lease(tmp_path, monkeypatch):
    engine, factory, service = setup(tmp_path)
    regular = Worker(factory, service)
    void = Worker(factory, service, void_lane=True)
    for owner in (regular, void):
        assert owner.acquire(100)
    vid = enqueue(factory, ERP_VOID_RUN, {'date': str(DAY)})
    manual = enqueue(factory, 'run', {})
    assert claim_job(factory, regular.owner, 100).id == manual
    assert claim_job(factory, void.owner, 100, void_lane=True).id == vid
    regular.current_job, void.current_job = manual, vid
    monkeypatch.setattr(worker_module, 'time', SimpleNamespace(time=lambda: 150))
    void.heartbeat()
    with factory() as session:
        assert session.get(Job, manual).lease_until == session.get(WorkerLease, 'worker').expires == 220
        assert session.get(Job, vid).lease_until == session.get(WorkerLease, 'worker-void').expires == 270
    assert not Worker(factory, service, void_lane=True).acquire(260)
    assert Worker(factory, service).acquire(260)
    engine.dispose()


def test_void_restart_resumes_its_own_batch_and_regular_shares_target_guard(department, monkeypatch):
    service, factory, prepared, transport, _, submitted = department
    day = prepared.day
    now = datetime.combine(day, time(18, 5), BEIJING).timestamp()
    void_id = enqueue(factory, ERP_VOID_RUN, {'date': str(day), 'void_hour': 11}, f'daily-void:{day}:1100')
    evening_id = enqueue(factory, ERP_VOID_RUN, {'date': str(day), 'void_hour': 18}, f'daily-void:{day}:1800')
    regular_id = enqueue(factory, 'run', {'date': str(day)}, f'daily:{day}')
    monkeypatch.setattr(scheduled_departments, 'ERP_DEPARTMENTS', (prepared.department,))
    monkeypatch.setattr('app.services.execution.PricingService._department_transport', lambda self: transport)
    old = Worker(factory, service, void_lane=True)
    assert old.acquire(now - 121)
    assert claim_job(factory, old.owner, now - 121, void_lane=True).id == void_id
    # Lost process: submission unknown, batch durable, no department checkpoint yet.
    batch_id = service.run_department_batch(void_id, prepared, round_id=void_id)
    captures = []

    def capture(config, *, on_department, round_kind, **kwargs):
        captures.append(round_kind)
        on_department({'department': prepared.department, 'status': 'completed', 'ready_prices': 1})
        return {}

    monkeypatch.setattr(scheduled_departments, 'run_workflow', capture)
    monkeypatch.setattr(erp_department_pricing, 'load_department_batch', lambda *args: prepared)
    Worker(factory, service).tick(now)
    resumed = Worker(factory, service, void_lane=True)
    resumed.tick(now)
    resumed.tick(now + 5)
    assert captures == ['regular', 'void']
    with factory() as session:
        void = session.get(Job, void_id)
        regular = session.get(Job, regular_id)
        assert void.state == regular.state == 'done'
        assert void.batch_id == batch_id != regular.batch_id
        assert void.payload['department_batches'] == {prepared.department: batch_id}
        assert regular.payload['department_batches'] == {prepared.department: regular.batch_id}
        evening = session.get(Job, evening_id)
        assert evening.state == 'done' and evening.batch_id not in (batch_id, regular.batch_id)
        assert {b.run_key for b in session.scalars(select(Batch))} == {
            department_batch_key(day, prepared.department, r) for r in (void_id, evening_id, None)}
        execution = session.scalars(select(Execution)).one()
        assert execution.state == 'unknown' and submitted == [execution.id]
        assert session.get(VariantGuard, execution.variant_id).execution_id == execution.id


def test_void_retry_across_midnight_is_cancelled_without_collection(tmp_path):
    engine, factory, service = setup(tmp_path)
    service.adapter = SimpleNamespace(mode='live')
    yesterday = DAY - timedelta(days=1)
    job_id = enqueue(factory, ERP_VOID_RUN, {'date': str(yesterday), 'void_hour': 18}, f'daily-void:{yesterday}:1800')
    Worker(factory, service, void_lane=True).tick(at(4))
    with factory() as session:
        assert session.get(Job, job_id).state == 'cancelled'
    assert service.calls == 0
    engine.dispose()


@pytest.mark.parametrize('ticks', [(at(4), at(11)-1, at(11), at(18)-1, at(18)), (at(19), at(19)+5)])
def test_void_slots_are_caught_up_once_per_day(tmp_path, monkeypatch, ticks):
    engine, factory, service = setup(tmp_path)
    service.adapter = SimpleNamespace(mode='live')
    update_settings(factory, {'schedule_enabled': True})
    calls = []
    monkeypatch.setattr(worker_module, 'run_daily_departments',
                        lambda service, job, day: calls.append((job.dedupe_key, job.payload['void_hour'])))
    worker = Worker(factory, service, void_lane=True)
    for tick in (*ticks, at(20)):
        worker.tick(tick)
        assert len(calls) == int(tick >= at(11))
    assert calls == [(f'daily-void:{DAY}:1100', 11)]
    with factory() as session:
        assert session.scalar(select(Job).where(Job.dedupe_key == f'daily-void:{DAY}:1800')) is None
    with factory() as session:
        assert all(job.state == 'done' for job in session.scalars(select(Job)))
    engine.dispose()


def test_void_dedup_uses_all_morning_attempts_and_only_same_day_scheduled_jobs(tmp_path):
    from app.adapters.base import SourceUnavailable
    from app.services.void_schedule import earlier_round_orders, record_round_orders

    engine, factory, _ = setup(tmp_path)
    def add(key, orders):
        jid = enqueue(factory, 'run', {'date': str(DAY)}, key)
        with factory() as session:
            job = session.get(Job, jid)
        if orders is not None:
            record_round_orders(tmp_path, job, orders)
        return job

    try:
        add('daily:2026-11-30', ['other-day'])
        add('manual', ['manual'])
        morning = add(f'daily:{DAY}', None)
        with pytest.raises(SourceUnavailable):
            earlier_round_orders(factory, tmp_path, DAY, 11)
        record_round_orders(tmp_path, morning, ['M1'])
        record_round_orders(tmp_path, morning, ['M2'])
        assert earlier_round_orders(factory, tmp_path, DAY, 11) == {'M1', 'M2'}
        add(f'daily-void:{DAY}:1100', ['M1', 'N'])
        assert earlier_round_orders(factory, tmp_path, DAY, 18) == {'M1', 'M2', 'N'}
    finally:
        engine.dispose()
