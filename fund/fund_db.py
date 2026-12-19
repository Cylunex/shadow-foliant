"""基金数据库 —— 生产运行统一使用 db_compat 的 PostgreSQL 连接。

表:
  funds             基金基本信息(代码/简称/类型/经理/规模,缓存自数据源)
  fund_nav          净值历史缓存(code+date 唯一)
  fund_holdings     我的持有(份额/成本净值)
  fund_dca_plans    定投计划(周期/金额/策略/止盈/开关)
  fund_transactions 申赎/定投流水 + 持仓快照(对齐股票 trade_records 设计)

申赎流水写入时自动更新 fund_holdings(买入加仓重算移动加权成本、赎回减仓)。
历史 SQL 仍用 `?` 占位符，由 db_compat 转成 PostgreSQL `%s`；非 PG 分支仅供测试注入。
"""

from __future__ import annotations

from typing import Dict, List, Optional
from decimal import Decimal, InvalidOperation
import json

import os
import sys
# 路径引导:作为库被 import 时入口已 import _bootstrap;独立运行本文件时补根目录到 sys.path
if not any(os.path.basename(p) == 'shadow-foliant' for p in sys.path):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import _bootstrap  # noqa: E402

from db_compat import connect, is_postgres
from fund_dca import moving_cost as moving_cost

_DB_FILE = 'fund.db'
import threading
_INIT_LOCK = threading.RLock()
_INITIALIZED_FOR = None


def _conn():
    return connect(_bootstrap.db_path(_DB_FILE), check_same_thread=False) if not is_postgres() else connect()


# --------------------------------------------------------------------------
# 建表(幂等)。生产使用 PG 类型；另一分支仅供显式注入的测试连接。
# --------------------------------------------------------------------------
def _ddl() -> List[str]:
    if is_postgres():
        pk = 'BIGSERIAL PRIMARY KEY'
        ts = 'TIMESTAMPTZ DEFAULT NOW()'
        num = 'DOUBLE PRECISION'
    else:
        pk = 'INTEGER PRIMARY KEY AUTOINCREMENT'
        ts = "TIMESTAMP DEFAULT CURRENT_TIMESTAMP"
        num = 'REAL'
    return [
        f"""CREATE TABLE IF NOT EXISTS funds (
            code TEXT PRIMARY KEY, name TEXT, ftype TEXT,
            manager TEXT, scale {num}, updated_at {ts})""",
        f"""CREATE TABLE IF NOT EXISTS fund_nav (
            code TEXT, nav_date DATE, unit_nav {num}, acc_nav {num},
            daily_return {num}, PRIMARY KEY (code, nav_date))""",
        f"""CREATE TABLE IF NOT EXISTS fund_holdings (
            code TEXT PRIMARY KEY, name TEXT,
            shares {num}, cost_nav {num}, note TEXT, updated_at {ts})""",
        f"""CREATE TABLE IF NOT EXISTS fund_dca_plans (
            id {pk}, code TEXT, name TEXT,
            period TEXT, amount {num}, day_of INTEGER,
            strategy TEXT DEFAULT 'normal', enabled INTEGER DEFAULT 1,
            target_profit_pct {num}, auto_record INTEGER DEFAULT 0,
            note TEXT, created_at {ts})""",
        f"""CREATE TABLE IF NOT EXISTS fund_transactions (
            id {pk}, code TEXT, name TEXT, txn_type TEXT,
            nav {num}, shares {num}, amount {num}, fee {num},
            trade_date DATE,
            pos_shares {num}, pos_cost_nav {num}, delta_shares {num},
            source TEXT DEFAULT 'manual', note TEXT, created_at {ts})""",
        f"""CREATE TABLE IF NOT EXISTS fund_portfolio_snapshots (
            snap_date DATE PRIMARY KEY, total_mv {num}, total_cost {num},
            pnl_pct {num}, n_funds INTEGER, holdings_json TEXT, created_at {ts})""",
    ]


def init_db():
    global _INITIALIZED_FOR
    if _INITIALIZED_FOR is _conn:return
    with _INIT_LOCK:
        if _INITIALIZED_FOR is _conn:return
        conn = _conn()
        try:
            cur = conn.cursor()
            for sql in _ddl():cur.execute(sql)
            from fund.fund_ledger import create_schema
            create_schema(cur)
            conn.commit()
        except Exception:
            conn.rollback();raise
        finally:conn.close()
        _ensure_columns()
        _INITIALIZED_FOR = _conn


