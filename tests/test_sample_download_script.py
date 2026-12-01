"""独立下载脚本回归测试，不访问 ERP。"""
from contextlib import contextmanager
import importlib.util
from pathlib import Path


def test_sample_download_script_uses_999_and_order_export(tmp_path, monkeypatch):
    scripts = Path(__file__).resolve().parents[1] / 'scripts'
    monkeypatch.syspath_prepend(str(scripts))
    spec = importlib.util.spec_from_file_location('sample_download_script', scripts / 'test_sample_orders_download.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, 'ROOT', tmp_path)
    monkeypatch.setattr(module, 'load_config', lambda: dict(
        username='test', password='test', bloc='test', platform_id='test', interval=0))
    calls = []

    @contextmanager
    def session(settings):
        def post(path, body, **kwargs):
            calls.append((path, body))
            if path == module.BLOCKED_LIST:
                return {'records': [{'orderid': 'SAMPLE-1'}], 'pages': 1, 'total': 1}
            assert path == module.ORDER_EXPORT
            return '下载任务【test-task】'
        yield post, lambda *args, **kwargs: b''

    def finish(post, download, path, orders, archive):
        assert orders == ['SAMPLE-1']
        assert archive['task_name'] == 'test-task'
        archive.update(status='complete', file=str(path))

    monkeypatch.setattr(module, '_session', session)
    monkeypatch.setattr(module, '_finish_sample_export', finish)
    assert module.main() == 0
    assert calls == [
        (module.BLOCKED_LIST, {'ptid': 'test', 'blocs': 'test', 'sampleOrder': '1', 'limit': 999, 'page': 1}),
        (module.ORDER_EXPORT, {'orderIdList': ['SAMPLE-1']}),
    ]
