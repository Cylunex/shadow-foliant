"""每日收益快照 — 盘后统一计算股票+基金单日收益并存表。
供早间 08:50 morning_pnl 只读库发通知，零 API 调用。
"""

from __future__ import annotations

import os
import sys
import threading
from datetime import datetime, timezone
from typing import Dict, List, Optional

if not any(os.path.basename(p) == "shadow-foliant" for p in sys.path):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import _bootstrap  # noqa: E402

from db_compat import connect, is_postgres  # noqa: E402


_DB_FILE = "stock_portfolio_snapshots.db"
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
    """只读获取现有列，避免每个短进程都用幂等 DDL 探测表结构。"""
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
    num = "DOUBLE PRECISION" if is_postgres() else "REAL"
    ts = "TIMESTAMPTZ DEFAULT NOW()" if is_postgres() else "TIMESTAMP DEFAULT CURRENT_TIMESTAMP"
    conn = _conn()
    cur = conn.cursor()
    try:
        columns = _table_columns(cur, 'daily_pnl_snapshots')
        if not columns:
            cur.execute(f"""CREATE TABLE IF NOT EXISTS daily_pnl_snapshots (
                snap_date DATE PRIMARY KEY,
                stock_count INTEGER DEFAULT 0,
                stock_mv {num} DEFAULT 0,
                stock_daily_pnl {num} DEFAULT 0,
                stock_daily_pct {num} DEFAULT 0,
                fund_count INTEGER DEFAULT 0,
                fund_total_count INTEGER DEFAULT 0,
                fund_fresh_count INTEGER DEFAULT 0,
                fund_mv {num} DEFAULT 0,
                fund_daily_pnl {num} DEFAULT 0,
                fund_daily_pct {num} DEFAULT 0,
                total_daily_pnl {num} DEFAULT 0,
                total_daily_pct {num} DEFAULT 0,
                created_at {ts})""")
            columns = {'fund_total_count', 'fund_fresh_count'}
        for name, ddl in (
            ('fund_total_count', 'fund_total_count INTEGER DEFAULT 0'),
            ('fund_fresh_count', 'fund_fresh_count INTEGER DEFAULT 0'),
            ('fund_updated_at', 'fund_updated_at TEXT'),
            ('fund_prior_fresh_count', 'fund_prior_fresh_count INTEGER'),
            ('fund_revision_delta', f'fund_revision_delta {num}'),
        ):
            if name not in columns:
                suffix = ' IF NOT EXISTS' if is_postgres() else ''
                cur.execute(f'ALTER TABLE daily_pnl_snapshots ADD COLUMN{suffix} {ddl}')
        conn.commit()
    finally:
        conn.close()


def calculate_fund_pnl(holdings: List[Dict], nav_cache: Dict[str, Dict],
                       snap_date: str, *, gaps=None) -> Dict:
    """按份额×净值差精算；滞后净值只计市值，不冒充当日收益。"""
    from fund.fund_contracts import daily_result
    from fund.fund_currency import daily_cny, to_cny
    total_count = valued_count = fresh_count = 0
    fund_mv = fund_daily_pnl = fund_prev_mv = 0.
    for h in holdings or []:
        if float(h.get('shares') or 0)<=0 and not h.get('day_transactions'): continue
        total_count+=1
        code=str(h.get('code') or '').zfill(6)
        transactions=h.get('day_transactions',[])
        r=daily_result(h,nav_cache.get(code,{}),snap_date,transactions,positions=h.get('positions') or None)
        mv = to_cny(r['mv'], h.get('profile'), r['nav_date'])
        pnl, opening = daily_cny(r, nav_cache.get(code, {}), h.get('profile'))
        if pnl is None and gaps is not None:
            nav = nav_cache.get(code) or {}
            reason = ("fx_unavailable" if r["today_pnl"] is not None else
                      "missing_nav" if not nav.get("unit_nav") else
                      "nav_date_mismatch" if nav.get("nav_date") != snap_date else
                      "missing_previous_nav" if not nav.get("prev_nav") else
                      "corporate_actions" if nav.get("actions_status") in ("partial", "unknown", "error")
                      else "cashflow_or_income_unverified")
            gaps.append({"code": code, "reason": reason, "nav_date": nav.get("nav_date"),
                         "source": nav.get("source"), "actions_status": nav.get("actions_status")})
        if mv is not None:
            valued_count += 1
            fund_mv += mv
        if pnl is not None:
            fresh_count += 1
            fund_daily_pnl += pnl
            fund_prev_mv += opening or 0
    return {'fund_count':valued_count,'fund_total_count':total_count,'fund_fresh_count':fresh_count,
            'fund_mv':round(fund_mv,2),'fund_daily_pnl':round(fund_daily_pnl,2),
            'fund_daily_pct':round(fund_daily_pnl/fund_prev_mv*100,4) if fund_prev_mv else 0.}


