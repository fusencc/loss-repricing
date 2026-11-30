"""部门单商品上传及价格回读；所有外部端点仅通过模拟传输访问。"""
import io
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier
from decimal import Decimal
from email import policy
from email.parser import BytesParser
from uuid import uuid4

import httpx
import pytest
from openpyxl import load_workbook

from app.adapters.base import SourceUnavailable
from app.adapters.erp_price_upload import ERP_UPLOAD_TRACE, ErpPriceTransport
from app.adapters.http import UPLOAD_PATH
from app.adapters.sales_auth import LOGIN_PATH
from app.config import Settings
from app.domain.engine import evaluate
from app.services.store import BEIJING
from fake_adapter import DemoAdapter


@pytest.mark.parametrize('response_lost,readback,expected_status', [
    (False, 'live_price', 'accepted'), (True, 'live_price', 'accepted'),
    (False, 'wrong_sku', 'unknown'), (True, 'no_new_task', 'unknown'),
    (False, 'pending_task', 'unknown'), (False, 'failed_task', 'rejected'),
    (False, 'changed_retail', 'accepted'), (False, 'logs_unavailable', 'blocked'),
    (True, 'preflight_recovers', 'accepted'),
])
@pytest.mark.parametrize('is_local_shop', [False, True])
def test_single_department_upload_and_task_only_lookup(tmp_path, monkeypatch, response_lost, readback, expected_status, is_local_shop):
    now = datetime.now(timezone.utc)
    day = now.astimezone(BEIJING).date()
    snapshot = DemoAdapter(tmp_path).collect(day)
    online = snapshot.online[0].model_copy(update={"is_local_shop": is_local_shop})
    snapshot.online[0] = online
    online.discount_off_percent = Decimal(0)
    online.marketing_price = online.retail_price
    key = online.key
    decision = next(row for row in evaluate(snapshot, snapshot.as_of) if row.ready and row.key == key)
    assert decision.upload_column == ("税前价格" if is_local_shop else "税后价格")
    shop = '部门测试店'
    sent = []
    live_reads = []
    log_queries = []
    live_retail = decision.upload_price + Decimal(1)
    live_actual = (live_retail * Decimal('.90')).quantize(Decimal('.01'))
    assert live_actual != decision.upload_price
    task = {'id': 'new', 'type': 2, 'status': 2, 'shopName': shop, 'productId': key.product_id,
            'sellerSkuId': key.item_id, 'priceIncludeVat': None if is_local_shop else str(decision.upload_price),
            'priceNew': str(decision.upload_price) if is_local_shop else str(decision.upload_price - 1)}

    def request(req):
        if req.url.path == LOGIN_PATH:
            return httpx.Response(200, json={'access_token': 'fake', 'expires_in': 600})
        if req.url.path == UPLOAD_PATH:
            sent.append(req)
            if response_lost:
                raise httpx.ReadTimeout('mock upload response lost', request=req)
            return httpx.Response(200, json={'resp_code': 0, 'resp_msg': '上传完成,'})
        if req.url.path.endswith('/operationLog/findByPage'):
            log_queries.append(json.loads(req.content))
            if readback == 'logs_unavailable' or (readback == 'preflight_recovers' and len(log_queries) <= 2):
                raise httpx.ReadTimeout('mock log read timeout', request=req)
            rows = [task | {'id': 'old'}]
            if sent and readback != 'no_new_task':
                status = {'pending_task': 1, 'failed_task': 3}.get(readback, 2)
                rows.append(task | {'status': status, 'sellerSkuId': 'OTHER' if readback == 'wrong_sku' else key.item_id})
            return httpx.Response(200, json={'resp_code': 0, 'datas': {'count': len(rows), 'data': rows}})
        pytest.fail(f'Unexpected endpoint {req.url.path}')

    config = Settings(_env_file=None, runtime_dir=tmp_path, live_submit_enabled=True,
                      vendor_username='mock', vendor_password='mock')
    execution_id = str(uuid4())
    with httpx.Client(transport=httpx.MockTransport(request)) as client:
        transport = ErpPriceTransport(config, client)
        if expected_status == 'blocked':
            expected_error = SourceUnavailable if readback == 'logs_unavailable' else ValueError
            with pytest.raises(expected_error):
                transport.prepare(execution_id, 'batch', day, shop, decision)
            assert not sent
            assert len(log_queries) == 3
            return
        proof = transport.prepare(execution_id, 'batch', day, shop, decision)
        if readback == 'preflight_recovers':
            assert len(log_queries) == 3 and log_queries[0] == log_queries[1] == log_queries[2]
        assert proof['previous_log_ids'] == ['old'] and not sent
        assert live_reads == []  # 上传前只使用本轮算价证据，不再读取商品现态。
        decision.trace[ERP_UPLOAD_TRACE] = proof
        if not response_lost and readback == 'live_price':
            from app.adapters.excel import price_upload_workbook
            simultaneous = Barrier(2)

            def build(*args):
                simultaneous.wait(timeout=5)
                return price_upload_workbook(*args)

            monkeypatch.setattr('app.adapters.manual_live.price_upload_workbook', build)
            with ThreadPoolExecutor(2) as pool:
                calls = [pool.submit(transport.submit, execution_id, decision) for _ in range(2)]
                assert sorted(call.result().status for call in calls) == ['accepted', 'unknown']
        else:
            result = transport.submit(execution_id, decision)
            assert result.status == ('unknown' if response_lost else 'accepted')
        assert transport.submit(execution_id, decision).status == 'unknown'
        restored = ErpPriceTransport(config, client)
        tomorrow = now + timedelta(days=1)
        monkeypatch.setattr('app.adapters.erp_price_upload.utcnow', lambda: tomorrow)
        task_id = None if response_lost else 'new'
        outcome = restored.lookup(execution_id, task_id, decision)
        end_day = tomorrow.astimezone(BEIJING).date() if task_id else day
        assert log_queries[-1]['createTimeEnd'] == f'{end_day} 23:59:59'
        assert outcome.status == expected_status
        assert outcome.actual_price is None and outcome.observed_at is None
        assert live_reads == []  # MockTransport rejects any product/variant query.
    assert len(sent) == 1
    headers = f"Content-Type: {sent[0].headers['content-type']}\r\n\r\n".encode()
    body = BytesParser(policy=policy.default).parsebytes(headers + sent[0].content)
    book = load_workbook(io.BytesIO(next(body.iter_parts()).get_payload(decode=True)))
    try:
        values = [cell.value for cell in book.active[2]]
        assert values[:3] == [shop, key.product_id, key.item_id]
        upload_index = 3 if is_local_shop else 4
        assert Decimal(str(values[upload_index])) == decision.upload_price
        assert values[7 - upload_index] is None
        assert values[5:] == [None] * 4
    finally:
        book.close()
