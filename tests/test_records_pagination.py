from sqlalchemy import event

from app.models import Execution, Item
from test_records_api import client, key


def seed_pages(client):
    with client.app.state.factory.begin() as session:
        for index in range(25):
            k = dict(key(3), sku=f'PAGE-{index:02}')
            session.add(Item(id=f'page-{index:02}', batch_id='b3', variant_id=f'page-{index}', key=k,
                status='不调价' if index % 2 else '待处理', phase='done', reason='分页测试',
                decision={'current_actual': '12', 'target_actual': '15', 'upload_price': '18',
                    'trace': {'erp_department': {'department': 'Tiktok一部', 'shop_name': f'店铺-{index:02}'},
                        'online_rows': [{'key': k, 'profit_check': {'department': 'Tiktok一部'}}]}},
                updated_at=f'2026-11-17T03:{index:02}:00+00:00'))
        # Same process spans raw row page boundaries; merge must precede pagination.
        k = dict(key(3), sku='PAGE-00')
        session.add(Item(id='page-success', batch_id='b3', variant_id='success', key=k,
            status='已提价', phase='done', reason='成功',
            decision={'current_actual': '12', 'target_actual': '15', 'upload_price': '18',
                'trace': {'online_rows': [{'key': k, 'profit_check': {'department': 'Tiktok一部'}}]}},
            updated_at='2026-11-17T04:00:00+00:00'))
        session.flush()
        session.add(Execution(id='page-execution', item_id='page-success', variant_id='success', state='verified',
            request={}, response={}, evidence={}, created_at='2026-11-17T04:00:00+00:00',
            updated_at='2026-11-17T04:00:00+00:00'))


def test_paginated_projection_merges_before_paging_and_full_export(client):
    seed_pages(client)
    params = dict(department='department:Tiktok一部', seller='seller:seller-1', start='2026-11-17', end='2026-11-17')
    loaded = []
    def track(item, context):
        loaded.append(item.id)
    event.listen(Item, 'load', track)
    try:
        first = client.get('/api/records', params=params | {'limit': 10}).json()
    finally:
        event.remove(Item, 'load', track)
    assert len(first['items']) == 10 and len(loaded) == 10
    assert first['total'] == first['matched_total'] == 26
    assert sum(first['display_counts'].values()) == 26
    assert first['next_offset'] == 10
    assert first['items'][0]['id'] == 'page-success'
    assert {p['id'] for p in first['items'][0]['process']} == {'page-00', 'page-success'}
    second = client.get('/api/records', params=params | {'limit': 10, 'offset': 10}).json()
    third = client.get('/api/records', params=params | {'limit': 10, 'offset': 20}).json()
    assert len(second['items']) == 10 and len(third['items']) == 6
    assert third['next_offset'] is None
    ids = [r['id'] for p in (first, second, third) for r in p['items']]
    assert len(set(ids)) == 26 and 'page-00' not in ids and 'i0' not in ids
    full = client.get('/api/records', params=params).json()
    assert [r['id'] for r in full['items']] == ids
    cross = client.get('/api/records', params=params | {'start': '2025-10-31'}).json()
    assert len(cross['items']) == 27 and 'i0' in {r['id'] for r in cross['items']}


def test_search_and_status_use_complete_range_not_loaded_page(client):
    seed_pages(client)
    params = dict(department='department:Tiktok一部', seller='seller:seller-1', start='2026-11-17', end='2026-11-17', limit=10)
    all_rows = client.get('/api/records', params=params).json()
    for keyword in ['PAGE-01', '店铺-01']:
        result = client.get('/api/records', params=params | {'keyword': keyword}).json()
        assert [r['id'] for r in result['items']] == ['page-01']
        assert result['matched_total'] == 1 and result['total'] == 26
        assert result['display_counts'] == all_rows['display_counts']
    result = client.get('/api/records', params=params | {'status': '不调价'}).json()
    assert result['matched_total'] == 12 and len(result['items']) == 10
    assert result['display_counts'] == all_rows['display_counts']
    combined = client.get('/api/records', params=params | {'status': '待处理', 'keyword': 'PAGE-01'}).json()
    assert combined['items'] == [] and combined['matched_total'] == 0


def test_standalone_readonly_service_forwards_pagination_and_search(client, tmp_path):
    from pathlib import Path
    from runpy import run_path
    from fastapi.testclient import TestClient
    from app.models import Batch
    seed_pages(client)
    with client.app.state.factory.begin() as session:
        session.get(Batch, 'b3').mode = 'live'
    module = run_path(str(Path(__file__).resolve().parents[1] / 'deploy/serve-records-live.py'))
    app = module['create_records_app'](tmp_path / 'records.db', tmp_path / 'bindings.json', config=client.app.state.config)
    params = dict(department='department:Tiktok一部', seller='seller:seller-1', start='2026-11-17', end='2026-11-17')
    with TestClient(app) as standalone:
        standalone.cookies.update(client.cookies)
        params['view'] = 'seller'
        first = standalone.get('/api/records', params=params | {'limit': 10}).json()
        assert 'departments' not in first
        assert len(first['items']) == 10 and first['next_offset'] == 10
        last = standalone.get('/api/records', params=params | {'limit': 10, 'offset': 20}).json()
        assert len(last['items']) == 6 and last['next_offset'] is None
        search = standalone.get('/api/records', params=params | {'limit': 10, 'keyword': '店铺-01', 'status': '不调价'}).json()
        assert [r['id'] for r in search['items']] == ['page-01']
        assert len(standalone.get('/api/records', params=params).json()['items']) == 26