def merge_save(snap_date: str) -> Optional[Dict]:
    """22:30 调用：读股票快照(含 daily_mv_change) + 已有基金数据 → 合并写入 daily_pnl_snapshots。"""
    # 保证旧库先补齐股票行情质量列，再建立本函数的查询连接。
    from portfolio.portfolio_snapshot import init_db as _init_stock_snapshot_db
    _init_stock_snapshot_db()
    init_db()
    conn = _conn()

    # ─── 股票：从本轮 snapshot 取 daily_mv_change ───
    stock_count = stock_mv = stock_daily_pnl = stock_daily_pct = 0
    stock_fallback_count = stock_anomaly_count = 0

    def _read_today_snapshot():
        cur.execute(
            """SELECT snap_date, total_mv, n_stocks, daily_mv_change, total_cost,
                      quote_count, fallback_count, anomaly_count
               FROM stock_portfolio_snapshots WHERE snap_date=? ORDER BY snap_date DESC LIMIT 1""",
            (snap_date,),
        )
        return cur.fetchone()

    try:
        cur = conn.cursor()
        row = _read_today_snapshot()
        # ⭐ 2026-06-18 兜底:portfolio_indicator_snapshot(15:45) 卡死被杀时, stock_portfolio_snapshots
        # 不会写当日 row → 这里读到 None → 推送显示"股票 +0(0只)"虚假数据。
        # 缺当日快照时立即调 portfolio_snapshot.save_snapshot 现场算一份, 再读。
        if row is None or row[3] is None:
            # PostgreSQL 下 SELECT 会开启事务并持有表级 AccessShareLock；save_snapshot()
            # 会用另一个连接执行幂等 ALTER TABLE 迁移，需要 AccessExclusiveLock。如果这里
            # 不先结束当前读事务，两条连接会被同一个任务自锁，继而让后续整库备份也排队。
            conn.close()
            conn = None
            from portfolio.portfolio_snapshot import save_snapshot as _save_snap
            print(f'[daily_pnl] 当日 stock_portfolio_snapshots 缺失, 兜底现场算({snap_date})')
            _save_snap(snap_date)
            conn = _conn()
            cur = conn.cursor()
            row = _read_today_snapshot()
        if row:
            if row[3] is None:
                raise ValueError('股票快照缺少收益金额')
            stock_mv = float(row[1])
            stock_count = int(row[2] or 0)
            stock_daily_pnl = float(row[3])
            stock_fallback_count = int(row[6] or 0)
            stock_anomaly_count = int(row[7] or 0)
            prev_mv = stock_mv - stock_daily_pnl
            stock_daily_pct = (stock_daily_pnl / prev_mv * 100) if prev_mv > 0 else 0
    except Exception:
        # 读取或计算失败不能当作空仓，否则合并写入会用零覆盖原有收益。
        if conn is not None:
            conn.close()
        raise

    # ─── 基金：读已有记录（fund_nav_refresh 22:00 写入） ───
    fund_count = fund_total_count = fund_fresh_count = 0
    fund_mv = fund_daily_pnl = fund_daily_pct = 0
    cur.execute(
        """SELECT fund_count, fund_total_count, fund_fresh_count,
                  fund_mv, fund_daily_pnl, fund_daily_pct
           FROM daily_pnl_snapshots WHERE snap_date=?""",
        (snap_date,),
    )
    existing = cur.fetchone()
    fund_pending = False
    if existing is None:
        # fund_nav_refresh(22:00)没写(失败/迟到/净值源抖动)→ 现场补算一次基金当日(与股票侧兜底对称),
        # 避免把"基金数据缺失"静默写成"基金 0 收益"并推送虚假数字。
        try:
            from fund_db import save_portfolio_snapshot as _fund_snap
            _fund_snap(snap_date)
            cur.execute(
                """SELECT fund_count, fund_total_count, fund_fresh_count,
                          fund_mv, fund_daily_pnl, fund_daily_pct
                   FROM daily_pnl_snapshots WHERE snap_date=?""", (snap_date,))
            existing = cur.fetchone()
        except Exception as _fe:
            print(f'[daily_pnl] 基金当日兜底现场算失败: {type(_fe).__name__}: {str(_fe)[:80]}')
            fund_pending = True   # 取数异常 → 基金数据确实缺失,标注供推送提示,而非按 0
    if existing:
        fund_count = int(existing[0] or 0)
        fund_total_count = int(existing[1] or fund_count)
        fund_fresh_count = int(existing[2] or 0)
        fund_mv = float(existing[3] or 0)
        fund_daily_pnl = float(existing[4] or 0)
        fund_daily_pct = float(existing[5] or 0)

    total_daily_pnl = stock_daily_pnl + fund_daily_pnl
    total_prev = (stock_mv - stock_daily_pnl) + (fund_mv - fund_daily_pnl)
    total_daily_pct = (total_daily_pnl / total_prev * 100) if total_prev > 0 else 0

    cur.execute(
        """INSERT INTO daily_pnl_snapshots
           (snap_date, stock_count, stock_mv, stock_daily_pnl, stock_daily_pct, total_daily_pnl, total_daily_pct)
           VALUES (?,?,?,?,?,?,?)
           ON CONFLICT(snap_date) DO UPDATE SET
             stock_count=excluded.stock_count, stock_mv=excluded.stock_mv,
             stock_daily_pnl=excluded.stock_daily_pnl, stock_daily_pct=excluded.stock_daily_pct,
             total_daily_pnl=excluded.stock_daily_pnl+COALESCE(daily_pnl_snapshots.fund_daily_pnl,0),
             total_daily_pct=CASE
               WHEN excluded.stock_mv-excluded.stock_daily_pnl+COALESCE(daily_pnl_snapshots.fund_mv,0)
                    -COALESCE(daily_pnl_snapshots.fund_daily_pnl,0)>0
               THEN (excluded.stock_daily_pnl+COALESCE(daily_pnl_snapshots.fund_daily_pnl,0))*100.0
                   /(excluded.stock_mv-excluded.stock_daily_pnl+COALESCE(daily_pnl_snapshots.fund_mv,0)
                    -COALESCE(daily_pnl_snapshots.fund_daily_pnl,0))
               ELSE 0 END
           RETURNING fund_count, fund_total_count, fund_fresh_count, fund_mv, fund_daily_pnl,
                     fund_daily_pct, total_daily_pnl, total_daily_pct""",
        (
            snap_date,
            stock_count,
            round(stock_mv, 2),
            round(stock_daily_pnl, 2),
            round(stock_daily_pct, 4),
            round(total_daily_pnl, 2),
            round(total_daily_pct, 4),
        ),
    )
    saved = cur.fetchone()
    if saved:
        fund_count, fund_total_count, fund_fresh_count = (int(value or 0) for value in saved[:3])
        fund_total_count = fund_total_count or fund_count
        fund_mv, fund_daily_pnl, fund_daily_pct, total_daily_pnl, total_daily_pct = map(_f, saved[3:])
    conn.commit()
    conn.close()
    return {
        "snap_date": snap_date,
        "stock_count": stock_count,
        "stock_mv": round(stock_mv, 2),
        "stock_daily_pnl": round(stock_daily_pnl, 2),
        "stock_daily_pct": round(stock_daily_pct, 4),
        "fund_count": fund_count,
        "fund_total_count": fund_total_count,
        "fund_fresh_count": fund_fresh_count,
        "fund_mv": round(fund_mv, 2),
        "fund_daily_pnl": round(fund_daily_pnl, 2),
        "fund_daily_pct": round(fund_daily_pct, 4),
        "total_daily_pnl": round(total_daily_pnl, 2),
        "total_daily_pct": round(total_daily_pct, 4),
        "fund_pending": fund_pending,   # True=基金数据缺失,推送/展示应标注而非当真 0
        "stock_fallback_count": stock_fallback_count,
        "stock_anomaly_count": stock_anomaly_count,
    }


