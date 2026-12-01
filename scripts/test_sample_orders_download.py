#!/usr/bin/env python3
"""手动实测样品名单每页 999 条，再按订单号导出；不调价、不推送。"""
from time import monotonic
from types import SimpleNamespace
from uuid import uuid4

from pydantic import SecretStr

from benchmark_erp_department_capture import ROOT, Reporter, load_config, save_json
from app.adapters.erp_bulk_capture import BLOCKED_LIST, ORDER_EXPORT, TASKS, _session
from app.adapters.erp_order_headers import _sample_ids, _submit_sample_export, _finish_sample_export


def main():
    cfg = load_config()
    if not cfg['username'] or not cfg['password']:
        print('项目 ERP 账号未配置，未发起下载。', flush=True)
        return 1
    settings = SimpleNamespace(
        erp_username=cfg['username'], erp_password=SecretStr(cfg['password']),
        erp_capture_bloc=cfg['bloc'], erp_capture_platform_id=cfg['platform_id'],
        erp_capture_request_interval_seconds=cfg['interval'])
    folder = ROOT / 'output' / f'sample-download-{uuid4().hex[:8]}'
    folder.mkdir(mode=0o700, parents=True)
    emit = Reporter(folder).emit
    started = monotonic()
    totals = {'list': 0.0, 'submit': 0.0, 'poll': 0.0, 'download': 0.0}
    result = {'status': 'running', 'mode': 'existing_sample_inventory', 'list_page_size': 999}
    emit(f'开始下载现有样品订单存量，名单每页999条，继续按订单号导出，不限定业务日期；请求间隔={cfg["interval"]}秒')
    emit(f'保存目录：{folder}；账号、订单明细、令牌和下载地址不输出')
    try:
        with _session(settings) as (post, download):
            def traced_post(path, body, **kwargs):
                if path == BLOCKED_LIST and body.get('sampleOrder') == '1':
                    body = dict(body, limit=999)
                stage = 'list' if path == BLOCKED_LIST else 'submit' if path == ORDER_EXPORT else 'poll'
                label = {'list': '样品存量查询', 'submit': '导出提交', 'poll': '导出状态查询'}[stage]
                emit(f'{label}开始' + (f'，第{body["page"]}页' if stage == 'list' else ''))
                clock = monotonic()
                try:
                    data = post(path, body, **kwargs)
                finally:
                    elapsed = monotonic() - clock
                    totals[stage] += elapsed
                    emit(f'{label}耗时={elapsed:.2f}秒，累计={monotonic() - started:.2f}秒（含会话等待及重试）')
                if stage == 'list':
                    emit(f'本页={len(data["records"])}条，总页数={data["pages"]}，接口总条数={data.get("total")}')
                elif path == TASKS:
                    rows = data.get('records', []) if isinstance(data, dict) else data
                    emit(f'下载中心返回={len(rows)}条任务')
                return data

            def traced_download(address, **kwargs):
                emit('文件下载开始（地址隐藏）')
                clock = monotonic()
                try:
                    content = download(address, **kwargs)
                finally:
                    elapsed = monotonic() - clock
                    totals['download'] += elapsed
                    emit(f'文件下载耗时={elapsed:.2f}秒（含等待、重试及工作簿读取）')
                emit(f'文件大小={len(content)}字节')
                return content

            ids = _sample_ids(settings, traced_post)
            exports = []
            for offset in range(0, len(ids), 1000):
                batch = ids[offset:offset + 1000]
                path = folder / f'tk-sample-orders-{offset // 1000 + 1:03d}.xlsx'
                archive = {'attempts': 0, 'order_count': len(batch)}
                exports.append(archive)
                archive['task_name'] = _submit_sample_export(traced_post, batch)
                _finish_sample_export(traced_post, traced_download, path, batch, archive)
        result.update(status='complete' if all(x['status'] == 'complete' for x in exports) else 'partial',
                      sample_orders=len(ids), exports=exports)
        emit(f'样品订单={len(ids)}单，导出文件={len(exports)}个，成功={sum(x["status"] == "complete" for x in exports)}个')
    except (Exception, KeyboardInterrupt) as error:
        result.update(status='failed', error_type=type(error).__name__)
        emit(f'测试结束：{type(error).__name__}，敏感错误详情省略')
    finally:
        result.update(elapsed_seconds=round(monotonic() - started, 3),
                      phases_seconds={key: round(value, 3) for key, value in totals.items()})
        save_json(folder / 'summary.json', result)
        emit(f'状态={result["status"]}，总耗时={result["elapsed_seconds"]}秒，各阶段={result["phases_seconds"]}')
    return 0 if result['status'] == 'complete' else 1


if __name__ == '__main__':
    raise SystemExit(main())