def _ensure_columns():
    conn=_conn()
    try:
        cur=conn.cursor()
        if is_postgres():
            cur.execute("SELECT column_name FROM information_schema.columns WHERE table_schema=current_schema() AND table_name='fund_dca_plans'")
            names={r[0] for r in cur.fetchall()}
        else:
            cur.execute('PRAGMA table_info(fund_dca_plans)')
            names={r[1] for r in cur.fetchall()}
        if 'auto_record' not in names:cur.execute('ALTER TABLE fund_dca_plans ADD COLUMN auto_record INTEGER DEFAULT 0')
        conn.commit()
    except Exception:
        conn.rollback();raise
    finally:conn.close()


def has_transaction_on(code: str, trade_date: str, source: str) -> bool:
    """某基金某日某来源是否已有流水(定投自动记账去重用,防重复)。"""
    conn = _conn()
    cur = conn.cursor()
    cur.execute("""SELECT 1 FROM fund_transactions
                   WHERE code=? AND trade_date=? AND source=? LIMIT 1""",
                (str(code).zfill(6), trade_date, source))
    hit = cur.fetchone() is not None
    conn.close()
    return hit


# --------------------------------------------------------------------------
# 持有 CRUD
# --------------------------------------------------------------------------
def get_holdings() -> List[Dict]:
    conn = _conn()
    cur = conn.cursor()
    cur.execute("SELECT code, name, shares, cost_nav, note FROM fund_holdings ORDER BY code")
    rows = cur.fetchall()
    conn.close()
    return [{'code': r[0], 'name': r[1], 'shares': r[2], 'cost_nav': r[3], 'note': r[4]} for r in rows]


def upsert_holding(code: str, name: str = None, shares: float = None,
                   cost_nav: float = None, note: str = None):
    init_db()
    code = str(code).zfill(6)
    conn = _conn()
    cur = conn.cursor()
    cur.execute('SELECT 1 FROM fund_ledger_openings WHERE code=?',(code,))
    if cur.fetchone():
        conn.close();raise ValueError('已接入账本的基金须通过期初余额迁移或成交流水修改')
    cur.execute("SELECT code FROM fund_holdings WHERE code=?", (code,))
    exists = cur.fetchone()
    if exists:
        cur.execute("""UPDATE fund_holdings SET
            name=COALESCE(?,name), shares=COALESCE(?,shares),
            cost_nav=COALESCE(?,cost_nav), note=COALESCE(?,note)
            WHERE code=?""", (name, shares, cost_nav, note, code))
    else:
        cur.execute("""INSERT INTO fund_holdings (code, name, shares, cost_nav, note)
            VALUES (?,?,?,?,?)""", (code, name, shares or 0, cost_nav or 0, note))
    conn.commit()
    conn.close()


def delete_holding(code: str):
    init_db()
    conn = _conn()
    cur = conn.cursor()
    cur.execute('SELECT 1 FROM fund_ledger_openings WHERE code=?',(str(code).zfill(6),))
    if cur.fetchone():
        conn.close();raise ValueError('已接入账本的持仓不能直接移除，请通过实际赎回或冲正处理')
    cur.execute("DELETE FROM fund_holdings WHERE code=?", (str(code).zfill(6),))
    conn.commit()
    conn.close()


# --------------------------------------------------------------------------
# 申赎/定投流水(自动更新持有)
# --------------------------------------------------------------------------
def add_transaction(code: str, txn_type: str, nav: float, amount=None, shares=None,
                    fee=0., trade_date=None, name=None, source='manual', note=None,
                    update_position=True, **details):
    from fund import fund_ledger as ledger
    row = dict(code=code,txn_type=txn_type,nav=nav,amount=amount,shares=shares,fee=fee,
               trade_date=trade_date,name=name,source=source,note=note,**details)
    event = ledger.normalize(row)
    if not update_position:
        ledger.save('simulation',event['event_id'],event)
        return {**event,'status':'simulated','pos_shares':None}
    result = ledger.commit([event])
    position = next((p for p in result['positions']
                     if all(p[k] == event[k] for k in ('code', 'account', 'channel'))), {})
    # Receipt values belong to this trade. The resulting balance has its own fields.
    return {**position, **event, 'name': event.get('name') or position.get('name'),
            **{k: float(event[k]) for k in ('shares', 'amount', 'nav', 'fee')},
            'pos_shares': position.get('shares'), 'pos_cost_nav': position.get('cost_nav'),
            'skipped': result['skipped']}


