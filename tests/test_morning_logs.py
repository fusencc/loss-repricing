from datetime import date
from contextlib import closing
import pytest
import json

from openpyxl import Workbook, load_workbook

from app.config import Settings
from app.db import Base, create_database
from app.models import Batch, Item, Execution
from app.services import morning_log


DAY = date(2026, 11, 25)
HEADERS = ('处理时间', '销售员', 'SKU', '商品ID', '产品ID', '店铺ID', '站点', '仓配',
           '状态', '原实际营销价', '目标实际营销价', '上传价', '币种', '处理说明')


def setup_log(tmp_path, monkeypatch):
    engine, factory = create_database(f'sqlite:///{tmp_path / "logs.db"}')
    Base.metadata.create_all(engine)
    config = Settings(_env_file=None, runtime_dir=tmp_path)
    monkeypatch.setattr('app.services.erp_capture_store.load_capture', lambda *_: {
        'groups': [{'rows': [{'orderid': order, 'fields': {
            '订单编号': order, '店铺': 'Tiktok-583TH', '销售员': '杨颖'}}
            for order in ('erp-order', 'unknown-order', 'second-order')]}]})
    with factory.begin() as session:
        session.add(Batch(id='batch', run_key='erp-roster:job:杨颖:2026-11-25',
                          business_date='2026-11-25', mode='live', status='completed',
                          created_at='2026-11-25T01:00:00+00:00',
                          snapshot={'source_versions': {'erp_roster_salesperson': '杨颖',
                                                       'erp_roster_department': 'Tiktok十二部'}}, summary={}))
        session.flush()
        for n, state in enumerate(('verified', 'unknown', None)):
            key = dict(platform='TikTok', shop_id='1919695864650514433', site='TH',
                       product_id='1738438776194172241', item_id=f'173843884476462011{n}',
                       sku=f'SKU-{n}', warehouse='东莞仓库')
            decision = {'key': key, 'current_actual': '1.23499', 'target_actual': '2.345',
                        'upload_price': '4.6800', 'trace': {'station_currency': 'THB',
                        'source_versions': {'erp_capture_id': 'capture'}, 'source_rows': [
                            {'order_id': 'erp-order' if n == 0 else 'unknown-order'},
                            {'order_id': 'erp-order' if n == 0 else 'unknown-order'}]}}
            session.add(Item(id=f'item-{n}', batch_id='batch', variant_id=f'variant-{n}', key=key,
                             status='已核验' if state == 'verified' else '待核验' if state else '不调价',
                             phase='verified' if state == 'verified' else 'pending', reason='持久原因',
                             decision=decision, updated_at='2026-11-25T02:00:00+00:00'))
            session.flush()
            if state:
                session.add(Execution(id=f'exec-{n}', item_id=f'item-{n}', variant_id=f'variant-{n}',
                                      state=state, request=decision, response={},
                                      evidence={'actual_price': '2.34', 'confirmed_at': '2026-11-25T02:00:00+00:00'},
                                      created_at='2026-11-25T01:00:00+00:00', updated_at='2026-11-25T02:00:00+00:00'))
    return engine, factory, config


def test_detail_log_has_fourteen_columns_and_regenerates_after_upload_acceptance(tmp_path, monkeypatch):
    engine, factory, config = setup_log(tmp_path, monkeypatch)
    path = morning_log.save_morning_log(config, DAY, factory=factory)
    with closing(load_workbook(path)) as book:
        rows = list(book['明细'].values)
        assert book.sheetnames == ['明细']
        assert rows[0] == HEADERS
        assert len(rows) == 4
        by_sku = {row[2]: row for row in rows[1:]}
        assert by_sku['SKU-0'][1:8] == ('杨颖', 'SKU-0', '1738438844764620110', '1738438776194172241',
                                  '1919695864650514433', 'TH', '东莞仓库')
        assert by_sku['SKU-0'][9:12] == ('1.23', '2.35', '4.68')
        assert by_sku['SKU-1'][8] == '待核验'
        assert by_sku['SKU-1'][-1] == '上传结果待确认，请勿重复上传'
    with factory.begin() as session:
        execution = session.get(Execution, 'exec-1')
        execution.state, execution.response = 'accepted', {'status': 'accepted'}
        execution.evidence = {}
    morning_log.save_morning_log(config, DAY, factory=factory)
    with closing(load_workbook(path)) as book:
        assert {row[2]: row[8] for row in list(book['明细'].values)[1:]}['SKU-1'] == '已提价'
    engine.dispose()


