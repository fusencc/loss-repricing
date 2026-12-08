"""销售系统账号复用登录及提价记录（列表/摘要/实时推送）数据权限隔离测试。"""
import asyncio
import json
import logging

import httpx
import pytest
from fastapi.testclient import TestClient

from app.adapters.sales_auth import (
    SalesAuthUnavailable,
    SalesCredentialsInvalid,
    SalesUserProfile,
    authenticate_sales_user,
)
from app.config import Settings
from app.main import create_app
from app.models import Batch, Item, Ownership, UserAccount
from app.services.coordination import Principal, scope_key
from app.services.records_stream import record_events, records_payload


def _key(index, shop_prefix='SHOP'):
    return {
        'platform': 'tiktok',
        'shop_id': f'{shop_prefix}-{index}',
        'site': 'MY',
        'product_id': f'P-{index}',
        'item_id': f'ITEM-{index}',
        'sku': f'SKU-{index}',
        'warehouse': 'local',
    }


def test_authenticate_sales_user_success_and_privacy(caplog):
    calls = []

    def handler(request):
        calls.append((request.method, request.url.path))
        if request.url.path == '/Api/api-auth/oauth/user/token':
            assert request.headers['client_id'] == 'webApp'
            assert request.headers['client_secret'] == 'webApp'
            assert request.content == b'username=mock-admin-login&password=secret-sales-password'
            return httpx.Response(200, json={
                'access_token': 'private-access-token',
                'token_type': 'bearer',
                'expires_in': 180000,
                'refresh_token': 'private-refresh-token',
            })
        if request.url.path == '/Api/api-user/users/current':
            assert request.headers['Authorization'] == 'Bearer private-access-token'
            return httpx.Response(200, json={
                'id': 87001,
                'username': '常福生',
                'nickname': '常福生',
                'phone': 'mock-admin-login',
                'enabled': True,
                'deptname': 'Tiktok一部',
                'erpUserName': None,
            })
        raise AssertionError(f'unexpected path: {request.url.path}')

    with caplog.at_level(logging.DEBUG), httpx.Client(transport=httpx.MockTransport(handler)) as http:
        profile = authenticate_sales_user(
            'https://sales.example.test',
            'mock-admin-login',
            'secret-sales-password',
            client=http,
        )
    assert profile == SalesUserProfile(
        sales_user_id='87001',
        display_name='常福生',
        sales_username='常福生',
        phone='mock-admin-login',
        department='Tiktok一部',
    )
    assert calls == [
        ('POST', '/Api/api-auth/oauth/user/token'),
        ('GET', '/Api/api-user/users/current'),
    ]
    for secret in ('secret-sales-password', 'private-access-token', 'private-refresh-token'):
        assert secret not in caplog.text


@pytest.mark.parametrize('origin', ['', 'http://sales.example.test', 'https://user@sales.example.test'])
def test_employee_password_requires_https_origin(origin):
    def unexpected_request(request):
        pytest.fail('无效认证地址不能收到密码')

    with httpx.Client(transport=httpx.MockTransport(unexpected_request)) as http:
        with pytest.raises(SalesAuthUnavailable):
            authenticate_sales_user(origin, 'mock-login', 'mock-password', client=http)


def test_authenticate_sales_user_errors():
    def bad_password(request):
        return httpx.Response(400, json={'resp_code': 400, 'resp_msg': 'bad credentials'})

    with httpx.Client(transport=httpx.MockTransport(bad_password)) as http:
        with pytest.raises(SalesCredentialsInvalid):
            authenticate_sales_user('https://sales.example.test', 'mock-admin-login', 'wrong', client=http)

    def disabled_user(request):
        if request.url.path.endswith('/token'):
            return httpx.Response(200, json={'access_token': 'tok', 'expires_in': 100})
        return httpx.Response(200, json={'id': 1, 'username': '禁用销售', 'enabled': False})

    with httpx.Client(transport=httpx.MockTransport(disabled_user)) as http:
        with pytest.raises(SalesCredentialsInvalid):
            authenticate_sales_user('https://sales.example.test', 'mock-admin-login', 'ok', client=http)

    def upstream_down(request):
        raise httpx.ConnectError('network down', request=request)

    with httpx.Client(transport=httpx.MockTransport(upstream_down)) as http:
        with pytest.raises(SalesAuthUnavailable):
            authenticate_sales_user('https://sales.example.test', 'mock-admin-login', 'ok', client=http)


