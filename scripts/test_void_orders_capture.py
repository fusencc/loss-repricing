#!/usr/bin/env python3
"""手动运行正式作废订单采集：先提交各部门导出，再集中轮询下载；不调价、不推送。"""
from __future__ import annotations

import argparse
from datetime import date, datetime, time, timedelta, timezone
import json
from pathlib import Path
import sys
from time import monotonic
from types import SimpleNamespace
from uuid import uuid4

from pydantic import SecretStr

sys.path.insert(0, str(Path(__file__).resolve().parent))
from benchmark_erp_department_capture import ROOT, Reporter, load_config, save_json  # noqa: E402
from app.adapters.erp_bulk_capture import ERP_DEPARTMENTS, ORDER_EXPORT, TASKS, _session  # noqa: E402
from app.adapters.erp_void_capture import capture_void_departments  # noqa: E402
from benchmark_erp_void_orders import xlsx_rows  # noqa: E402

CHINA = timezone(timedelta(hours=8))
ROW_FIELDS = ('订单编号', '订单状态', '平台', '集团', '部门', '作废时间')


def dump(value):
    return json.dumps(value, ensure_ascii=False, default=str)


def trace_session(session, emit):
    post, download = session
    submitted = {}
    started = monotonic()

    def traced_post(path, body, **kwargs):
        department = body.get('department')
        label = f'{department} 导出提交' if path == ORDER_EXPORT else '下载中心查询'
        emit(f'[请求开始] {label} {path} 参数={dump(body)}；含正式会话的登录、间隔等待和只读重试')
        clock = monotonic()
        try:
            data = post(path, body, **kwargs)
        except Exception as error:
            emit(f'[请求失败] {label}，类型={type(error).__name__}，耗时={monotonic() - clock:.2f} 秒；敏感详情省略')
            raise
        emit(f'[请求返回] {label}，耗时={monotonic() - clock:.2f} 秒，本轮已用={monotonic() - started:.2f} 秒')
        if path == ORDER_EXPORT:
            submitted[department] = monotonic()
            emit(f'[提交返回] {department}，正式采集函数将关联导出任务名')
        elif path == TASKS:
            rows = data.get('records') if isinstance(data, dict) else data
            if isinstance(rows, list):
                emit(f'[任务列表] 返回 {len(rows)} 条任务记录')
                for row in rows:
                    if isinstance(row, dict) and row.get('source') == 'orderList':
                        emit('[任务状态] ' + dump({key: row.get(key) for key in ('id', 'fileName', 'status')}))
        return data

    def traced_download(address):
        emit('[下载开始] 使用正式下载逻辑，带权限地址隐藏')
        clock = monotonic()
        try:
            content = download(address)
        except Exception as error:
            emit(f'[下载失败] 类型={type(error).__name__}，耗时={monotonic() - clock:.2f} 秒；敏感详情省略')
            raise
        emit(f'[下载返回] {len(content)} 字节，耗时={monotonic() - clock:.2f} 秒；随后由正式函数解析保存')
        return content

    def progress(message):
        now = monotonic()
        emit(f'[正式采集进度] {message} 本轮已用={now - started:.2f} 秒')
        for department, clock in submitted.items():
            if message.startswith(department + ' 作废名单已就绪'):
                emit(f'[部门就绪耗时] {department}，提交返回至解析保存完成={now - clock:.2f} 秒')

    return (traced_post, traced_download), progress


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--date', type=date.fromisoformat,
                        default=datetime.now(CHINA).date() - timedelta(days=1), help='作废日期，默认北京时间昨天')
    parser.add_argument('--department', action='append', help='可重复指定；默认正式四部门：' + '、'.join(ERP_DEPARTMENTS))
    parser.add_argument('--tiktok', action='store_true', help='沿用旧运行命令；本脚本始终和正式代码一样使用配置的平台 ID')
    parser.add_argument('--output', type=Path, default=ROOT / 'output')
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    cfg = load_config()
    if not cfg['username'] or not cfg['password']:
        parser.error('请在本项目 .env 配置 LR_ERP_USERNAME / LR_ERP_PASSWORD')
    settings = SimpleNamespace(
        erp_username=cfg['username'], erp_password=SecretStr(cfg['password']),
        erp_capture_bloc=cfg['bloc'], erp_capture_platform_id=cfg['platform_id'],
        erp_capture_request_interval_seconds=cfg['interval'],
    )
    departments = list(dict.fromkeys(args.department or ERP_DEPARTMENTS))
    folder = args.output.resolve() / f'void-trace-{args.date}-{uuid4().hex[:8]}'
    folder.mkdir(mode=0o700, parents=True)
    emit = Reporter(folder).emit
    result = {'date': str(args.date), 'department_order': departments, 'status': 'running',
              'mode': 'production_void_capture', 'departments': {}}
    started = monotonic()
    emit('[开始] 直接调用正式 capture_void_departments 和 _session；先提交全部部门，再集中轮询下载')
    emit(f'[范围] 作废日期={args.date}，集团={cfg["bloc"]}，部门={"、".join(departments)}，'
         f'平台 ID={cfg["platform_id"]}，请求间隔={cfg["interval"]} 秒')
    emit(f'[输出目录] {folder}；仅采集，不调价、不推送；密码、令牌和下载地址不输出')
    try:
        # 由正式会话自行创建客户端，保持正式的请求间隔、懒登录和重试行为。
        with _session(settings) as session:
            traced, progress = trace_session(session, emit)
            start = datetime.combine(args.date, time.min, CHINA)
            orders, reports = capture_void_departments(
                settings, (start, start + timedelta(days=1)), departments, traced, folder, progress=progress)
        result['departments'] = reports
        result['unique_orders'] = len(orders)
        save_json(folder / 'order-ids.json', sorted(orders))
        for department, report in reports.items():
            emit(f'[部门结果] {department} 状态={report.get("status")}，订单数={report.get("orders", 0)}，'
                 f'错误类型={report.get("error_kind")}')
        result['status'] = 'complete' if all(r.get('status') == 'complete' for r in reports.values()) else 'partial'
        # 只展示已经保存的原表，不再发起订单查询或另一套导出。
        for department, report in reports.items():
            if report.get('status') != 'complete':
                continue
            rows = xlsx_rows(Path(report['file']))
            try:
                emit(f'[原表列名] {department} ' + dump(next(rows)))
                for number, row in enumerate(rows, 1):
                    emit(f'[原表数据] {department} 行={number} ' + dump({k: row[k] for k in ROW_FIELDS if k in row}))
            finally:
                rows.close()
    except KeyboardInterrupt:
        result.update(status='interrupted', error='用户中止，正式采集检查点和已保存原件保留')
        emit('[中止] 检查点和已保存原件保留')
    except Exception as error:
        result.update(status='failed', error_type=type(error).__name__)
        emit(f'[失败] 类型={type(error).__name__}，敏感详情省略')
    finally:
        result['elapsed_seconds'] = round(monotonic() - started, 3)
        save_json(folder / 'summary.json', result)
        emit(f'[结束] 状态={result["status"]}，总耗时={result["elapsed_seconds"]} 秒，汇总={folder / "summary.json"}')
    return 0 if result['status'] == 'complete' else 1


if __name__ == '__main__':
    raise SystemExit(main())
