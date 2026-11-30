import copy
import json
from decimal import Decimal
import pytest
from app.domain.money import MoneyRatio


def sources():
    flags={'erp_capture_id':'C1','synthetic':True,'sample_only':False,
        'queried_at':'2026-11-11T02:00:00+00:00','completed_at':'2026-11-11T02:01:00+00:00'}
    capture={'capture_id':'C1','queried_at':'2026-11-11T01:00:00+00:00','synthetic':True,'sample_only':False}
    key={'platform':'TikTok','shop_id':'SHOP-ID','site':'PH','product_id':'P1','item_id':'I1','sku':'S1','warehouse':'WH-PH'}
    target={'erp_shop':'SHOPPH','erp_sku':'S1','main_sku':'M1','key':key}
    variant={'shopName':'SHOPPH','shopId':'SHOP-ID','productId':'P1','sellerSkuId':'I1','sellerSku':'S1','localSellerSku':'S1',
        'currency':'PHP','priceIncludeVat':'61.49','marketPrice':'30.745','overseasStockSum':114,
        'currentOverseasProfitMargin':'-14.93','overseasStockWarehouseInfo':json.dumps([{
            'overseasWarehouses':['WH-PH'],'quantity':114,'jqCostpriceList':['1.0557'],'jqFreightList':['0.0532']}])}
    rate={'siteCode':'PH','authType':2,'departmentName':'D1','blocName':'GROUP','totalRate':'35.0411','totalCost':'1.4503',
        'costOfCapital':'2','procedureRate':'2.24','platformRate':'12.8','returnRate':'8','warehouseStorageRate':'0.0001',
        'marketingRate':'10','otherRate':'0.001','packageFee':'0.0001','warehouseCost':'0.7','warehouseCostDomestic':'0.0001',
        'overseaPackageFee':'0.2','publishFee':'0.0001','dischargeFee':'0.35','orderProcessFee':'0.2'}
    sales={'schema_version':'sales-source-observations-v1','source_id':'SALES',**flags,
        'overseas_rates':[rate],'issues':[],'currency_rate_unit':'cny_per_currency',
        'currency_rates':[{'name':'CNY','rate':'1'},{'name':'PHP','rate':'0.1042'}]}
    platform={'schema_version':'sales-platform-controls-v1','source_id':'PLATFORM',**flags,'records':[{
        'erp_shop':'SHOPPH','product_id':'P1','observed_at':flags['completed_at'],'ref':'PLATFORM/1',
        'company_parent':{'shopName':'SHOPPH','shopId':'SHOP-ID','productId':'P1','bloc':'GROUP','department':'D1','localMainSku':'M1','productStatus':4,'mainlandId':1},
        'company_activity_locked':True,'current_variants':[variant],
        'data':{'id':'P1','product_status':'ACTIVATE','status':'ACTIVATE','is_not_for_sale':False,'skus':[{
            'id':'I1','seller_sku':'S1','price':{'sale_price':'61.49','currency':'PHP'},'status_info':{'status':'NORMAL'}}]}}]}
    local={'schema_version':'local-live-price-history-v1','source_id':'LOCAL',**flags,
        'acquisition_complete':True,'archive_binding':'injected_synthetic_test','executions':[],'guards':[],'protections':[]}
    rate['vatRate']='0'
    fixed={'schema_version':'sales-daily-pricing-fees-v2','source_id':'FIXED',**flags,'acquisition_complete':True,'artifact_file':'synthetic-fees.json','daily_source':{'version':'synthetic','checked_at':flags['queried_at']},
        'config':{'version':'fixed-test-v1','overseas':{'PH':rate},'public':{},'departments':{},'freight':{}}}
    return capture,[target],{'sales':sales,'platform':platform,
        'local_history':local,'fixed_fees':fixed,'official_history':{
            'schema_version':'official-recent-price-v1','basis':'official_type_2_completion_time','synthetic':True,
            'source_id':'OFFICIAL','artifact_file':'synthetic.json','completed_at':flags['completed_at'],
            'window_start':'2026-11-08T02:00:30+00:00','window_end':'2026-11-11T02:00:30+00:00',
            'records':{'I1':{'status':'ok','count':0},'I2':{'status':'ok','count':0}}}}


