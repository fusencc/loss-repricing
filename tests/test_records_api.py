import pytest
from fastapi.testclient import TestClient
from app.config import Settings
from app.main import create_app
from app.models import Batch, Item, Execution, Ownership, UserAccount
from app.services.coordination import scope_key
from app.domain.types import VariantKey


def key(index):
    return {'platform': 'tiktok', 'shop_id': f'SHOP-{index}', 'site': 'MY',
            'product_id': '001', 'item_id': '002', 'sku': f'SKU-{index}', 'warehouse': 'local'}


@pytest.fixture
def client(tmp_path):
    cfg = Settings(database_url=f"sqlite:///{tmp_path/'records.db'}", runtime_dir=tmp_path,
        coordination_required=False, admin_password='test-local-password',
        session_secret='test-session-secret-32-characters-long', _env_file=None)
    with TestClient(create_app(cfg)) as client:
        with client.app.state.factory.begin() as session:
            for i, department in enumerate(['Tiktok一部', 'Tiktok五部', None, 'Tiktok一部']):
                day = ['2025-10-31', '2026-11-01', '2026-11-13', '2026-11-17'][i]
                session.add(Batch(id=f'b{i}', run_key=f'b{i}', business_date=day, mode='demo',
                    status='completed', created_at=f'{day}T01:00:00+00:00', snapshot={}, summary={}))
                session.flush()
                session.add(Item(id=f'i{i}', batch_id=f'b{i}', variant_id=f'v{i}', key=key(i),
                    status='已核验' if i == 3 else '待处理', phase='done', reason='测试处理说明',
                    decision={'current_actual': '12.00', 'target_actual': '15.123456789123456789',
                        'upload_price': '18.00', 'trace': {'station_currency': 'MYR', 'online_rows': [
                            {'key': key(i), 'profit_check': {'department': department}}]}},
                    updated_at=f'{day}T02:00:00+00:00'))
            for ident in ['seller-1', 'seller-2']:
                session.add(UserAccount(id=ident, username=ident, display_name='同名销售', role='sales',
                    active=True, password_hash='private-password', dingtalk_userid='private-'+ident,
                    created_at='2026-01-01T00:00:00+00:00', updated_at='2026-01-01T00:00:00+00:00'))
            for i in [0, 3]:
                k = key(i)
                session.add(Ownership(id=f'o{i}', scope_key=scope_key(k['platform'], k['shop_id'], k['site']),
                    platform=k['platform'], shop_id=k['shop_id'], site=k['site'],
                    owner_id='seller-1', autonomous=False))
        yield client


def test_record_display_time_uses_completed_upload_then_collection(client):
    with client.app.state.factory.begin() as session:
        item = session.get(Item, 'i3')
        row = dict(item.decision['trace']['online_rows'][0], observed_at='2026-11-17T01:30:00+00:00')
        item.decision = dict(item.decision, trace=dict(item.decision['trace'], online_rows=[row]))
        session.add(Execution(id='exec-time', item_id=item.id, variant_id=item.variant_id, state='verified',
            request={}, response={}, evidence={'price_record': {'operation_log': {
                'status': 2, 'completeTime': '2026-11-17 13:10:00'}}},
            created_at='2026-11-17T04:00:00+00:00', updated_at='2026-11-17T06:00:00+00:00'))
    rows = {r['id']: r for r in client.get('/api/records').json()['items']}
    assert rows['i3']['display_time'] == '2026-11-17T13:10:00+08:00'
    with client.app.state.factory.begin() as session:
        execution = session.get(Execution, 'exec-time')
        execution.evidence = {}
    rows = {r['id']: r for r in client.get('/api/records').json()['items']}
    assert rows['i3']['display_time'] == '2026-11-17T01:30:00+00:00'
    assert rows['i0']['display_time'] is None


