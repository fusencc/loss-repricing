from datetime import datetime, timezone
import json

from app.config import Settings
from app.db import Base, create_database
from app.models import Job
from app.adapters.base import SourceUnavailable
from app.services.store import enqueue, update_settings
from app.worker import Worker
from test_erp_department_pricing import department_artifact  # noqa: F401


class FakeService:
    calls = 0
    ready = True
    def run_batch(self, run_key):
        self.calls += 1
        if not self.ready:
            raise SourceUnavailable("当日汇率尚未更新")
        return "batch-result"
    def reconcile(self):
        pass


def setup(tmp_path):
    engine, factory = create_database(f"sqlite:///{tmp_path/'worker.db'}")
    Base.metadata.create_all(engine)
    return engine, factory, FakeService()


def test_job_completes_and_schedule_creates_only_one_daily_job(tmp_path):
    engine, factory, service = setup(tmp_path)
    update_settings(factory, {"schedule_enabled": True})
    worker = Worker(factory, service)
    now = datetime(2026, 11, 4, 22, 0, tzinfo=timezone.utc).timestamp()
    worker.tick(now)
    worker.tick(now + 5)
    assert service.calls == 1
    with factory() as session:
        assert session.query(Job).count() == 1
        assert session.query(Job).first().state == "done"
    engine.dispose()


def test_live_worker_starts_only_the_regular_loop(tmp_path, monkeypatch):
    from types import SimpleNamespace

    engine, factory, service = setup(tmp_path)
    service.adapter = SimpleNamespace(mode='live')
    worker = Worker(factory, service)
    loops = []
    monkeypatch.setattr(Worker, '_run_loop', lambda current, *_: loops.append(current))
    try:
        worker.run_forever()
        assert loops == [worker]
    finally:
        engine.dispose()


def test_schedule_starts_at_beijing_two(tmp_path):
    engine, factory, service = setup(tmp_path)
    update_settings(factory, {"schedule_enabled": True})
    worker = Worker(factory, service)
    before = datetime(2026, 11, 4, 17, 59, 59, tzinfo=timezone.utc).timestamp()
    worker.tick(before)
    assert service.calls == 0
    with factory() as session:
        assert session.query(Job).count() == 0
    worker.tick(before + 1)
    worker.tick(before + 6)
    assert service.calls == 1
    with factory() as session:
        job = session.query(Job).one()
        assert job.dedupe_key == "daily:2026-11-05"
        assert job.state == "done"
    engine.dispose()


def test_schedule_disabled_at_beijing_two(tmp_path):
    engine, factory, service = setup(tmp_path)
    update_settings(factory, {"schedule_enabled": False})
    worker = Worker(factory, service)
    worker.tick(datetime(2026, 11, 4, 18, 0, tzinfo=timezone.utc).timestamp())
    assert service.calls == 0
    with factory() as session:
        assert session.query(Job).count() == 0
    engine.dispose()


def test_not_ready_retries_after_five_minutes_without_marking_success(tmp_path):
    engine, factory, service = setup(tmp_path)
    service.ready = False
    job_id = enqueue(factory, "run", {})
    worker = Worker(factory, service)
    worker.tick(100)
    worker.tick(101)
    assert service.calls == 1
    with factory() as session:
        assert session.get(Job, job_id).state == "queued"
    service.ready = True
    worker.tick(401)
    assert service.calls == 2
    with factory() as session:
        assert session.get(Job, job_id).state == "done"
    engine.dispose()


def test_second_worker_cannot_consume_while_leader_alive(tmp_path):
    engine, factory, service = setup(tmp_path)
    worker_a, worker_b = Worker(factory, service), Worker(factory, service)
    worker_a.tick(100)
    enqueue(factory, "run", {})
    worker_b.tick(101)
    assert service.calls == 0
    worker_b.tick(300)
    assert service.calls == 1
    engine.dispose()


def test_slow_source_failure_waits_five_minutes_from_failure(tmp_path, monkeypatch):
    engine, factory, service = setup(tmp_path)
    elapsed = [0]
    reconciles = []
    monkeypatch.setattr("app.worker.time.monotonic", lambda: elapsed[0])
    monkeypatch.setattr(service, "reconcile", lambda: reconciles.append(True))
    original = service.run_batch
    def slow_source(run_key):
        if not service.ready:
            elapsed[0] += 360
        return original(run_key)
    service.run_batch = slow_source
    service.ready = False
    job_id = enqueue(factory, "run", {})
    worker = Worker(factory, service)
    worker.tick(100)
    with factory() as session:
        job = session.get(Job, job_id)
        assert job.state == "queued" and job.lease_until == 760
    service.ready = True
    worker.tick(461)
    worker.tick(759)
    assert service.calls == 1 and reconciles == []
    worker.tick(760)
    assert service.calls == 2
    with factory() as session:
        assert session.get(Job, job_id).state == "done"
    engine.dispose()