def upsert_fund_pnl(snap_date: str, fund_count: int, fund_mv: float,
                    fund_daily_pnl: float, fund_daily_pct: float,
                    *, fund_total_count: int = None, fund_fresh_count: int = None,
                    only_improve: bool = False, basis: list[dict] | None = None):
    """Update fund and combined P&L atomically while preserving the stock leg."""
    init_db()
    fund_total_count = fund_count if fund_total_count is None else int(fund_total_count)
    fund_fresh_count = fund_count if fund_fresh_count is None else int(fund_fresh_count)
    conn = _conn()
    try:
        cur = conn.cursor()
        changed_pnl = "(COALESCE(fund_fresh_count,0)<>? OR COALESCE(fund_daily_pnl,0)<>?)"
        has_previous = "(fund_updated_at IS NOT NULL OR COALESCE(fund_total_count,0)>0)"
        update = f"""
            fund_revision_delta=CASE WHEN {has_previous} AND {changed_pnl}
                THEN ROUND(CAST(?-COALESCE(fund_daily_pnl,0) AS NUMERIC),2) ELSE fund_revision_delta END,
            fund_prior_fresh_count=CASE WHEN {has_previous} AND {changed_pnl}
                THEN COALESCE(fund_fresh_count,0) ELSE fund_prior_fresh_count END,
            fund_updated_at=CASE WHEN fund_updated_at IS NULL OR {changed_pnl} OR COALESCE(fund_total_count,0)<>?
                THEN ? ELSE fund_updated_at END,
            fund_count=?, fund_mv=?, fund_daily_pnl=?, fund_daily_pct=?,
            fund_total_count=?, fund_fresh_count=?,
            total_daily_pnl = COALESCE(stock_daily_pnl,0) + ?,
            total_daily_pct = CASE WHEN (COALESCE(stock_mv,0) - COALESCE(stock_daily_pnl,0) + (? - ?)) > 0
                THEN (COALESCE(stock_daily_pnl,0) + ?) / (COALESCE(stock_mv,0) - COALESCE(stock_daily_pnl,0) + (? - ?)) * 100
                ELSE 0 END
        """
        if not only_improve:
            cur.execute("""INSERT INTO daily_pnl_snapshots (snap_date)
                           VALUES (?) ON CONFLICT(snap_date) DO NOTHING""", (snap_date,))
        where = "WHERE snap_date=?"
        comparison = (fund_fresh_count, fund_daily_pnl)
        params = (*comparison, fund_daily_pnl, *comparison, *comparison, fund_total_count,
                  datetime.now(timezone.utc).isoformat(timespec="seconds"),
                  fund_count, fund_mv, fund_daily_pnl, fund_daily_pct,
                  fund_total_count, fund_fresh_count, fund_daily_pnl, fund_mv,
                  fund_daily_pnl, fund_daily_pnl, fund_mv, fund_daily_pnl, snap_date)
        if only_improve:
            where += " AND fund_total_count=? AND COALESCE(fund_fresh_count,0)<?"
            params += (fund_total_count, fund_fresh_count)
        cur.execute(f"UPDATE daily_pnl_snapshots SET {update} {where}", params)
        changed = cur.rowcount > 0
        if changed and basis is not None:
            from fund.fund_ledger import _save
            _save(cur, "pnl_basis", snap_date, {"holdings": basis})
        conn.commit()
        return changed
    finally:
        conn.close()


