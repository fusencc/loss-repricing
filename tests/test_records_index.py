"""验证轻量级只读投影索引与常规查询结果 100% 一致，并覆盖增量同步与别名隔离。"""
from app.config import Settings
from app.main import create_app
from app.models import Batch, Execution, Item, Ownership, Setting
from app.services.coordination import Principal, ownership_scopes
from app.services.records import department_records
from app.services.records_index import query_indexed_records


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


def test_indexed_records_match_regular_query_and_incremental_sync(tmp_path):
    cfg = Settings(
        database_url=f"sqlite:///{tmp_path / 'idx-test.db'}",
        runtime_dir=tmp_path,
        admin_password='admin-secret-password',
        session_secret='test-session-secret-32-characters-long',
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
        for idx, seller in ((1, '杨颖'), (2, '杨颖'), (3, '桂露')):
            k = _key(idx)
            session.add(Item(
                id=f'item-{idx}',
                batch_id='b1',
                variant_id=f'v-{idx}',
                key=k,
                status='已提价' if idx != 3 else '待处理',
                phase='done',
                reason='测试',
                decision={
                    'current_actual': '10.00',
                    'target_actual': '12.00',
                    'upload_price': '12.00',
                    'trace': {
                        'station_currency': 'MYR',
                        'erp_department': {'department': 'Tiktok一部', 'salesperson': seller, 'shop_name': f'店铺-{idx}'},
                        'online_rows': [{'key': k, 'profit_check': {'department': 'Tiktok一部'}}],
                    },
                },
                updated_at=f'2026-12-08T02:0{idx}:00+00:00',
            ))
        session.add(Setting(key='sales_erp_aliases', value={'杨颖324': ['杨颖']}))

    admin = Principal('admin', 'admin', '管理员', 'admin', True)
    sales_alias = Principal('sales-sso:30501', 'sales-sso:30501', '杨颖324', 'sales', False)

    with app.state.factory() as session:
        for actor in (admin, sales_alias):
            for view in ('summary', 'directory', 'detail'):
                expected = department_records(session, 'department:Tiktok一部', view=view, actor=actor)
                actual = query_indexed_records(session, 'department:Tiktok一部', view=view, actor=actor, force_index=True)
                assert actual == expected
        # Seller pagination
        expected_page = department_records(
            session, 'department:Tiktok一部', view='seller', seller='seller:erp:杨颖',
            start='2026-12-08', end='2026-12-08', limit=1, offset=1, actor=sales_alias,
        )
        actual_page = query_indexed_records(
            session, 'department:Tiktok一部', view='seller', seller='seller:erp:杨颖',
            start='2026-12-08', end='2026-12-08', limit=1, offset=1, actor=sales_alias, force_index=True,
        )
        assert actual_page == expected_page
        assert len(actual_page['items']) == 1 and actual_page['total'] == 2

    # Incremental sync: insert a new item and execution, verify index picks it up immediately
    with app.state.factory.begin() as session:
        k4 = _key(4)
        session.add(Item(
            id='item-4',
            batch_id='b1',
            variant_id='v-4',
            key=k4,
            status='待核验',
            phase='accepted',
            reason='增量新增',
            decision={
                'current_actual': '15.00',
                'target_actual': '18.00',
                'upload_price': '18.00',
                'trace': {
                    'station_currency': 'MYR',
                    'erp_department': {'department': 'Tiktok一部', 'salesperson': '杨颖', 'shop_name': '店铺-4'},
                    'online_rows': [{'key': k4, 'profit_check': {'department': 'Tiktok一部'}}],
                },
            },
            updated_at='2026-12-08T03:00:00+00:00',
        ))
        session.flush()
        session.add(Execution(
            id='exec-4',
            item_id='item-4',
            variant_id='v-4',
            state='accepted',
            request={},
            response={'status': 'accepted'},
            evidence={},
            created_at='2026-12-08T03:00:00+00:00',
            updated_at='2026-12-08T03:00:00+00:00',
        ))

    with app.state.factory() as session:
        inc = query_indexed_records(session, 'department:Tiktok一部', view='summary', actor=sales_alias, force_index=True)
        assert inc['total'] == 3
        assert inc['sellers'][0]['latestPriced']['id'] == 'item-4'


def test_seller_history_success_count_matches_both_paths_and_respects_visibility(tmp_path):
    app = create_app(Settings(database_url=f"sqlite:///{tmp_path / 'history.db'}", runtime_dir=tmp_path,
        admin_password='admin-secret-password', session_secret='test-session-secret-32-characters-long',
        _env_file=None))
    key = _key(0)
    day = '2026-12-08'
    dept = 'Tiktok一部'
    alice = Principal('alice', 'sales-sso:1', '销售甲324', 'sales', False)
    namesake = Principal('namesake', 'sales-sso:3', '销售甲', 'sales', False)
    admin = Principal('admin', 'admin', '管理员', 'admin', True)

    with app.state.factory.begin() as session:
        def add(ident, *, date='2026-12-07', seller='销售甲', record_key=key, status='已提价',
                state=None, submit=None, row_status=None, department=dept, mode='live'):
            timestamp = f'{date}T01:00:00+00:00'
            session.add(Batch(id=ident, run_key=f'erp-department:{ident}', business_date=date, mode=mode,
                status='completed', created_at=timestamp, snapshot={}, summary={}))
            session.flush()
            session.add(Item(id=ident, batch_id=ident, variant_id=ident, key=record_key, status=status,
                phase='done', reason='测试', updated_at=timestamp,
                decision={'trace': {'erp_department': {'department': department, 'salesperson': seller}}}))
            if state:
                session.flush()
                session.add(Execution(id=ident, item_id=ident, variant_id=ident, state=state, request={},
                    response={'status': submit}, evidence={'row_status': row_status},
                    created_at=timestamp, updated_at=timestamp))

        add('today-1', date=day, status='不调价', record_key=dict(key, sku='query-today-1'))
        add('today-2', date=day, status='不调价', record_key=dict(key, sku='query-today-2'))
        add('today-zero', date=day, status='不调价', record_key=_key(8))
        add('today-incomplete', date=day, status='不调价', record_key=dict(key, item_id=''))
        add('legacy')
        add('accepted', status='待核验', state='accepted', record_key=dict(key, sku='old', warehouse='overseas'),
            department='Tiktok五部')
        add('verified', status='已核验', state='verified')
        add('rejected-row', state='verified', row_status='rejected')
        add('rejected-submit', state='verified', submit='rejected')
        add('failed', state='failed', submit='accepted')
        add('unknown', state='unknown', submit='accepted')
        add('submitting', state='submitting', submit='accepted')
        add('mismatch', status='待核验', state='mismatch')
        add('skipped', status='不调价')
        add('other-seller', seller='销售乙')
        add('too-old', date='2026-12-01')
        add('demo', mode='demo')
        for field, different in dict(platform='shopee', shop_id='other', site='SG', product_id='other', item_id='other').items():
            add(f'other-{field}', record_key=dict(key, **{field: different}))
        session.add(Setting(key='sales_erp_aliases', value={'alice': ['销售甲']}))

    params = dict(view='seller', seller='seller:erp:销售甲', start=day, end=day,
                  mode='live', display_after='2026-12-06', sales_user_ids={'销售甲': '1', '销售乙': '2'})
    with app.state.factory() as session:
        def read(actor, **filters):
            kwargs = params | {'actor': actor} | filters
            regular = department_records(session, 'department:' + dept, **kwargs)
            indexed = query_indexed_records(session, 'department:' + dept, force_index=True, **kwargs)
            assert indexed == regular
            return regular

        for actor, expected in ((alice, 3), (admin, 4)):
            for offset, ident in enumerate(('today-2', 'today-1')):
                page = read(actor, limit=1, offset=offset, keyword='query', status='不调价')
                assert page['matched_total'] == 2
                assert [(row['id'], row['historical_success_count']) for row in page['items']] == [(ident, expected)]
            assert {row['id']: row['historical_success_count'] for row in read(actor)['items']} == {
                'today-1': expected, 'today-2': expected, 'today-zero': 0, 'today-incomplete': None}
        assert read(namesake)['items'] == []

    with app.state.factory.begin() as session:
        session.add(Ownership(id='target-ownership', scope_key=ownership_scopes(key)[0],
            platform=key['platform'], shop_id=key['shop_id'], site=key['site'], owner_id='admin'))
    with app.state.factory() as session:
        assert read(alice, limit=1, keyword='query')['items'] == []