def get_transactions(code: str = None, *, recent: int = 0, through=None) -> List[Dict]:
    """Default to chronological history. A bounded recent view is newest first."""
    if not 0 <= recent <= 500:
        raise ValueError("最近流水笔数须在 0 至 500 之间")
    sql = """SELECT code,name,txn_type,nav,shares,amount,fee,trade_date,
             pos_shares,pos_cost_nav,delta_shares,source,note FROM fund_transactions"""
    params = []
    if code:
        sql += " WHERE code=?"
        params.append(str(code).zfill(6))
    if through is not None:
        sql += (" AND" if code else " WHERE") + " trade_date <= ?"
        params.append(through)
    if recent:
        sql += " ORDER BY trade_date DESC NULLS LAST, id DESC LIMIT ?"
        params.append(recent)
    else:
        sql += " ORDER BY trade_date, id"
    conn = _conn()
    try:
        cur = conn.cursor()
        cur.execute(sql, params)
        rows = cur.fetchall()
    finally:
        conn.close()
    if recent:
        rows.reverse()
    cols = ['code', 'name', 'txn_type', 'nav', 'shares', 'amount', 'fee', 'trade_date',
            'pos_shares', 'pos_cost_nav', 'delta_shares', 'source', 'note']
    old = [{**dict(zip(cols,r)), 'history_status':'legacy_unverified'} for r in rows]
    from fund.fund_ledger import read
    books = read([str(code).zfill(6)] if code else None, as_of=through)
    new = books['transactions'] if books is not None else []
    history = sorted(old + new, key=lambda r: str(r.get('trade_date') or ''))
    return history[-recent:][::-1] if recent else history


# --------------------------------------------------------------------------
# 定投计划
# --------------------------------------------------------------------------
def add_plan(code: str, amount: float, period: str = 'monthly', day_of: int = 1,
             strategy: str = 'normal', name: str = None,
             target_profit_pct: float = None, auto_record: bool = False,
             note: str = None, **settings) -> int:
    from fund.fund_contracts import number, now, code6
    from fund.fund_calendar import scheduled_dates
    code6(code); number(amount,positive=True)
    settings={k:v for k,v in settings.items() if v is not None}
    from fund.fund_contracts import plan_currency
    if 'currency' in settings: settings['currency'] = plan_currency(settings['currency'])
    anchor = settings.get('anchor_date') or now()[:10]
    list(scheduled_dates(anchor,anchor,period,day_of,anchor))
    if strategy not in ('normal','price_position','valuation','value_avg'): raise ValueError('无效策略')
    from fund.fund_ledger import transaction, _save
    with transaction(True) as cur:
        cur.execute('''INSERT INTO fund_dca_plans
            (code,name,period,amount,day_of,strategy,enabled,target_profit_pct,auto_record,note)
            VALUES (?,?,?,?,?,?,1,?,?,?)''',
            (str(code).zfill(6),name,period,amount,day_of,strategy,target_profit_pct,1 if auto_record else 0,note))
        pid=cur.lastrowid
        _save(cur,'plan',str(pid),{'id':pid,'anchor_date':anchor,'account':'default','channel':'default',
                                   'calendar_id':'CN',**settings,'known_at':now()})
        return pid


def get_plans(only_enabled: bool = False) -> List[Dict]:
    conn = _conn()
    cur = conn.cursor()
    sql = """SELECT id,code,name,period,amount,day_of,strategy,enabled,
                    target_profit_pct,auto_record,note
             FROM fund_dca_plans"""
    if only_enabled:
        sql += " WHERE enabled=1"
    sql += " ORDER BY id"
    cur.execute(sql)
    cols = ['id', 'code', 'name', 'period', 'amount', 'day_of', 'strategy',
            'enabled', 'target_profit_pct', 'auto_record', 'note']
    rows = cur.fetchall()
    conn.close()
    from fund.fund_ledger import list_saved
    settings = {str(p['id']):p for p in list_saved('plan')}
    statuses = {str(p['id']):p for p in list_saved('plan_status')}
    return [{**dict(zip(cols,r)),**settings.get(str(r[0]),{}),
             'auto_record_semantics':'pending_only','schedule_status':statuses.get(str(r[0]),{}).get('status','needs_calendar' if settings.get(str(r[0])) else 'needs_anchor')} for r in rows]


def import_transactions(rows, update_position=True, source='import', skip_existing=True,
                        preview_only=False, expected_version=None):
    from fund import fund_ledger as ledger
    init_db()
    items=[{**r,'source':r.get('source') or source} for r in rows]
    if not update_position: raise ValueError('模拟记录请使用模拟入口，不混入真实导入')
    try:
        return ledger.preview(items) if preview_only else ledger.commit(items,expected_version)
    except ValueError as exc:
        return {'imported':0,'skipped':0,'errors':[str(exc)]}


