from datetime import date
from io import BytesIO
from types import SimpleNamespace

from openpyxl import Workbook

from app.adapters.erp_bulk_capture import ORDER_EXPORT, TASKS
from app.adapters.erp_morning_capture import capture_morning
from app.adapters.erp_pricing import prepare_pricing
from app.services.erp_department_capture import department_captures
from app.services.erp_capture_store import find_order
from scripts.verify_erp_replay import check_originals


def workbook(orders):
    book = Workbook()
    sheet = book.active
    sheet.append(['订单编号', '修正一次毛利', '订单状态', '集团', '平台', '创建时间', '部门', '销售员',
                  '店铺', '商品SKU列表', 'item ID', '订单属性', '实体仓库名称', '毛利', '修正毛利', '订单金额', '运费金额'])
    for order, amount, *financial in orders:
        sheet.append([order, amount, '作废', '集团二部', 'Tiktok', '2026-12-02', 'Tiktok一部', 'A',
                      '店', 'Ax2', '123', '正常订单', '仓', 0, 0, *(financial or [12, 0])])
    stream = BytesIO()
    book.save(stream)
    return stream.getvalue()


def test_single_product_sources_feed_department_finance(tmp_path):
    requested = []
    data = {'delivery3': [('B', '-0.01'), ('Z', '0'), ('sample', '-2', '0.00', 3), ('overlap', '-2')],
            'no_delivery': [('N', '-1.01'), ('edge', '-1'), ('bad', None), ('overlap', '-2'),
                            ('free-loss', '-2', 0, 0), ('blank-amount', '-2', None, 0)]}

    def post(path, body, **kwargs):
        if path == ORDER_EXPORT:
            requested.append(body)
            return f"下载任务【{body['orderOptimizeList'][1]}】"
        assert path == TASKS
        return [{'status': 'success', 'source': 'orderList', 'fileName': flag, 'id': i, 'downloadUrl': flag}
                for i, flag in enumerate(data)]

    raw = capture_morning(SimpleNamespace(erp_capture_platform_id='TK', erp_capture_bloc='集团二部'),
                          date(2026, 12, 2), tmp_path, (post, lambda flag: workbook(data[flag])))
    assert requested == [dict(platformId='TK', timeType='createTime', startTime='2026-12-02',
                              endTime='2026-12-02', orderOptimizeList=['few', flag]) for flag in data]
    assert set(raw['observed_order_ids']) == {'B', 'N', 'sample', 'edge', 'bad', 'Z', 'overlap', 'free-loss', 'blank-amount'}
    assert raw['summary']['duplicate_order_ids'] == ['overlap']
    assert [g['candidate_order_ids'] for g in raw['groups']] == [['B'], ['N', 'blank-amount']]
    assert [g['excluded_candidate_order_ids'] for g in raw['groups']] == [['sample'], ['free-loss']]
    assert raw['groups'][1]['rejected_rows'][0]['orderid'] == 'bad'
    raw.update(capture_id='test-parent', tk_sample_order_ids=['sample', 'free-loss'])
    assert check_originals(raw)['failures'] == []
    assert find_order(raw, 'B')['groups'][0]['finance_batches'][0]['originals'] == raw['groups'][0]['files']
    views, unknown = department_captures(raw, ['Tiktok一部'])
    assert not unknown
    capture = dict(views['Tiktok一部'], capture_id='test-department')
    report = prepare_pricing(capture).report
    assert all(s['finance_complete'] and s['preparation_complete'] for s in report['source_coverage'])
    assert all(issue['code'] != 'order_status_conflict' for issue in report['issues'])


def test_failed_export_preserves_other_source(tmp_path):
    from app.adapters.base import SourceUnavailable

    def post(path, body, **kwargs):
        if path == ORDER_EXPORT:
            if body['orderOptimizeList'] == ['few', 'delivery3']:
                raise SourceUnavailable('导出失败')
            return '下载任务【nonblocked】'
        return [{'fileName': 'nonblocked', 'source': 'orderList', 'id': 2, 'status': 'success', 'downloadUrl': 'ok'}]

    raw = capture_morning(SimpleNamespace(erp_capture_platform_id='TK', erp_capture_bloc='集团二部'),
                          date(2026, 12, 2), tmp_path, (post, lambda url: workbook([('N', '-1.01')])))
    assert not raw['capture_complete']
    assert raw['not_read_groups'] == ['blocked_single']
    raw.update(capture_id='parent', tk_sample_order_ids=[])
    scopes, _ = department_captures(raw, ['Tiktok一部'])
    preview = prepare_pricing(dict(scopes['Tiktok一部'], capture_id='department')).report
    assert preview['evaluation_complete_sources'] == ['loss_single']