@pytest.mark.parametrize(('state', 'receipt', 'row_status', 'priced'), [
    ('accepted', 'accepted', None, True), ('uploaded', 'accepted', None, True),
    ('mismatch', 'accepted', None, True), ('mismatch', 'unknown', None, False),
    ('submitting', 'accepted', None, False), ('failed', 'accepted', 'rejected', False),
])
def test_success_log_refresh_uses_accepted_upload_not_price_readback(tmp_path, monkeypatch, state, receipt, row_status, priced):
    engine, factory, config = setup_log(tmp_path, monkeypatch)
    path = morning_log.save_success_log(config, DAY, factory=factory)
    initial = path.read_bytes()
    morning_log.save_success_log(config, DAY, factory=factory)
    assert path.read_bytes() == initial
    with factory.begin() as session:
        execution = session.get(Execution, 'exec-1')
        execution.state = state
        execution.response, execution.evidence = {'status': receipt}, {'row_status': row_status}
    morning_log.save_success_log(config, DAY, factory=factory)
    with closing(load_workbook(path)) as book:
        assert [row[0] for row in list(book['成功清单'].values)[1:]] == (
            ['1738438776194172241', '1738438776194172241'] if priced else ['1738438776194172241'])
    engine.dispose()


def test_damaged_content_cache_does_not_block_workbook(tmp_path, monkeypatch):
    engine, factory, config = setup_log(tmp_path, monkeypatch)
    path = morning_log.save_morning_log(config, DAY, factory=factory)
    path.with_suffix('.content.json').write_bytes(b'\xff')
    with factory.begin() as session:
        session.get(Item, 'item-2').reason = '更新后的说明'
    morning_log.save_morning_log(config, DAY, factory=factory)
    with closing(load_workbook(path)) as book:
        assert any(row[-1] == '更新后的说明' for row in book['明细'].values)
    engine.dispose()


def test_unmatched_source_order_skips_only_that_order(tmp_path, monkeypatch, caplog):
    engine, factory, config = setup_log(tmp_path, monkeypatch)
    with factory.begin() as session:
        execution = session.get(Execution, 'exec-0')
        request = json.loads(json.dumps(execution.request))
        request['trace']['source_rows'].append({'order_id': 'missing-order'})
        execution.request = request
    path = morning_log.save_success_log(config, DAY, factory=factory)
    with closing(load_workbook(path)) as book:
        assert [row[0] for row in list(book['成功清单'].values)[1:]] == ['1738438776194172241']
    assert '订单归属缺失或不唯一' in caplog.text
    engine.dispose()