def import_plans(rows, dedup: bool = True) -> Dict:
    """批量导入定投计划。rows: list[dict],字段(中英任一):
      code/代码(必)、amount/金额(必)、period/周期(monthly|weekly|daily,默认monthly)、
      day_of/扣款日(默认1)、strategy/策略(normal|valuation|value_avg,默认normal)、
      name/名称(可选,缺则按 code 补)、target_profit_pct/止盈%(可选)、auto_record/自动记账(可选)、note/备注。
    dedup=True 时跳过已存在同 code 的计划(避免重复导入)。返回 {imported, skipped, errors:[...]}。"""
    init_db()
    from fund.fund_contracts import plan_currency
    identity=lambda p:(plan_currency(p.get('currency')),str(p['code']).zfill(6),p.get('period','monthly'),float(p['amount']),int(p.get('day_of') or 1),p.get('account','default'),p.get('channel','default'),p.get('anchor_date'),p.get('strategy','normal'))
    existing = set()
    imported = skipped = 0
    errors = []
    if dedup:
        for plan in get_plans():
            try:
                existing.add(identity(plan))
            except (ValueError, TypeError, KeyError):
                errors.append("已有计划字段无效，未参与去重")

    def _g(r, *names):
        for n in names:
            if r.get(n) not in (None, ''):
                return r.get(n)
        return None

    for i, r in enumerate(rows or []):
        try:
            code = str(_g(r, 'code', '代码') or '').strip()
            if not code:
                errors.append(f'行{i}: 缺 code'); continue
            code = code.zfill(6)
            amount = _g(r, 'amount', '金额')
            if amount in (None, ''):
                errors.append(f'行{i}({code}): 缺 amount'); continue
            from fund.fund_contracts import now
            candidate={**r,'currency':_g(r,'currency','币种'),'anchor_date':r.get('anchor_date') or now()[:10],'code':code,'amount':amount,'period':_g(r,'period','周期') or 'monthly','day_of':_g(r,'day_of','扣款日') or 1}
            if dedup and identity(candidate) in existing:
                skipped += 1; continue
            name = _g(r, 'name', '名称')
            if not name:
                try:
                    from fund_data import fund_name
                    name = fund_name(code)
                except Exception:
                    name = None
            add_plan(
                code=code, amount=float(amount), currency=candidate['currency'],
                period=str(_g(r, 'period', '周期') or 'monthly'),
                day_of=int(_g(r, 'day_of', '扣款日') or 1),
                strategy=str(_g(r, 'strategy', '策略') or 'normal'),
                name=name,
                target_profit_pct=_f(_g(r, 'target_profit_pct', '止盈%', '止盈')),
                auto_record=bool(_g(r, 'auto_record', '自动记账')),
                note=_g(r, 'note', '备注'),
                **{k:r[k] for k in ('account','channel','anchor_date','calendar_id','open_dates') if r.get(k) is not None},
            )
            existing.add(identity(candidate))
            imported += 1
        except Exception as e:
            errors.append(f'行{i}: {e}')
    return {'imported': imported, 'skipped': skipped, 'errors': errors}


def set_plan_enabled(plan_id: int, enabled: bool):
    conn = _conn()
    cur = conn.cursor()
    cur.execute("UPDATE fund_dca_plans SET enabled=? WHERE id=?", (1 if enabled else 0, plan_id))
    conn.commit()
    conn.close()


def delete_plan(plan_id: int):
    conn = _conn()
    cur = conn.cursor()
    cur.execute("DELETE FROM fund_dca_plans WHERE id=?", (plan_id,))
    conn.commit()
    conn.close()


# --------------------------------------------------------------------------
# 净值缓存
# --------------------------------------------------------------------------
def upsert_nav(code: str, nav_date, unit_nav, acc_nav=None, daily_return=None):
    """单条净值落库(幂等)。供持仓页"现抓即存"复用,下次直接读库。
    nav_date 为空(如货币基金无公布净值日)→ 用今日,避免撞 PK NOT NULL。"""
    if unit_nav is None:
        return
    if not nav_date:
        raise ValueError('确认净值必须包含真实净值日期')
    from fund.fund_contracts import day, number
    nav_date = day(nav_date)
    from fund.fund_contracts import now
    if nav_date>now()[:10]:raise ValueError('未来净值不能作为已确认值')
    number(unit_nav, positive=True)
    code = str(code).zfill(6)
    conn = _conn()
    cur = conn.cursor()
    from core.db_compat import upsert_sql
    keys = ['code', 'nav_date']
    all_cols = ['code', 'nav_date', 'unit_nav', 'acc_nav', 'daily_return']
    vals = (code, str(nav_date)[:10], float(unit_nav),
            float(acc_nav) if acc_nav is not None else None,
            float(daily_return) if daily_return is not None else None)
    sql, ordered = upsert_sql('fund_nav', keys, all_cols, vals)
    cur.execute(sql, ordered)
    conn.commit()
    conn.close()


