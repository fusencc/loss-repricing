"""早上任务的 Excel 日志，独立于价格提交和机器人私聊。"""
import base64
from datetime import date, datetime
from hashlib import sha256
import json
import logging
from pathlib import Path
import shutil
import subprocess

from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from sqlalchemy import select

from app.models import Batch, Execution, Item, Job, Ownership, UserAccount
from app.services.decimal_display import format_decimal
from app.services.erp_capture_store import write_json
from app.services.store import stamp, BEIJING
from app.services.void_schedule import void_job_key

logger = logging.getLogger(__name__)

DETAIL_HEADERS = ('处理时间', '销售员', 'SKU', '商品ID', '产品ID', '店铺ID', '站点', '仓配',
                  '状态', '原实际营销价', '目标实际营销价', '上传价', '币种', '轮次', '处理说明')


def _sheet(workbook, title, headers, rows):
    sheet = workbook.create_sheet(title)
    for row in (headers, *rows):
        # ERP名称、SKU及编号均为文本，避免Excel公式执行和长编号截断。
        cells = []
        for value in row:
            cell = WriteOnlyCell(sheet, value=value)
            if isinstance(value, str):
                cell.data_type = 's'
            cells.append(cell)
        sheet.append(cells)


def _records(factory, day, job_key):
    from app.services.records import (combine_pricing_process, public_record, record_department,
                                      record_seller)
    with factory() as session:
        ownerships = {row.scope_key: row for row in session.scalars(select(Ownership))}
        names = dict(session.execute(select(UserAccount.id, UserAccount.display_name)).all())
        # 部门快照可达数 MB；每批只读一次，不能随每条商品重复传输、解码。
        job = session.scalar(select(Job).where(Job.dedupe_key == job_key))
        if job is None or job.state != 'done':
            raise ValueError(f'本轮尚无已完成任务：{job_key}')
        batch_ids = set(job.payload.get('department_batches', {}).values())
        if job.batch_id:
            batch_ids.add(job.batch_id)
        query = select(Batch).where(Batch.mode == 'live', Batch.business_date == day.isoformat(),
                                    Batch.id.in_(batch_ids))
        batches = {batch.id: batch for batch in session.scalars(query)}
        rows = session.execute(select(Item, Execution)
            .outerjoin(Execution, Execution.item_id == Item.id)
            .where(Item.batch_id.in_(batches))
            .order_by(Item.updated_at.desc(), Item.id.desc()).execution_options(yield_per=100))
        projected = []
        for item, execution in rows:
            batch = batches[item.batch_id]
            record = public_record(item, batch, execution, record_department(item, batch),
                                   record_seller(item, batch, ownerships, names))
            if record['synthetic']:
                continue
            projected.append(record)
        return combine_pricing_process(projected)