def test_background_readback_does_not_write_logs(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from datetime import datetime, timezone
    from app.worker import Worker
    engine, factory, config = setup_log(tmp_path, monkeypatch)
    config = config.model_copy(update={'ding_tk_morning_log_folder': 'own',
        'ding_cancellation_log_folder': 'luodi', 'erp_roster_schedule_enabled': False})
    calls = []
    monkeypatch.setattr('app.services.notifications.dispatch_notices', lambda *_: None)
    monkeypatch.setattr(morning_log, 'publish_morning_log', lambda *_, success=False: calls.append(success))
    def reconcile():
        with factory.begin() as session:
            session.get(Item, 'item-1').status = '已核验'
            session.get(Execution, 'exec-1').state = 'verified'
    worker = Worker(factory, SimpleNamespace(config=config, reconcile=reconcile))
    worker.tick(datetime(2026, 11, 25, 8, 0, tzinfo=timezone.utc).timestamp())
    assert calls == []
    assert not (tmp_path / 'morning-logs').exists()
    assert not (tmp_path / 'success-logs').exists()
    engine.dispose()


def test_success_log_skips_a_record_without_product_id(tmp_path, monkeypatch):
    engine, factory, config = setup_log(tmp_path, monkeypatch)
    with factory.begin() as session:
        item = session.get(Item, 'item-0')
        item.key = {**item.key, 'product_id': ''}
        execution = session.get(Execution, 'exec-0')
        execution.request = {**execution.request, 'key': item.key}
    path = morning_log.save_success_log(config, DAY, factory=factory)
    with closing(load_workbook(path)) as book:
        assert list(book['成功清单'].values)[1:] == []
    engine.dispose()


def test_success_log_exports_product_id_preserving_order_and_child_rows(tmp_path, monkeypatch):
    engine, factory, config = setup_log(tmp_path, monkeypatch)
    with factory.begin() as session:
        first = session.get(Execution, 'exec-0')
        request = json.loads(json.dumps(first.request))
        request['trace']['source_rows'].append({'order_id': 'second-order'})
        first.request = request
        second = session.get(Execution, 'exec-1')
        second.state, second.response = 'accepted', {'status': 'accepted'}
        request = json.loads(json.dumps(second.request))
        request['trace']['source_rows'] = [{'order_id': 'erp-order'}]
        second.request = request
    path = morning_log.save_success_log(config, DAY, factory=factory)
    assert path.name == '11.25早上运行日志-调价.xlsx'
    detail_path = morning_log.save_morning_log(config, DAY, factory=factory)
    assert detail_path.name == '11.25早上运行日志.xlsx'
    assert path.parent != detail_path.parent
    with closing(load_workbook(path)) as book:
        assert book.sheetnames == ['成功清单', '失败清单', '汇总']
        assert list(book['成功清单'].values) == [
            ('itemID', '店铺', '销售', '状态'),
            ('1738438776194172241', 'Tiktok-583TH', '杨颖', '提价成功'),
            ('1738438776194172241', 'Tiktok-583TH', '杨颖', '提价成功'),
            ('1738438776194172241', 'Tiktok-583TH', '杨颖', '提价成功'),
        ]
        assert list(book['失败清单'].values) == [('itemID', '店铺', '销售', '失败原因')]
        assert list(book['汇总'].values)[1][1:] == (3, 3, 0, 0)
    engine.dispose()


def test_daily_run_writes_both_logs_only_after_all_price_attempts(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from datetime import datetime, timezone
    from app.worker import Worker
    from app.services.store import enqueue

    engine, factory, config = setup_log(tmp_path, monkeypatch)
    config = config.model_copy(update={'ding_tk_morning_log_folder': 'own',
        'ding_cancellation_log_folder': 'luodi', 'coordination_required': False})
    events = []

    def run_batch(job_id):
        assert events == []
        events.extend(['first-item-finished', 'last-item-finished'])
        # 仍有 unknown 执行，不要求全部核验成功才写日志。
        with factory() as session:
            assert session.get(Execution, 'exec-1').state == 'unknown'
        return 'batch'

    def publish(config, path, *, success=False):
        from app.models import Job
        assert events[:2] == ['first-item-finished', 'last-item-finished']
        with factory() as session:
            job = session.query(Job).one()
            assert job.state == 'done' and job.payload['archive_pending']
        events.append(('publish', success))

    monkeypatch.setattr(morning_log, 'publish_morning_log', publish)
    enqueue(factory, 'run', {'date': DAY.isoformat()}, f'daily:{DAY.isoformat()}')
    worker = Worker(factory, SimpleNamespace(config=config, reconcile=lambda: None, run_batch=run_batch))
    now = datetime(2026, 11, 25, 8, tzinfo=timezone.utc).timestamp()
    worker.tick(now)
    assert events == ['first-item-finished', 'last-item-finished', ('publish', False), ('publish', True)]
    worker.tick(now + 61)
    assert len(events) == 4
    with factory() as session:
        from app.models import Job
        assert 'archive_pending' not in session.query(Job).one().payload
    engine.dispose()


def test_evening_job_publishes_only_its_results_to_luodi_as_a_separate_file(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    from types import SimpleNamespace

    from app.models import Job
    from app.services.store import ERP_DEPARTMENT_RUN, enqueue
    from app.worker import Worker

    engine, factory, config = setup_log(tmp_path, monkeypatch)
    config = config.model_copy(update={'ding_tk_morning_log_folder': 'own',
                                       'ding_cancellation_log_folder': 'luodi'})
    morning = morning_log.save_success_log(config, DAY, factory=factory)
    morning_content = morning.read_bytes()
    evening_product_id = '1738438776194179999'
    with factory.begin() as session:
        session.add(Batch(id='evening-batch', run_key='erp-department:2026-11-25:Tiktok十二部:evening',
                          business_date=DAY.isoformat(), mode='live', status='completed',
                          created_at='2026-11-25T11:00:00+00:00',
                          snapshot={'source_versions': {'erp_department': 'Tiktok十二部'}}, summary={}))
        session.flush()
        morning_item = session.get(Item, 'item-0')
        key = {**morning_item.key, 'product_id': evening_product_id}
        morning_request = session.get(Execution, 'exec-0').request
        trace = {**morning_request['trace'], 'erp_department': {
            'department': 'Tiktok十二部', 'salesperson': '杨颖', 'shop_name': 'Tiktok-583TH',
        }}
        request = {**morning_request, 'key': key, 'trace': trace}
        session.add(Item(id='evening-item', batch_id='evening-batch', variant_id='variant-0',
                         key=key, status='已核验', phase='verified', reason='',
                         decision=request, updated_at='2026-11-25T11:30:00+00:00'))
        session.flush()
        session.add(Execution(id='evening-exec', item_id='evening-item', variant_id='variant-0',
                              state='verified', request=request, response={}, evidence={},
                              created_at='2026-11-25T11:00:00+00:00', updated_at='2026-11-25T11:30:00+00:00'))

    job_id = enqueue(factory, ERP_DEPARTMENT_RUN, {'date': DAY.isoformat(), 'evening_archive': True},
                     f'erp-rerun:{DAY.isoformat()}:1900')
    uploads = []

    def run_departments(_, job, day):
        with factory.begin() as session:
            current = session.get(Job, job.id)
            current.payload = {**current.payload, 'department_batches': {'Tiktok十二部': 'evening-batch'}}
        return 'evening-batch'

    def drive(args, directory):
        if args[1] == '+list':
            assert args[args.index('--folder') + 1] == 'luodi'
            return {'files': [{'name': morning.name, 'type': 'FILE', 'nodeId': 'morning-node'}],
                    'hasMore': False}
        assert args[1] == '+upload'
        assert args[args.index('--folder') + 1] == 'luodi' and '--node' not in args
        filename = args[args.index('--file') + 1]
        with factory() as session:
            job = session.get(Job, job_id)
            assert job.state == 'done' and job.payload['archive_pending']
        with closing(load_workbook(directory / filename)) as book:
            uploads.append((filename, book.sheetnames, list(book['成功清单'].values)))
        return {'nodeId': 'evening-node'}

    monkeypatch.setattr('app.worker.run_daily_departments', run_departments)
    monkeypatch.setattr(morning_log, '_dws', drive)
    worker = Worker(factory, SimpleNamespace(config=config, adapter=SimpleNamespace(mode='live')))
    now = datetime(2026, 11, 25, 11, tzinfo=timezone.utc).timestamp()
    worker.tick(now)
    worker.tick(now + 61)

    assert uploads == [('11.25晚上运行日志-调价.xlsx', ['成功清单', '失败清单', '汇总'], [
        ('itemID', '店铺', '销售', '状态'), (evening_product_id, 'Tiktok-583TH', '杨颖', '提价成功'),
    ])]
    assert morning.read_bytes() == morning_content
    with factory() as session:
        job = session.get(Job, job_id)
        assert job.state == 'done' and not job.payload.get('archive_pending') and not job.error
    engine.dispose()


def test_two_destinations_are_independent_and_second_still_runs_after_failure(tmp_path, monkeypatch):
    from app.worker import Worker
    from types import SimpleNamespace
    engine, factory, config = setup_log(tmp_path, monkeypatch)
    config = config.model_copy(update={'ding_tk_morning_log_folder': 'own',
                                       'ding_cancellation_log_folder': 'luodi'})
    calls = []
    def publish(config, filename, *, success=False):
        calls.append((success, filename.name))
        if not success:
            raise RuntimeError('own unavailable')
    monkeypatch.setattr(morning_log, 'publish_morning_log', publish)
    worker = Worker(factory, SimpleNamespace(config=config))
    assert worker._publish_logs(config, DAY)
    assert calls == [(False, '11.25早上运行日志.xlsx'), (True, '11.25早上运行日志-调价.xlsx')]
    engine.dispose()


def test_publisher_uses_each_confirmed_folder_and_numeric_parent(tmp_path, monkeypatch):
    config = Settings(_env_file=None, runtime_dir=tmp_path, ding_drive_space_id='123',
        ding_tk_morning_log_folder='own', ding_tk_drive_parent_id='456',
        ding_cancellation_log_folder='luodi', ding_cancellation_drive_parent_id='789')
    calls = []
    monkeypatch.setattr('app.adapters.dingtalk_drive.publish_drive_workbook',
                        lambda config, filename, folder, parent: calls.append((folder, parent)))
    morning_log.publish_morning_log(config, tmp_path / '11.25早上运行日志.xlsx')
    morning_log.publish_morning_log(config, tmp_path / '11.25早上运行日志.xlsx', success=True)
    assert calls == [('own', '456'), ('luodi', '789')]


def test_success_log_does_not_export_explicitly_excluded_order(tmp_path, monkeypatch):
    engine, factory, config = setup_log(tmp_path, monkeypatch)
    with factory.begin() as session:
        execution = session.get(Execution, 'exec-0')
        request = json.loads(json.dumps(execution.request))
        request['trace']['source_rows'].append({'row_id': 'excluded', 'order_id': 'unknown-order'})
        request['trace']['excluded_source_rows'] = {'excluded': 'nonnegative_loss'}
        execution.request = request
    path = morning_log.save_success_log(config, DAY, factory=factory)
    with closing(load_workbook(path)) as book:
        assert len(list(book['成功清单'].values)) == 2
    engine.dispose()


def test_unknown_upload_keeps_original_workbook_when_records_change(tmp_path, monkeypatch):
    from hashlib import sha256
    engine, factory, config = setup_log(tmp_path, monkeypatch)
    path = morning_log.save_morning_log(config, DAY, factory=factory)
    original = path.read_bytes()
    path.with_suffix('.publish-intent.json').write_text(json.dumps({
        'sha256': sha256(original).hexdigest(), 'folder_id': 'own'}))
    with factory.begin() as session:
        session.get(Item, 'item-1').status = '已核验'
    with pytest.raises(RuntimeError, match='待核验'):
        morning_log.save_morning_log(config, DAY, factory=factory)
    assert path.read_bytes() == original
    engine.dispose()


def test_cross_day_readback_does_not_republish_finished_logs(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from datetime import datetime, timezone
    from app.worker import Worker
    engine, factory, config = setup_log(tmp_path, monkeypatch)
    with factory.begin() as session:
        batch = session.get(Batch, 'batch')
        batch.business_date = '2026-11-24'
        batch.run_key = 'erp-roster:job:杨颖:2026-11-24'
    config = config.model_copy(update={'ding_tk_morning_log_folder': 'own',
        'ding_cancellation_log_folder': 'luodi', 'erp_roster_schedule_enabled': False})
    calls = []
    monkeypatch.setattr(morning_log, 'publish_morning_log',
                        lambda config, path, success=False: calls.append((path.name, success)))
    def reconcile():
        with factory.begin() as session:
            session.get(Item, 'item-1').status = '已核验'
            session.get(Execution, 'exec-1').state = 'verified'
    Worker(factory, SimpleNamespace(config=config, reconcile=reconcile)).tick(
        datetime(2026, 11, 25, 8, tzinfo=timezone.utc).timestamp())
    assert calls == []
    engine.dispose()


def test_cli_attempts_second_destination_when_first_fails(tmp_path, monkeypatch):
    engine, factory, config = setup_log(tmp_path, monkeypatch)
    monkeypatch.setattr('app.config.get_settings', lambda: config)
    monkeypatch.setattr('app.db.create_database', lambda *_: (engine, factory))
    calls = []
    def publish(config, path, *, success=False):
        calls.append(success)
        if not success:
            raise RuntimeError('own unavailable')
    monkeypatch.setattr(morning_log, 'publish_morning_log', publish)
    with pytest.raises(SystemExit) as result:
        morning_log.main(['2026-11-25'])
    assert result.value.code == 1
    assert calls == [False, True]


def test_cli_does_not_overwrite_replaced_node(tmp_path, monkeypatch):
    from hashlib import sha256
    path = tmp_path / '11.25早上运行日志.xlsx'
    path.write_bytes(b'changed')
    path.with_suffix('.receipt.json').write_text(json.dumps({
        'folder_id': 'own', 'node_id': 'original-node', 'sha256': sha256(b'old').hexdigest()}))
    calls = []
    monkeypatch.setattr(morning_log, '_dws', lambda args, _: calls.append(args) or {
        'files': [{'type': 'FILE', 'name': path.name, 'nodeId': 'replacement-node'}], 'hasMore': False})
    with pytest.raises(RuntimeError, match='归档文件'):
        morning_log.publish_workbook('own', path)
    assert len(calls) == 1 and calls[0][1] == '+list'


def test_historical_log_failure_is_retried_after_worker_restart(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from datetime import datetime, timezone
    from app.worker import Worker
    engine, factory, config = setup_log(tmp_path, monkeypatch)
    with factory.begin() as session:
        batch = session.get(Batch, 'batch')
        batch.business_date = '2026-11-24'
        batch.run_key = 'erp-roster:job:杨颖:2026-11-24'
    config = config.model_copy(update={'ding_tk_morning_log_folder': 'own',
        'ding_cancellation_log_folder': 'luodi', 'erp_roster_schedule_enabled': False})
    calls = []
    unavailable = [True]
    def publish(config, path, success=False):
        calls.append((path.name, success))
        if unavailable[0]:
            raise RuntimeError('network unavailable')
    def reconcile():
        with factory.begin() as session:
            session.get(Item, 'item-1').status = '待处理'
            session.get(Execution, 'exec-1').state = 'failed'
    from app.models import Job
    from app.services.store import enqueue
    monkeypatch.setattr(morning_log, 'publish_morning_log', publish)
    now = datetime(2026, 11, 24, 8, tzinfo=timezone.utc).timestamp()
    day = '2026-11-24'
    job_id = enqueue(factory, 'run', {'date': day}, f'daily:{day}')
    reconcile()
    worker = Worker(factory, SimpleNamespace(config=config, run_batch=lambda _: 'batch'))
    worker.tick(now)
    with factory() as session:
        job = session.get(Job, job_id)
        assert job.state == 'done' and job.payload['archive_pending'] and job.error
    assert len(calls) == 2
    unavailable[0] = False
    restarted = Worker(factory, SimpleNamespace(config=config))
    restarted.tick(now + 86400)
    assert calls == [('11.24早上运行日志.xlsx', False), ('11.24早上运行日志-调价.xlsx', True)] * 2
    with factory() as session:
        job = session.get(Job, job_id)
        assert 'archive_pending' not in job.payload and job.error is None
    with closing(load_workbook(tmp_path / 'morning-logs' / day / '11.24早上运行日志.xlsx')) as book:
        assert {row[2]: row[8] for row in list(book['明细'].values)[1:]}['SKU-1'] == '待处理'
    engine.dispose()


def test_interrupted_archive_resumes_without_rerunning_prices(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from datetime import datetime, timezone
    from app.worker import Worker
    from app.models import Job
    from app.services.store import enqueue

    engine, factory, config = setup_log(tmp_path, monkeypatch)
    config.ding_tk_morning_log_folder = 'own'
    day = DAY.isoformat()
    job_id = enqueue(factory, 'run', {'date': day}, f'daily:{day}')
    now = datetime(2026, 11, 25, 8, tzinfo=timezone.utc).timestamp()

    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(morning_log, 'publish_morning_log', interrupt)
    with pytest.raises(KeyboardInterrupt):
        Worker(factory, SimpleNamespace(config=config, run_batch=lambda _: 'batch')).tick(now)
    with factory() as session:
        job = session.get(Job, job_id)
        assert job.state == 'done' and job.payload['archive_pending']
    archived = []
    monkeypatch.setattr(morning_log, 'publish_morning_log', lambda config, path, **kw: archived.append(path.name))
    Worker(factory, SimpleNamespace(config=config)).tick(now + 121)
    assert archived == ['11.25早上运行日志.xlsx']
    engine.dispose()
