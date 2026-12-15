"""股票持仓组合净值快照(借鉴 portfolio-tracker 思路)—— 每日落一行组合市值,供画净值曲线。

独立于现有 portfolio_db 与 portfolio_db_pg，生产存储走 db_compat 的 PostgreSQL 连接，
不改动现有持仓逻辑。市值 = Σ(数量 × 实时价),实时价用 a_stock_data_adapter 批量报价,取不到退成本价。
"""

from __future__ import annotations

import os
import sys
import json
import math
import threading
from contextlib import closing
from datetime import datetime, timezone
from typing import List, Dict, Optional

if not any(os.path.basename(p) == 'shadow-foliant' for p in sys.path):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import _bootstrap  # noqa: E402

from db_compat import connect, is_postgres  # noqa: E402

_DB_FILE = 'stock_portfolio_snapshots.db'
_INIT_LOCK = threading.Lock()
_INITIALIZED = False


def _conn():
    return connect(_bootstrap.db_path(_DB_FILE), check_same_thread=False) if not is_postgres() else connect()


def init_db():
    global _INITIALIZED
    if _INITIALIZED:
        return
    with _INIT_LOCK:
        if _INITIALIZED:
            return
        _init_db_once()
        _INITIALIZED = True


def _table_columns(cur, table: str) -> set[str]:
    """只读获取现有列；表已就绪时绝不申请 PostgreSQL DDL 强锁。"""
    if is_postgres():
        cur.execute(
            """SELECT column_name FROM information_schema.columns
               WHERE table_schema=current_schema() AND table_name=?""",
            (table,),
        )
        return {str(row[0]) for row in cur.fetchall()}
    cur.execute(f"PRAGMA table_info({table})")
    return {str(row[1]) for row in cur.fetchall()}


def _init_db_once():
    num = 'DOUBLE PRECISION' if is_postgres() else 'REAL'
    ts = 'TIMESTAMPTZ DEFAULT NOW()' if is_postgres() else 'TIMESTAMP DEFAULT CURRENT_TIMESTAMP'
    conn = _conn()
    cur = conn.cursor()
    try:
        columns = _table_columns(cur, 'stock_portfolio_snapshots')
        if not columns:
            cur.execute(f"""CREATE TABLE IF NOT EXISTS stock_portfolio_snapshots (
                snap_date DATE PRIMARY KEY, total_mv {num}, total_cost {num},
                pnl_pct {num}, n_stocks INTEGER, holdings_json TEXT,
                daily_mv_change {num} DEFAULT 0,
                quote_count INTEGER DEFAULT 0, fallback_count INTEGER DEFAULT 0,
                anomaly_count INTEGER DEFAULT 0, trade_watermark BIGINT,
                created_at {ts})""")
            columns = {
                'daily_mv_change', 'quote_count', 'fallback_count',
                'anomaly_count', 'trade_watermark',
            }
        # 成交 id 水位比成交日期可靠：补录成交可以晚于当日快照，但不能在下一交易日
        # 被当成收益。旧行保留 NULL，首轮由 created_at 反推当时已存在的最大成交 id。
        migrations = [
            ('daily_mv_change', f'daily_mv_change {num} DEFAULT 0'),
            ('quote_count', 'quote_count INTEGER DEFAULT 0'),
            ('fallback_count', 'fallback_count INTEGER DEFAULT 0'),
            ('anomaly_count', 'anomaly_count INTEGER DEFAULT 0'),
            ('trade_watermark', 'trade_watermark BIGINT'),
        ]
        for name, ddl in migrations:
            if name not in columns:
                suffix = ' IF NOT EXISTS' if is_postgres() else ''
                cur.execute(f"ALTER TABLE stock_portfolio_snapshots ADD COLUMN{suffix} {ddl}")
        conn.commit()
    finally:
        conn.close()


def _as_utc(value) -> Optional[datetime]:
    """兼容 PG timestamptz、旧库 TEXT 与 SQLite CURRENT_TIMESTAMP。"""
    if value in (None, ''):
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        raw = str(value).strip().replace('Z', '+00:00')
        try:
            dt = datetime.fromisoformat(raw)
        except (TypeError, ValueError):
            return None
    # 生产旧 trade_records.created_at 是 UTC 文本；SQLite CURRENT_TIMESTAMP 也是 UTC。
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _infer_trade_watermark(cur, snapshot_created_at) -> Optional[int]:
    """旧快照没有录入水位时，按生成时刻还原；没有时间证据再回退到成交日。"""
    cutoff = _as_utc(snapshot_created_at)
    if cutoff is None:
        return None
    if is_postgres():
        # 旧库可能仍保留 UTC 文本，新库使用 timestamptz。
        cur.execute("SET LOCAL TIME ZONE 'UTC'")
        before = "created_at::timestamptz <= ?"
    else:
        before = "julianday(created_at) <= julianday(?)"
        cutoff = cutoff.isoformat()
    cur.execute(f"""SELECT CASE WHEN COUNT(created_at) > 0
                    THEN COALESCE(MAX(CASE WHEN {before} THEN id END), 0) END
                    FROM trade_records WHERE trade_type IN ('买入', '卖出')""", (cutoff,))
    return cur.fetchone()[0]


