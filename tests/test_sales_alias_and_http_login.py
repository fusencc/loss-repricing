"""验证显式销售姓名别名映射（如 杨颖324 -> 杨颖）、7人管理员名单及 HTTP 登录可用。"""
import json

from fastapi.testclient import TestClient

from app.adapters.sales_auth import SalesUserProfile
from app.config import Settings
from app.main import create_app
from app.models import Batch, Item


def _key(index):
    return {
        'platform': 'tiktok',
        'shop_id': f'SHOP-{index}',
        'site': 'MY',
        'product_id': f'P-{index}',
        'item_id': f'ITEM-{index}',
        'sku': f'SKU-{index}',
        'warehouse': 'local',
    }


def test_explicit_sales_alias_and_admin_names_without_https_gate(tmp_path, monkeypatch):
    cfg = Settings(
        database_url=f"sqlite:///{tmp_path / 'alias.db'}",
        runtime_dir=tmp_path,
        admin_password='admin-secret-password',
        session_secret='test-session-secret-32-characters-long',
        vendor_api_url='http://121.46.237.218:8071',
        _env_file=None,
    )
    app = create_app(cfg)
    with app.state.factory.begin() as session:
        session.add(Batch(
            id='b1',
            run_key='erp-department:2026-12-08:Tiktok一部',
            business_date='2026-12-08',
            mode='live',
            status='completed',
            created_at='2026-12-08T01:00:00+00:00',
            snapshot={},
            summary={},
        ))
        session.flush()
        for idx, seller in ((1, '杨颖'), (2, '桂露')):
            k = _key(idx)
            session.add(Item(
                id=f'item-{idx}',
                batch_id='b1',
                variant_id=f'v-{idx}',
                key=k,
                status='已提价',
                phase='done',
                reason='测试',
                decision={'trace': {
                    'erp_department': {'department': 'Tiktok一部', 'salesperson': seller},
                    'online_rows': [{'key': k, 'profit_check': {'department': 'Tiktok一部'}}],
                }},
                updated_at=f'2026-12-08T02:0{idx}:00+00:00',
            ))

    profiles = {
        'yy324': SalesUserProfile('30501', '杨颖324', '杨颖324'),
        'zenglei': SalesUserProfile('75', '曾蕾', '曾蕾'),
        'wangshumin': SalesUserProfile('888', '王淑敏', '王淑敏'),
    }
    monkeypatch.setattr(
        'app.api.routes.authenticate_sales_user',
        lambda origin, username, password: profiles[username],
    )

    async def one_frame(request, read_payload, initial):
        yield f'data: {initial}\n\n'

    monkeypatch.setattr('app.services.records_stream.record_events', one_frame)

    with TestClient(app) as admin_client, TestClient(app) as sales_client:
        # 1. Whitelisted admins (including 王淑敏 without sales_user_ids) get role='admin'
        for u, expected_name in (('zenglei', '曾蕾'), ('wangshumin', '王淑敏')):
            r = admin_client.post('/api/auth/login', json={'username': u, 'password': 'ok'})
            assert r.status_code == 200
            assert r.json()['role'] == 'admin' and r.json()['display_name'] == expected_name
        assert {i['id'] for i in admin_client.get('/api/records', params={'department': 'department:Tiktok一部'}).json()['items']} == {'item-1', 'item-2'}

        # 2. 杨颖324 logs in -> before explicit alias, sees 0 records (no unsafe suffix stripping)
        r = sales_client.post('/api/auth/login', json={'username': 'yy324', 'password': 'ok'})
        assert r.status_code == 200 and r.json()['role'] == 'sales'
        assert sales_client.get('/api/records', params={'department': 'department:Tiktok一部'}).json()['items'] == []
        assert sales_client.get('/api/sales-aliases').status_code == 403

        # 3. Admin adds explicit alias: 杨颖324 -> [杨颖]
        saved = admin_client.put('/api/sales-aliases', json={'aliases': {'杨颖324': ['杨颖']}})
        assert saved.status_code == 200
        assert saved.json()['aliases'] == {'杨颖324': ['杨颖']}

        # 4. 杨颖324 immediately sees ONLY 杨颖's records across list, summary, and SSE stream
        recs = sales_client.get('/api/records', params={'department': 'department:Tiktok一部'}).json()
        assert [i['id'] for i in recs['items']] == ['item-1']
        summ = sales_client.get('/api/records/summary', params={'department': 'department:Tiktok一部'}).json()
        assert [s['name'] for s in summ['sellers']] == ['杨颖']
        stream = json.loads(
            sales_client.get('/api/records/stream', params={'department': 'department:Tiktok一部'}).text.removeprefix('data: ')
        )
        assert [s['name'] for s in stream['sellers']] == ['杨颖']

        # 5. Removing alias immediately revokes visibility
        assert admin_client.put('/api/sales-aliases', json={'aliases': {}}).status_code == 200
        assert sales_client.get('/api/records', params={'department': 'department:Tiktok一部'}).json()['items'] == []