@pytest.fixture
def isolated_app(tmp_path):
    cfg = Settings(
        database_url=f"sqlite:///{tmp_path / 'sales-isolation.db'}",
        runtime_dir=tmp_path,
        admin_password='admin-secret-password',
        sales_user_ids={'常福生': '87001', '桂露': '20001'},
        session_secret='test-session-secret-32-characters-long',
        _env_file=None,
    )
    app = create_app(cfg)
    with app.state.factory.begin() as session:
        # 1. ERP department batch with two different salespeople: 常福生 and 桂露
        session.add(Batch(
            id='b-dept',
            run_key='erp-department:2026-12-08:Tiktok一部',
            business_date='2026-12-08',
            mode='live',
            status='completed',
            created_at='2026-12-08T01:00:00+00:00',
            snapshot={},
            summary={},
        ))
        # 2. ERP roster batch with scope_issues for 桂露 and 常福生
        session.add(Batch(
            id='b-roster-guilu',
            run_key='erp-roster:job1:history:桂露:2026-12-08',
            business_date='2026-12-08',
            mode='live',
            status='completed',
            created_at='2026-12-08T01:10:00+00:00',
            snapshot={
                'source_versions': {'erp_roster_salesperson': '桂露', 'erp_roster_department': 'Tiktok一部'},
                'erp_roster_filter_log': {
                    'capture_complete': False,
                    'department': 'Tiktok一部',
                    'salesperson': '桂露',
                    'capture_id': 'cap-guilu',
                },
            },
            summary={},
        ))
        session.add(Batch(
            id='b-roster-chang',
            run_key='erp-roster:job2:history:常福生:2026-12-08',
            business_date='2026-12-08',
            mode='live',
            status='completed',
            created_at='2026-12-08T01:11:00+00:00',
            snapshot={
                'source_versions': {'erp_roster_salesperson': '常福生', 'erp_roster_department': 'Tiktok一部'},
                'erp_roster_filter_log': {
                    'capture_complete': False,
                    'department': 'Tiktok一部',
                    'salesperson': '常福生',
                    'capture_id': 'cap-chang',
                },
            },
            summary={},
        ))
        # 3. Demo batch for Ownership-based isolation (including duplicate display_name and unassigned)
        session.add(Batch(
            id='b-own',
            run_key='own-1',
            business_date='2026-12-08',
            mode='demo',
            status='completed',
            created_at='2026-12-08T01:20:00+00:00',
            snapshot={},
            summary={},
        ))
        session.flush()

        # Item for 常福生 (ERP department)
        session.add(Item(
            id='item-chang',
            batch_id='b-dept',
            variant_id='v-chang',
            key=_key(1),
            status='已提价',
            phase='done',
            reason='提价完成',
            decision={
                'current_actual': '10.00',
                'target_actual': '12.00',
                'upload_price': '12.00',
                'trace': {
                    'station_currency': 'MYR',
                    'erp_department': {'department': 'Tiktok一部', 'salesperson': '常福生', 'shop_name': '常福生店铺'},
                    'online_rows': [{'key': _key(1), 'profit_check': {'department': 'Tiktok一部'}}],
                },
            },
            updated_at='2026-12-08T02:00:00+00:00',
        ))
        # Item for 桂露 (ERP department)
        session.add(Item(
            id='item-guilu',
            batch_id='b-dept',
            variant_id='v-guilu',
            key=_key(2),
            status='待处理',
            phase='blocked',
            reason='待核对',
            decision={
                'current_actual': '20.00',
                'target_actual': '25.00',
                'upload_price': '25.00',
                'trace': {
                    'station_currency': 'MYR',
                    'erp_department': {'department': 'Tiktok一部', 'salesperson': '桂露', 'shop_name': '桂露店铺'},
                    'online_rows': [{'key': _key(2), 'profit_check': {'department': 'Tiktok一部'}}],
                },
            },
            updated_at='2026-12-08T02:01:00+00:00',
        ))
        # Unassigned item in Tiktok一部
        session.add(Item(
            id='item-unassigned',
            batch_id='b-own',
            variant_id='v-unassigned',
            key=_key(3),
            status='待处理',
            phase='blocked',
            reason='未分配',
            decision={'trace': {'online_rows': [{'key': _key(3), 'profit_check': {'department': 'Tiktok一部'}}]}},
            updated_at='2026-12-08T02:02:00+00:00',
        ))
        # Two different Ownership users with the SAME display_name
        for uid in ('sales-sso:101', 'sales-sso:102'):
            session.add(UserAccount(
                id=uid,
                username=uid,
                display_name='同名销售',
                role='sales',
                active=True,
                password_hash='',
                session_version=1,
                created_at='2026-12-08T00:00:00+00:00',
                updated_at='2026-12-08T00:00:00+00:00',
            ))
        for idx, uid in ((4, 'sales-sso:101'), (5, 'sales-sso:102')):
            k = _key(idx)
            session.add(Ownership(
                id=f'own-{idx}',
                scope_key=scope_key(k['platform'], k['shop_id'], k['site']),
                platform=k['platform'],
                shop_id=k['shop_id'],
                site=k['site'],
                owner_id=uid,
                autonomous=False,
            ))
            session.add(Item(
                id=f'item-dup-{idx}',
                batch_id='b-own',
                variant_id=f'v-dup-{idx}',
                key=k,
                status='已提价',
                phase='done',
                reason='同名隔离测试',
                decision={'trace': {'online_rows': [{'key': k, 'profit_check': {'department': 'Tiktok五部'}}]}},
                updated_at=f'2026-12-08T02:0{idx}:00+00:00',
            ))
    return app


