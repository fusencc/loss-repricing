"""正式采集手动入口测试；模拟网络，不触发真实 ERP。"""
from contextlib import contextmanager
import importlib.util
from io import BytesIO
import json
from pathlib import Path

from openpyxl import Workbook
import pytest

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts' / 'test_void_orders_capture.py'
spec = importlib.util.spec_from_file_location('void_trace_script', SCRIPT)
trace = importlib.util.module_from_spec(spec)
spec.loader.exec_module(trace)


def workbook(department):
    book = Workbook()
    book.active.append(list(trace.ROW_FIELDS))
    book.active.append([department, '作废', 'Tiktok', '集团二部', department, '2026-11-30 12:00:00'])
    stream = BytesIO()
    book.save(stream)
    book.close()
    return stream.getvalue()


@pytest.mark.parametrize('failed_department', [None, 'Tiktok一部'])
def test_main_uses_real_capture_submits_all_before_poll(tmp_path, monkeypatch, failed_department):
    from app.adapters.erp_void_capture import capture_void_departments
    assert trace.capture_void_departments is capture_void_departments
    monkeypatch.setattr(trace, 'load_config', lambda: {
        'username': 'private-user', 'password': 'secret-password', 'interval': 16,
        'bloc': '集团二部', 'platform_id': 'test-platform',
    })
    calls = []
    tasks = {}

    @contextmanager
    def session(settings):
        assert settings.erp_capture_request_interval_seconds == 16
        assert settings.erp_password.get_secret_value() == 'secret-password'

        def post(path, body, **kwargs):
            calls.append((path, dict(body)))
            if path == trace.ORDER_EXPORT:
                department = body['department']
                if department == failed_department:
                    from app.adapters.base import SourceUnavailable
                    raise SourceUnavailable('模拟导出提交失败')
                name = f'task-{len(tasks)}'
                tasks[name] = department
                return f'下载任务【{name}】后台执行中'
            assert path == trace.TASKS
            return {'records': [
                {'id': name, 'fileName': name, 'source': 'orderList', 'status': 'success',
                 'downloadUrl': f'https://files.example/{name}?signature=private'}
                for name in tasks
            ]}

        def download(address):
            name = address.split('?')[0].rsplit('/', 1)[1]
            return workbook(tasks[name])

        yield post, download

    monkeypatch.setattr(trace, '_session', session)
    code = trace.main(['--date', '2026-11-30', '--tiktok', '--output', str(tmp_path)])
    assert code == (1 if failed_department else 0)
    assert [path for path, _ in calls[:4]] == [trace.ORDER_EXPORT] * 4
    assert calls[4][0] == trace.TASKS
    assert [body['department'] for path, body in calls if path == trace.ORDER_EXPORT] == list(trace.ERP_DEPARTMENTS)
    for path, body in calls:
        if path == trace.ORDER_EXPORT:
            assert body['status'] == 8
            assert body['timeType'] == 'cancelTime'
            assert body['platformId'] == 'test-platform'
            assert body['startTime'] == body['endTime'] == '2026-11-30'
    folder = next(tmp_path.iterdir())
    result = json.loads((folder / 'summary.json').read_text())
    assert result['status'] == ('partial' if failed_department else 'complete')
    assert result['unique_orders'] == (3 if failed_department else 4)
    logs = (folder / 'progress.log').read_text()
    for secret in ('private-user', 'secret-password', 'signature=private', 'files.example'):
        assert secret not in logs
    assert '[原表数据]' in logs
    assert '[部门就绪耗时]' in logs


def test_department_argument_can_repeat():
    args = trace.build_parser().parse_args([
        '--department', 'Tiktok一部', '--department', 'Tiktok五部',
    ])
    assert args.department == ['Tiktok一部', 'Tiktok五部']


def test_trace_session_keeps_original_exception():
    error = TimeoutError('hidden-url')
    messages = []

    def post(path, body):
        raise error

    session, _ = trace.trace_session((post, lambda _: b''), messages.append)
    with pytest.raises(TimeoutError) as caught:
        session[0](trace.TASKS, {'pageNum': 1})
    assert caught.value is error
    assert 'hidden-url' not in '\n'.join(messages)