def retry_historical_nav(queue, deadline, *, limit=4, recent_hk=None):
    """Rotate missing historical codes independently from today's holdings and budget."""
    import time
    import fund_data
    import fund_db
    from fund.fund_ledger import save
    if not queue:
        return
    state = queue[0]
    pending = state.get("pending", [])
    if not pending:
        return
    index = int(state.get("offset", 0)) % len(pending)
    attempts = []
    # 互认基金接口固定返回最近 40 行，与目标日期无关。只在本轮复用，
    # 仍逐日核验净值和公司行动。其他来源按 require_date 选择，不能跨日复用。
    recent_hk = dict(recent_hk or {})
    for entry in (pending[index:] + pending[:index])[:limit]:
        if time.monotonic() >= deadline:
            break
        code, day = entry["code"], entry["date"]
        status = "source_unavailable"
        try:
            df = recent_hk.get(code)
            if df is None:
                df = fund_data.get_nav_history(code, require_date=day)
                if df is not None and df.attrs.get("source") == "eastmoney_hk_nav":
                    recent_hk[code] = df
            if df is not None and not df.empty:
                status = "date_missing"
                if df["date"].astype(str).str[:10].eq(day).any():
                    status = "awaiting_evidence"
                    if df.attrs.get("dated_actions", {}).get(day, df.attrs).get("actions_status") == "ready":
                        fund_db.save_nav(code, df, refresh_through=day)
                        status = "refreshed"
        except Exception as error:
            status = type(error).__name__
        attempts.append({"code": code, "date": day, "status": status})
    if attempts:
        save("pnl_retry", "queue", {**state, "attempts": attempts, "offset": (index + len(attempts)) % len(pending)})