def test_live_online_uses_actual_platform_price_explicit_activity_exact_fee_and_official_history():
    from app.adapters.live_online_preparation import prepare_online_states
    c,t,s=sources()
    control = s['platform']['records'][0]
    control['company_parent']['taxVatRate'] = '0'
    control['data']['skus'][0]['price']['tax_exclusive_price'] = '42.99'
    control['current_variants'][0]['logisticsCost'] = '18.5'
    r=prepare_online_states(c,t,**s)
    assert not r['issues'] and len(r['online'])==1
    state=r['online'][0]['state']
    assert state['tax_exclusive_price'] == '42.99'
    assert (state['sales_vat_percent'], state['cross_border_logistics_cost']) == ('0', '18.5')
    assert state['activity_locked'] is True and state['sellable'] is True
    assert state['history_known'] and state['recent_price_log']['count']==0
    assert state['protected'] is False and state['pending_submission'] is False
    assert state['profit_check']['model']['fixed_cost_divisor']=='0.1042'
    assert r['contracts'][0]['contract']['rounding']=='ROUND_UP'
    assert r['contracts'][0]['contract']['price_step']=='0.01'
    assert r['contracts'][0]['contract']['upload_column']=='税后价格'
    assert r['pricing_ready'] is False


@pytest.mark.parametrize('case',['price_changed','wrong_main','missing_protection_archive'])
def test_unknown_live_input_never_becomes_optimistic_online_state(case):
    from app.adapters.live_online_preparation import prepare_online_states
    c,t,s=sources()
    if case=='price_changed':s['platform']['records'][0]['data']['skus'][0]['price']['sale_price']='62'
    elif case=='wrong_main':s['platform']['records'][0]['company_parent']['localMainSku']='OTHER'
    else:s['local_history']['acquisition_complete']=False
    r=prepare_online_states(c,t,**s)
    assert not r['online'] and r['issues']




def test_foreign_sample_source_cannot_be_joined_to_live_bundle():
    from app.adapters.live_online_preparation import prepare_online_states
    c,t,s=sources();s['platform']['sample_only']=True
    with pytest.raises(ValueError):prepare_online_states(c,t,**s)


def test_online_preparation_needs_no_warehouse_sales_source():
    from app.adapters.live_online_preparation import prepare_online_states
    c,t,s=sources()
    r=prepare_online_states(c,t,**s)
    assert len(r['online'])==1 and not r['issues']
    assert set(r['references'])=={'sales','platform','local_history','fixed_fees','official_price_history','proofs'}
    proof=next(iter(r['references']['proofs'].values()))
    assert set(proof)=={'fee','fixed_fee_source','platform_observed_at','current_components_observed_at',
        'bundle_completed_at','sales_batch_export','evaluated_at'}


@pytest.mark.parametrize('payload', [None, {}, {'schema_version': 'wrong'},
    {'schema_version': 'sales-sku-price-reference-v1', 'records': {}}])
def test_missing_or_invalid_price_reference_is_not_a_pricing_issue(payload):
    from app.adapters.live_online_preparation import prepare_online_states
    c,t,s=sources()
    baseline=prepare_online_states(c,t,**s)
    result=prepare_online_states(c,t,**s,price_references=payload)
    assert not result['issues'] and result['online']==baseline['online']


def test_top3_price_reference_survives_the_prepared_online_snapshot():
    from app.adapters.live_online_preparation import prepare_online_states
    from app.domain.types import VariantKey
    from test_sku_price_reference import reference, sample
    c,t,s=sources(); key=VariantKey.model_validate(t[0]['key'])
    ref=reference([sample(name, 1, '100', '0') for name in 'ABC'])
    ref=ref.model_copy(update={'sku':t[0]['erp_sku'], 'currency':'PHP'})
    payload={'schema_version':'sales-sku-price-reference-v1','source_id':'REFERENCE',
        'erp_capture_id':c['capture_id'],'synthetic':True,'sample_only':False,
        'records':{key.identity():ref.model_dump(mode='json')}}
    result=prepare_online_states(c,t,**s,price_references=payload)
    assert not result['issues']
    assert result['online'][0]['state']['sku_price_reference']['marketing_price']=='100'


def test_released_verified_guard_after_72_hours_is_not_a_permanent_submission_lock():
    from app.adapters.live_online_preparation import prepare_online_states
    c,t,s=sources()
    from app.domain.types import VariantKey
    key=VariantKey.model_validate(t[0]['key']);effective='2026-11-07T01:00:00+00:00'
    s['local_history']['executions']=[{'execution_id':'E1','mode':'live','key':t[0]['key'],'state':'verified',
        'evidence':{'mode':'live','price_basis':'actual_including_vat','actual_price':'30.745','effective_at':effective}}]
    s['local_history']['guards']=[{'variant_id':key.target_identity(),'execution_id':None,'last_effective_at':effective,'linked_mode':None}]
    state=prepare_online_states(c,t,**s)['online'][0]['state']
    assert state['history_known'] and not state['pending_submission']
    from app.adapters.normalization import source_time
    assert state['last_increase_at'] is None
    assert state['recent_price_log']['count']==0