def cached_confirmed_nav(code, today, cutoff):
    """Read one dated observation and its original provenance using the code index."""
    import json

    conn = _conn()
    try:
        cur = conn.cursor()
        cur.execute("""SELECT nav_date,unit_nav,acc_nav,daily_return FROM fund_nav
                       WHERE code=? AND nav_date<=? AND unit_nav>0
                       ORDER BY nav_date DESC LIMIT 1""", (code, today))
        row = cur.fetchone()
        if row is None:
            return None
        day = str(row[0])[:10]
        cur.execute("SELECT payload FROM fund_workspace WHERE kind='nav_snapshot' AND item_key=?", (code,))
        snapshot_row = cur.fetchone()
        snapshot = json.loads(snapshot_row[0]) if snapshot_row else {}
        record = next((item for item in reversed(snapshot.get("records", []))
                       if item.get("date") == day and _f(item.get("unit_nav")) == _f(row[1])), {})
        evidence = record.get("evidence", snapshot.get("metadata", {})) if record else {}
        cur.execute("SELECT MAX(trade_date) FROM research_trade_calendar WHERE trade_date<=?", (cutoff,))
        expected = cur.fetchone()[0]
        fresh = bool(expected and day >= str(expected)[:10] and evidence.get("source"))
        return {"date": day, "unit_nav": _f(row[1]), "acc_nav": _f(row[2]), "daily_return": _f(row[3]),
                "source": evidence.get("source") or "fund_nav_archive", "actions_status": evidence.get("actions_status"),
                "unit_nav_kind": evidence.get("unit_nav_kind"), "cache": "database",
                "quality": {"status": "ready" if fresh else "partial",
                            "reasons": [] if fresh else ["latest_publication_unconfirmed"]}}
    finally:
        conn.close()


def _disclosed_number(value, *, percent=False):
    if not isinstance(value, (int, float, str)) or isinstance(value, bool):
        return None
    raw = str(value).strip()
    if percent:
        raw = raw.removesuffix('%').strip()
    try:
        return raw if Decimal(raw).is_finite() else None
    except InvalidOperation:
        return None


def _dated_nav_snapshots(cur, codes, *, required_dates=None):
    if not codes:
        return {}
    placeholders = ','.join('?' for _ in codes)
    cur.execute(f"SELECT item_key,payload FROM fund_workspace WHERE kind='nav_snapshot' AND item_key IN ({placeholders})", tuple(codes))
    snapshots = {}
    for code, payload in cur.fetchall():
        try:
            snapshot = json.loads(payload)
        except (TypeError, ValueError):
            continue
        if not isinstance(snapshot, dict) or snapshot.get('code', code) != code:
            continue
        records = snapshot.get('records')
        metadata = snapshot.get('metadata')
        snapshots[code] = (
            {r['date']: r for r in records if isinstance(r, dict) and isinstance(r.get('date'), str)
             and (required_dates is None or r['date'] in required_dates[code])}
            if isinstance(records, list) else {},
            metadata if isinstance(metadata, dict) else {},
        )
    return snapshots


def _nav_publication(record, metadata, stored_nav, stored_acc=None):
    """Keep the dated evidence only when it agrees with the persisted valuation."""
    if not record or _f(stored_nav) is None or _f(record.get('unit_nav')) != _f(stored_nav):
        return {}
    evidence = record.get('evidence', metadata) or {}
    evidence = evidence if isinstance(evidence, dict) else {}
    kind = evidence.get('unit_nav_kind')
    if kind is None and evidence.get('source') == 'akshare_fund_em':
        # This adapter explicitly requests the ordinary unit NAV series.
        kind = 'confirmed'
    if kind not in ('confirmed', 'accounting_reference'):
        kind = None
    result = {'unit_nav_kind': kind, 'reported_unit_nav': _disclosed_number(record.get('unit_nav'))}
    if stored_acc is not None and _f(record.get('acc_nav')) == _f(stored_acc):
        result['reported_acc_nav'] = _disclosed_number(record.get('acc_nav'))
    if kind == 'accounting_reference':
        result['income_per_10000'] = _disclosed_number(record.get('income_per_10000'))
        result['yield_7d'] = _disclosed_number(record.get('yield_7d'), percent=True)
    return result


def recorded_nav_history(code: str, *, limit: int = 90, through=None) -> List[Dict]:
    """Read the latest stored net asset values without contacting a quote provider."""
    if not 1 <= limit <= 1097:
        raise ValueError("invalid NAV history limit")
    conn = _conn()
    try:
        cur = conn.cursor()
        cutoff = "AND nav_date <= ?" if through is not None else ""
        params = (code, through.isoformat(), limit) if through is not None else (code, limit)
        cur.execute(f"""SELECT nav_date, unit_nav, acc_nav FROM fund_nav
                        WHERE code=? {cutoff} ORDER BY nav_date DESC LIMIT ?""", params)
        values = cur.fetchall()
        records, metadata = _dated_nav_snapshots(cur, [code]).get(code, ({}, {}))
        result = []
        for nav_date, unit, accumulated in values:
            day = str(nav_date)[:10]
            publication = _nav_publication(records.get(day), metadata, unit, accumulated)
            result.append({'nav_date': day, 'unit_nav': unit, 'acc_nav': accumulated, **publication})
        return result
    finally:
        conn.close()


