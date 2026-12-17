# -*- coding: utf-8 -*-
"""成交记录的已实现盈亏。

口径:每笔【卖出】的已实现盈亏 = (卖出价 - 卖出时持仓成本 pos_cost_price) × 数量 - 佣金 - 印花税。
pos_cost_price 是 import_trades 写入的成交时点成本快照(移动加权),为 NULL(卖出未持有股)的算不了,跳过。

  backfill()   — 只回填 trade_records.profit_loss 为空的卖出记录
  summary()    — 按卖出时间汇总，不依赖回填
  format_text()— 推送用文本
"""
import json
import math
from decimal import Decimal, InvalidOperation
from contextlib import closing
from datetime import datetime, timedelta
from typing import Any, Dict, Optional
from zoneinfo import ZoneInfo

import _bootstrap  # noqa: F401
from psycopg2.extras import DictCursor, execute_values


_PROFIT_FIELDS = """
    trade_type, price, quantity, pos_cost_price, commission, tax,
    CASE WHEN commission IS NULL OR tax IS NULL THEN extra END AS extra
"""


def trade_fees(row):
    """Only an identified domestic A-share purchase has an implicit zero stamp duty."""
    extra = row.get("extra")
    if isinstance(extra, str):
        try:
            extra = json.loads(extra)
        except ValueError:
            extra = {}
    if not isinstance(extra, dict):
        extra = {}
    total = Decimal(0)
    for key in ("commission", "tax"):
        value = row.get(key)
        if value in (None, ""):
            value = extra.get(key)
        if key == "tax" and value in (None, "") and row.get("trade_type") == "买入":
            code = str(row.get("code") or row.get("stock_code") or "")
            if len(code) == 6 and code.isdigit() and code.startswith(("00", "30", "60", "68", "920", "43", "83", "87", "88")):
                continue
        try:
            fee = Decimal(str(value))
        except InvalidOperation:
            return None
        if not fee.is_finite() or fee < 0:
            return None
        total += fee
    return total


def realized_profit(row: Dict) -> Optional[float]:
    """单笔卖出的已实现盈亏;非卖出/缺成本快照返回 None"""
    if row.get('trade_type') != '卖出':
        return None
    cost = row.get('pos_cost_price')
    price = row.get('price')
    qty = row.get('quantity')
    if cost in (None, '') or price in (None, '') or not qty:
        return None
    try:
        qty = float(qty)
        fees = trade_fees(row)
        if fees is None:
            return None
        pl = (float(price) - float(cost)) * qty - float(fees)
        return round(pl, 2) if math.isfinite(pl) and qty > 0 else None
    except (TypeError, ValueError, OverflowError):
        return None


def backfill() -> Dict[str, int]:
    """为 profit_loss IS NULL 的卖出行回填已实现盈亏。幂等,可重复跑。"""
    from core.database_pg import get_conn
    scanned = updated = 0
    with closing(get_conn()) as conn, conn:
        with conn.cursor(name='realized_pending', cursor_factory=DictCursor) as rows, conn.cursor() as writer:
            rows.execute(f"""SELECT id, {_PROFIT_FIELDS} FROM trade_records
                WHERE trade_type = '卖出' AND profit_loss IS NULL ORDER BY id""")
            while batch := rows.fetchmany(1000):
                scanned += len(batch)
                values = [(row['id'], pl) for row in batch if (pl := realized_profit(row)) is not None]
                if not values:
                    continue
                # 单批只发一次 UPDATE，保留并发回填已写入的结果。
                execute_values(
                    writer,
                    """UPDATE trade_records AS t SET profit_loss = v.pl
                        FROM (VALUES %s) AS v(id, pl)
                        WHERE t.id = v.id AND t.trade_type = '卖出' AND t.profit_loss IS NULL""",
                    values, page_size=len(values),
                )
                updated += writer.rowcount
    return {'updated': updated, 'skipped': scanned - updated}


