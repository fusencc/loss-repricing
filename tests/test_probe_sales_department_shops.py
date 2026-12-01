import json
from pathlib import Path

import httpx
import pytest


@pytest.mark.parametrize('failure', [None, 'timeout', 'before_headers', 'during_body'])
def test_department_and_shop_probe(tmp_path, monkeypatch, capsys, failure):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / 'scripts'))
    import probe_sales_department_shops as script
    from app.adapters.sales_auth import ORIGIN

    settings = script.Settings(_env_file=None, vendor_api_url=ORIGIN, vendor_username='test',
                               vendor_password='secret-password', erp_capture_bloc='测试集团',
                               sales_request_interval_seconds=0)
    paths = []

    def respond(request):
        path = request.url.path
        paths.append(path)
        if path == script.LOGIN_PATH:
            return httpx.Response(200, json={'access_token': 'secret-token', 'expires_in': 600})
        body = json.loads(request.content)
        if path == script.DEPARTMENT:
            assert body == {'blocName': '测试集团', 'authType': 2, 'page': 1, 'limit': 100}
            data = {'count': 1, 'code': 0, 'data': [{'id': 1, 'blocName': '测试集团', 'authType': 2,
                                                      'departmentName': '测试部门'}]}
        else:
            assert path == script.SHOPS and body == {'blocNames': ['测试集团']}
            assert request.extensions['timeout']['read'] == 90
            if failure == 'timeout':
                raise httpx.ReadTimeout('timeout', request=request)
            if failure == 'before_headers':
                raise httpx.RemoteProtocolError('disconnected', request=request)
            if failure == 'during_body':
                class BrokenStream(httpx.SyncByteStream):
                    def __iter__(self):
                        yield b'{'
                        raise httpx.RemoteProtocolError('incomplete body', request=request)
                return httpx.Response(200, stream=BrokenStream())
            data = [{'id': i, 'blocName': '测试集团', 'shopName': f'测试店铺{i}'} for i in (1, 2)]
        return httpx.Response(200, json={'resp_code': 0, 'datas': data})

    with script.TerminalClient(transport=httpx.MockTransport(respond)) as client:
        assert script.probe(settings, client, tmp_path, 1) == int(failure is not None)
    assert paths == [script.LOGIN_PATH, script.DEPARTMENT, script.SHOPS]
    output = capsys.readouterr().out
    assert '测试部门' in output and '测试店铺2' not in output
    assert {None: '测试店铺1', 'timeout': 'ReadTimeout', 'before_headers': '未收到完整响应头',
            'during_body': '已收到 HTTP 200 响应头，读取正文时失败'}[failure] in output
    if failure:
        assert '店铺属性：查询失败，条数未知' in output
    assert 'secret-token' not in output and 'secret-password' not in output