def test_ready_job_runs_before_slow_reconciliation_and_rounds_do_not_repeat_immediately(tmp_path, monkeypatch):
    engine, factory, service = setup(tmp_path)
    clock = [100]
    timeline = []
    monkeypatch.setattr('app.worker.time.monotonic', lambda: clock[0])

    def reconcile():
        timeline.append(('reconcile', clock[0]))
        clock[0] += 70

    monkeypatch.setattr(service, 'reconcile', reconcile)
    monkeypatch.setattr(service, 'run_batch', lambda _: timeline.append(('run', clock[0])))
    try:
        worker = Worker(factory, service)
        for now in (100, 175, 230):
            clock[0] = now
            enqueue(factory, 'run', {})
            worker.tick(now)
        assert timeline == [('run', 100), ('run', 175), ('run', 230)]
    finally:
        engine.dispose()


def test_expired_daily_retry_does_not_process_the_new_business_day(tmp_path):
    engine, factory, service = setup(tmp_path)
    yesterday = enqueue(factory, "run", {"date": "2026-11-05"}, "daily:2026-11-05")
    update_settings(factory, {"schedule_enabled": True})
    worker = Worker(factory, service)
    morning = datetime(2026, 11, 6, 1, 0, tzinfo=timezone.utc).timestamp()
    worker.tick(morning)
    worker.tick(morning + 5)
    assert service.calls == 1
    with factory() as session:
        assert session.get(Job, yesterday).state == "cancelled"
        assert session.query(Job).filter_by(dedupe_key="daily:2026-11-06").one().state == "done"
    engine.dispose()