def test_first_margin_exposes_only_selected_erp_order_amount(client):
    with client.app.state.factory.begin() as session:
        item = session.get(Item, 'i3')
        row = {'row_id': 'selected', 'basis': 'order', 'fee_scope': 'erp-corrected-first-margin-v1',
               'loss_amount': '-12.3000', 'currency': 'CNY', 'order_id': 'private-order'}
        item.decision = dict(item.decision, selected_row_id='selected', unit_loss='4.10',
                             trace=dict(item.decision['trace'], source_rows=[dict(row, row_id='other'), row]))
    rows = {row['id']: row for row in client.get('/api/records').json()['items']}
    assert rows['i3']['first_margin'] == {'amount': '-12.3000', 'currency': 'CNY'}
    assert rows['i0']['first_margin'] is None


def test_record_projection_exposes_optional_saved_reference_without_changing_status(client):
    from test_sku_price_reference import reference, sample
    ref=reference([sample(s, 1, '100', '50') for s in 'ABC']).model_dump(mode='json')
    with client.app.state.factory.begin() as session:
        item=session.get(Item, 'i3')
        item.decision=dict(item.decision, trace=dict(item.decision['trace'], sku_price_reference=ref,
            price_limit={'upper_actual':'50','applied':True,'reduction_amount':'1.2'}))
    rows={r['id']:r for r in client.get('/api/records').json()['items']}
    assert rows['i3']['decision']['sku_price_reference']['marketing_price']=='50'
    assert len(rows['i3']['decision']['sku_price_reference']['samples'])==3
    assert rows['i3']['decision']['price_limit']['reduction_amount']=='1.2'
    assert rows['i3']['status']=='已核验'
    assert rows['i0']['decision'].get('sku_price_reference') is None


@pytest.mark.parametrize(('upload', 'amount', 'expected'), [
    ('40100', '26.1534', {'amount': '26.1534', 'limit': '2'}),
    ('0', '26.1534', None),
    ('40100', 'NaN', None),
])
def test_record_exposes_only_saved_vietnam_rounding_gap(client, upload, amount, expected):
    with client.app.state.factory.begin() as session:
        item = session.get(Item, 'i0')
        item.key = dict(item.key, site='VN')
        row = dict(item.decision['trace']['online_rows'][0], key=item.key)
        item.reason = '站点价格档位导致实际价无效或超出误差容限'
        item.decision = dict(item.decision, reason_code='rounding_error', upload_price=upload,
            trace=dict(item.decision['trace'], online_rows=[row], station_currency='VND',
                       actual_price_error=amount, allowed_error='2'))
    record = next(row for row in client.get('/api/records').json()['items'] if row['id'] == 'i0')
    assert record['decision']['vietnam_rounding_gap'] == expected
    assert record['reason'] == '站点价格档位导致实际价无效或超出误差容限'


def test_department_records_are_public_but_management_remains_protected(client):
    response = client.get('/api/records')
    assert response.status_code == 200
    data = response.json()
    assert [d['name'] for d in data['departments']] == ['Tiktok一部', 'Tiktok五部', 'Tiktok十二部', 'Tiktok二十二部', '待确认部门']
    assert data['department'] == 'department:Tiktok一部'
    assert {r['id'] for r in data['items']} == {'i0', 'i3'}
    assert data['total'] == 2 and data['shops'] == 2
    assert data['counts'] == {'待处理': 1, '已核验': 1}
    assert data['items'][0]['id'] == 'i3'
    assert client.get('/api/auth/me').status_code == 401
    assert client.get('/api/settings').status_code == 401
    assert client.get('/api/items/i3').status_code == 401
    assert client.post('/api/items/i3/reevaluate', json={}).status_code == 401


def test_department_switch_and_unassigned_are_explicit(client):
    data = client.get('/api/records', params={'department': 'department:Tiktok五部'}).json()
    assert [r['id'] for r in data['items']] == ['i1']
    assert data['items'][0]['seller'] == {'id': None, 'name': '待分配'}
    data = client.get('/api/records', params={'department': 'unassigned'}).json()
    assert [r['id'] for r in data['items']] == ['i2']
    assert data['items'][0]['department'] is None
    assert client.get('/api/records', params={'department': 'department:不存在'}).status_code == 404