def _snapshot_trade_flow(cur, previous, snap_date):
    """只读成交录入水位及其增量，不按成交时间分页，避免漏掉迟到的补录。"""
    cur.execute("SELECT COALESCE(MAX(id), 0) FROM trade_records WHERE trade_type IN ('买入', '卖出')")
    current = cur.fetchone()[0]
    if previous is None or previous[2] is None:
        return current, 0.0
    after = previous[3]
    if after is None:
        after = _infer_trade_watermark(cur, previous[4])
    if after is not None:
        if after == current:
            return current, 0.0
        if after > current:
            raise ValueError('成交记录水位低于上次快照')
        window, params = 'id > ? AND id <= ?', (after, current)
    else:
        day = "(trade_time AT TIME ZONE 'Asia/Shanghai')::date" if is_postgres() else "substr(trade_time, 1, 10)"
        window, params = f'{day} > ? AND {day} <= ?', (previous[0], snap_date)
    # 仅记流水的补录不改变持仓。推进录入水位，但不能再向市值差额扣一次资金。
    applied = ("AND position_effect IS DISTINCT FROM 'record_only'"
               if is_postgres() or 'position_effect' in _table_columns(cur, 'trade_records') else '')
    cur.execute(f"""SELECT COALESCE(SUM(CASE WHEN trade_type='买入' THEN amount ELSE -amount END), 0),
                           COUNT(*) - COUNT(CASE WHEN amount > 0 THEN 1 END)
                    FROM trade_records WHERE trade_type IN ('买入', '卖出') {applied} AND {window}""", params)
    flow, invalid = cur.fetchone()
    if invalid or not math.isfinite(flow):
        raise ValueError('快照区间内存在无效成交金额')
    return current, round(flow, 2)


def _snapshot_inputs(snap_date):
    """持仓与录入水位必须来自同一视图。取行情前关闭事务，期间的成交留给下一张快照。"""
    with closing(_conn()) as conn:
        cur = conn.cursor()
        cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY" if is_postgres() else "BEGIN")
        cur.execute("""SELECT code, quantity, cost_price FROM portfolio_stocks
                       WHERE quantity IS NULL OR quantity != 0 ORDER BY created_at DESC""")
        stocks = cur.fetchall()
        if not stocks:
            return None
        cur.execute("""SELECT snap_date, holdings_json, total_mv, trade_watermark, created_at
                       FROM stock_portfolio_snapshots
                       WHERE snap_date < ? ORDER BY snap_date DESC LIMIT 1""", (snap_date,))
        previous = cur.fetchone()
        watermark, flow = _snapshot_trade_flow(cur, previous, snap_date)
        return stocks, previous, watermark, flow


def _resolve_price(quote_price, previous_price: float, cost_price: float):
    """返回 (采用价格, 来源, 是否异常)。

    相邻快照间单价跨越 3 倍基本不可能由正常涨跌造成；遇到这类值沿用上次有效价。
    这个保护专门防止代码映射错误、字段错位等“有值但不是这只证券”的静默污染。
    """
    try:
        current = float(quote_price)
    except (TypeError, ValueError):
        current = 0.0
    current_ok = math.isfinite(current) and current > 0
    previous_ok = math.isfinite(previous_price) and previous_price > 0
    if current_ok and previous_ok:
        ratio = current / previous_price
        if ratio > 3.0 or ratio < (1.0 / 3.0):
            return previous_price, 'previous_anomaly', True
    if current_ok:
        return current, 'quote', False
    if previous_ok:
        return previous_price, 'previous_missing', False
    return cost_price, 'cost_missing', False


