import json
from decimal import Decimal

import pytest


def source():
    variant={'currency':'PHP','marketPrice':'30.745','overseasStockSum':114,
        'currentOverseasProfitMargin':'-14.93',
        'overseasStockWarehouseInfo':json.dumps([{'overseasWarehouses':['WH-PH'],'quantity':114,
            'jqCostpriceList':['1.0557'],'jqFreightList':['0.0532']}])}
    rate={'vatRate':'0','version':'fixed-test-v1','siteCode':'PH','totalRate':'35.0411','totalCost':'1.4503',
        'costOfCapital':'2','procedureRate':'2.24','platformRate':'12.8','returnRate':'8',
        'warehouseStorageRate':'0.0001','marketingRate':'10','otherRate':'0.001',
        'packageFee':'0.0001','warehouseCost':'0.7','warehouseCostDomestic':'0.0001',
        'overseaPackageFee':'0.2','publishFee':'0.0001','dischargeFee':'0.35','orderProcessFee':'0.2'}
    return variant,rate


def test_overseas_full_model_includes_marketing():
    from app.adapters.sales_fee_model import compile_overseas_fee
    from app.domain.money import MoneyRatio
    v,r=source();result=compile_overseas_fee(v,r,site='PH',company_cny_per_currency='0.1042')
    model=result['online_model']
    assert model.verified and model.revenue_factor==Decimal('0.649589')
    assert model.fixed_cost==Decimal('2.5592') and model.fixed_cost_divisor==Decimal('0.1042')
    assert result['proof']['reported_margin_percent']=='-14.93'
    assert result['proof']['fixed_cost_currency']=='CNY'
    current=MoneyRatio(Decimal('30.745'))
    target=current+MoneyRatio(Decimal('0.2949'),Decimal('0.1049'))
    assert model.evaluate(target).profit<MoneyRatio(Decimal(0))
    assert "model" not in result


@pytest.mark.parametrize('change', ['missing_cost', 'missing_component', 'conflicting_costs',
                                    'no_stocked_bucket', 'multiple_procurement', 'wrong_total'])
def test_unknown_or_conflicting_fee_input_is_not_approved(change):
    from app.adapters.sales_fee_model import compile_overseas_fee
    v,r=source()
    if change=='missing_cost':
        buckets=json.loads(v['overseasStockWarehouseInfo']);buckets[0]['jqCostpriceList']=[None]
        v['overseasStockWarehouseInfo']=json.dumps(buckets)
    elif change == 'conflicting_costs':
        buckets = json.loads(v['overseasStockWarehouseInfo'])
        buckets.append(dict(buckets[0], overseasWarehouses=['OTHER'], jqFreightList=['0.2']))
        v['overseasStockWarehouseInfo'] = json.dumps(buckets)
    elif change == 'no_stocked_bucket':
        v['overseasStockWarehouseInfo'] = '[]'
    elif change == 'multiple_procurement':
        buckets = json.loads(v['overseasStockWarehouseInfo'])
        buckets[0]['jqCostpriceList'] = ['1', '1.03']
        v['overseasStockWarehouseInfo'] = json.dumps(buckets)
    elif change == 'missing_component':
        del r['publishFee']
    else:
        r['totalCost'] = '1.440299'  # 差 0.010001，超过展示尾差上限。
    with pytest.raises(ValueError):
        compile_overseas_fee(v,r,site='PH',company_cny_per_currency='0.1042')


@pytest.mark.parametrize(('total_rate', 'total_cost'), [('35.04', '1.45'), ('35.0511', '1.4403')])
def test_display_total_difference_uses_exact_components(total_rate, total_cost):
    from app.adapters.sales_fee_model import compile_overseas_fee

    v,r=source()
    r.update(totalRate=total_rate, totalCost=total_cost)
    result = compile_overseas_fee(v,r,site='PH',company_cny_per_currency='0.1042')
    assert result['online_model'].revenue_factor == Decimal('0.649589')
    assert result['online_model'].fixed_cost == Decimal('2.5592')
    proof = result['proof']['display_total_check']
    assert Decimal(proof['rate_delta_percentage_points']) == abs(Decimal('35.0411') - Decimal(total_rate))
    assert Decimal(proof['cost_delta_cny_per_item']) == abs(Decimal('1.4503') - Decimal(total_cost))


def test_overseas_extra_public_commission_is_not_a_formula_input():
    from app.adapters.sales_fee_model import compile_overseas_fee
    v,r=source();r['publicCommissionRate']='10'
    result=compile_overseas_fee(v,r,site='PH',company_cny_per_currency='0.1042')
    assert result['online_model'].revenue_factor==Decimal('0.649589')
    r.pop('publicCommissionRate')
    assert compile_overseas_fee(v,r,site='PH',company_cny_per_currency='0.1042')['online_model']==result['online_model']


def test_overseas_fee_accepts_equal_unit_costs_across_warehouses_despite_stock_total_difference():
    from app.adapters.sales_fee_model import compile_overseas_fee

    variant, rate = source()
    buckets = json.loads(variant['overseasStockWarehouseInfo'])
    buckets.append(dict(buckets[0], overseasWarehouses=['OTHER'], quantity=2))
    variant['overseasStockWarehouseInfo'] = json.dumps(buckets)
    result = compile_overseas_fee(variant, rate, site='PH', company_cny_per_currency='0.1042')
    assert result['online_model'].fixed_cost == Decimal('2.5592')
    assert result['proof']['warehouse_groups'] == [['WH-PH'], ['OTHER']]