def test_all_history_and_more_than_one_hundred_records_are_returned(client):
    with client.app.state.factory.begin() as session:
        for i in range(125):
            session.add(Item(id=f'extra-{i}', batch_id='b0', variant_id=f'extra-{i}', key=key(0),
                status='待核验', phase='lookup', reason='等待回读',
                decision={'trace': {'online_rows': [{'key': key(0), 'profit_check': {'department': 'Tiktok一部'}}]}},
                updated_at='2025-10-31T03:00:00+00:00'))
    data = client.get('/api/records').json()
    assert data['total'] == 127 and len(data['items']) == 127
    assert len({r['id'] for r in data['items']}) == 127
    assert data['counts']['待核验'] == 125


def test_target_ownership_wins_and_duplicate_names_keep_distinct_ids(client):
    k = key(3)
    target = VariantKey.model_validate(k).target_identity()
    with client.app.state.factory.begin() as session:
        session.add(Ownership(id='override', scope_key=scope_key(k['platform'], k['shop_id'], k['site'], target),
            platform=k['platform'], shop_id=k['shop_id'], site=k['site'], target_id=target,
            owner_id='seller-2', autonomous=False))
    rows = {r['id']: r for r in client.get('/api/records').json()['items']}
    assert rows['i0']['seller'] == {'id': 'seller-1', 'name': '同名销售'}
    assert rows['i3']['seller'] == {'id': 'seller-2', 'name': '同名销售'}


def test_department_requires_matching_complete_nonconflicting_source(client):
    with client.app.state.factory.begin() as session:
        item = session.get(Item, 'i0')
        item.decision = {'trace': {'online_rows': [
            {'key': key(0), 'profit_check': {'department': 'Tiktok一部'}},
            {'key': key(0), 'profit_check': {'department': 'Tiktok五部'}},
            {'key': key(1), 'profit_check': {'department': '别的商品部门'}},
        ]}}
        item = session.get(Item, 'i3')
        item.decision = {'trace': {'online_rows': [
            {'key': key(3), 'profit_check': {'department': 'Tiktok一部'}},
            {'key': key(3), 'profit_check': None},
        ]}}
    data = client.get('/api/records', params={'department': 'unassigned'}).json()
    assert {r['id'] for r in data['items']} == {'i0', 'i2', 'i3'}
    assert '别的商品部门' not in str(data['departments'])


@pytest.mark.parametrize('upload_column', ['税前价格', '税后价格', None])
def test_public_projection_keeps_price_evidence_but_no_private_payload(client, upload_column):
    with client.app.state.factory.begin() as session:
        item = session.get(Item, 'i3')
        item.decision = {**item.decision, 'unit_loss': 'private-cost'}
        item.key = {**item.key, 'internal_token': 'private-token'}
        session.add(Execution(id='e3', item_id='i3', variant_id='v3', state='verified', task_id='task-3',
            request={'upload_price': '18.00', 'secret': 'private-request',
                **({'upload_column': upload_column} if upload_column is not None else {})},
            response={'secret': 'private-response'},
            evidence={'actual_price': '15.12', 'confirmed_at': '2026-11-17T03:00:00+00:00',
                'effective_at': '2026-11-17T03:00:00+00:00', 'effective_time_source': 'confirmed_at',
                'private': 'private-evidence', 'price_record': {'shop_name': '示例店铺', 'raw': 'private-raw',
                    'prices': {'tax_exclusive': {'amount': '16.50', 'currency': 'MYR',
                        'observed_at': '2026-11-17T03:00:00+00:00', 'raw': 'private-raw'}}}},
            created_at='2026-11-17T02:00:00+00:00', updated_at='2026-11-17T03:00:00+00:00'))
    response = client.get('/api/records')
    assert response.status_code == 200
    row = next(r for r in response.json()['items'] if r['id'] == 'i3')
    assert row['decision']['target_actual'] == '15.123456789123456789'
    assert row['execution']['uploaded_price'] == '18.00'
    assert row['execution']['upload_column'] == upload_column
    assert row['execution']['actual_price'] == '15.12'
    assert row['execution']['effective_time_source'] == 'confirmed_at'
    # 用户已确认记录页不展示四价存档：投影不再返回 prices，原始证据仍在数据库。
    assert 'prices' not in row['execution']
    assert row['synthetic'] is True
    assert 'private' not in response.text
    assert 'internal_token' not in row['key']


