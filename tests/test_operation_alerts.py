from datetime import datetime, timedelta, timezone
from threading import Event
from unittest.mock import Mock

import pytest
from sqlalchemy import select

from app.adapters.base import SourceUnavailable
from app.adapters.dingtalk import DingTalkClient
from app.config import Settings
from app.db import Base, create_database
from app.models import Job, Notice
from app.services.notifications import dispatch_notices
from app.services.operation_alerts import enqueue_operation_alert, enqueue_sample_alert, operation_card, watch_operations
from app.services.store import claim_job, enqueue, update_settings
from app.worker import Worker


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    engine, factory = create_database(f'sqlite:///{tmp_path / "alerts.db"}')
    Base.metadata.create_all(engine)
    config = Settings(_env_file=None, runtime_dir=tmp_path, ding_enabled=True,
                      ding_client_id='robot', ding_client_secret='secret', ding_alert_userid='only-admin')
    send = Mock(return_value={'state': 'unknown'})
    monkeypatch.setattr(DingTalkClient, 'send_notice', send)
    yield factory, config, send
    engine.dispose()


def test_missing_daily_at_eight_is_deduped_and_goes_only_to_admin(runtime, monkeypatch):
    factory, config, send = runtime
    now = datetime(2026, 11, 26, 0, tzinfo=timezone.utc)
    monkeypatch.setattr('app.services.notifications.utcnow', lambda: now)
    dispatch_notices(factory, config)
    send.assert_not_called()
    update_settings(factory, {'schedule_enabled': True})
    now -= timedelta(seconds=1)
    dispatch_notices(factory, config)
    send.assert_not_called()
    now += timedelta(seconds=1)
    dispatch_notices(factory, config)
    dispatch_notices(factory, config)
    send.assert_called_once()
    userid, title, text, _ = send.call_args.args
    assert userid == 'only-admin' and title == '亏损提价运行告警' and '未看到任务入队' in text
    with factory() as session:
        notice = session.scalars(select(Notice)).one()
        assert notice.batch_id is None and notice.recipient_id == 'admin'
        assert notice.delivery_state == 'unknown' and notice.summary['code'] == 'daily_missing'


def test_watch_operations_distinguishes_long_running_expired_and_not_started(runtime):
    factory, _, _ = runtime
    now = datetime(2026, 11, 26, 0, tzinfo=timezone.utc)
    running = enqueue(factory, 'run', {})
    expired = enqueue(factory, 'run', {})
    for _ in range(2):
        claim_job(factory, 'worker', (now - timedelta(minutes=70)).timestamp())
    waiting = enqueue(factory, 'run', {'date': '2026-11-26'}, 'daily:2026-11-26')
    update_settings(factory, {'schedule_enabled': True})
    with factory.begin() as session:
        session.get(Job, running).lease_until = now.timestamp() + 120
    watch_operations(factory, now)
    watch_operations(factory, now + timedelta(seconds=5))
    with factory() as session:
        assert {n.summary['code']: n.summary['job_id'] for n in session.scalars(select(Notice))} == {
            'stalled': running, 'interrupted': expired, 'daily_queued': waiting,
        }
        assert session.get(Job, running).state == 'running'
        assert session.get(Job, expired).state == 'running'
        assert session.get(Job, waiting).state == 'queued'


@pytest.mark.parametrize('mode', ['live', 'file'])
def test_worker_alerts_preserve_source_retry_and_final_failure(runtime, mode):
    factory, config, _ = runtime
    config.adapter_mode = mode
    class Service:
        def reconcile(self):
            pass
        def run_batch(self, job_id):
            if not self.ready:
                raise SourceUnavailable('do not send raw response')
            raise RuntimeError('do not send raw response')
    service = Service()
    service.config = config
    service.ready = False
    worker = Worker(factory, service)
    job_id = enqueue(factory, 'run', {})
    worker.tick(100)
    worker.tick(401)
    with factory() as session:
        assert session.get(Job, job_id).state == 'queued'
    service.ready = True
    worker.tick(702)
    with factory() as session:
        assert session.get(Job, job_id).state == 'failed'
        assert sorted(n.summary['code'] for n in session.scalars(select(Notice))) == (
            ['job_failed', 'source_waiting'] if mode == 'live' else [])


def test_operation_sends_before_eight_and_never_falls_back_to_sales(runtime, monkeypatch):
    factory, config, send = runtime
    now = datetime(2026, 11, 25, 23, 59, tzinfo=timezone.utc)
    monkeypatch.setattr('app.services.notifications.utcnow', lambda: now)
    with factory.begin() as session:
        enqueue_operation_alert(session, 'archive_failed', 'job', now, job_id='job')
    config.adapter_mode = 'file'
    dispatch_notices(factory, config)
    config.adapter_mode = 'live'
    config.ding_alert_userid = ''
    dispatch_notices(factory, config)
    send.assert_not_called()
    with factory() as session:
        notice = session.scalars(select(Notice)).one()
        assert notice.delivery_state == 'pending' and '管理员' in notice.last_error
    config.ding_alert_userid = 'only-admin'
    dispatch_notices(factory, config)
    send.assert_called_once()
    assert send.call_args.args[0] == 'only-admin' and '钉盘' in send.call_args.args[2]


