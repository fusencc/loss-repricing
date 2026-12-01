from datetime import date

from app.adapters import erp_void_capture as void
from app.config import Settings
from test_erp_bulk_capture import xlsx


def test_void_capture_submits_all_departments_before_poll_and_reuses_files(tmp_path):
    settings = Settings(_env_file=None, runtime_dir=tmp_path)
    day = date(2026, 11, 30)
    departments = ('Tiktok一部', 'Tiktok五部')
    requests = []
    tasks = {}
    failed = False

    def post(path, payload):
        nonlocal failed
        requests.append((path, payload))
        if path == void.ORDER_EXPORT:
            name = f'task-{len(tasks)+1}'
            tasks[name] = payload['department']
            return f'下载任务【{name}】后台执行中'
        assert path == void.TASKS
        result = []
        for name in tasks:
            is_failed = name == 'task-1' and not failed
            if is_failed:
                failed = True
            result.append({'fileName': name, 'source': 'orderList', 'id': name,
                           'status': 'failure' if is_failed else 'success', 'downloadUrl': name})
        return result

    def download(name):
        return xlsx(['订单编号', '订单状态', '平台', '集团', '部门', '作废时间'],
                    [[tasks[name], '作废', 'Tiktok', '集团二部', tasks[name], '2026-11-30 23:59:00']])

    hits, report = void.capture_void_departments(settings, day, departments, (post, download), tmp_path)
    assert [path for path, _ in requests[:3]] == [void.ORDER_EXPORT, void.ORDER_EXPORT, void.TASKS]
    assert requests[0][1] == {'status': 8, 'bloc': '集团二部', 'platformId': settings.erp_capture_platform_id,
                              'department': departments[0], 'timeType': 'cancelTime',
                              'startTime': '2026-11-30', 'endTime': '2026-11-30'}
    assert hits == set(departments)
    assert all(item['status'] == 'complete' for item in report.values())
    assert [body['department'] for path, body in requests if path == void.ORDER_EXPORT] == [
        *departments, departments[0]]
    requests.clear()
    assert void.capture_void_departments(settings, day, departments, (post, download), tmp_path)[0] == hits
    assert not requests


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