def test_sales_login_auto_provisions_and_isolates_records_summary_and_stream(isolated_app, monkeypatch):
    sales_calls = []

    def fake_sales_auth(origin, username, password):
        sales_calls.append(username)
        if (username, password) == ('mock-admin-login', 'mock-admin-password'):
            return SalesUserProfile(
                sales_user_id='87001',
                display_name='常福生',
                sales_username='常福生',
                phone='mock-admin-login',
                department='Tiktok一部',
            )
        if (username, password) == ('guilu-phone', 'guilu-pass'):
            return SalesUserProfile(
                sales_user_id='20001',
                display_name='桂露',
                sales_username='桂露',
                phone='guilu-phone',
                department='Tiktok一部',
            )
        if (username, password) == ('dup101', 'pass101'):
            return SalesUserProfile(
                sales_user_id='101',
                display_name='同名销售',
                sales_username='同名销售',
            )
        raise SalesCredentialsInvalid('账号或密码不正确')

    monkeypatch.setattr('app.api.routes.authenticate_sales_user', fake_sales_auth)

    async def one_frame(request, read_payload, initial):
        yield f'data: {initial}\n\n'

    monkeypatch.setattr('app.services.records_stream.record_events', one_frame)

    with TestClient(isolated_app) as admin_client, TestClient(isolated_app) as sales_admin_client, TestClient(isolated_app) as sales_client, TestClient(isolated_app) as dup_client:
        # 1. Admin wrong password must NEVER call external sales auth
        assert admin_client.post('/api/auth/login', json={'username': 'admin', 'password': 'wrong'}).status_code == 401
        assert sales_calls == []

        # 2. Local admin login succeeds and sees ALL records, summaries, and stream
        assert admin_client.post('/api/auth/login', json={'username': 'admin', 'password': 'admin-secret-password'}).status_code == 200
        admin_records = admin_client.get('/api/records', params={'department': 'department:Tiktok一部'}).json()
        assert {r['id'] for r in admin_records['items']} == {'item-chang', 'item-guilu', 'item-unassigned'}
        assert {issue['salesperson'] for issue in admin_records['scope_issues']} == {'常福生', '桂露'}
        admin_summary = admin_client.get('/api/records/summary', params={'department': 'department:Tiktok一部'}).json()
        assert {s['name'] for s in admin_summary['sellers']} == {'常福生', '桂露', '待分配'}
        admin_stream = json.loads(
            admin_client.get('/api/records/stream', params={'department': 'department:Tiktok一部'}).text.removeprefix('data: ')
        )
        assert {s['name'] for s in admin_stream['sellers']} == {'常福生', '桂露', '待分配'}

        # 3. Whitelisted admin (常福生) logs in via sales system -> gets role='admin' and sees ALL records
        sa_login = sales_admin_client.post('/api/auth/login', json={'username': 'mock-admin-login', 'password': 'mock-admin-password'})
        assert sa_login.status_code == 200
        sa_me = sa_login.json()
        assert sa_me['id'] == 'sales-sso:87001' and sa_me['display_name'] == '常福生'
        assert sa_me['role'] == 'admin' and sa_me['can_correct'] is True
        sa_records = sales_admin_client.get('/api/records', params={'department': 'department:Tiktok一部'}).json()
        assert {r['id'] for r in sa_records['items']} == {'item-chang', 'item-guilu', 'item-unassigned'}

        # 4. Non-whitelisted salesperson (桂露) logs in directly with sales system credentials -> role='sales'
        login_resp = sales_client.post('/api/auth/login', json={'username': 'guilu-phone', 'password': 'guilu-pass'})
        assert login_resp.status_code == 200
        me = login_resp.json()
        assert me['id'] == 'sales-sso:20001'
        assert me['display_name'] == '桂露'
        assert me['role'] == 'sales' and me['can_correct'] is False

        # Verify local DB does NOT store the sales password
        with isolated_app.state.factory() as session:
            saved = session.get(UserAccount, 'sales-sso:20001')
            assert saved is not None and saved.password_hash == ''

        # 5. Records list isolation (including forged seller filter)
        sales_records = sales_client.get('/api/records', params={'department': 'department:Tiktok一部'}).json()
        assert [r['id'] for r in sales_records['items']] == ['item-guilu']
        assert [issue['salesperson'] for issue in sales_records['scope_issues']] == ['桂露']
        forged = sales_client.get('/api/records', params={
            'department': 'department:Tiktok一部',
            'seller': 'seller:erp:常福生',
        }).json()
        assert forged['items'] == [] and forged['total'] == 0
        forged_unassigned = sales_client.get('/api/records', params={
            'department': 'department:Tiktok一部',
            'seller': 'unassigned',
        }).json()
        assert forged_unassigned['items'] == [] and forged_unassigned['total'] == 0

        # 6. Summary & directory isolation (even immediately after admin populated the cache!)
        sales_summary = sales_client.get('/api/records/summary', params={'department': 'department:Tiktok一部'}).json()
        assert [s['name'] for s in sales_summary['sellers']] == ['桂露']
        assert sales_summary['total'] == 1
        assert sales_summary['unassigned_today'] is False
        sales_dir = sales_client.get('/api/records/summary', params={
            'department': 'department:Tiktok一部',
            'view': 'directory',
        }).json()
        assert [s['name'] for s in sales_dir['sellers']] == ['桂露']

        # 7. SSE stream isolation
        sales_stream = json.loads(
            sales_client.get('/api/records/stream', params={'department': 'department:Tiktok一部'}).text.removeprefix('data: ')
        )
        assert [s['name'] for s in sales_stream['sellers']] == ['桂露']
        assert sales_stream['total'] == 1

        # 8. Explicit ownership distinguishes two accounts with the same display name.
        assert dup_client.post('/api/auth/login', json={'username': 'dup101', 'password': 'pass101'}).status_code == 200
        dup_records = dup_client.get('/api/records', params={'department': 'department:Tiktok五部'}).json()
        assert [r['id'] for r in dup_records['items']] == ['item-dup-4']
        dup_summary = dup_client.get('/api/records/summary', params={'department': 'department:Tiktok五部'}).json()
        assert len(dup_summary['sellers']) == 1 and dup_summary['sellers'][0]['id'] == 'seller:sales-sso:101'

        # 9. Disabling the sales user locally immediately blocks login and active sessions
        assert admin_client.patch('/api/users/sales-sso:20001', json={'active': False}).status_code == 200
        assert sales_client.get('/api/records').status_code == 401
        assert sales_client.post('/api/auth/login', json={'username': 'guilu-phone', 'password': 'guilu-pass'}).status_code == 401