def test_price_change_is_target_minus_current_with_decimal_precision(client):
    """价格变动 = 目标实际价 − 调整前实际价，Decimal 保存精度；任一价缺失则不显示。"""
    rows = {row['id']: row for row in client.get('/api/records').json()['items']}
    # i3 保存的 12.00 → 15.123456789123456789；十进制差值完整保留，不截断不四舍五入。
    assert rows['i3']['decision']['price_change'] == '3.123456789123456789'
    with client.app.state.factory.begin() as session:
        item = session.get(Item, 'i0')
        item.decision = {**item.decision, 'current_actual': '12.5', 'target_actual': '11.25'}
        missing = session.get(Item, 'i1')
        missing.decision = {**missing.decision, 'current_actual': None, 'target_actual': '15.00'}
    rows = {row['id']: row for row in client.get('/api/records').json()['items']}
    assert rows['i0']['decision']['price_change'] == '-1.25'
    # i1 属于 Tiktok五部；缺调整前实际价时不显示价格变动，不猜测。
    rows_wu = {row['id']: row for row in client.get('/api/records', params={'department': 'department:Tiktok五部'}).json()['items']}
    assert rows_wu['i1']['decision']['price_change'] is None


def test_price_stages_split_loss_and_profit_check_steps(client):
    """三环节：① 原实际营销价 ② 补亏损 ③ 利润校验，折合人民币与环比都由后端算好。"""
    with client.app.state.factory.begin() as session:
        batch = session.get(Batch, 'b3')
        batch.snapshot = {'fx_rates': {'MYR': '0.65', 'CNY': '1'}, 'fx_rate_unit': 'cny_per_currency',
                          'fx_date': '2026-11-17'}
        item = session.get(Item, 'i3')
        item.decision = dict(item.decision, current_actual='14', target_actual='34.868', station_loss='11.9602',
                             trace=dict(item.decision['trace'], online_profit={
                                 'initial_target': '25.9602', 'correction_amount': '8.9078',
                                 'initial_profit': '-0.8000', 'initial_margin': '-0.0308164'}))
    rows = {row['id']: row for row in client.get('/api/records').json()['items']}
    stages = rows['i3']['decision']['stages']
    assert stages['currency'] == 'MYR' and stages['fx_rate'] == '0.65'
    assert [(row['label'], row['price']) for row in stages['rows']] == [
        ('① 原实际营销价', '14'), ('② 补亏损', '25.96'), ('③ 利润校验', '34.87')]
    # 每1MYR折0.65元；增量与涨幅先按原值计算，再四舍五入展示。
    assert [row['cny'] for row in stages['rows']] == ['9.1', '16.87', '22.66']
    assert [row['change_cny'] for row in stages['rows']] == [None, '7.77', '5.79']
    assert [row['change_percent'] for row in stages['rows']] == [None, '85.43', '34.31']
    assert [row['profit_change_cny'] for row in stages['rows']] == [None, None, '5.79']
    assert stages['rows'][1]['trial_profit'] == '-0.8'
    assert stages['rows'][1]['trial_margin_percent'] == '-3.08'
    assert all('trial_margin_percent' not in stages['rows'][index] for index in (0, 2))