def test_daily_sample_alert_dedupes_new_blocks_without_overwriting_legacy_alert(runtime):
    factory, _, send = runtime
    with factory.begin() as session:
        enqueue_operation_alert(session, 'sample_list', '2026-11-25', datetime(2026, 11, 25, tzinfo=timezone.utc),
                                job_id='legacy-job', details={'day': '2026-11-25', 'reason': 'failed',
                                                             'reused_date': '2026-11-24'})
        enqueue_sample_alert(session, '2026-11-25', 'empty', 'first-job')
        enqueue_sample_alert(session, '2026-11-25', 'failed', 'duplicate-job')
    with factory() as session:
        notices = list(session.scalars(select(Notice)))
        assert len(notices) == 2
        assert all(n.recipient_id == 'admin' and n.delivery_state == 'pending' for n in notices)
        cards = {n.summary['job_id']: operation_card(n.summary) for n in notices}
        assert '沿用 2026-11-24' in cards['legacy-job']
        assert 'ERP 返回空名单' in cards['first-job'] and '本轮已阻断' in cards['first-job']
    send.assert_not_called()


@pytest.mark.parametrize('reason', ['empty', 'failed'])
def test_scheduled_sample_list_failure_blocks_collection_and_resumes_no_uploads(runtime, monkeypatch, reason):
    import json
    from contextlib import nullcontext
    from types import SimpleNamespace

    from app.models import Batch
    from app.services import erp_workflow, scheduled_departments
    from app.services.execution import PricingService
    from app.services.store import department_batch_key

    factory, config, send = runtime
    now = datetime(2026, 11, 25, 18, tzinfo=timezone.utc)  # 北京时间 11 月 26 日 02:00
    day = '2026-11-26'
    job_id = enqueue(factory, 'run', {'date': day}, f'daily:{day}')
    with factory.begin() as session:
        session.add(Batch(id='saved-batch', run_key=department_batch_key(day, scheduled_departments.ERP_DEPARTMENTS[0]),
                          business_date=day, mode='live', status='running', created_at=now.isoformat(), snapshot={}))

    def post(path, body):
        assert body['sampleOrder'] == '1'
        if reason == 'failed':
            if body['page'] == 2:
                raise SourceUnavailable('page unavailable')
            return {'pages': 2, 'records': [{'orderid': 'PARTIAL'}]}
        return {'pages': 0, 'records': []}

    def unexpected(*args, **kwargs):
        pytest.fail('样品名单失败后不应采集其它来源或提交价格')

    monkeypatch.setattr(erp_workflow, '_session', lambda settings: nullcontext((post, unexpected)))
    monkeypatch.setattr(erp_workflow, 'refresh_daily_fees', unexpected)
    monkeypatch.setattr(erp_workflow, 'capture_morning', unexpected)
    monkeypatch.setattr(PricingService, 'run_department_batch', unexpected)
    monkeypatch.setattr(PricingService, 'resume_department_batch', unexpected)
    monkeypatch.setattr('app.services.notifications.utcnow', lambda: now)
    worker = Worker(factory, SimpleNamespace(config=config, factory=factory, adapter=SimpleNamespace(mode='live')))
    worker.tick(now.timestamp())

    with factory() as session:
        job = session.get(Job, job_id)
        assert job.state == 'queued' and job.lease_until >= now.timestamp() + 300
        assert 'group_capture_id' not in job.payload
    manifest, = config.runtime_dir.glob('erp-workflows/*/result.json')
    result = json.loads(manifest.read_text())
    assert result['status'] == 'blocked' and result['sample_list_failure'] == reason
    assert not result['execution_allowed'] and result['ready_prices'] == 0 and result['departments'] == []

    dispatch_notices(factory, config)
    cards = [call.args for call in send.call_args_list if '本轮已阻断' in call.args[2]]
    assert len(cards) == 1
    userid, _, text, _ = cards[0]
    assert userid == 'only-admin' and day in text and job_id in text
    assert ('ERP 返回空名单' if reason == 'empty' else 'ERP 名单分页读取失败') in text


def test_notification_service_checks_operations_without_price_worker(runtime, monkeypatch):
    from types import SimpleNamespace
    from app.notification_worker import _serve

    factory, config, _ = runtime
    update_settings(factory, {'schedule_enabled': True})
    monkeypatch.setattr('app.services.notifications.utcnow', lambda: datetime(2026, 11, 26, 1, tzinfo=timezone.utc))
    stop = Event()
    _serve(factory, config, SimpleNamespace(is_set=stop.is_set, wait=lambda _: stop.set()))
    with factory() as session:
        assert session.scalar(select(Notice)).summary['code'] == 'daily_missing'