def test_released_local_guard_does_not_replace_official_history():
    from app.adapters.live_online_preparation import prepare_online_states
    from app.domain.types import VariantKey
    c,t,s=sources();key=VariantKey.model_validate(t[0]['key'])
    s['local_history']['guards']=[{'variant_id':key.target_identity(),'execution_id':None,
        'last_effective_at':'2026-11-11T01:30:00+00:00','linked_mode':None}]
    state=prepare_online_states(c,t,**s)['online'][0]['state']
    assert state['history_known'] is True and state['last_increase_at'] is None
    assert state['recent_price_log']['count']==0



def test_confirmed_terminal_failure_is_not_a_permanent_submission_lock():
    from app.adapters.live_online_preparation import prepare_online_states
    c,t,s=sources()
    s['local_history']['executions']=[{'execution_id':'FAILED','mode':'live','key':t[0]['key'],'state':'failed','evidence':{}}]
    state=prepare_online_states(c,t,**s)['online'][0]['state']
    assert state['history_known'] and not state['pending_submission']






@pytest.mark.parametrize('mainland_id, upload_column', [(0, '税前价格'), (1, '税后价格')])
def test_user_approved_rounding_runs_the_shared_engine_to_an_archivable_price(mainland_id, upload_column):
    from app.adapters.live_online_preparation import prepare_online_states
    from app.domain.types import Snapshot,OnlineState,SiteContract,SourceLine
    from app.domain.engine import evaluate
    from app.adapters.normalization import source_time
    c,t,s=sources();s['platform']['records'][0]['company_activity_locked']=False
    s['platform']['records'][0]['company_parent']['mainlandId'] = mainland_id
    bundle=prepare_online_states(c,t,**s);state=OnlineState.model_validate(bundle['online'][0]['state'])
    lines=[SourceLine(row_id='R1',order_id='O1',source=name,key=state.key,main_sku=state.main_sku,quantity=Decimal(1),
        loss_amount=Decimal('-0.2949'),currency='CNY',basis='order',allocation_reliable=True,
        fee_scope=state.fee_scope,abnormal=False,source_ref=name+'/O1')
        for name in ('loss_allocatable','loss_pending','blocked_allocatable','blocked_pending')]
    snapshot=Snapshot(as_of=state.observed_at,business_date='2026-11-11',fx_date='2026-11-11',
        fx_rates={'CNY':'1','PHP':'0.1049'},fx_rate_unit='cny_per_currency',complete_sources=[line.source for line in lines],
        lines=lines,online=[state],contracts={entry['contract']['site']:SiteContract.model_validate(entry['contract'])
            for entry in bundle['contracts']})
    decision=evaluate(snapshot,source_time(bundle['evaluated_at']))[0]
    # 1%下限：((1.0557+.0532+1.4503)/.1042)/(.649589-.01)，五折上传向上进档。
    assert decision.ready and decision.upload_price==Decimal('76.81')
    assert decision.upload_column == upload_column
    assert Decimal(decision.trace['online_profit']['rounded_margin']) >= Decimal('.01')
    assert decision.target_actual>=Decimal('33.556') and decision.predicted_profit>=0







@pytest.mark.parametrize('platform_matches',[True,False])
def test_raw_platform_sku_spaces_must_match_without_trimming(platform_matches):
    from app.adapters.live_online_preparation import prepare_online_states
    capture,targets,inputs=sources()
    targets[0]['key']['sku']='S1 '
    record=inputs['platform']['records'][0]
    record['current_variants'][0]['sellerSku']='S1 '
    record['data']['skus'][0]['seller_sku']='S1 ' if platform_matches else 'S1'
    result=prepare_online_states(capture,targets,**inputs)
    assert bool(result['online']) is platform_matches
    if platform_matches:assert result['online'][0]['state']['key']['sku']=='S1 '


@pytest.mark.parametrize('reverse',[False,True])
def test_conflicting_target_warehouses_are_all_held_without_stopping_independent_targets(reverse):
    from app.adapters.live_online_preparation import prepare_online_states
    c,targets,inputs=sources()
    conflict=copy.deepcopy(targets[0]);conflict['key']['warehouse']='OTHER-WH'
    independent=copy.deepcopy(targets[0]);independent['key']['item_id']='I2'
    control=inputs['platform']['records'][0]
    variant=copy.deepcopy(control['current_variants'][0]);variant['sellerSkuId']='I2';control['current_variants'].append(variant)
    sku=copy.deepcopy(control['data']['skus'][0]);sku['id']='I2';control['data']['skus'].append(sku)
    candidates=[targets[0],conflict,independent]
    if reverse:candidates.reverse()
    result=prepare_online_states(c,candidates,**inputs)
    assert [entry['state']['key']['item_id'] for entry in result['online']]==['I2']
    assert {entry['target']['warehouse'] for entry in result['issues']}=={'WH-PH','OTHER-WH'}
    assert all('冲突' in entry['reason'] for entry in result['issues'])