def summary(days: Optional[int] = None, limit: Optional[int] = None) -> Dict[str, Any]:
    """默认累计全部卖出。days=N 取上海含今天的 N 个自然日，limit 只限制卖出笔数。"""
    from core.database_pg import get_conn

    where = ["trade_type = '卖出'", "pos_cost_price IS NOT NULL", "price IS NOT NULL", "quantity > 0"]
    params = []
    if days:
        today = datetime.now(ZoneInfo('Asia/Shanghai')).replace(hour=0, minute=0, second=0, microsecond=0)
        where.append("trade_time >= %s AND trade_time < %s")
        params.extend([today - timedelta(days=days - 1), today + timedelta(days=1)])
    with closing(get_conn()) as conn, conn.cursor(name='realized_sales', cursor_factory=DictCursor) as rows:
        rows.execute(f"""SELECT stock_code, stock_name, {_PROFIT_FIELDS} FROM trade_records
            WHERE {' AND '.join(where)} ORDER BY trade_time DESC, id DESC LIMIT %s""", [*params, limit])
        return _aggregate(rows, days)


def _aggregate(rows, days):
    """逐笔按分累计，只保留每只股票的汇总。"""
    count = wins = losses = won = lost = skipped = 0
    by_stock: Dict[str, Dict] = {}
    for row in rows:
        pl = realized_profit(row)
        if pl is None:
            skipped += 1
            continue
        cents = round(pl * 100)
        count += 1
        if cents > 0:
            wins += 1
            won += cents
        elif cents < 0:
            losses += 1
            lost -= cents
        code = row['stock_code']
        b = by_stock.setdefault(code, {'code': code, 'name': row['stock_name'] or code, 'pl': 0, 'n': 0})
        b['pl'] += cents
        b['n'] += 1
    if not count:
        return {'count': 0, 'unverified_count': skipped, 'total': None if skipped else 0.0, 'win_rate': None, 'by_stock': [], 'days': days}
    for b in by_stock.values():
        b['pl'] /= 100
    ranked = sorted(by_stock.values(), key=lambda x: x['pl'], reverse=True)

    avg_win = won / 100 / wins if wins else 0
    avg_loss = lost / 100 / losses if losses else 0
    return {
        'count': count, 'unverified_count': skipped, 'total': (won - lost) / 100,
        'wins': wins, 'losses': losses,
        'win_rate': round(wins / count * 100, 1),
        'avg_win': round(avg_win, 2), 'avg_loss': round(avg_loss, 2),
        'profit_factor': round(avg_win / avg_loss, 2) if avg_loss else None,
        'by_stock': ranked, 'days': days,
    }


def format_text(s: Dict[str, Any], top_n: int = 5) -> str:
    """汇总 → 推送文本"""
    if s and not s.get('count') and s.get('unverified_count'):
        return '卖出费税或成本待核实，无法确认已实现盈亏'
    if not s or not s.get('count'):
        rng = f"近{s.get('days')}天" if s and s.get('days') else '累计'
        return f'({rng}无已实现卖出记录)'
    rng = f"近{s['days']}天" if s.get('days') else '累计'
    icon = '📈' if s['total'] >= 0 else '📉'
    lines = [f"{icon} 已实现盈亏({rng}): {s['total']:+,.0f}元 | "
             f"{s['count']}笔 胜率{s['win_rate']}%"
             + (f" 盈亏比{s['profit_factor']}" if s.get('profit_factor') else '')]
    if s.get('unverified_count'):
        lines.append(f"仅含已核实部分，另有{s['unverified_count']}笔待核实")
    for b in s['by_stock'][:top_n]:
        lines.append(f"  · {b['name']} {b['code']}: {b['pl']:+,.0f}元({b['n']}笔)")
    if len(s['by_stock']) > top_n:
        worst = s['by_stock'][-1]
        if worst['pl'] < 0 and worst not in s['by_stock'][:top_n]:
            lines.append(f"  · 最大亏损: {worst['name']} {worst['code']} {worst['pl']:+,.0f}元")
    return '\n'.join(lines)


if __name__ == '__main__':
    print('=== 已实现盈亏自检 ===')
    print('backfill:', backfill())
    s = summary()
    print(f"累计: {s.get('total')}元 / {s.get('count')}笔 / 胜率{s.get('win_rate')}%")
    print(format_text(s))