def save_snapshot(snap_date: str) -> Optional[Dict]:
    """按当前股票持仓 + 实时价算组合市值,落一行(幂等 upsert)。无持仓返回 None。"""
    init_db()
    inputs = _snapshot_inputs(snap_date)
    if inputs is None:
        return None
    stocks, prev_row, current_trade_watermark, flow = inputs

    # 旧快照没有 price/qty 时，在持仓数量未变的常见场景下仍可由 mv/qty 反推。
    previous = {}
    if prev_row and prev_row[1]:
        try:
            previous = {str(x.get('code')): x for x in json.loads(prev_row[1]) if x.get('code')}
        except (TypeError, ValueError, json.JSONDecodeError):
            previous = {}

    codes = [str(code) for code, _, _ in stocks if code]
    quotes = {}
    try:
        import datahub
        quotes = datahub.quotes(codes)
    except Exception:
        quotes = {}

    total_mv = total_cost = 0.0
    quote_count = fallback_count = anomaly_count = 0
    rows = []
    for code, qty, cost_price in stocks:
        code = str(code)
        qty = float(qty or 0)
        cost_price = float(cost_price or 0)
        prev_item = previous.get(code) or {}
        prev_price = float(prev_item.get('price') or 0)
        if prev_price <= 0 and qty > 0:
            prev_price = float(prev_item.get('mv') or 0) / qty
        quote = quotes.get(code) or {}
        price, price_source, anomalous = _resolve_price(quote.get('price'), prev_price, cost_price)
        if price_source == 'quote':
            quote_count += 1
        else:
            fallback_count += 1
        if anomalous:
            anomaly_count += 1
            print(f"[portfolio_snapshot] 异常报价已隔离: {code} quote={quote.get('price')} "
                  f"prev={prev_price:.4f} name={quote.get('name') or '-'}")
        mv = qty * float(price)
        total_mv += mv
        total_cost += qty * cost_price
        rows.append({'code': code, 'qty': qty, 'price': round(float(price), 6),
                     'mv': round(mv, 2), 'price_source': price_source})
    pnl_pct = (total_mv - total_cost) / total_cost if total_cost else None

    daily_mv_change = 0.0
    if prev_row is not None and prev_row[2] is not None:
        daily_mv_change = round(total_mv - float(prev_row[2]) - flow, 2)

    # 同日重算只替换不早于已保存成交水位的结果，避免慢行情覆盖更新后的持仓。
    with closing(_conn()) as conn:
        cur = conn.cursor()
        cur.execute("""INSERT INTO stock_portfolio_snapshots
            (snap_date, total_mv, total_cost, pnl_pct, n_stocks, holdings_json, daily_mv_change,
             quote_count, fallback_count, anomaly_count, trade_watermark)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(snap_date) DO UPDATE SET
                total_mv=excluded.total_mv, total_cost=excluded.total_cost, pnl_pct=excluded.pnl_pct,
                n_stocks=excluded.n_stocks, holdings_json=excluded.holdings_json,
                daily_mv_change=excluded.daily_mv_change, quote_count=excluded.quote_count,
                fallback_count=excluded.fallback_count, anomaly_count=excluded.anomaly_count,
                trade_watermark=excluded.trade_watermark, created_at=CURRENT_TIMESTAMP
            WHERE stock_portfolio_snapshots.trade_watermark IS NULL
               OR stock_portfolio_snapshots.trade_watermark <= excluded.trade_watermark""",
            (snap_date, round(total_mv, 2), round(total_cost, 2),
             round(pnl_pct, 4) if pnl_pct is not None else None,
             len(stocks), json.dumps(rows, ensure_ascii=False),
             daily_mv_change, quote_count, fallback_count, anomaly_count,
             current_trade_watermark))
        if not cur.rowcount:
            return None
        conn.commit()
    return {'snap_date': snap_date, 'total_mv': round(total_mv, 2),
            'pnl_pct': round(pnl_pct, 4) if pnl_pct is not None else None,
            'daily_mv_change': daily_mv_change, 'quote_count': quote_count,
            'fallback_count': fallback_count, 'anomaly_count': anomaly_count,
            'trade_watermark': current_trade_watermark}


def snapshot_revision() -> str:
    """Fingerprint the stored window used by the performance and benchmark readers.

    Bind both cache tiers to committed data, including same-day replacements by
    another worker. An older in-flight request can only populate its old key.
    """
    import hashlib

    init_db()
    conn = _conn()
    try:
        cur = conn.cursor()
        cur.execute("""SELECT snap_date, created_at, total_mv, total_cost, n_stocks,
                              daily_mv_change, trade_watermark
                       FROM stock_portfolio_snapshots ORDER BY snap_date DESC LIMIT 730""")
        rows = [tuple(row) for row in cur.fetchall()]
    finally:
        conn.close()
    return hashlib.sha256(json.dumps(rows, default=str).encode()).hexdigest()[:24]


def get_snapshots(limit: int = 365, *, prepare: bool = True, include_holdings: bool = False, through=None) -> List[Dict]:
    if prepare:
        init_db()
    conn = _conn()
    try:
        cur = conn.cursor()
        available = None
        if not prepare:
            available = _table_columns(cur, 'stock_portfolio_snapshots')
            if not available:
                return []
            change = 'daily_mv_change' if 'daily_mv_change' in available else 'NULL'
        else:
            change = 'daily_mv_change'
        cols = ['snap_date', 'total_mv', 'total_cost', 'pnl_pct', 'n_stocks', 'daily_mv_change']
        select = f"snap_date, total_mv, total_cost, pnl_pct, n_stocks, {change}"
        for name in ('quote_count', 'fallback_count', 'anomaly_count'):
            if available is None or name in available:
                cols.append(name)
                select += ", " + name
        if include_holdings:
            cols.append('holdings_json')
            select += ", holdings_json" if available is None or 'holdings_json' in available else ", NULL"
        where = "WHERE snap_date <= ?" if through is not None else ""
        params = (through.isoformat(), limit) if through is not None else (limit,)
        cur.execute(f"""SELECT {select}
                        FROM stock_portfolio_snapshots {where} ORDER BY snap_date DESC LIMIT ?""", params)
        return [dict(zip(cols, row)) for row in reversed(cur.fetchall())]
    finally:
        conn.close()


if __name__ == '__main__':
    import io
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')
    init_db()
    print('建表 OK, 后端 PG?', is_postgres())
    print('快照:', save_snapshot('2026-06-06'))
    print('历史:', get_snapshots())
