from datetime import date, datetime, time, timedelta
from app.services.store import BEIJING

from app.adapters import erp_void_capture as void
from app.config import Settings
from test_erp_bulk_capture import xlsx


def test_void_capture_submits_all_departments_before_poll_and_reuses_files(tmp_path):
    settings = Settings(_env_file=None, runtime_dir=tmp_path)
    day = date(2026, 11, 30)
    window = (datetime.combine(day, time(11), BEIJING), datetime.combine(day, time(18), BEIJING))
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
                    [[tasks[name], '作废', 'Tiktok', '集团二部', tasks[name], '2026-11-30 17:59:59']])

    hits, report = void.capture_void_departments(settings, window, departments, (post, download), tmp_path)
    assert [path for path, _ in requests[:3]] == [void.ORDER_EXPORT, void.ORDER_EXPORT, void.TASKS]
    assert requests[0][1] == {'status': 8, 'bloc': '集团二部', 'platformId': settings.erp_capture_platform_id,
                              'department': departments[0], 'timeType': 'cancelTime',
                              'startTime': '2026-11-30', 'endTime': '2026-11-30'}
    assert hits == set(departments)
    assert all(item['status'] == 'complete' for item in report.values())
    assert [body['department'] for path, body in requests if path == void.ORDER_EXPORT] == [
        *departments, departments[0]]
    requests.clear()
    assert void.capture_void_departments(settings, window, departments, (post, download), tmp_path)[0] == hits
    assert not requests


def test_void_bad_rows_do_not_hide_good_orders_from_the_same_window(tmp_path):
    settings = Settings(_env_file=None, runtime_dir=tmp_path)
    day = date(2026, 11, 30)
    window = (datetime.combine(day - timedelta(days=1), time(18), BEIJING), datetime.combine(day, time(11), BEIJING))
    dept = 'Tiktok一部'
    def post(path, body):
        if path == void.ORDER_EXPORT:
            return '下载任务【void-1】'
        return [{'id': '1', 'source': 'orderList', 'fileName': 'void-1', 'status': 'success', 'downloadUrl': '/1'}]
    rows = [[order, '作废', 'Tiktok', '集团二部', dept, stamp] for order, stamp in
            [('OK', '2026-11-30 06:05:00'), ('WRONG-DAY', '2026-12-01'), (12345, '2026-11-30')]]
    session = (post, lambda _: xlsx(list(void.FIELDS[:6]), rows))
    ids, reports = void.capture_void_departments(settings, window, [dept], session, tmp_path)
    assert ids == {'OK'} and reports[dept]['skipped_rows'] == 2
    assert reports[dept]['order_ids'] == ['OK']


def test_void_capture_marks_only_orders_with_known_nonnegative_margin(tmp_path):
    settings = Settings(_env_file=None, runtime_dir=tmp_path)
    day = date(2026, 12, 1)
    window = (datetime.combine(day, time(11), BEIJING), datetime.combine(day, time(18), BEIJING))
    dept = 'Tiktok一部'

    def post(path, body):
        if path == void.ORDER_EXPORT:
            return '下载任务【void-1】'
        return [{'id': '1', 'source': 'orderList', 'fileName': 'void-1', 'status': 'success', 'downloadUrl': '/1'}]

    margins = [('positive', 1.23), ('zero', 0), ('loss', -1), ('empty', None),
               ('invalid', 'NaN'), ('mixed', 1), ('mixed', -1), ('incomplete', 1), ('incomplete', None)]
    rows = [[order, '作废', 'Tiktok', '集团二部', dept, '2026-12-01 12:00:00', margin]
            for order, margin in margins]
    session = (post, lambda _: xlsx(
        ['订单编号', '订单状态', '平台', '集团', '部门', '作废时间', '修正一次毛利'], rows))
    ids, reports = void.capture_void_departments(settings, window, [dept], session, tmp_path)
    assert ids == {order for order, _ in margins}
    assert reports[dept]['nonnegative_order_ids'] == ['positive', 'zero']
    assert void.capture_void_departments(settings, window, [dept], session, tmp_path) == (ids, reports)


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


def test_adjacent_void_exports_split_cutoffs_and_resume_only_their_own_checkpoints(tmp_path):
    settings = Settings(_env_file=None, runtime_dir=tmp_path)
    dept = 'Tiktok一部'
    orders = [
        ('before', '2026-11-30 10:59:59'), ('overnight', '2026-11-30 11:00:00'),
        ('morning', '2026-12-01 10:59:59.999'), ('midday', '2026-12-01 11:00:00'),
        ('afternoon', datetime(2026, 12, 1, 17, 59, 59)), ('evening', '2026-12-01 18:00:00'),
        ('next-day', '2026-12-02 00:00:00'), ('invalid', 'invalid'),
    ]
    workbook = xlsx(list(void.FIELDS), [[order, '作废', 'Tiktok', '集团二部', dept, stamp] for order, stamp in orders])
    requests = []

    def post(path, body):
        if path == void.ORDER_EXPORT:
            requests.append((body['startTime'], body['endTime']))
            return '下载任务【void】'
        return [{'id': '1', 'source': 'orderList', 'fileName': 'void', 'status': 'success', 'downloadUrl': '/1'}]

    from datetime import date
    from app.services.void_schedule import void_window

    windows = [void_window(date(2026, 12, day), 11) for day in (1, 2)]
    expected = [{'overnight', 'morning'}, {'midday', 'afternoon', 'evening', 'next-day'}]
    for window, wanted in zip(windows, expected):
        collect = lambda: void.capture_void_departments(settings, window, [dept], (post, lambda _: workbook), tmp_path)
        assert collect()[0] == wanted
        assert collect()[0] == wanted
    assert requests == [('2026-11-30', '2026-12-01'), ('2026-12-01', '2026-12-02')]