def test_price_stages_never_invent_the_loss_step_or_fx_rate(client):
    """没有保存补亏环节或汇率的记录：该行留空，不用目标价顶替。"""
    rows = {row['id']: row for row in client.get('/api/records').json()['items']}
    stages = rows['i3']['decision']['stages']
    assert stages['rows'][1]['price'] is None and stages['rows'][1]['change_cny'] is None
    assert 'trial_profit' not in stages['rows'][1] and 'trial_margin_percent' not in stages['rows'][1]
    # 上一环节缺失时「比上一环节」留空，不跨行比较制造环比。
    assert stages['rows'][2]['change_cny'] is None and stages['rows'][2]['change_percent'] is None
    # 没有保存在线利润校正额时该列留空，不把缺证据当 0。
    assert stages['rows'][2]['profit_change_cny'] is None
    assert stages['rows'][0]['cny'] is None
    with client.app.state.factory.begin() as session:
        batch = session.get(Batch, 'b3')
        # 旧快照未标注单位时是「每1CNY可兑换的站点币」，折人民币要相除。
        batch.snapshot = {'fx_rates': {'MYR': '1.5385', 'CNY': '1'}, 'fx_date': '2026-11-17'}
    stages = {row['id']: row for row in client.get('/api/records').json()['items']}['i3']['decision']['stages']
    # 该记录原始价 12.00 MYR；12 ÷ 1.5385 = 7.7998 元。
    assert stages['rows'][0]['cny'] == '7.8'


def test_price_stages_round_once_from_saved_values():
    from app.services.records import price_stages
    result = price_stages({'current_actual': '10.00499', 'target_actual': '10.005'},
                          {'station_currency': 'MYR'}, {}, key(0))
    assert result['rows'][0]['price'] == '10'
    assert result['rows'][2]['price'] == '10.01'


def test_reference_stage_shows_decrease_without_claiming_profit_check_passed():
    from app.services.records import price_stages
    trace={'station_currency':'MYR','price_limit':{'upper_actual':'9'},
           'online_profit':{'initial_target':'11.2','correction_amount':None}}
    stages=price_stages({'current_actual':'10','target_actual':'9'},trace,
                       {'fx_rates':{'MYR':'1'},'fx_rate_unit':'cny_per_currency'},key(0))
    final=stages['rows'][2]
    assert final['label']=='③ 参考价优先'
    assert final['price'] == '9' and final['change_cny'] == '-2.2'
    assert final['profit_change_cny'] is None


def test_empty_database_is_a_valid_empty_page(client):
    with client.app.state.factory.begin() as session:
        session.query(Item).delete()
    data = client.get('/api/records').json()
    assert [d['name'] for d in data['departments']] == ['Tiktok一部', 'Tiktok五部', 'Tiktok十二部', 'Tiktok二十二部']
    assert all(d['total'] == 0 for d in data['departments'])
    assert data['department'] == 'department:Tiktok一部'
    assert data['total'] == 0 and data['items'] == []
    assert client.get('/api/records', params={'department': 'department:Tiktok二十二部'}).json()['items'] == []


def test_late_verification_of_older_batch_is_the_latest_record(client):
    with client.app.state.factory.begin() as session:
        session.get(Item, 'i0').updated_at = '2026-11-18T09:00:00+00:00'
    data = client.get('/api/records').json()
    assert data['items'][0]['id'] == 'i0'
    assert data['items'][0]['business_date'] == '2025-10-31'


def test_live_records_normalize_source_department_and_exclude_demo(client):
    with client.app.state.factory.begin() as session:
        batch = session.get(Batch, 'b3')
        batch.mode = 'live'
        item = session.get(Item, 'i3')
        item.decision = {'trace': {'online_rows': [{'key': key(3), 'currency': 'PHP', 'profit_check': {'department': 'TIKTOK十二部'}}]}}
    from app.services.records import department_records
    with client.app.state.factory() as session:
        data = department_records(session, 'department:Tiktok十二部', mode='live')
    assert data['total'] == 1
    assert data['items'][0]['id'] == 'i3'
    assert data['items'][0]['department'] == 'Tiktok十二部'
    assert data['items'][0]['synthetic'] is False

    assert data['items'][0]['decision']['trace']['station_currency'] == 'PHP'


