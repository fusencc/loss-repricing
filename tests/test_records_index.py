"""验证轻量级只读投影索引与常规查询结果 100% 一致，并覆盖增量同步与别名隔离。"""
from app.config import Settings
from app.main import create_app
from app.models import Batch, Execution, Item, Setting
from app.services.coordination import Principal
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