def test_interrupted_daily_job_is_not_marked_done(tmp_path, monkeypatch):
    import pytest

    engine, factory, service = setup(tmp_path)
    service.config = Settings(_env_file=None, runtime_dir=tmp_path, ding_tk_morning_log_folder='own')
    update_settings(factory, {'schedule_enabled': True})
    now = datetime(2026, 11, 4, 22, 0, tzinfo=timezone.utc).timestamp()
    monkeypatch.setattr(service, 'run_batch', lambda _: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        Worker(factory, service).tick(now)
    with factory() as session:
        job = session.query(Job).one()
        assert job.state == 'running' and not job.payload.get('archive_pending')
    engine.dispose()


def test_former_roster_day_does_not_override_disabled_schedule(tmp_path):
    engine, factory, service = setup(tmp_path)
    service.config = Settings(_env_file=None, runtime_dir=tmp_path, coordination_required=False)
    worker = Worker(factory, service)
    for hour in (23, 1):
        day = 25 if hour == 23 else 26
        worker.tick(datetime(2026, 11, day, hour, tzinfo=timezone.utc).timestamp())
    assert service.calls == 0
    with factory() as session:
        assert session.query(Job).count() == 0
    engine.dispose()


def test_former_roster_day_uses_regular_schedule_and_batch(tmp_path, monkeypatch):
    engine, factory, service = setup(tmp_path)
    service.config = Settings(_env_file=None, runtime_dir=tmp_path, coordination_required=False,
                              ding_tk_morning_log_folder='test')
    update_settings(factory, {'schedule_enabled': True})
    written_days = []
    def write_log(worker, config, day):
        assert service.calls == 1
        written_days.append(day.isoformat())
    monkeypatch.setattr(Worker, '_publish_log', write_log)
    worker = Worker(factory, service)
    worker.tick(datetime(2026, 11, 25, 17, tzinfo=timezone.utc).timestamp())
    assert service.calls == 0
    assert written_days == []
    worker.tick(datetime(2026, 11, 26, 1, tzinfo=timezone.utc).timestamp())
    assert service.calls == 1
    assert written_days == ['2026-11-26']
    with factory() as session:
        job = session.query(Job).one()
        assert job.state == 'done' and job.batch_id == 'batch-result'
    engine.dispose()


def test_retired_roster_resume_cannot_become_regular_price_submission(tmp_path):
    engine, factory, service = setup(tmp_path)
    job_id = enqueue(factory, 'run', {'date': '2026-11-26', 'resume_roster_workflow': 'a' * 32},
                     'daily:2026-11-26')
    Worker(factory, service).tick(datetime(2026, 11, 26, 1, tzinfo=timezone.utc).timestamp())
    assert service.calls == 0
    with factory() as session:
        assert session.get(Job, job_id).state == 'cancelled'
    engine.dispose()


def test_daily_live_job_runs_department_capture_instead_of_http_contract(tmp_path, monkeypatch):
    from types import SimpleNamespace

    engine, factory, service = setup(tmp_path)
    service.config = Settings(_env_file=None, runtime_dir=tmp_path)
    service.adapter = SimpleNamespace(mode='live')
    calls = []
    def departments(pricing, job, day):
        calls.append((pricing, job.id, day.isoformat()))
        return 'department-batch'
    monkeypatch.setattr('app.worker.run_daily_departments', departments, raising=False)
    monkeypatch.setattr(Worker, '_publish_log', lambda *args, **kwargs: None)
    update_settings(factory, {'schedule_enabled': True})
    Worker(factory, service).tick(datetime(2026, 11, 26, 22, 0, tzinfo=timezone.utc).timestamp())
    with factory() as session:
        job = session.query(Job).one()
        assert calls == [(service, job.id, '2026-11-27')]
        assert job.state == 'done' and job.batch_id == 'department-batch'
    assert service.calls == 0
    engine.dispose()


def test_daily_capture_keeps_completed_department_when_another_needs_retry(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from app.services import scheduled_departments

    engine, factory, service = setup(tmp_path)
    service.config = Settings(_env_file=None, runtime_dir=tmp_path, live_submit_enabled=True)
    service.factory = factory
    service.adapter = SimpleNamespace(mode='live')
    saved = []
    def capture(config, *, on_department, departments_to_collect, **kwargs):
        assert 'Tiktok五部' in departments_to_collect
        on_department({"department":"Tiktok五部","status":"completed"})
        assert not config.live_submit_enabled
        return {'group_capture_id': 'parent', 'departments': [
            {'department': 'Tiktok一部', 'status': 'failed'},
            {'department': 'Tiktok五部', 'status': 'completed'},
        ]}
    def execute(job_id, prepared, *, round_id=None):
        assert round_id is None
        saved.append(prepared)
        return 'batch-5'
    service.run_department_batch = execute
    service.close = lambda: None
    monkeypatch.setattr('app.services.execution.PricingService', lambda *args: service)
    monkeypatch.setattr(scheduled_departments, 'run_workflow', capture)
    monkeypatch.setattr('app.services.erp_department_pricing.load_department_batch',
                        lambda folder, day, scope: scope['department'])
    update_settings(factory, {'schedule_enabled': True})
    Worker(factory, service).tick(datetime(2026, 11, 26, 22, tzinfo=timezone.utc).timestamp())
    with factory() as session:
        job = session.query(Job).one()
        assert job.state == 'queued'
        assert job.payload['department_batches'] == {'Tiktok五部': 'batch-5'}
    assert saved == ['Tiktok五部']
    engine.dispose()


def test_daily_capture_retries_when_fx_is_unavailable(tmp_path, monkeypatch, department_artifact):
    from types import SimpleNamespace

    from app.services import scheduled_departments
    from app.services.execution import PricingService
    from app.services.erp_workflow import _prepare_evaluation

    path, report, scope, day = department_artifact
    path.write_text(json.dumps({key: value for key, value in report.items() if key != '_snapshot'}),
                    encoding='utf-8')
    department = scope['department']
    empty = 'Tiktok五部'
    incomplete = 'Tiktok十二部'
    engine, factory, service = setup(tmp_path)
    service.config = Settings(_env_file=None, runtime_dir=tmp_path)
    service.factory = factory
    service.adapter = SimpleNamespace(mode='live')
    attempts = []
    submitted = []
    fx_available = False

    def capture(config, *, on_department, departments_to_collect, **kwargs):
        attempts.append(departments_to_collect)
        for name in (empty, incomplete):
            if name in departments_to_collect:
                capture = {'department': name, 'capture_id': 'no-orders',
                           'groups': [{'candidate_order_ids': []}], 'capture_complete': name == empty or fx_available}
                evaluate = _prepare_evaluation(config, capture, replay=False)
                on_department(evaluate())
        if fx_available:
            on_department(dict(scope, status='completed', fx_status='saved', ready_prices=2))
        else:
            on_department(dict(scope, status='blocked', fx_status='unavailable', ready_prices=0))
        return {'group_capture_id': scope['capture_id']}

    def execute(self, job_id, prepared, *, round_id=None):
        assert round_id is None
        submitted.append(prepared.department)
        return 'department-batch'

    monkeypatch.setattr(scheduled_departments, 'ERP_DEPARTMENTS', (department, empty, incomplete))
    monkeypatch.setattr(scheduled_departments, 'run_workflow', capture)
    monkeypatch.setattr(PricingService, 'run_department_batch', execute)
    job_id = enqueue(factory, 'run', {'date': day.isoformat()}, f'daily:{day.isoformat()}')
    worker = Worker(factory, service)
    now = datetime(day.year, day.month, day.day, 1, tzinfo=timezone.utc).timestamp()
    worker.tick(now)
    with factory() as session:
        job = session.get(Job, job_id)
        assert job.state == 'queued'
        assert job.payload['empty_departments'] == [empty]
        retry_at = job.lease_until
    assert submitted == [] and retry_at >= now + 300

    fx_available = True
    path.write_text(json.dumps(report), encoding='utf-8')
    worker.tick(retry_at - 1)
    assert attempts == [(department, empty, incomplete)]
    worker.tick(retry_at)
    assert attempts == [(department, empty, incomplete), (department, incomplete)]
    assert submitted == [department]
    with factory() as session:
        job = session.get(Job, job_id)
        assert job.state == 'done' and job.batch_id == 'department-batch'
        assert set(job.payload['empty_departments']) == {empty, incomplete}
    engine.dispose()