def test_configured_admin_whitelist_assigns_admin_and_others_sales(isolated_app, monkeypatch):
    admins = ['曾蕾', '周佳', '王淑敏', '陈思源', '罗迪', '常福生', '曾甲晅']
    isolated_app.state.config.sales_user_ids = {name: str(9000 + idx) for idx, name in enumerate(admins)}
    profiles = {
        f'u-{idx}': SalesUserProfile(sales_user_id=str(9000 + idx), display_name=name, sales_username=name)
        for idx, name in enumerate(admins)
    }
    profiles['u-sales'] = SalesUserProfile(sales_user_id='9999', display_name=admins[0], sales_username=admins[0])

    monkeypatch.setattr(
        'app.api.routes.authenticate_sales_user',
        lambda origin, username, password: profiles[username],
    )
    with TestClient(isolated_app) as client:
        for idx, name in enumerate(admins):
            resp = client.post('/api/auth/login', json={'username': f'u-{idx}', 'password': 'ok'})
            assert resp.status_code == 200
            data = resp.json()
            assert data['display_name'] == name and data['role'] == 'admin' and data['can_correct'] is True
        resp = client.post('/api/auth/login', json={'username': 'u-sales', 'password': 'ok'})
        assert resp.status_code == 200
        data = resp.json()
        assert data['display_name'] == admins[0] and data['role'] == 'sales' and data['can_correct'] is False