def get_latest_navs(codes=None) -> Dict[str, Dict]:
    """取每只基金的最新净值(读库,不联网)。返回 {code: {'unit_nav','nav_date','daily_return'}}。
    持仓页用它免去逐只现抓 → 秒开。"""
    conn = _conn()
    cur = conn.cursor()
    cur.execute("""SELECT f.code, f.unit_nav, f.nav_date, f.daily_return FROM fund_nav f
        JOIN (SELECT code, MAX(nav_date) md FROM fund_nav GROUP BY code) m
          ON f.code=m.code AND f.nav_date=m.md""")
    out = {}
    for row in cur.fetchall():
        code, nav, d, dr = row[0], row[1], row[2], row[3] if len(row) > 3 else None
        out[str(code)] = {
            'unit_nav': float(nav) if nav is not None else None,
            'nav_date': str(d)[:10] if d else None,
            'daily_return': float(dr) if dr is not None else None,
        }
    conn.close()
    if codes:
        cset = {str(c).zfill(6) for c in codes}
        out = {k: v for k, v in out.items() if k in cset}
    return out


def get_nav_pairs(codes=None, upto_date: str = None) -> Dict[str, Dict]:
    """取截止日期每只基金的最新/上一期净值，供收益按真实净值差精算。"""
    conn = _conn()
    try:
        cur = conn.cursor()
        out = _nav_pair_values(cur, codes, upto_date)
        dates = {code: {pair['nav_date']} for code, pair in out.items()}
        return _attach_nav_evidence(out, _dated_nav_snapshots(cur, out, required_dates=dates))
    finally:
        conn.close()


def nav_pairs_by_date(codes_by_day):
    """Reuse one archive read for the whole reconciliation, retaining only relevant dates."""
    conn = _conn()
    try:
        cur = conn.cursor()
        pairs = {day: _nav_pair_values(cur, codes, day) if codes else {}
                 for day, codes in codes_by_day.items()}
        required = {}
        for out in pairs.values():
            for code, pair in out.items():
                required.setdefault(code, set()).add(pair['nav_date'])
        snapshots = _dated_nav_snapshots(cur, required, required_dates=required)
        return {day: _attach_nav_evidence(out, snapshots) for day, out in pairs.items()}
    finally:
        conn.close()


def _nav_pair_values(cur, codes, upto_date):
    filters, params = [], []
    if upto_date:
        filters.append('nav_date<=?')
        params.append(str(upto_date)[:10])
    if codes:
        requested = sorted({str(code).zfill(6) for code in codes})
        if not requested:
            return {}
        filters.append('code IN (' + ','.join('?' for _ in requested) + ')')
        params.extend(requested)
    where = 'WHERE ' + ' AND '.join(filters) if filters else ''
    out = {}
    cur.execute(f"""SELECT f.code, f.unit_nav, f.nav_date, f.daily_return,
        (SELECT p.unit_nav FROM fund_nav p
          WHERE p.code=f.code AND p.nav_date<f.nav_date
          ORDER BY p.nav_date DESC LIMIT 1) AS prev_nav,
        (SELECT MAX(p.nav_date) FROM fund_nav p WHERE p.code=f.code AND p.nav_date<f.nav_date) AS prev_nav_date
      FROM fund_nav f
      JOIN (SELECT code, MAX(nav_date) md FROM fund_nav {where} GROUP BY code) m
        ON f.code=m.code AND f.nav_date=m.md""", tuple(params))
    for code, nav, nav_date, daily_return, prev_nav, prev_date in cur.fetchall():
        out[str(code)] = {
            'unit_nav': _f(nav),
            'nav_date': str(nav_date)[:10] if nav_date else None,
            'daily_return': _f(daily_return),
            'prev_nav': _f(prev_nav),
            'prev_nav_date': str(prev_date)[:10] if prev_date else None,
        }
    return out


def _attach_nav_evidence(out, snapshots):
    for code, info in out.items():
        records, metadata = snapshots.get(code, ({}, {}))
        record = records.get(info['nav_date'], {})
        publication = _nav_publication(record, metadata, info['unit_nav'])
        info['publication'] = publication
        # Legacy calculation callers keep their original numbers, dividends and splits.
        # Reject stale same-day evidence when the archive identifies a different NAV.
        if record.get('unit_nav') is not None and not publication:
            record = {}
        info.update({k: record[k] for k in ('cash_dividend', 'split_ratio', 'income_per_10000', 'yield_7d') if k in record})
        evidence = (record.get('evidence') or metadata) if record else {}
        evidence = evidence if isinstance(evidence, dict) else {}
        info.update({k: evidence.get(k) for k in ('source', 'upstream', 'actions_status', 'unit_nav_kind')})
        if evidence.get("basis") == "hk_accumulation_nav_change" and (
                info["prev_nav_date"] != evidence.get("previous_date")
                or info["prev_nav"] != evidence.get("previous_nav")
                or info["daily_return"] != evidence.get("return_pct")):
            info["actions_status"] = "unknown"
        if not info.get('actions_status'):
            info['actions_status'] = 'unknown'
    return out