def reconcile_fund_pnl(before_date: str) -> dict[str, dict]:
    """Keep revisiting unresolved dated books after the normal NAV refresh window."""
    from fund.fund_ledger import _save
    report = _fund_review(before_date, 365, write=True)
    candidates = {}
    for row in report["days"]:
        if row["status"] in {"updated", "awaiting_evidence"}:
            for gap in row["gaps"]:
                if gap["reason"] in {"missing_nav", "nav_date_mismatch", "missing_previous_nav", "corporate_actions"}:
                    candidates[(gap["code"], row["date"])] = {"code": gap["code"], "date": row["date"]}
    conn = _conn()
    try:
        cur = conn.cursor()
        state = _retry_state(cur)
        if report["days"] or state:
            # Preserve the next untried pair even when earlier gaps disappear.
            previous = state.get("pending") or []
            start = int(state.get("offset", 0)) % max(len(previous), 1)
            queue = []
            for entry in previous[start:] + previous[:start]:
                item = candidates.pop((entry["code"], entry["date"]), None)
                if item:
                    queue.append(item)
            queue.extend(candidates.values())
            _save(cur, "pnl_retry", "queue", {**state, "pending": queue, "offset": 0,
                                              "last_repaired": sorted(report["updated"]) or state.get("last_repaired", [])})
            conn.commit()
    finally:
        conn.close()
    return report["updated"]


def _retry_state(cur):
    import json
    cur.execute("SELECT payload FROM fund_workspace WHERE kind='pnl_retry' AND item_key='queue'")
    row = cur.fetchone()
    return json.loads(row[0]) if row else {}


def fund_gap_report(days=90):
    from datetime import timedelta
    from zoneinfo import ZoneInfo
    from fund.nav_disclosure import LABELS, gap_reason, recent_sessions
    from fund.fund_ledger import list_saved
    from data.research_store import ResearchStore
    today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    until = today + timedelta(days=1)
    report = _fund_review(until.isoformat(), days, write=False)
    conn = _conn()
    try:
        report["last_reconciliation"] = _retry_state(conn.cursor())
    finally:
        conn.close()
    missing = [(row["date"], gap) for row in report["days"] for gap in row["gaps"]
               if gap["reason"] in ("missing_nav", "nav_date_mismatch")]
    if missing:
        profiles = {row["code"]: row for row in list_saved("profile")}
        diagnostics = {row["target"]: row for row in list_saved("nav_backfill_diagnostics")}
        sessions = recent_sessions(ResearchStore(ensure_schema=False), today.isoformat())
        for target, gap in missing:
            code = gap["code"]
            kind = gap_reason(code, profiles.get(code), gap["nav_date"], target,
                              today.isoformat(), sessions, diagnostics.get(target, {}))
            gap.update(nav_status=kind, nav_note=LABELS[kind])
    return report


