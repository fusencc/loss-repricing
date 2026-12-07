"""离线覆盖常规候选去重与订单财务归属。"""


from app.adapters import erp_bulk_capture as bulk
from app.adapters.erp_pricing import prepare_pricing
from app.config import Settings
from app.services.erp_department_capture import department_captures
from scripts.verify_erp_replay import check_originals
from test_erp_bulk_capture import xlsx


class ExportSession:
    def __init__(self, finance, lists=None):
        self.finance, self.lists = finance, lists
        self.calls, self.batches = [], []

    def post(self, path, body, **kwargs):
        self.calls.append((path, body))
        if path == bulk.ORDER_EXPORT:
            self.batches.append(body['orderIdList'])
            return f'下载任务【{len(self.batches)}】'
        if path == bulk.TASKS:
            return [dict(source='orderList', fileName=str(n), id=n, status='success', downloadUrl=str(n))
                    for n in range(1, len(self.batches) + 1)]
        ids = self.lists[path, body['status']]
        if path == bulk.BLOCKED_LIST:
            return {'total': len(ids), 'records': [dict(orderid=i, jzfh='1', status=body['status'], platform='TikTok') for i in ids]}
        assert path == bulk.LOSS_EXPORT
        return xlsx(['订单编号', '平台', '集团', '订单状态'], [[i, 'Tiktok', 'GROUP', bulk.STATUS_LABELS[body['status']]] for i in ids])

    def download(self, number):
        orders = self.batches[int(number) - 1]
        headers = list(self.finance[orders[0]])
        return xlsx(headers, [[self.finance[i][h] for h in headers] for i in orders])


def test_morning_filters_both_loss_groups_without_second_finance_observation(tmp_path):
    excluded = ['sample']
    lists = {(bulk.BLOCKED_LIST, 4): ['b4', *excluded], (bulk.BLOCKED_LIST, 3): ['b3', *excluded],
             (bulk.LOSS_EXPORT, 4): ['b3', 'same-sku-4', *excluded],
             (bulk.LOSS_EXPORT, 3): ['b4', 'same-sku-3', *excluded]}
    dept = bulk.ERP_DEPARTMENTS[0]
    finance = {order: {'订单编号': order, '订单状态': label, '平台': 'Tiktok', '集团': 'GROUP', '部门': dept,
                       '店铺': 'SHOPPH', '毛利': '1', '修正毛利': '1', '修正一次毛利': '-1.01', '商品SKU列表': 'S1x1'}
               for order, label in [('b4', '可配货'), ('b3', '待处理'), ('same-sku-4', '可配货'), ('same-sku-3', '待处理')]}
    session = ExportSession(finance, lists)

    capture = bulk.capture_erp_bulk(Settings(_env_file=None, runtime_dir=tmp_path, erp_capture_bloc='GROUP'),
                                    excluded_order_ids=excluded, dedupe_blocked=True,
                                    web_session=(session.post, session.download))
    assert [(p, b['status']) for p, b in session.calls[:4]] == list(lists)
    assert session.batches == [['b4'], ['b3'], ['same-sku-4'], ['same-sku-3']]
    assert all(group['excluded_candidate_order_ids'] == ['sample'] for group in capture['groups'])
    assert capture['capture_complete'] and not check_originals(capture)['failures']
    children, unknown = department_captures(dict(capture, capture_id='parent', tk_sample_order_ids=['sample']), [dept])
    child = children[dept]
    assert not unknown
    assert child['observed_sources']['b4'] == ['blocked_allocatable', 'loss_pending']
    assert child['observed_sources']['b3'] == ['blocked_pending', 'loss_allocatable']
    preview = prepare_pricing(dict(child, capture_id='child')).report
    assert preview['evaluation_complete_sources'] == list(bulk.SOURCES)
    assert not any(issue['code'] == 'missing_order_finance' for issue in preview['issues'])
    assert [r['source'] for r in preview['references']['order_finance']['b4']] == ['blocked_allocatable']


def test_finance_submits_batches_before_polling_and_preserves_batch_order(tmp_path):
    from app.adapters import erp_bulk_capture as bulk

    orders = ['A', 'B']
    headers = ['订单编号', '订单状态', '平台', '集团', '部门', '毛利', '修正毛利', '修正一次毛利']
    rows = {order: [order, '可配货', 'Tiktok', '集团二部', 'Tiktok一部', -1, -1, -1] for order in orders}
    events = []
    polls = 0

    def post(path, body, **kwargs):
        nonlocal polls
        events.append(path)
        if path == bulk.LOSS_EXPORT:
            return xlsx(headers, rows.values())
        if path == bulk.ORDER_EXPORT:
            return f'下载任务【{body["orderIdList"][0]}】'
        polls += 1
        return [{'fileName': order, 'source': 'orderList', 'id': order,
                 'status': 'processing' if order == 'A' and polls == 1 else 'success',
                 'downloadUrl': order} for order in orders]

    settings = Settings(_env_file=None, runtime_dir=tmp_path)
    result = bulk.capture_erp_bulk(settings, source='loss_allocatable', export_batch_size=1,
                                   web_session=(post, lambda key: xlsx(headers, [rows[key]])))
    assert events == [bulk.LOSS_EXPORT, bulk.ORDER_EXPORT, bulk.ORDER_EXPORT, bulk.TASKS, bulk.TASKS]
    assert [r['orderid'] for r in result['groups'][0]['rows']] == orders
    assert result['capture_complete']


def test_four_sources_keep_blocked_orders_and_exclude_only_void_before_finance(tmp_path):
    from app.adapters import erp_bulk_capture as bulk

    headers = ['订单编号', '订单状态', '平台', '集团', '部门', '毛利', '修正毛利', '修正一次毛利']
    expected = {
        4: (['common', 'void', 'loss-only'], ['common', 'void', 'blocked-only']),
        3: (['pending-loss', 'pending-void'], ['pending-blocked', 'pending-void']),
    }
    submissions = {}

    def workbook(ids, status):
        return xlsx(headers, [[order, bulk.STATUS_LABELS[status], 'Tiktok', '集团二部', 'Tiktok一部', -1, -1, -1]
                              for order in ids])

    def post(path, body, **kwargs):
        if path == bulk.BLOCKED_LIST:
            status = body['status']
            ids = expected[status][1]
            return {'records': [{'orderid': order, 'status': str(status), 'jzfh': '1', 'platform': 'Tiktok'}
                                for order in ids], 'total': len(ids)}
        if path == bulk.LOSS_EXPORT:
            return workbook(expected[body['status']][0], body['status'])
        if path == bulk.ORDER_EXPORT:
            name = str(len(submissions))
            submissions[name] = body['orderIdList']
            return f'下载任务【{name}】'
        return [{'fileName': name, 'source': 'orderList', 'id': name,
                 'status': 'success', 'downloadUrl': name} for name in submissions]

    settings = Settings(_env_file=None, runtime_dir=tmp_path)
    result = bulk.capture_erp_bulk(settings, excluded_order_ids={'void', 'pending-void'},
                                  web_session=(post, lambda name: workbook(
                                      submissions[name], 4 if name in ('0', '2') else 3)))
    assert list(submissions.values()) == [
        ['common', 'loss-only'], ['pending-loss'], ['common', 'blocked-only'], ['pending-blocked']]
    assert [group['excluded_candidate_order_ids'] for group in result['groups']] == [
        ['void'], ['pending-void'], ['void'], ['pending-void']]
    assert result['capture_complete']
