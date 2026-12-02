from datetime import date
from contextlib import closing
import pytest
import json

from openpyxl import load_workbook

from app.config import Settings
from app.db import Base, create_database
from app.models import Batch, Item, Execution
from app.services import morning_log


DAY = date(2026, 11, 25)
HEADERS = ('处理时间', '销售员', 'SKU', '商品ID', '产品ID', '店铺ID', '站点', '仓配',
           '状态', '原实际营销价', '目标实际营销价', '上传价', '币种', '轮次', '处理说明')


def setup_log(tmp_path):
    engine, factory = create_database(f'sqlite:///{tmp_path / "logs.db"}')
    Base.metadata.create_all(engine)
    config = Settings(_env_file=None, runtime_dir=tmp_path)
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
                        'upload_price': '4.6800', 'trace': {'station_currency': 'THB'}}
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


def setup_completed_log(tmp_path):
    from app.models import Job
    from app.services.store import enqueue
    engine, factory, config = setup_log(tmp_path)
    job_id = enqueue(factory, 'run', {'date': str(DAY)}, f'daily:{DAY}')
    with factory.begin() as session:
        job = session.get(Job, job_id)
        job.state, job.batch_id = 'done', 'batch'
    return engine, factory, config


def test_detail_log_labels_round_and_regenerates_after_upload_acceptance(tmp_path):
    engine, factory, config = setup_completed_log(tmp_path)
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


def test_damaged_content_cache_does_not_block_workbook(tmp_path):
    engine, factory, config = setup_completed_log(tmp_path)
    path = morning_log.save_morning_log(config, DAY, factory=factory)
    path.with_suffix('.content.json').write_bytes(b'\xff')
    with factory.begin() as session:
        session.get(Item, 'item-2').reason = '更新后的说明'
    morning_log.save_morning_log(config, DAY, factory=factory)
    with closing(load_workbook(path)) as book:
        assert any(row[-1] == '更新后的说明' for row in book['明细'].values)
    engine.dispose()


