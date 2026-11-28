import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from sqlalchemy import select

from app.adapters.dingtalk import DingTalkClient
from app.db import create_database
from app.models import Notice
from app.services import notifications
from app.services.operation_alerts import enqueue_operation_alert
from app.services.store import BEIJING
from test_notifications import notices_context


@pytest.mark.parametrize('stage,reply,state,delay', [
    ('token', httpx.Response(503, headers={'Retry-After': '75'}), 'failed', 75),
    ('token', httpx.ReadTimeout('connection lost'), 'failed', 30),
    ('token', httpx.ReadError('connection lost'), 'failed', 30),
    ('token', httpx.RemoteProtocolError('disconnected'), 'failed', 30),
    ('token', httpx.Response(403), 'failed', None),
    ('token', httpx.Response(200, json={'code': 'invalidClientSecret'}), 'failed', None),
    ('send', httpx.ConnectError('offline'), 'failed', 30),
    ('send', httpx.ConnectTimeout('offline'), 'failed', 30),
    ('send', httpx.Response(429, text='rate limited', headers={'Retry-After': '42'}), 'failed', 42),
    ('send', httpx.Response(429, headers={'Retry-After': 'Tue, 14 Nov 2023 22:14:35 GMT'}), 'failed', 75),
    ('send', httpx.Response(429, headers={'Retry-After': 'invalid'}), 'failed', 30),
    ('send', httpx.Response(200, json={'flowControlledStaffIdList': ['seller']}), 'failed', 30),
    ('send', httpx.Response(200, json={'flowControlledStaffIdList': ['seller2']}), 'failed', None),
    ('send', httpx.Response(200, json={'invalidStaffIdList': ['seller']}), 'failed', None),
    ('send', httpx.Response(403, json={'code': 'forbidden'}), 'failed', None),
    ('send', httpx.Response(403, json={'flowControlledStaffIdList': ['seller']}), 'failed', None),
    ('send', httpx.Response(503), 'unknown', None),
    ('send', httpx.ReadTimeout('no response'), 'unknown', None),
    ('send', httpx.WriteError('send interrupted'), 'unknown', None),
])
def test_only_definitely_unsent_transient_failures_offer_a_retry(monkeypatch, stage, reply, state, delay):
    monkeypatch.setattr('app.adapters.dingtalk.time.time', lambda: 1_700_000_000)

    def handler(request):
        if stage == 'send' and request.url.path.endswith('/accessToken'):
            return httpx.Response(200, json={'accessToken': 'token'})
        assert request.url.path.endswith('/accessToken' if stage == 'token' else '/batchSend')
        if isinstance(reply, Exception):
            raise reply
        return reply

    client = DingTalkClient(SimpleNamespace(ding_client_id='c', ding_client_secret='s'),
                            transport=httpx.MockTransport(handler))
    try:
        result = client.send_notice('seller', 'title', 'summary', '')
        assert result['state'] == state
        assert result.get('retry_after_seconds') == delay
    finally:
        client.close()


@pytest.mark.parametrize('second_send,final_state', [
    ('accepted', 'read'), ('failed', 'failed'), ('unknown', 'unknown'),
])
def test_limited_notice_retries_once_after_restart_while_other_notices_send(
    notices_context, tmp_path, monkeypatch, second_send, final_state,
):
    factory, config = notices_context
    config.ding_enabled = True
    config.ding_alert_userid = 'admin-staff'
    now = datetime(2026, 11, 29, 9, tzinfo=BEIJING)
    monkeypatch.setattr(notifications, 'utcnow', lambda: now)
    notifications.enqueue_batch_notices(factory, 'b')
    now += timedelta(seconds=1)
    with factory.begin() as session:
        enqueue_operation_alert(session, 'worker_error', 'test', now)
    recipients = []

    def handler(request):
        if request.url.path.endswith('/accessToken'):
            return httpx.Response(200, json={'accessToken': 'token'})
        if request.url.path.endswith('/readStatus'):
            recipient = request.url.params['processQueryKey']
            return httpx.Response(200, json={'messageReadInfoList': [{'userId': recipient, 'readStatus': 'READ'}]})
        userid, = json.loads(request.content)['userIds']
        recipients.append(userid)
        if userid == 'ding-seller':
            if recipients.count(userid) == 1 or second_send == 'failed':
                return httpx.Response(429, headers={'Retry-After': '75'})
            if second_send == 'unknown':
                return httpx.Response(503)
        return httpx.Response(200, json={'processQueryKey': userid})

    monkeypatch.setattr(notifications, 'DingTalkClient', lambda cfg: DingTalkClient(cfg, httpx.MockTransport(handler)))
    notifications.dispatch_notices(factory, config)
    assert recipients == ['ding-seller', 'admin-staff']
    engine, restarted = create_database(f"sqlite:///{tmp_path / 'notices.db'}")
    try:
        with restarted() as session:
            row = session.scalars(select(Notice).where(Notice.recipient_id == 'seller')).one()
            notice_id = row.id
            assert row.delivery_state == 'pending'
        now += timedelta(seconds=74)
        notifications.dispatch_notices(restarted, config)
        assert recipients == ['ding-seller', 'admin-staff']
        now += timedelta(seconds=1)
        notifications.dispatch_notices(restarted, config)
        now += timedelta(minutes=5)
        notifications.dispatch_notices(restarted, config)
        notifications.dispatch_notices(restarted, config)
        assert recipients == ['ding-seller', 'admin-staff', 'ding-seller']
        with restarted() as session:
            row = session.get(Notice, notice_id)
            assert row.delivery_state == final_state
            sends = [entry['state'] for entry in row.delivery_evidence if entry['operation'] == 'send']
            assert sends == ['failed', second_send]
    finally:
        engine.dispose()


@pytest.mark.parametrize('result', [
    {'state': 'failed', 'error': '无效收件人'},
    {'state': 'unknown', 'error': '发送响应超时'},
])
def test_worker_preserves_a_permanent_failure_or_unknown_send(notices_context, monkeypatch, result):
    factory, config = notices_context
    config.ding_enabled = True
    now = datetime(2026, 11, 29, 9, tzinfo=BEIJING)
    monkeypatch.setattr(notifications, 'utcnow', lambda: now)
    send = Mock(return_value=result)
    monkeypatch.setattr(DingTalkClient, 'send_notice', send)
    notifications.enqueue_batch_notices(factory, 'b')
    notifications.dispatch_notices(factory, config)
    now += timedelta(minutes=5)
    notifications.dispatch_notices(factory, config)

    assert send.call_count == 1
    with factory() as session:
        assert session.scalars(select(Notice.delivery_state)).one() == result['state']