def test_preparations_and_failed_attempts_belong_to_one_successful_price_change():
    from copy import deepcopy
    from app.services.records import combine_pricing_process
    def row(ident, state, hour, shop='shop'):
        return {'id': ident, 'key': dict(key(1), shop_id=shop), 'mode': 'live',
                'business_date': '2026-11-17', 'updated_at': f'2026-11-17T{hour}:00:00+00:00',
                'decision': {'current_actual': '14', 'target_actual': '34.872', 'upload_price': '87.18'},
                'execution': {'state': state} if state else None, 'reason': ident,
                'status': '已核验' if state == 'verified' else '待处理'}
    rows = [row('success', 'verified', '10'), row('retry', None, '09'),
            row('rejected', 'failed', '08'), row('prepare', None, '07')]
    result = combine_pricing_process(deepcopy(rows))
    assert len(result) == 1 and result[0]['id'] == 'success'
    assert [p['stage'] for p in result[0]['process']] == ['准备提价', '提交失败', '准备提价', '提价成功']
    assert len(combine_pricing_process(deepcopy(rows) + [row('other-shop', None, '08', 'other')])) == 2
    # 未知提交不能隐藏；成功后的新一轮准备不能隐藏；两次成功不能视为一次。
    assert len(combine_pricing_process(deepcopy(rows) + [row('unknown', 'unknown', '09')])) == 2
    assert len(combine_pricing_process(deepcopy(rows) + [row('later', None, '11')])) == 2
    # 失败/未知不能凭旧受理回执成为合并主记录，准备记录也必须继续可见。
    for state in ('failed', 'unknown', 'submitting'):
        uncertain = row('uncertain', state, '10')
        uncertain['execution']['submit_status'] = 'accepted'
        assert len(combine_pricing_process([uncertain, row('prepare', None, '09')])) == 2
    accepted = row('accepted', 'accepted', '10')
    assert len(combine_pricing_process([accepted, row('prepare', None, '09')])) == 1
    assert accepted['execution']['state'] == 'accepted'
    assert len(combine_pricing_process(deepcopy(rows) + [row('second-success', 'verified', '11')])) == 5


def test_live_roster_reuses_persisted_salesperson_for_regular_and_stock_batches(client):
    with client.app.state.factory.begin() as session:
        for suffix, name, item_id in (("桂露", "桂露", "i0"), ("stock:桂露", "桂露", "i3")):
            item = session.get(Item, item_id)
            batch = session.get(Batch, item.batch_id)
            batch.mode = 'live'
            batch.run_key = f'erp-roster:roster-job:{suffix}:{batch.business_date}'
            batch.snapshot = {'source_versions': {'erp_roster_salesperson': name}}
    rows = client.get('/api/records').json()['items']
    assert {row['id'] for row in rows} == {'i0', 'i3'}
    assert {row['seller']['name'] for row in rows} == {'桂露'}
    assert rows[0]['seller']['id'] == rows[1]['seller']['id'] is not None


def test_live_roster_receipt_changes_display_and_merge_but_preserves_readback(client):
    with client.app.state.factory.begin() as session:
        item = session.get(Item, 'i0')
        batch = session.get(Batch, item.batch_id)
        batch.mode = 'live'
        batch.run_key = f'erp-roster:job:桂露:{batch.business_date}'
        batch.snapshot = {'source_versions': {'erp_roster_salesperson': '桂露'}}
        item.status = '待核验'
        session.add(Item(id='earlier', batch_id=batch.id, variant_id='prior', key=item.key,
            status='待处理', phase='proposed', reason='准备', decision=item.decision, updated_at=batch.created_at))
        session.add(Execution(id='old-mismatch', item_id=item.id, variant_id=item.variant_id, state='mismatch',
            request={}, response={'status': 'accepted'}, evidence={'actual_price': '1.23'},
            created_at=item.updated_at, updated_at=item.updated_at))
    data = client.get('/api/records').json()
    item, = [row for row in data['items'] if row['batch_id'] == 'b0']
    assert item['status'] == '已提价' and item['reason'] == '提价上传完成'
    assert item['execution']['state'] == 'mismatch' and item['execution']['actual_price'] == '1.23'
    assert [step['id'] for step in item['process']] == ['earlier', 'i0']
    with client.app.state.factory.begin() as session:
        assert session.get(Item, 'i0').status == '待核验'
        session.get(Batch, 'b0').run_key = 'ordinary-live-job'
    rows = {row['id']: row for row in client.get('/api/records').json()['items']}
    assert rows['i0']['status'] == '已提价' and 'earlier' not in rows