def _save_book(config, day, filename, sheets):
    path = config.runtime_dir / 'morning-logs' / day.isoformat()
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    filename = path / filename
    intent = filename.with_suffix('.publish-intent.json')
    if intent.exists():
        pending = json.loads(intent.read_text(encoding='utf-8'))
        receipt = filename.with_suffix('.receipt.json')
        confirmed = json.loads(receipt.read_text(encoding='utf-8')) if receipt.exists() else {}
        if (confirmed.get('sha256') == pending.get('sha256')
                and confirmed.get('folder_id') == pending.get('folder_id')):
            intent.unlink()
        else:
            # 未知提交仍需核对原字节；不能先生成新版本覆盖待核验的本地工作簿。
            raise RuntimeError('上次钉盘提交结果待核验，保留原工作簿')
    content = sha256(json.dumps(sheets, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    manifest = filename.with_suffix('.content.json')
    if filename.exists():
        try:
            if manifest.read_bytes() == json.dumps(content).encode():
                return filename
        except FileNotFoundError:
            pass
        except OSError as exc:
            logger.warning('工作簿缓存不可读，将重新生成：%s', exc)
    book = Workbook(write_only=True)
    for title, headers, rows in sheets:
        _sheet(book, title, headers, rows)
    temporary = filename.with_suffix('.tmp')
    book.save(temporary)
    temporary.replace(filename)
    try:
        write_json(manifest, content)
    except OSError as exc:
        logger.warning('工作簿已生成，缓存未写入：%s', exc)
    return filename


def save_morning_log(config, day, *, factory, job_key=None):
    job_key = job_key or f'daily:{day}'
    label, period = {
        f'daily:{day}': ('常规早班', '早上'),
        void_job_key(day): ('早班作废', '早上作废'),
        f'daily-void:{day}:1100': ('11:00 作废', '中午作废'),
        f'daily-void:{day}:1800': ('18:00 作废', '晚上作废'),
    }[job_key]
    filename = f'{day.month}.{day.day}{period}运行日志.xlsx'
    records = _records(factory, day, job_key)
    details = []
    for record in records:
        key, decision = record['key'], record.get('decision') or {}
        when = datetime.fromisoformat(record['updated_at']).astimezone(BEIJING).strftime('%Y-%m-%d %H:%M:%S')
        details.append((when, record['seller']['name'], key['sku'], key['item_id'], key['product_id'],
                        key['shop_id'], key['site'], key['warehouse'], record['status'],
                        format_decimal(decision.get('current_actual')), format_decimal(decision.get('target_actual')),
                        format_decimal(decision.get('upload_price')),
                        (decision.get('trace') or {}).get('station_currency'), label, record['reason']))
    return _save_book(config, day, filename, [('明细', DETAIL_HEADERS, details)])


def _dws(args, directory):
    if command := shutil.which('dws'):
        cmd = [command, *args]
    else:
        # Windows 上已有登录的 dws，WSL 通过同一 Windows 用户调用并在临时目录暂存文件。
        directory_win = subprocess.check_output(['wslpath', '-w', str(directory)], text=True).strip()
        payload = base64.b64encode(json.dumps([directory_win, args]).encode()).decode()
        ps = """
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
$payload = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('PAYLOAD')) | ConvertFrom-Json
$arguments = @($payload[1])
$cli = (Get-Command dws.cmd -ErrorAction Stop).Source
$staging = Join-Path $env:TEMP ('loss-repricing-morning-' + [guid]::NewGuid())
New-Item -ItemType Directory -Path $staging -ErrorAction Stop | Out-Null
Push-Location $staging
try {
    $index = [Array]::IndexOf($arguments, '--file')
    if ($index -ge 0) {
        $name = $arguments[$index + 1]
        Copy-Item -LiteralPath (Join-Path $payload[0] $name) -Destination $staging -ErrorAction Stop
    }
    & $cli @arguments
    exit $LASTEXITCODE
} finally {
    Pop-Location
    if ($index -ge 0 -and $name) {
        $stagedFile = Join-Path $staging $name
        if (Test-Path -LiteralPath $stagedFile) { Remove-Item -LiteralPath $stagedFile }
    }
    Remove-Item -LiteralPath $staging
}
""".replace('PAYLOAD', payload)
        powershell = shutil.which('powershell.exe') or '/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe'
        cmd = [powershell, '-NoProfile', '-NonInteractive', '-EncodedCommand',
               base64.b64encode(ps.encode('utf-16-le')).decode()]
    result = subprocess.run(cmd, cwd=directory, capture_output=True, encoding='utf-8', timeout=90)
    try:
        response = json.loads(result.stdout)
    except ValueError:
        raise RuntimeError('钉盘未返回可核验的结果') from None
    if result.returncode or not response.get('ok'):
        raise RuntimeError('钉盘日志操作未成功，请核对目录权限及登录状态')
    return response['data']


def publish_morning_log(config, filename):
    folder = config.ding_tk_morning_log_folder
    if not folder:
        return
    if config.ding_drive_space_id:
        from app.adapters.dingtalk_drive import publish_drive_workbook
        return publish_drive_workbook(config, filename, folder, config.ding_tk_drive_parent_id)
    return publish_workbook(folder, filename)


def find_workbook(folder, directory, name):
    listing = _dws(['drive', '+list', '--folder', folder, '--page-all', '--max-pages', '20',
                    '--max-items', '500', '--format', 'json'], directory)
    if listing.get('hasMore'):
        raise RuntimeError('钉盘目录分页未核对完整')
    matches = [row for row in listing['files'] if row.get('name') == name]
    if len(matches) > 1:
        raise RuntimeError('钉盘存在多份同名早上日志')
    if matches and matches[0].get('type') != 'FILE':
        raise ValueError('早上日志同名节点不是普通文件')
    return matches[0] if matches else None


def publish_workbook(folder, filename):
    receipt = filename.with_suffix('.receipt.json')
    digest = sha256(filename.read_bytes()).hexdigest()
    record = None
    if receipt.exists():
        record = json.loads(receipt.read_text(encoding='utf-8'))
        if record['folder_id'] != folder:
            raise ValueError('现有上传回执属于其他目录')
        if record.get('sha256') == digest:
            return record
    intent = filename.with_suffix('.publish-intent.json')
    if intent.exists():
        raise RuntimeError('上次钉盘提交结果待核验，禁止自动重传')
    existing = find_workbook(folder, filename.parent, filename.name)
    if existing and record and existing['nodeId'] != record['node_id']:
        raise RuntimeError('同名日志不是本次归档文件')
    target = ['--node', existing['nodeId']] if existing else ['--folder', folder]
    write_json(intent, {'folder_id': folder, 'name': filename.name, 'sha256': digest})
    result = _dws(['drive', '+upload', *target, '--file', filename.name, '--format', 'json', '--yes'], filename.parent)
    node = result.get('nodeId')
    if not node or (existing and node != existing['nodeId']):
        raise RuntimeError('钉盘未返回一致的文件节点，不自动重传')
    record = {'node_id': node, 'folder_id': folder, 'name': filename.name,
              'sha256': digest, 'published_at': stamp()}
    write_json(receipt, record)
    intent.unlink()
    return record


def main(argv=None):
    import argparse
    from app.config import get_settings
    from app.db import create_database

    parser = argparse.ArgumentParser(description='生成并发布早班提价明细日志')
    parser.add_argument('day', type=date.fromisoformat)
    parser.add_argument('--void', action='store_true', help='选择作废轮，默认选择常规早班')
    args = parser.parse_args(argv)
    config = get_settings()
    engine, factory = create_database(config.database_url)
    try:
        filename = save_morning_log(config, args.day, factory=factory, job_key=void_job_key(args.day) if args.void else None)
        publish_morning_log(config, filename)
    except Exception as exc:
        parser.exit(1, f'完整明细写入失败（{type(exc).__name__}）\n')
    finally:
        engine.dispose()


if __name__ == '__main__':
    main()
