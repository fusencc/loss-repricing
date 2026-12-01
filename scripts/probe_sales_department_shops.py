#!/usr/bin/env python3
"""实测销售系统部门直发费率和店铺属性，查询逻辑直接复用正式采集器。"""
import argparse
from datetime import datetime
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import monotonic

import httpx
from pydantic import ValidationError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'backend'))
from app.adapters.current_pricing_fees import DEPARTMENT, SHOPS, _collect
from app.adapters.sales_auth import LOGIN_PATH, SalesAuth
from app.config import Settings

LABELS = {LOGIN_PATH: '登录', DEPARTMENT: '部门直发费率', SHOPS: '店铺属性'}


class TerminalClient(httpx.Client):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.event_hooks['response'].append(self.note_shop_headers)

    @staticmethod
    def note_shop_headers(response):
        if response.request.url.path == SHOPS:
            response.request.extensions['probe_header_status'] = response.status_code

    def send(self, request, **kwargs):
        label = LABELS.get(request.url.path, '销售查询')
        print(f'{datetime.now().astimezone().isoformat(timespec="seconds")} {label}：正在请求…', flush=True)
        started = monotonic()
        try:
            response = super().send(request, **kwargs)
        except httpx.RequestError as error:
            phase = ''
            if request.url.path == SHOPS:
                status = request.extensions.get('probe_header_status')
                phase = '，未收到完整响应头' if status is None else f'，已收到 HTTP {status} 响应头，读取正文时失败'
            print(f'{label}：{type(error).__name__}{phase}，耗时 {monotonic()-started:.2f} 秒。', flush=True)
            raise
        print(f'{label}：HTTP {response.status_code}，耗时 {monotonic()-started:.2f} 秒。', flush=True)
        return response


def probe(settings, client, directory, limit):
    auth = SalesAuth(settings, client)
    if not auth.configured:
        print('请检查本项目 .env 的销售系统地址、用户名和密码。', file=sys.stderr)
        return 2
    result = _collect(settings, directory, client, auth, skip_scopes=('overseas', 'public', 'logistics'))
    for scope, label in [('departments', LABELS[DEPARTMENT]), ('shops', LABELS[SHOPS])]:
        rows = result['raw'][scope]
        if any(i['code'] == f'daily_{scope}_unavailable' for i in result['issues']):
            print(f'{label}：查询失败，条数未知。')
        else:
            print(f'{label}：正式采集函数返回 {len(rows)} 条。')
        for row in (rows[:limit] if limit else rows):
            if scope == 'departments':
                row = {key: row[key] for key in ('departmentName', 'siteCode', 'mainlandId', 'shop3pf',
                       'returnRate', 'marketingRate', 'otherRate', 'packageFee', 'fixedFreight') if key in row}
            print('  ' + json.dumps(row, ensure_ascii=False))
        for item in (*result['warnings'], *result['issues']):
            if item['scope'] == scope:
                print('  采集提示：' + json.dumps(item, ensure_ascii=False))
    return int(bool(result['issues']))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--rows', type=int, default=5, help='每类在终端显示的条数，0 表示全部；不改变查询范围')
    args = parser.parse_args(argv)
    if args.rows < 0:
        parser.error('--rows 不能为负数')
    try:
        settings = Settings(_env_file=ROOT / '.env')
    except ValidationError:
        parser.exit(2, '本项目环境配置无效，未连接销售系统。\n')
    with TemporaryDirectory() as tmp, TerminalClient(timeout=40, trust_env=False, follow_redirects=False) as client:
        return probe(settings, client, Path(tmp), args.rows)


if __name__ == '__main__':
    sys.exit(main())