def test_fixed_fee_ignores_dynamic_personal_and_shop_overrides():
    from app.adapters.live_online_preparation import prepare_online_states
    c,t,s=sources()
    parent=s["platform"]["records"][0]["company_parent"]
    parent["department"]="D1"
    rate=s["sales"]["overseas_rates"][0]
    rate.update(authType=2,departmentName="D1")
    s["sales"]["overseas_rates"].append({**rate,"authType":5,"totalRate":"99"})
    result=prepare_online_states(c,t,**s)
    assert not result["issues"]
    check=result["online"][0]["state"]["profit_check"]
    assert check["mode"]=="overseas" and check["department"]=="D1"
    assert Decimal(check["model"]["revenue_factor"])==Decimal("0.649589")


def test_no_overseas_inventory_never_uses_overseas_fee_as_direct_formula():
    from app.adapters.live_online_preparation import prepare_online_states
    c,t,s=sources()
    s["platform"]["records"][0]["current_variants"][0]["overseasStockSum"]=0
    result=prepare_online_states(c,t,**s)
    assert not result["online"]
    assert "店铺属性缺少唯一配置" in result["issues"][0]["reason"]


def test_th_online_vat_flows_into_profit_model_without_new_source():
    from app.adapters.live_online_preparation import prepare_online_states
    from test_sales_fee_inputs import direct_source
    c,targets,inputs=sources()
    targets[0]['key']['site']='TH'
    control=inputs['platform']['records'][0]
    parent=control['company_parent'];parent.update(taxVatRate='24.12',tkCategoryIdLeaf='600747')
    variant=control['current_variants'][0]
    variant.update(currency='THB',overseasStockSum=0,overseasStockWarehouseInfo='[]',localWeight='21',costPrice='2')
    control['data']['skus'][0]['price']['currency']='THB'
    inputs['sales']['currency_rates']=[{'name':'CNY','rate':'1'},{'name':'THB','rate':'0.1'}]
    _,rate=direct_source()
    config=inputs['fixed_fees']['config']
    configure_direct(config,rate,'TH')
    result=prepare_online_states(c,targets,**inputs)
    assert not result['issues']
    state=result['online'][0]['state']
    assert Decimal(state['profit_check']['model']['fixed_cost'])==Decimal('6.206')
    proof=next(iter(result['references']['proofs'].values()))['fee']['vat_source']
    assert proof['category_id']=='600747'
    assert proof['source_ref']=='PLATFORM/1'
    assert proof['observed_at']==control['observed_at']
    parent['taxVatRate']=None
    result=prepare_online_states(c,targets,**inputs)
    assert not result['online'] and 'VAT' in result['issues'][0]['reason']


@pytest.mark.parametrize('mode', ['overseas', 'direct'])
def test_erp_loss_is_priced_even_when_current_full_online_profit_is_positive(mode):
    from app.adapters.live_online_preparation import prepare_online_states
    from app.adapters.normalization import source_time
    from app.domain.engine import evaluate
    from app.domain.types import OnlineState, SiteContract, Snapshot, SourceLine
    from test_sales_fee_inputs import direct_source

    capture, targets, inputs = sources()
    control = inputs['platform']['records'][0]
    variant = control['current_variants'][0]
    variant.update(priceIncludeVat='200', marketPrice='100')
    control['data']['skus'][0]['price']['sale_price'] = '200'
    inputs['sales']['currency_rates'][1]['rate'] = '0.1'
    if mode == 'direct':
        _, rate = direct_source()
        variant.update(overseasStockSum=0, overseasStockWarehouseInfo='[]', localWeight='21', costPrice='2')
        config = inputs['fixed_fees']['config']
        configure_direct(config,rate,'PH')
    prepared = prepare_online_states(capture, targets, **inputs)
    assert not prepared['issues']
    state = OnlineState.model_validate(prepared['online'][0]['state'])
    assert state.profit_check.model.evaluate(MoneyRatio(Decimal('100'))).profit.decimal() > 0
    # ERP 已给出 -1 CNY 的订单修正一次毛利；汇率 0.1 CNY/PHP，补亏实际价为 110 PHP。
    loss = SourceLine(row_id='O1', order_id='O1', source='loss_allocatable', key=state.key,
        main_sku=state.main_sku, quantity='1', loss_amount='-1', currency='CNY',
        basis='order', allocation_reliable=True, fee_scope=state.fee_scope)
    snapshot = Snapshot(as_of=state.observed_at, business_date='2026-11-11', fx_date='2026-11-11',
        fx_rates={'CNY': '1', 'PHP': '0.1'}, fx_rate_unit='cny_per_currency',
        complete_sources=['loss_allocatable', 'loss_pending', 'blocked_allocatable', 'blocked_pending'],
        lines=[loss], online=[state], contracts={entry['contract']['site']:
            SiteContract.model_validate(entry['contract']) for entry in prepared['contracts']})
    decision = evaluate(snapshot, source_time(prepared['evaluated_at']))[0]
    assert decision.ready, decision.reason
    assert decision.target_actual == Decimal('110')
    assert decision.upload_price == Decimal('220')