def test_realtime_stream_does_not_push_other_sellers_updates(isolated_app, monkeypatch):
    monkeypatch.setattr('app.services.records_stream.POLL_SECONDS', 0)
    monkeypatch.setattr('app.services.records_stream.CACHE_SECONDS', 0)
    factory = isolated_app.state.factory
    sales_actor = Principal('sales-sso:87001', 'sales-sso:87001', '常福生', 'sales', False)
    dept = 'department:Tiktok一部'

    class Connected:
        async def is_disconnected(self):
            return False

    async def check():
        initial = records_payload(factory, dept, view='summary', actor=sales_actor, sales_user_ids=isolated_app.state.config.sales_user_ids)
        assert [s['name'] for s in json.loads(initial)['sellers']] == ['常福生']
        stream = record_events(
            Connected(),
            lambda: records_payload(factory, dept, view='summary', actor=sales_actor, sales_user_ids=isolated_app.state.config.sales_user_ids),
            initial,
        )
        try:
            assert await anext(stream) == f'data: {initial}\n\n'
            # Modify ANOTHER seller's item -> salesperson stream must emit keepalive, NOT data!
            with factory.begin() as session:
                other = session.get(Item, 'item-guilu')
                other.status = '已提价'
                other.updated_at = '2026-12-08T03:00:00+00:00'
            assert await anext(stream) == ': keepalive\n\n'
            # Modify OWN item -> salesperson stream MUST push the update!
            with factory.begin() as session:
                mine = session.get(Item, 'item-chang')
                mine.status = '待处理'
                mine.updated_at = '2026-12-08T03:05:00+00:00'
            pushed = json.loads((await anext(stream)).removeprefix('data: '))
            assert [s['name'] for s in pushed['sellers']] == ['常福生']
            assert pushed['updated_at'] == '2026-12-08T03:05:00+00:00'
        finally:
            await stream.aclose()

    asyncio.run(check())