def test_background_readback_does_not_write_logs(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from datetime import datetime, timezone
    from app.worker import Worker
    engine, factory, config = setup_log(tmp_path)
    config = config.model_copy(update={'ding_tk_morning_log_folder': 'own',
        'erp_roster_schedule_enabled': False})
    calls = []
    monkeypatch.setattr('app.services.notifications.dispatch_notices', lambda *_: None)
    monkeypatch.setattr(morning_log, 'publish_morning_log', lambda _, path: calls.append(path.name))
    def reconcile():
        with factory.begin() as session:
            session.get(Item, 'item-1').status = '已核验'
            session.get(Execution, 'exec-1').state = 'verified'
    worker = Worker(factory, SimpleNamespace(config=config, reconcile=reconcile))
    worker.tick(datetime(2026, 11, 25, 8, 0, tzinfo=timezone.utc).timestamp())
    assert calls == []
    assert not (tmp_path / 'morning-logs').exists()
    engine.dispose()


def test_daily_run_writes_own_log_only_after_all_price_attempts(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from datetime import datetime, timezone
    from app.worker import Worker
    from app.services.store import enqueue

    engine, factory, config = setup_log(tmp_path)
    config = config.model_copy(update={'ding_tk_morning_log_folder': 'own',
        'coordination_required': False})
    events = []

    def run_batch(job_id):
        assert events == []
        events.extend(['first-item-finished', 'last-item-finished'])
        # 仍有 unknown 执行，不要求全部核验成功才写日志。
        with factory() as session:
            assert session.get(Execution, 'exec-1').state == 'unknown'
        return 'batch'

    def publish(config, path):
        from app.models import Job
        assert events[:2] == ['first-item-finished', 'last-item-finished']
        with factory() as session:
            job = session.query(Job).one()
            assert job.state == 'done' and job.payload['archive_pending']
        events.append(('publish', path.name))

    monkeypatch.setattr(morning_log, 'publish_morning_log', publish)
    enqueue(factory, 'run', {'date': DAY.isoformat()}, f'daily:{DAY.isoformat()}')
    worker = Worker(factory, SimpleNamespace(config=config, reconcile=lambda: None, run_batch=run_batch))
    now = datetime(2026, 11, 25, 8, tzinfo=timezone.utc).timestamp()
    worker.tick(now)
    assert events == ['first-item-finished', 'last-item-finished', ('publish', '11.25早上运行日志.xlsx')]
    worker.tick(now + 61)
    assert len(events) == 3
    with factory() as session:
        from app.models import Job
        assert 'archive_pending' not in session.query(Job).one().payload
    engine.dispose()


def test_pending_archive_from_old_evening_job_does_not_publish_morning_log(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from app.models import Job
    from app.services.store import ERP_DEPARTMENT_RUN, enqueue
    from app.worker import Worker

    engine, factory, config = setup_log(tmp_path)
    config.ding_tk_morning_log_folder = 'own'
    job_id = enqueue(factory, ERP_DEPARTMENT_RUN, {'date': DAY.isoformat(), 'archive_pending': True},
                     f'erp-rerun:{DAY.isoformat()}:1900')
    with factory.begin() as session:
        session.get(Job, job_id).state = 'done'

    uploads = []
    monkeypatch.setattr(morning_log, 'publish_morning_log', lambda _, path: uploads.append(path.name))
    Worker(factory, SimpleNamespace(config=config)).tick(
        datetime(2026, 11, 25, 11, tzinfo=timezone.utc).timestamp())

    assert uploads == []
    assert not (tmp_path / 'morning-logs').exists()
    engine.dispose()


def test_publisher_uses_own_folder_and_numeric_parent(tmp_path, monkeypatch):
    config = Settings(_env_file=None, runtime_dir=tmp_path, ding_drive_space_id='123',
        ding_tk_morning_log_folder='own', ding_tk_drive_parent_id='456')
    calls = []
    monkeypatch.setattr('app.adapters.dingtalk_drive.publish_drive_workbook',
                        lambda config, filename, folder, parent: calls.append((folder, parent)))
    morning_log.publish_morning_log(config, tmp_path / '11.25早上运行日志.xlsx')
    assert calls == [('own', '456')]


def test_unknown_upload_keeps_original_workbook_when_records_change(tmp_path):
    from hashlib import sha256
    engine, factory, config = setup_completed_log(tmp_path)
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
    engine, factory, config = setup_log(tmp_path)
    with factory.begin() as session:
        batch = session.get(Batch, 'batch')
        batch.business_date = '2026-11-24'
        batch.run_key = 'erp-roster:job:杨颖:2026-11-24'
    config = config.model_copy(update={'ding_tk_morning_log_folder': 'own',
        'erp_roster_schedule_enabled': False})
    calls = []
    monkeypatch.setattr(morning_log, 'publish_morning_log',
                        lambda _, path: calls.append(path.name))
    def reconcile():
        with factory.begin() as session:
            session.get(Item, 'item-1').status = '已核验'
            session.get(Execution, 'exec-1').state = 'verified'
    Worker(factory, SimpleNamespace(config=config, reconcile=reconcile)).tick(
        datetime(2026, 11, 25, 8, tzinfo=timezone.utc).timestamp())
    assert calls == []
    engine.dispose()


def test_cli_reports_own_log_publish_failure(tmp_path, monkeypatch):
    engine, factory, config = setup_completed_log(tmp_path)
    monkeypatch.setattr('app.config.get_settings', lambda: config)
    monkeypatch.setattr('app.db.create_database', lambda *_: (engine, factory))
    calls = []
    def publish(config, path):
        calls.append(path.name)
        raise RuntimeError('own unavailable')
    monkeypatch.setattr(morning_log, 'publish_morning_log', publish)
    with pytest.raises(SystemExit) as result:
        morning_log.main(['2026-11-25'])
    assert result.value.code == 1
    assert calls == ['11.25早上运行日志.xlsx']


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
    engine, factory, config = setup_log(tmp_path)
    with factory.begin() as session:
        batch = session.get(Batch, 'batch')
        batch.business_date = '2026-11-24'
        batch.run_key = 'erp-roster:job:杨颖:2026-11-24'
    config = config.model_copy(update={'ding_tk_morning_log_folder': 'own',
        'erp_roster_schedule_enabled': False})
    calls = []
    unavailable = [True]
    def publish(config, path):
        calls.append(path.name)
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
    assert calls == ['11.24早上运行日志.xlsx']
    unavailable[0] = False
    restarted = Worker(factory, SimpleNamespace(config=config))
    restarted.tick(now + 86400)
    assert calls == ['11.24早上运行日志.xlsx'] * 2
    with factory() as session:
        job = session.get(Job, job_id)
        assert 'archive_pending' not in job.payload and job.error is None
    with closing(load_workbook(tmp_path / 'morning-logs' / day / '11.24早上运行日志.xlsx')) as book:
        assert {row[2]: row[8] for row in list(book['明细'].values)[1:]}['SKU-1'] == '待处理'
    engine.dispose()


def test_each_completed_round_publishes_its_own_workbook_after_restart(tmp_path, monkeypatch):
    from datetime import datetime, time
    from types import SimpleNamespace
    from sqlalchemy import select
    from app.models import Job
    from app.services.store import BEIJING, ERP_VOID_RUN, enqueue
    from app.worker import Worker

    engine, factory, config = setup_log(tmp_path)
    config.ding_tk_morning_log_folder = 'test-folder'
    now = datetime.combine(DAY, time(6), BEIJING).timestamp()
    void = enqueue(factory, ERP_VOID_RUN, {'date': str(DAY), 'void_hour': 11}, f'daily-void:{DAY}:1100')
    evening = enqueue(factory, ERP_VOID_RUN, {'date': str(DAY), 'void_hour': 18}, f'daily-void:{DAY}:1800')
    regular = enqueue(factory, 'run', {'date': str(DAY)}, f'daily:{DAY}')
    with factory.begin() as session:
        early, late = session.get(Job, regular), session.get(Job, void)
        early.state, early.payload = 'done', {**early.payload, 'archive_pending': True,
                                             'department_batches': {'Tiktok十二部': 'batch'}}
        late.state, late.lease_until = 'running', now + 121
        session.get(Job, evening).state = 'running'
        # Identical plan & target, successful regular vs unsubmitted void. Both must be visible.
        base = session.get(Batch, 'batch')
        row = session.get(Item, 'item-0')
        for label in ('void', 'evening', 'manual'):
            session.add(Batch(id=label, run_key=label, business_date=str(DAY), mode='live', status='completed',
                              created_at=base.created_at, snapshot=base.snapshot, summary={}))
            session.flush()
            session.add(Item(id=label, batch_id=label, variant_id=row.variant_id, key=row.key, status='不调价',
                             phase='blocked', reason=label, decision=row.decision, updated_at=row.updated_at))

    files = []
    def publish(config, path):
        with closing(load_workbook(path, read_only=True)) as book:
            _, *rows = book['明细'].values
            files.append((path.name, [(row[2], row[-2]) for row in rows]))

    monkeypatch.setattr(morning_log, 'publish_morning_log', publish)
    service = SimpleNamespace(config=config, adapter=SimpleNamespace(mode='live'))
    worker = Worker(factory, service)
    worker.tick(now)
    assert files[0][1].count(('SKU-0', '常规早班')) == 1
    assert len(files[0][1]) == 3
    # The later round finishes; process exits before regular worker has polled again.
    with factory.begin() as session:
        late = session.get(Job, void)
        late.state, late.payload = 'done', {**late.payload, 'archive_pending': True,
                                          'department_batches': {'Tiktok十二部': 'void'}}
    restarted = Worker(factory, service)
    restarted.tick(now + 122)
    assert files[0][0] == '11.25早上运行日志.xlsx'
    assert files[1:] == [('11.25中午作废运行日志.xlsx', [('SKU-0', '11:00 作废')])]
    with factory.begin() as session:
        job = session.get(Job, evening)
        job.state, job.payload = 'done', {**job.payload, 'archive_pending': True,
                                          'department_batches': {'Tiktok十二部': 'evening'}}
    restarted.tick(now + 12 * 3600)
    assert len(files) == 3
    assert files[2] == ('11.25晚上作废运行日志.xlsx', [('SKU-0', '18:00 作废')])
    assert {path.name for path in (tmp_path / 'morning-logs' / str(DAY)).glob('*.xlsx')} == {name for name, _ in files}
    with factory() as session:
        assert all(not job.payload.get('archive_pending') for job in session.scalars(select(Job)))
    engine.dispose()


def test_interrupted_archive_resumes_without_rerunning_prices(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from datetime import datetime, timezone
    from app.worker import Worker
    from app.models import Job
    from app.services.store import enqueue

    engine, factory, config = setup_log(tmp_path)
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