def test_residual_overseas_stock_is_listed_for_the_affected_target_only():
    from app.adapters.live_online_preparation import prepare_online_states
    from test_sales_fee_inputs import direct_source

    capture, targets, inputs = sources()
    control = inputs['platform']['records'][0]
    first = control['current_variants'][0]
    first.update(overseasStockSum=0, localWeight='21', costPrice='2')
    # 第一条汇总为零却仍有海外库存，第二条是同行主 SKU 下仓配证据齐全的子商品。
    second = dict(first, sellerSkuId='I2', sellerSku='S2', localSellerSku='S2', overseasStockWarehouseInfo='[]')
    control['current_variants'].append(second)
    control['data']['skus'].append(dict(control['data']['skus'][0], id='I2', seller_sku='S2'))
    targets.append(dict(targets[0], erp_sku='S2', key=dict(targets[0]['key'], item_id='I2', sku='S2')))
    _, rate = direct_source()
    configure_direct(inputs['fixed_fees']['config'], rate, 'PH')
    prepared = prepare_online_states(capture, targets, **inputs)
    assert [row['state']['key']['item_id'] for row in prepared['online']] == ['I2']
    assert len(prepared['issues']) == 1
    assert prepared['issues'][0]['target']['item_id'] == 'I1'
    assert '仍有库存' in prepared['issues'][0]['reason']


def test_unknown_official_history_still_prepares_online_state():
    from app.adapters.live_online_preparation import prepare_online_states
    c,t,s=sources();s['official_history']['records']={}
    result=prepare_online_states(c,t,**s)
    assert len(result['online'])==1 and not result['issues']
    state=result['online'][0]['state']
    assert state['history_known'] is False and state['recent_price_log'] is None


def configure_direct(config, rate, site):
    config['shops']=[{'shopName':'SHOPPH','site':site,'mainlandId':1,'shop3pf':1,'property':'铺货店铺'}]
    config['public']=[{'id':t,'platform':'TIKTOK','site':site,'rateType':t,'associationCategory':False,
        'shopMainland':-1,'shop3pf':-1,'shopProperty':'全部','rateFormat':1 if t==4 else 0,
        'currency':'RMB' if t==4 else '', 'expense':rate[f]}
        for t,f in [(0,'vatRate'),(1,'procedureRate'),(2,'commissionRate'),(4,'warehouseCost')]]
    config['departments']=[{'departmentName':'D1','siteCode':site,'mainlandId':1,'shop3pf':1,
        **{k:rate[k] for k in ('returnRate','otherRate','marketingRate','packageFee','fixedFreight')}}]
    config['freight']=[{'id':1,'siteCode':site,'mainlandId':1,'shop3pf':1,'priceType':1,'fixedFreight':'0',
        'firstWeight':rate['freight']['base_weight_g'],'firstAmount':rate['freight']['base_price'],
        'secondWeight':rate['freight']['step_weight_g'],'secondAmount':rate['freight']['step_price']}]


def test_export_controls_use_explicit_company_status_without_fabricating_platform_status():
    from app.adapters.live_online_preparation import prepare_online_states
    c,t,s=sources()
    s['platform']['source_mode']='sales_batch_export_with_parent_list'
    data=s['platform']['records'][0]['data']
    for key in ['product_status','status','is_not_for_sale']:data.pop(key)
    data['skus'][0].pop('status_info')
    r=prepare_online_states(c,t,**s)
    assert len(r['online'])==1 and not r['issues']
    assert r['online'][0]['state']['sellable'] is True
    s['platform']['records'][0]['company_parent']['productStatus']=2
    r=prepare_online_states(c,t,**s)
    assert r['online'][0]['state']['sellable'] is False
