"""独立的本地模拟预览：不读取 .env，不连接真实数据库，不启动 worker。

运行：.venv/bin/python deploy/start-preview.py
前端：cd frontend && npm run dev -- --host 127.0.0.1 --port 5173
"""
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from random import Random
import secrets
import sys
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'backend'))

from sqlalchemy import select
import uvicorn
from app.config import Settings
from app.main import create_app
from app.models import Batch, Item, Execution, Ownership, UserAccount
from app.services.coordination import scope_key


def create_preview():
    runtime = ROOT / 'runtime' / 'visual-preview'
    config = Settings(
        _env_file=None, environment='development', adapter_mode='file',
        database_url=f'sqlite:///{runtime / "preview.db"}', runtime_dir=runtime,
        live_history_database_url='', live_submit_enabled=False,
        admin_username='preview', admin_password=secrets.token_urlsafe(24),
        session_secret=secrets.token_urlsafe(48), coordination_required=True,
        ding_enabled=False, snapshot_path=runtime / 'unused-snapshot.json',
    )
    app = create_app(config)
    today = datetime.now(ZoneInfo('Asia/Shanghai')).date()
    names = ['林晓', '陈晨', '王悦', '李欣', '周航', '张宁', '赵敏', '刘洋',
             '何静', '孙悦', '唐悦', '高远', '吴桐', '梁雪', '许安', '欧阳明月·跨境运营负责人']
    departments = ['Tiktok一部', 'Tiktok五部', 'Tiktok十二部', 'Tiktok二十二部']
    sites = [('MY', 'MYR', '1.62', '39.90'), ('TH', 'THB', '.21', '299'),
             ('VN', 'VND', '.00028', '129000'), ('PH', 'PHP', '.125', '359'),
             ('SG', 'SGD', '5.35', '19.90')]
    products = ['收纳盒', '便携水杯', '运动背包', '无线耳机', '桌面支架', '厨房置物架',
                '旅行收纳袋', '瑜伽垫', 'LED台灯', '宠物玩具', '防晒帽', '床头阅读灯']
    reasons = ['模拟：订单亏损补回后通过利润校验', '模拟：在线利润校验增加目标价',
               '模拟：上传失败，等待人工检查', '模拟：ERP费用数据尚未补齐',
               '模拟：近三天已有调价记录', '模拟：当前营销价已满足利润要求',
               '模拟：活动期间暂不调整价格', '模拟：待确认上传结果，请勿重复上传']
    rng = Random(20261207)
    added = 0
    with app.state.factory.begin() as session:
        for d, department in enumerate(departments):
            for n, name in enumerate(names):
                owner = f'preview-seller-{d}-{n}'
                if session.get(UserAccount, owner) is None:
                    session.add(UserAccount(id=owner, username=owner, display_name=f'{name}（模拟）',
                        role='sales', active=True, password_hash='!disabled-preview-login',
                        created_at=today.isoformat(), updated_at=today.isoformat()))
                    session.flush()
                    for site, *_ in sites:
                        shop = f'DEMO-{d}-{n}-{site}'
                        session.add(Ownership(id=f'{owner}-{site}',
                            scope_key=scope_key('tiktok', shop, site), platform='tiktok',
                            shop_id=shop, site=site, owner_id=owner, autonomous=False))
            for days_ago in range(3):
                day = today - timedelta(days=days_ago)
                batch_id = f'preview-{day}-{d}'
                if session.get(Batch, batch_id) is not None:
                    continue
                session.add(Batch(id=batch_id, run_key=batch_id, business_date=str(day),
                    mode='demo', status='completed', created_at=f'{day}T00:00:00+08:00',
                    snapshot={'erp_reconciliation': {'synthetic': True},
                        'fx_rates': {currency: rate for _, currency, rate, _ in sites},
                        'fx_rate_unit': 'cny_per_currency', 'fx_date': str(day)}, summary={}))
                session.flush()
                for n, name in enumerate(names):
                    for i in range(60):
                        ident = f'{batch_id}-{n}-{i}'
                        site, currency, _, base = sites[(i + n) % len(sites)]
                        key = dict(platform='tiktok', shop_id=f'DEMO-{d}-{n}-{site}', site=site,
                            product_id=f'900000000000{d:02}{n:02}{i:03}', item_id=f'000{i:05}',
                            sku=f'DEMO-{products[i % len(products)]}-{i:03}', warehouse='local')
                        when = datetime.combine(day, datetime.min.time(), ZoneInfo('Asia/Shanghai')) + timedelta(hours=8, minutes=(n * 17 + i * 7) % 540)
                        stamp = when.isoformat()
                        current = Decimal(base) * Decimal(str(rng.choice([1, 1.2, .8, 1.5, 2])))
                        loss = (current * Decimal(str(rng.choice([.03, .07, .12, .18])))).quantize(Decimal('.01'))
                        correction = (loss * Decimal('.35')).quantize(Decimal('.01')) if i % 3 else Decimal(0)
                        target = current + loss + correction
                        kind = i % 10
                        status = '已提价' if kind < 6 else '待处理' if kind < 8 else '不调价'
                        reason = reasons[(kind - 4) if kind >= 6 else kind % 2]
                        decision = {'current_actual': str(current), 'target_actual': str(target),
                            'upload_price': str(target), 'station_loss': str(loss), 'selected_row_id': ident,
                            'trace': {'station_currency': currency,
                                'erp_department': {'shop_name': f'模拟·{name}的{site}生活优选店'},
                                'online_rows': [{'key': key, 'currency': currency, 'observed_at': stamp,
                                    'profit_check': {'department': department}}],
                                'source_rows': [{'row_id': ident, 'order_id': f'DEMO-ORDER-{ident}',
                                    'basis': 'order', 'fee_scope': 'erp-corrected-first-margin-v1',
                                    'loss_amount': str(-loss), 'currency': currency}],
                                'online_profit': {'initial_target': str(current + loss),
                                    'correction_amount': str(correction), 'initial_profit': str(-correction),
                                    'initial_margin': '-0.025' if correction else '0.035'}}}
                        session.add(Item(id=ident, batch_id=batch_id, variant_id=ident,
                            key=key, status=status, phase='done' if kind < 6 or kind >= 8 else 'review',
                            reason=reason, decision=decision, updated_at=stamp))
                        if kind < 6:
                            session.flush()
                            session.add(Execution(id=ident, item_id=ident, variant_id=ident,
                                state='verified', task_id=f'DEMO-{ident}', request={'upload_price': str(target)},
                                response={'status': 'accepted'}, evidence={'row_status': 'accepted',
                                    'price_record': {'shop_name': f'模拟·{name}的{site}生活优选店',
                                        'operation_log': {'status': 2, 'completeTime': stamp}}},
                                created_at=stamp, updated_at=stamp))
                        added += 1
    print(f'模拟预览：4个部门 / 64名销售员 / 3个业务日；新增 {added} 条记录。', flush=True)
    print('独立模拟数据库；真实提交关闭；无采集、通知和自动执行进程。', flush=True)
    return app


if __name__ == '__main__':
    uvicorn.run(create_preview(), host='127.0.0.1', port=18765, access_log=False)