def test_standalone_auto_registration_and_identity_changes(isolated_app, tmp_path, monkeypatch):
    from pathlib import Path
    from runpy import run_path

    profiles = {
        'staff': SalesUserProfile('20001', '桂露', 'staff'),
        'namesake': SalesUserProfile('70002', '桂露', 'namesake'),
        'administrator': SalesUserProfile('87001', '常福生', 'administrator'),
    }
    monkeypatch.setattr('app.api.routes.authenticate_sales_user',
                        lambda origin, username, password: profiles[username])
    create = run_path(str(Path(__file__).resolve().parents[1] / 'deploy/serve-records-live.py'))['create_records_app']
    app = create(tmp_path / 'sales-isolation.db', tmp_path / 'bindings.json', config=isolated_app.state.config)
    with TestClient(app) as staff, TestClient(app) as other, TestClient(app) as admin:
        for path in ('/api/records', '/api/records/stream', '/api/records/summary'):
            assert staff.get(path).status_code == 401
        for client, login in ((staff, 'staff'), (other, 'namesake'), (admin, 'administrator')):
            assert client.post('/api/auth/login', json={'username': login, 'password': 'mock'}).is_success
        assert staff.get('/api/auth/me').json()['role'] == 'sales'
        assert admin.get('/api/auth/me').json()['role'] == 'admin'
        assert {item['id'] for item in staff.get('/api/records').json()['items']} == {'item-guilu'}
        assert other.get('/api/records').json()['items'] == []
        assert other.get('/api/records').json()['scope_issues'] == []
        assert other.get('/api/records/summary').json()['total'] == 0
        # 管理员名单调整后，现有 Cookie 立即服从新授权。
        del app.state.config.sales_user_ids['常福生']
        assert admin.get('/api/auth/me').json()['role'] == 'sales'
        assert admin.get('/api/records/summary').json()['total'] == 0
        assert staff.post('/api/auth/logout').is_success
        assert staff.get('/api/records').status_code == 401


def test_open_stream_stops_after_account_is_disabled(isolated_app, monkeypatch):
    from starlette.requests import Request
    from app.api.auth import COOKIE, make_session, require_user
    from app.services.records_stream import record_events

    monkeypatch.setattr('app.services.records_stream.POLL_SECONDS', 0)
    user_id = 'sales-sso:101'
    token = make_session(user_id, isolated_app.state.config.session_secret, user_id, 1)
    request = Request({'type': 'http', 'app': isolated_app, 'headers': [(b'cookie', f'{COOKIE}={token}'.encode())]})

    async def connected():
        return False

    monkeypatch.setattr(request, 'is_disconnected', connected)
    def read():
        return records_payload(isolated_app.state.factory, None, actor=require_user(request))

    async def check():
        initial = read()
        stream = record_events(request, read, initial)
        assert (await anext(stream)).startswith('data: ')
        with isolated_app.state.factory.begin() as session:
            session.get(UserAccount, user_id).active = False
        assert [frame async for frame in stream] == []

    asyncio.run(check())


def test_successful_login_does_not_erase_other_failed_attempts(isolated_app):
    with TestClient(isolated_app) as client:
        login = lambda password: client.post('/api/auth/login', json={'username': 'admin', 'password': password})
        for _ in range(9):
            assert login('invalid').status_code == 401
        assert login('admin-secret-password').is_success
        assert login('invalid').status_code == 401
        assert login('admin-secret-password').status_code == 429


def test_https_login_sets_secure_cookie_even_with_local_defaults(isolated_app):
    with TestClient(isolated_app, base_url='https://testserver') as client:
        response = client.post('/api/auth/login', json={'username': 'admin', 'password': 'admin-secret-password'})
        assert response.is_success
        flags = {part.strip().lower() for part in response.headers['set-cookie'].split(';')}
        assert {'secure', 'httponly', 'samesite=strict'} <= flags
