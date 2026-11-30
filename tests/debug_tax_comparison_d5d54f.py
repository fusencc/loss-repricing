"""仅用合成数据复现税前价比较；显式指定本文件才运行。"""
from decimal import Decimal
import json
from pathlib import Path
from time import time_ns
from types import SimpleNamespace

import pytest

from app.adapters.http import _check_collection
from app.adapters.normalization import ONLINE_FIELDS
from app.adapters.live_online_preparation import prepare_online_states
from app.domain.engine import SITE_CURRENCIES
from app.domain.types import VariantKey
from app.services.execution import _increase_skip
from test_live_online_preparation import sources


def log(h, data):
    # region agent log
    with Path('/home/developer/projects/loss-repricing/.cursor/debug-d5d54f.log').open('a') as f:
        print(json.dumps(dict(sessionId='d5d54f', runId='offline', hypothesisId=h, location='debug_tax_comparison_d5d54f.py', message='synthetic probe', data=data, timestamp=time_ns()//1_000_000), ensure_ascii=False), file=f)
    # endregion


def decision(state, upload):
    return SimpleNamespace(key=VariantKey.model_validate(state['key']), upload_price=Decimal(upload), upload_column='税后价格', trace={'online_rows':[state]})


def test_http_contract():
    spec = dict(version='v1', service='vendor', method='GET', path='/online', as_of_path='as_of', business_date_path='day', records_path='rows', field_map={k:k for k in ONLINE_FIELDS})
    _check_collection('online', spec, {'vendor'})
    spec['field_map']['tax_exclusive_price'] = 'price.net'
    try:
        _check_collection('online', spec, {'vendor'})
    except ValueError as e:
        log('http', {'without_field':'accepted','with_field':str(e)})
        raise


@pytest.mark.parametrize(('original','upload','freight'), [(None,'62','0'), ('0','62','0'), ('-2','62','63'), ('90','62','0')])
def test_baseline(original, upload, freight):
    c,t,s = sources()
    control = s['platform']['records'][0]
    price = control['data']['skus'][0]['price']
    price['tax_exclusive_price'] = original
    control['data']['skus'].insert(0, {'id':'other','seller_sku':'other','price':{'tax_exclusive_price':'1'}})
    control['company_parent']['taxVatRate'] = '0'
    control['current_variants'][0]['logisticsCost'] = freight
    report = prepare_online_states(c,t,**s)
    if not report['online']:
        log('baseline', {'original':original,'accepted_state':False})
        assert original is None or Decimal(original)<=0
        return
    state = report['online'][0]['state']
    skip = _increase_skip(decision(state, upload))
    log('baseline', {'original':original,'selected':state['tax_exclusive_price'],'expected_net':str(Decimal(upload)-Decimal(freight)), 'gate':skip or 'passed'})
    assert state['tax_exclusive_price'] == original
    assert skip is not None


def test_sites():
    c,t,s = sources()
    for site, currency in SITE_CURRENCIES.items():
        unit = Decimal(1) if currency=='VND' else Decimal('0.01')
        row = dict(key=dict(t[0]['key'],site=site),currency=currency,tax_exclusive_price='100',sales_vat_percent='10',cross_border_logistics_cost='2')
        outcomes = [_increase_skip(decision(row,(102+unit*n)*Decimal('1.10'))) is None for n in (Decimal('0.9'), Decimal(1))]
        log('precision', {'site':site,'sub_unit_passed':outcomes[0],'one_unit_passed':outcomes[1]})
        assert outcomes == [False,True]