NAV_RECONCILIATION_DAYS = 35


def _refresh_window(frame, through):
    """Include one preceding observation for the first return in the repair window."""
    from datetime import date, timedelta
    import pandas as pd

    dates = pd.to_datetime(frame["date"], errors="coerce").dt.strftime("%Y-%m-%d")
    lower = (date.fromisoformat(through) - timedelta(days=NAV_RECONCILIATION_DAYS)).isoformat()
    previous = dates[dates < lower]
    start = previous.max() if not previous.empty else lower
    return frame.loc[dates.between(start, through)]


def save_nav(code: str, nav_df, *, refresh_through: str = None):
    """Full history for explicit imports, bounded incremental writes for daily jobs."""
    if nav_df is None or len(nav_df) == 0:
        return 0
    code = str(code).zfill(6)
    import json
    from application.results import clean_json
    from core.db_compat import upsert_sql
    from fund.fund_contracts import day, nav_records, now, number
    from fund.fund_ledger import _save, transaction

    if refresh_through:
        nav_df = _refresh_window(nav_df, day(refresh_through))
        if nav_df.empty:
            return 0
    incoming = nav_records(nav_df)
    metadata = dict(nav_df.attrs)
    dated_actions = metadata.pop('dated_actions', {})
    unpaired_date = metadata.pop("unpaired_date", None)
    evidence_fields = ('source', 'upstream', 'actions_status', 'unit_nav_kind')
    evidence = {key: metadata.get(key) for key in evidence_fields}
    keys = ['code', 'nav_date']
    columns = ['code', 'nav_date', 'unit_nav', 'acc_nav', 'daily_return']
    n = 0
    today = now()[:10]
    with transaction(write=True) as cur:
        records = {}
        cur.execute("SELECT payload FROM fund_workspace WHERE kind='nav_snapshot' AND item_key=?", (code,))
        prior = cur.fetchone()
        if prior:
            snapshot = json.loads(prior[0])
            legacy = {key: snapshot.get('metadata', {}).get(key) for key in evidence_fields}
            records = {row['date']: {'evidence': legacy, **row} for row in snapshot.get('records', [])}
        stored = {}
        if refresh_through:
            days = [row['date'] for row in incoming]
            cur.execute("""SELECT nav_date,unit_nav,acc_nav,daily_return FROM fund_nav
                           WHERE code=? AND nav_date BETWEEN ? AND ?""", (code, min(days), max(days)))
            stored = {str(d)[:10]: tuple(map(_f, values)) for d, *values in cur.fetchall()}
        for row in incoming:
            try:
                when = day(row['date'])
                number(row.get('unit_nav'), positive=True)
                if when > today:
                    continue
            except (TypeError, ValueError):
                continue

            values = (code, when, _f(row.get('unit_nav')), _f(row.get('acc_nav')), _f(row.get('daily_return')))
            old = records.get(when, {})
            old_evidence = old.get('evidence') or {}
            same_unit = _f(old.get('unit_nav')) == values[2]
            if metadata.get("source") == "eastmoney_hk_nav":
                row_evidence = {**evidence, **dated_actions.get(when, {})}
                # The page boundary has no preceding observation. A rolling
                # refresh must not erase previously verified evidence there.
                if (when == unpaired_date and same_unit and old_evidence.get('basis') == 'hk_accumulation_nav_change'
                        and old.get("daily_return") == row.get("daily_return") and when not in dated_actions):
                    continue
            elif (same_unit and old_evidence.get('actions_status') == 'ready'
                    and evidence['actions_status'] != 'ready'):
                # A failed distribution request cannot retract dated evidence.
                row = {**row, **{k: old[k] for k in ('cash_dividend', 'split_ratio',
                       'income_per_10000', 'yield_7d') if k in old}}
                row_evidence = old_evidence
            else:
                row_evidence = evidence
            record = {**row, 'evidence': row_evidence}
            if (refresh_through and stored.get(when) == values[2:]
                    and all(old.get(k) == record.get(k) for k in old.keys() | record.keys())):
                continue
            sql, ordered = upsert_sql('fund_nav', keys, columns, values)
            if is_postgres():
                cur.execute('SAVEPOINT sp_nav')
            try:
                cur.execute(sql, ordered)
            except Exception:
                if is_postgres():
                    cur.execute('ROLLBACK TO SAVEPOINT sp_nav')
            else:
                records[when] = record
                stored[when] = values[2:]
                n += 1
            finally:
                if is_postgres():
                    cur.execute('RELEASE SAVEPOINT sp_nav')
        if n:
            _save(cur, 'nav_snapshot', code, clean_json(
                {'code': code, 'records': [records[when] for when in sorted(records)], 'metadata': metadata}
            ))
    return n