def _fund_review(before_date, days, *, write):
    from datetime import date, timedelta
    import json

    from fund import fund_ledger
    import fund_db

    if write:
        init_db()
    lower = (date.fromisoformat(before_date) - timedelta(days=days)).isoformat()
    report = {"from": lower, "until": before_date, "days": [], "updated": {}}
    conn = _conn()
    try:
        cur = conn.cursor()
        cur.execute("""SELECT p.snap_date,p.fund_total_count,b.payload,p.fund_fresh_count
                       FROM daily_pnl_snapshots p LEFT JOIN fund_workspace b
                         ON b.kind='pnl_basis' AND b.item_key=CAST(p.snap_date AS TEXT)
                       WHERE p.snap_date>=? AND p.snap_date<?
                         AND COALESCE(p.fund_fresh_count,0)<p.fund_total_count
                       ORDER BY p.snap_date ASC""", (lower, before_date))
        dates = cur.fetchall()
        profiles = {}
        if dates:
            cur.execute("SELECT item_key,payload FROM fund_workspace WHERE kind='profile'")
            profiles = {code: json.loads(payload) for code, payload in cur.fetchall()}
    finally:
        conn.close()

    books = {}
    for day, total, captured, fresh in dates:
        day = str(day)[:10]
        entry = {"date": day, "total": total, "fresh": fresh or 0,
                 "basis": "snapshot" if captured else "dated_ledger", "gaps": [], "status": "missing_basis"}
        report["days"].append(entry)
        if captured:
            holdings = json.loads(captured)["holdings"]
        else:
            book = fund_ledger.read(as_of=day)
            if book is None:
                continue
            by_code = {}
            for position in book["positions"]:
                code = position["code"]
                item = by_code.setdefault(code, {"code": code, "shares": 0, "day_transactions": []})
                item["shares"] += position["shares"]
                item.setdefault("positions", []).append(position)
            for event in book["transactions"]:
                if event["confirmation_date"] == day:
                    code = event["code"]
                    item = by_code.setdefault(code, {"code": code, "shares": 0, "day_transactions": []})
                    item["day_transactions"].append(event)
            holdings = list(by_code.values())
        if holdings:
            books[day] = entry, holdings

    if not books:
        return report
    codes = {day: [h["code"] for h in holdings] for day, (_, holdings) in books.items()}
    navs_by_day = fund_db.nav_pairs_by_date(codes)
    for day, (entry, holdings) in books.items():
        total = entry["total"]
        navs = navs_by_day[day]
        for h in holdings:
            h["profile"] = profiles.get(h["code"], {})
        result = calculate_fund_pnl(holdings, navs, day, gaps=entry["gaps"])
        entry["available"] = result["fund_fresh_count"]
        if result["fund_total_count"] != total:
            entry["status"] = "basis_count_mismatch"
        elif result["fund_fresh_count"] <= entry["fresh"]:
            entry["status"] = "awaiting_evidence"
        elif not write:
            entry["status"] = "ready_to_update"
        elif upsert_fund_pnl(day, **result, only_improve=True):
            report["updated"][day] = result
            entry["status"] = "updated"
        else:
            entry["status"] = "snapshot_changed"
    return report


def get_pnl(snap_date: str = None) -> Optional[Dict]:
    """取指定日期的收益快照。snap_date=None 取最新。"""
    init_db()
    conn = _conn()
    cur = conn.cursor()
    if snap_date:
        cur.execute(
            """SELECT snap_date, stock_count, stock_mv, stock_daily_pnl, stock_daily_pct,
                      fund_count, fund_total_count, fund_fresh_count,
                      fund_mv, fund_daily_pnl, fund_daily_pct,
                      total_daily_pnl, total_daily_pct, fund_updated_at, fund_prior_fresh_count, fund_revision_delta
               FROM daily_pnl_snapshots WHERE snap_date=?""",
            (snap_date,),
        )
    else:
        cur.execute(
            """SELECT snap_date, stock_count, stock_mv, stock_daily_pnl, stock_daily_pct,
                      fund_count, fund_total_count, fund_fresh_count,
                      fund_mv, fund_daily_pnl, fund_daily_pct,
                      total_daily_pnl, total_daily_pct, fund_updated_at, fund_prior_fresh_count, fund_revision_delta
               FROM daily_pnl_snapshots ORDER BY snap_date DESC LIMIT 1"""
        )
    row = cur.fetchone()
    conn.close()
    if not row:
        return None
    cols = [
        "snap_date", "stock_count", "stock_mv", "stock_daily_pnl", "stock_daily_pct",
        "fund_count", "fund_total_count", "fund_fresh_count",
        "fund_mv", "fund_daily_pnl", "fund_daily_pct",
        "total_daily_pnl", "total_daily_pct", "fund_updated_at", "fund_prior_fresh_count", "fund_revision_delta",
    ]
    return dict(zip(cols, row))