def test_live_roster_separates_sellers_even_with_the_same_project_owner(client):
    with client.app.state.factory.begin() as session:
        for name, item_id in (('桂露', 'i0'), ('莫雯舒', 'i3')):
            item = session.get(Item, item_id)
            batch = session.get(Batch, item.batch_id)
            batch.mode = 'live'
            batch.run_key = f'erp-roster:job:{name}:{batch.business_date}'
            batch.snapshot = {'source_versions': {'erp_roster_salesperson': name}}
    rows = {row['id']: row for row in client.get('/api/records').json()['items']}
    assert rows['i0']['seller'] == {'id': 'erp:桂露', 'name': '桂露'}
    assert rows['i3']['seller'] == {'id': 'erp:莫雯舒', 'name': '莫雯舒'}

@pytest.mark.parametrize('suffix', ['曹雪娇', 'stock:曹雪娇'])
def test_roster_department_uses_saved_batch_scope_when_online_snapshot_has_no_department(client, suffix):
    with client.app.state.factory.begin() as session:
        item = session.get(Item, 'i3')
        batch = session.get(Batch, item.batch_id)
        batch.mode = 'live'
        batch.run_key = f'erp-roster:job:{suffix}:{batch.business_date}'
        batch.snapshot = {'source_versions': {'erp_roster_salesperson': '曹雪娇',
                                              'erp_roster_department': 'TIKTOK五部'}}
        item.decision = {'trace': {'online_rows': [{'key': key(3), 'profit_check': {}}]}}
        session.add(Execution(id='roster-verified', item_id=item.id, variant_id=item.variant_id,
            state='verified', request={}, response={}, evidence={'actual_price': '5.225'},
            created_at='2026-11-17T01:00:00+00:00', updated_at='2026-11-17T02:00:00+00:00'))
    data = client.get('/api/records', params={'department': 'department:Tiktok五部'}).json()
    row = next(row for row in data['items'] if row['id'] == 'i3')
    assert row['department'] == 'Tiktok五部'
    assert row['seller']['name'] == '曹雪娇'
    assert row['execution']['actual_price'] == '5.225'
    assert row['execution']['state'] == 'verified'
    assert row['status'] == '已提价'
    unknown = client.get('/api/records', params={'department': 'unassigned'}).json()
    assert 'i3' not in {row['id'] for row in unknown['items']}


def test_unrelated_batch_cannot_claim_roster_department(client):
    with client.app.state.factory.begin() as session:
        batch = session.get(Batch, 'b3')
        batch.mode = 'live'
        batch.snapshot = {'source_versions': {'erp_roster_salesperson': '曹雪娇',
                                              'erp_roster_department': 'Tiktok五部'}}
    data = client.get('/api/records', params={'department': 'department:Tiktok一部'}).json()
    assert 'i3' in {row['id'] for row in data['items']}



def test_executed_record_prices_use_its_bound_immutable_submission_decision(client):
    from copy import deepcopy
    with client.app.state.factory.begin() as session:
        item = session.get(Item, 'i3')
        submitted = deepcopy(item.decision)
        submitted['key'] = key(3)
        submitted['selected_row_id'] = 'order-line'
        submitted['trace']['station_currency'] = 'MYR'
        submitted['trace']['source_rows'] = [{'row_id': 'order-line', 'basis': 'order',
            'fee_scope': 'erp-corrected-first-margin-v1', 'loss_amount': '-1.25', 'currency': 'CNY'}]
        # A later reevaluation no longer has candidate prices; it must not erase the submitted calculation in logs.
        item.decision = {'key': key(3), 'current_actual': None, 'target_actual': None,
                         'trace': {'online_rows': deepcopy(submitted['trace']['online_rows'])}}
        session.add(Execution(id='bound-decision', item_id=item.id, variant_id=item.variant_id,
            state='verified', request=submitted, response={}, evidence={'actual_price': '15.12'},
            created_at='2026-11-17T01:00:00+00:00', updated_at='2026-11-17T02:00:00+00:00'))
    row = next(r for r in client.get('/api/records').json()['items'] if r['id'] == 'i3')
    assert row['decision']['current_actual'] == '12.00'
    assert row['decision']['target_actual'] == '15.123456789123456789'
    assert row['decision']['trace']['station_currency'] == 'MYR'
    assert row['first_margin'] == {'amount': '-1.25', 'currency': 'CNY'}
    assert row['execution']['actual_price'] == '15.12'
    with client.app.state.factory() as session:
        assert session.get(Item, 'i3').decision['current_actual'] is None