def _f(v):
    try:
        import math
        return float(v) if v is not None and math.isfinite(float(v)) else None
    except (ValueError, TypeError):
        return None


# --------------------------------------------------------------------------
# 组合净值快照(借 portfolio-tracker 思路:每日落一行,供 UI 画组合净值曲线)
# --------------------------------------------------------------------------
def save_portfolio_snapshot(snap_date: str, nav_lookup=None) -> Optional[Dict]:
    """按当前持有 + 最新净值算组合市值,落一行快照(幂等 upsert)。
    nav_lookup(code)->unit_nav 可传入避免重复抓取;缺省用 fund_data.latest_nav。"""
    import json
    from fund.fund_ledger import valuation_profiles
    from fund.fund_currency import fund_currency, to_cny

    holdings = valuation_profiles(get_holdings())
    if not holdings:
        return None
    if nav_lookup is None:
        import fund_data
        nav_lookup = fund_data.latest_nav
    snap_rows = []
    costs = []
    for h in holdings:
        observation = nav_lookup(h['code'])
        if isinstance(observation, dict):
            nav = observation.get('unit_nav')
            nav_day = observation.get('nav_date') or observation.get('date')
        else:
            nav, nav_day = observation, None
        native_mv = (h['shares'] or 0) * nav if nav else None
        mv = to_cny(native_mv, h['profile'], nav_day)
        if fund_currency(h['profile']) == 'CNY':
            costs.append((h['shares'] or 0) * (h['cost_nav'] or 0))
        snap_rows.append({'code':h['code'], 'mv':round(mv,2) if mv is not None else None})
    valued = sum(r['mv'] is not None for r in snap_rows)
    total_mv = round(sum(r['mv'] for r in snap_rows), 2) if valued == len(snap_rows) else None
    total_cost = round(sum(costs), 2) if len(costs) == len(holdings) else None
    pnl_pct = (total_mv-total_cost)/total_cost if total_cost and total_mv is not None else None
    conn = _conn()
    cur = conn.cursor()
    cur.execute("DELETE FROM fund_portfolio_snapshots WHERE snap_date=?", (snap_date,))
    cur.execute("""INSERT INTO fund_portfolio_snapshots
        (snap_date, total_mv, total_cost, pnl_pct, n_funds, holdings_json)
        VALUES (?,?,?,?,?,?)""",
        (snap_date, total_mv, total_cost,
         round(pnl_pct, 4) if pnl_pct is not None else None,
         len(holdings), json.dumps(snap_rows, ensure_ascii=False)))
    conn.commit()
    conn.close()
    from fund.fund_ledger import save
    save('portfolio_snapshot_meta',snap_date,{'snap_date':snap_date,'status':'ready' if valued==len(snap_rows) else 'partial','valued_count':valued,'total_count':len(snap_rows)})
    return {'snap_date': snap_date, 'total_mv': total_mv,
            'status':'ready' if valued==len(snap_rows) else 'partial',
            'pnl_pct': round(pnl_pct, 4) if pnl_pct is not None else None}


def get_portfolio_snapshots(limit: int = 365) -> List[Dict]:
    conn = _conn()
    cur = conn.cursor()
    cur.execute("""SELECT snap_date, total_mv, total_cost, pnl_pct, n_funds
                   FROM fund_portfolio_snapshots ORDER BY snap_date DESC LIMIT ?""", (limit,))
    cols = ['snap_date', 'total_mv', 'total_cost', 'pnl_pct', 'n_funds']
    rows = cur.fetchall()
    conn.close()
    return [dict(zip(cols, r)) for r in reversed(rows)]


if __name__ == '__main__':
    import sys, io
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')
    init_db()
    print('建表完成。后端 PG?', is_postgres())
    add_transaction('000001', '定投', nav=1.5, amount=1000, fee=1.5, trade_date='2025-01-05', name='测试基金')
    add_transaction('000001', '定投', nav=1.2, amount=1000, fee=1.5, trade_date='2025-02-05')
    print('持有:', get_holdings())
    print('流水:', len(get_transactions('000001')), '条')
    pid = add_plan('000001', 1000, 'monthly', 5, name='测试基金')
    print('计划:', get_plans())
    delete_plan(pid)
    delete_holding('000001')