def _f(v):
    try:
        return float(v) if v is not None else 0.0
    except Exception:
        return 0.0


def get_recent(days: int = 30) -> List[Dict]:
    """近 N 日合并日收益序列(升序)。键:snap_date/stock_daily_pnl/fund_daily_pnl/total_daily_pnl/total_daily_pct/total_mv。"""
    init_db()
    conn = _conn()
    cur = conn.cursor()
    cur.execute(
        """SELECT snap_date, stock_daily_pnl, fund_daily_pnl, total_daily_pnl, total_daily_pct,
                  stock_mv, fund_mv, fund_count, fund_total_count, fund_fresh_count,
                  fund_updated_at, fund_prior_fresh_count, fund_revision_delta
           FROM daily_pnl_snapshots ORDER BY snap_date DESC LIMIT ?""",
        (int(days),),
    )
    rows = cur.fetchall()
    conn.close()
    out = [{
        "snap_date": str(r[0]), "stock_daily_pnl": _f(r[1]), "fund_daily_pnl": _f(r[2]),
        "total_daily_pnl": _f(r[3]), "total_daily_pct": _f(r[4]),
        "total_mv": round(_f(r[5]) + _f(r[6]), 2),
        "fund_total_count": int(r[8] or r[7] or 0),
        "fund_fresh_count": int(r[9] or 0),
        "fund_pending_count": max(0, int(r[8] or r[7] or 0) - int(r[9] or 0)),
        "fund_updated_at": r[10],
        "fund_prior_fresh_count": r[11],
        "fund_revision_delta": _f(r[12]) if r[12] is not None else None,
    } for r in rows]
    out.reverse()
    return out


def get_summary(days: int = 60) -> Dict:
    """日收益汇总:最新一日 + 本月累计 + 区间累计 + 胜率 + 最佳/最差日。无数据返回 {}。"""
    days = max(1, int(days))
    init_db()
    conn = _conn()
    try:
        cur = conn.cursor()
        cur.execute(
            """SELECT snap_date, total_daily_pnl, total_daily_pct, stock_mv, fund_mv, fund_total_count, fund_fresh_count
               FROM daily_pnl_snapshots ORDER BY snap_date DESC LIMIT ?""",
            (max(days, 31),),
        )
        rows = cur.fetchall()
    finally:
        conn.close()
    if not rows:
        return {}
    latest = {"snap_date": str(rows[0][0]), "total_daily_pnl": _f(rows[0][1]),
              "total_daily_pct": _f(rows[0][2]), "total_mv": round(_f(rows[0][3]) + _f(rows[0][4]), 2)}
    ym = str(rows[0][0])[:7]
    # 额外读取的行仅用于补齐当月累计，不扩张用户请求的区间。
    pnls = [_f(r[1]) for r in rows[:days]]
    mtd = sum(_f(r[1]) for r in rows if str(r[0]).startswith(ym))
    win = sum(1 for x in pnls if x > 0)
    return {
        "latest": latest,
        "mtd_partial_fund_days": sum((r[5] or 0) > (r[6] or 0) for r in rows if str(r[0]).startswith(ym)),
        "period_partial_fund_days": sum((r[5] or 0) > (r[6] or 0) for r in rows[:days]),
        "mtd_pnl": round(mtd, 2),
        "period_pnl": round(sum(pnls), 2),
        "period_days": len(pnls),
        "win_rate": round(win / len(pnls) * 100, 1) if pnls else 0,
        "best_day": round(max(pnls), 2) if pnls else 0,
        "worst_day": round(min(pnls), 2) if pnls else 0,
    }