def test_unmatched_execution_request_cannot_supply_another_products_prices(client):
    with client.app.state.factory.begin() as session:
        item = session.get(Item, 'i3')
        session.add(Execution(id='unmatched-decision', item_id=item.id, variant_id=item.variant_id,
            state='verified', request={'key': key(1), 'current_actual': '999'}, response={}, evidence={},
            created_at='2026-11-17T01:00:00+00:00', updated_at='2026-11-17T02:00:00+00:00'))
    row = next(r for r in client.get('/api/records').json()['items'] if r['id'] == 'i3')
    assert row['decision']['current_actual'] == '12.00'


def test_department_and_historical_roster_share_seller_display_identity():
    from types import SimpleNamespace
    from app.services.records import record_seller
    name = '刘付文昌'
    historical = SimpleNamespace(mode='live', business_date='2026-11-25',
        run_key=f'erp-roster:job:{name}:2026-11-25',
        snapshot={'source_versions': {'erp_roster_salesperson': name}})
    current = SimpleNamespace(mode='live', business_date='2026-11-27',
        run_key='erp-department:2026-11-27:Tiktok一部', snapshot={})
    old_item = SimpleNamespace(decision={}, key={})
    new_item = SimpleNamespace(decision={'trace': {'erp_department': {'salesperson': name}}}, key={})
    assert record_seller(old_item, historical, {}, {}) == record_seller(new_item, current, {}, {})


def test_recent_protection_reason_uses_saved_count_without_mutating_record(client):
    with client.app.state.factory.begin() as session:
        item = session.get(Item, 'i0')
        item.status = '不调价'
        item.reason = '近72小时已有官方调价记录，本轮不调价'
        item.decision = dict(item.decision, reason_code='recent_price_change',
            trace=dict(item.decision['trace'], recent_price_protection={'count': 3}))
    rows = {row['id']: row for row in client.get('/api/records').json()['items']}
    assert rows['i0']['reason'] == '近三天存在3条调价日志'
    with client.app.state.factory.begin() as session:
        assert session.get(Item, 'i0').reason == '近72小时已有官方调价记录，本轮不调价'

def test_operator_status_filter_includes_both_pending_states(client):
    with client.app.state.factory.begin() as session:
        session.get(Item, 'i0').status = '待核验'

    login = client.post('/api/auth/login', json={'username': 'admin', 'password': 'test-local-password'})
    assert login.status_code == 200
    unfiltered = client.get('/api/items', params={'status': ''})
    assert {row['id'] for row in unfiltered.json()} == {'i0', 'i1', 'i2', 'i3'}
    selected = [('status', '待处理'), ('status', '待核验')]
    for scope, expected in [([], {'i0', 'i1', 'i2'}), ([('batch_id', 'b1')], {'i1'})]:
        rows = client.get('/api/items', params=selected + scope)
        assert rows.status_code == 200
        assert {row['id'] for row in rows.json()} == expected


def test_price_stages_use_fx_from_refreshed_decision():
    from app.services.records import price_stages

    stages = price_stages(
        {'current_actual': '100', 'target_actual': '110'},
        {'station_currency': 'THB', 'fx_date': '2026-12-07',
         'fx_rates': {'THB': '0.194'}, 'fx_rate_unit': 'cny_per_currency'},
        {'fx_date': '2026-12-07', 'fx_rates': {'THB': '0.1931'}, 'fx_rate_unit': 'cny_per_currency'},
        {'site': 'TH'},
    )

    assert stages['fx_date'] == '2026-12-07'
    assert [row['cny'] for row in stages['rows']] == ['19.4', None, '21.34']
