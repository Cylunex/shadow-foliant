import os, sys  # noqa: E401
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import _bootstrap  # noqa: F401  路径引导（搬入子目录后定位项目根）
"""
Jobs Hub — 统一的后台任务注册与管理

借鉴 instock 的 Job 设计思路：
  - 后台预算重型数据（指标、龙虎榜），存入快照表
  - Agent 分析时直接读快照，避免每次重算
  - 复用现有 `schedule` 库（不引入 APScheduler，避免破坏既有 4 个 scheduler）

⚠️ 时区说明：系统时区为 Asia/Shanghai (CST, UTC+8)，所有时间和 register() 参数直接使用 CST。

用法：
    from jobs_hub import hub
    hub.register('daily_market_snapshot', '15:50', task_daily_market_snapshot)
    hub.start()
    # ...
    hub.stop()
"""

import os
import sys
import json
import math
import re
import threading
import time
import concurrent.futures

# PostgreSQL runtime storage.
from db_compat import USE_POSTGRES, connect as db_connect
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, List, Optional
from agent_tool_groups import share_macro_us_for_scan
from jobs.isolated_runtime import record_outcome
from jobs.task_health import scheduled_outcome
from jobs.task_history import dependency_satisfied, scheduled_today
from jobs.schedule_policy import BENCHMARK_REFRESH_TIMES, FUND_NAV_BACKFILL_TIMES, INTRADAY_POLL_MINUTES
from jobs.schedule_policy import DAILY_BACKTEST_RETRY_TIMES, EVENING_TIMES, MARKET_DATA_TIMES, REVISION_REPLAY_TIMES, WEEKEND_TIMES

import schedule
import datahub  # 统一外部数据层(行情/龙虎榜/板块/新闻等取数唯一入口)


# =============================================================================
# 快照存储使用 PostgreSQL。
# =============================================================================

_SNAPSHOT_DB_PATH = _bootstrap.db_path('jobs_snapshots.db')

# _log_run 高频调用，缓存连接复用（线程安全锁保护）
_LOG_DB_LOCK = threading.Lock()
_LOG_DB_CACHE: dict = {'conn': None, 'pid': None}
_RUN_TIMEZONE = timezone(timedelta(hours=8))


def _normalize_run_timestamp(value: str = None, *, default_now: bool = False):
    """把任务遥测时间统一成带 ``+08:00`` 的 ISO 字符串。

    jobs_hub 的业务时钟是上海时间，但大量任务仍传 ``datetime.now().isoformat()``，
    该字符串没有 offset。PostgreSQL 的会话时区为 UTC 时会把它误当 UTC，随后
    ``_latest_job_run_today`` 用上海日界查询就会读到前一天记录。带时区的 deferred
    记录与无时区的普通记录混写后，甚至会出现“上游刚成功、下游却看到 skipped”。
    """
    if value is None:
        if not default_now:
            return None
        return datetime.now(_RUN_TIMEZONE).isoformat()
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(str(value))
        except (TypeError, ValueError):
            return str(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_RUN_TIMEZONE)
    return parsed.astimezone(_RUN_TIMEZONE).isoformat()


def _get_log_db():
    """获取缓存后的连接（断线自动重连），仅用于 _log_run。
    ⚠️ 调用方必须已持有 _LOG_DB_LOCK:缓存连接是共享对象,取用/写入/失效都要在同一把锁内,
    否则两个任务线程并发收尾时 A 关/换连接会撞坏 B 正在用的(2026-07-16 修竞态)。"""
    pid = os.getpid()
    cache = _LOG_DB_CACHE
    if cache['conn'] is not None and cache['pid'] == pid:
        try:
            cache['conn'].execute('SELECT 1')
            return cache['conn']
        except Exception:
            try:
                cache['conn'].close()
            except Exception:
                pass
    conn = db_connect(_SNAPSHOT_DB_PATH)
    cache['conn'] = conn
    cache['pid'] = pid
    return conn


def _json_sanitize(obj):
    """递归把 NaN/Inf → None。PG 的 JSONB 列拒收 NaN/Infinity 字面量,而 json.dumps 默认
    (allow_nan=True)会把 float('nan') 原样写成 NaN → 写库报 `invalid input syntax for type
    json: Token "NaN" is invalid`。datahub 行情
    记录里常有 NaN(如 turnover_ratio),写快照前必须洗。numpy.float64 是 float 子类,
    isnan/isinf 通吃;其余 numpy 标量随后由 json.dumps(default=str) 兜底。"""
    if isinstance(obj, float):
        return None if (math.isnan(obj) or math.isinf(obj)) else obj
    if isinstance(obj, dict):
        return {k: _json_sanitize(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_sanitize(v) for v in obj]
    return obj


def save_indicator_snapshot(symbol: str, indicators: Dict, *, freeze_on: str | None = None):
    """保存当日指标。指定 freeze_on 时，保留该业务日先写入的快照。"""
    conn = db_connect(_SNAPSHOT_DB_PATH)
    try:
        cur = conn.cursor()
        conflict = ('DO NOTHING' if freeze_on else
                    'DO UPDATE SET indicators=excluded.indicators, created_at=CURRENT_TIMESTAMP')
        snap_date = freeze_on or datetime.now().strftime('%Y-%m-%d')
        cur.execute(f"""INSERT INTO indicator_snapshots(symbol, snapshot_date, indicators)
                        VALUES (?, ?, ?)
                        ON CONFLICT(symbol, snapshot_date) {conflict}""",
                    (symbol, snap_date, json.dumps(_json_sanitize(indicators), ensure_ascii=False, default=str)))
        result = None
        if freeze_on:
            cur.execute("SELECT indicators FROM indicator_snapshots WHERE symbol=? AND snapshot_date=?",
                        (symbol, snap_date))
            result = _coerce_json(cur.fetchone()[0])
        conn.commit()
        return result
    finally:
        conn.close()


def _coerce_json(value):
    """JSONB 通常已是 dict/list；兼容历史文本行。"""
    if value is None:
        return None
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except Exception:
        return None


def get_indicator_snapshot(symbol: str, date: str = None) -> Optional[Dict]:
    """读取快照；date=None 则取当日，当日无数据则回退到最近交易日"""
    date = date or datetime.now().strftime('%Y-%m-%d')
    conn = db_connect(_SNAPSHOT_DB_PATH)
    cur = conn.cursor()
    # PG ⚠️ 表存在但 indicator_snapshots 会有数据。
    sql = 'SELECT indicators FROM indicator_snapshots WHERE symbol=? AND snapshot_date=? LIMIT 1'
    cur.execute(sql, (symbol, date))
    row = cur.fetchone()
    if row:
        conn.close()
        return _coerce_json(row[0])
    # 当日无数据 → 回退到最近一条
    cur.execute(
        'SELECT indicators FROM indicator_snapshots WHERE symbol=? ORDER BY snapshot_date DESC LIMIT 1',
        (symbol,),
    )
    row = cur.fetchone()
    conn.close()
    return _coerce_json(row[0]) if row else None


def _formal_selection_rows(scope: str = 'top15', *, require_today: bool = True) -> List[Dict]:
    """读取追加式正式选股产物；旧 indicator snapshot 不得再充当任务输入。"""
    try:
        from data.research_store import ResearchStore
        formal = ResearchStore(ensure_schema=False).latest_formal_selection() or {}
        if require_today and str(formal.get('selection_date') or '')[:10] != datetime.now().strftime('%Y-%m-%d'):
            return []
        artifacts = formal.get('artifacts') or {}
        artifact_name = 'formal_top5' if str(scope).lower() == 'top5' else 'formal_top15'
        rows = (artifacts.get(artifact_name) or {}).get('payload') or []
        overlay = (artifacts.get('display_overlay') or {}).get('payload') or []
        overlay_by_code = {
            str(row.get('code') or row.get('symbol') or ''): row
            for row in overlay if isinstance(row, dict)
        }
        return [
            {**overlay_by_code.get(str(row.get('code') or row.get('symbol') or ''), {}), **row}
            for row in rows if isinstance(row, dict)
        ]
    except Exception:
        return []


def _last_selection_picks(scope: str = 'top15') -> List[str]:
    """兼容调用名：只返回今日权威 formal TOP15/TOP5 的代码。"""
    return [
        str(row.get('code') or row.get('symbol') or '').strip()
        for row in _formal_selection_rows(scope)
        if row.get('code') or row.get('symbol')
    ]


def save_market_snapshot(payload: Dict):
    today = datetime.now().strftime('%Y-%m-%d')
    conn = db_connect(_SNAPSHOT_DB_PATH)
    cur = conn.cursor()
    cur.execute('''
        INSERT INTO market_snapshots(snapshot_date, payload)
        VALUES (?, ?)
        ON CONFLICT(snapshot_date) DO UPDATE SET
            payload = excluded.payload,
            created_at = CURRENT_TIMESTAMP
    ''', (today, json.dumps(_json_sanitize(payload), ensure_ascii=False, default=str)))
    conn.commit()
    conn.close()


def get_market_snapshot(date: str = None) -> Optional[Dict]:
    date = date or datetime.now().strftime('%Y-%m-%d')
    conn = db_connect(_SNAPSHOT_DB_PATH)
    cur = conn.cursor()
    cur.execute('SELECT payload FROM market_snapshots WHERE snapshot_date=?', (date,))
    row = cur.fetchone()
    conn.close()
    return _coerce_json(row[0]) if row else None


def _log_run(job_name: str, status: str, error: str = None,
             started_at: str = None, finished_at: str = None, notify: bool = True):
    record_outcome(job_name, status, error)
    # 整个 jobs_hub 的可观测性靠这一个 DB 写入点,它被成功/失败/跳过三条路径调用。
    # 必须设防：遥测连接失效时，写失败不能击穿任务执行/调度。
    # (尤其 except 路径与 _skip_if_not_trading 内的调用,二次抛出会丢日志/让静默跳过变异常)。
    try:
        # 整个写入持锁串行(INSERT 极小,无争用之忧):缓存连接是共享对象,取用与写入必须原子,
        # 否则并发任务收尾时互相 close/换连接 → INSERT 撞 closed connection、记录静默丢失。
        # 连接不 close(缓存本意就是复用;之前每次 close 让缓存从未生效,PG 下每条遥测新建 TCP)。
        with _LOG_DB_LOCK:
            conn = _get_log_db()
            cur = conn.cursor()
            cur.execute('''
                INSERT INTO job_runs(job_name, started_at, finished_at, status, error)
                VALUES (?, ?, ?, ?, ?)
            ''', (
                job_name,
                _normalize_run_timestamp(started_at, default_now=True),
                _normalize_run_timestamp(finished_at),
                status,
                error,
            ))
            conn.commit()
    except Exception as _le:
        # 写失败连接可能处于 aborted 态 → 作废缓存,下次重连(探活 SELECT 1 也会兜住,这里更主动)
        try:
            with _LOG_DB_LOCK:
                if _LOG_DB_CACHE.get('conn') is not None:
                    try:
                        _LOG_DB_CACHE['conn'].close()
                    except Exception:
                        pass
                    _LOG_DB_CACHE['conn'] = None
        except Exception:
            pass
        print(f'[_log_run] 写 job_runs 失败(忽略,不阻断任务): {type(_le).__name__}: {str(_le)[:80]}',
              flush=True)
    # 任务失败自动推送告警(本身已设防,不让推送失败再冒泡)。
    # notify=False:调用方会自己发更贴切的通知(超时→平和的 _notify_data_unavailable;
    # 真异常→带 traceback 的 _notify_task_error),此处不再重复推一条吓人的「⚠️任务异常」
    # (否则同一次失败双推送,违背"超时只发平和提示"的约定)。任务内部自处理错误并直接调
    # _log_run('error') 的路径仍默认推送,保证那条是唯一告警。
    if status == 'error' and error and notify:
        try:
            _notify_task_error(job_name)
        except Exception:
            pass


# --- 交易日历（节假日感知） ---
def _is_trading_day(d: datetime = None) -> bool:
    """Only return true when the target date has persisted two-source evidence."""
    dt = d or datetime.now()
    day = dt.date() if isinstance(dt, datetime) else dt  # datetime 是 date 子类,纯 date 走 else
    try:
        from data.research_store import ResearchStore
        consensus = ResearchStore(ensure_schema=False).calendar_consensus(
            day.isoformat(), inclusive=True
        )
        return bool(consensus.get('ready')
                    and consensus.get('latest_confirmed_open_date') == day.isoformat())
    except Exception:
        return False


def _skip_if_not_trading(job_name: str) -> bool:
    """Only independently confirmed open days may run market business jobs."""
    try:
        from data.research_store import ResearchStore
        today = datetime.now().strftime('%Y-%m-%d')
        consensus = ResearchStore(ensure_schema=False).calendar_consensus(
            today, inclusive=True
        )
        confirmed = bool(consensus.get('ready'))
        is_open = confirmed and consensus.get('latest_confirmed_open_date') == today
    except Exception:
        confirmed, is_open = False, False
    if not is_open:
        reason = 'non-trading day' if confirmed else 'calendar_consensus_incomplete'
        _log_run(job_name, 'skipped', error=reason,
                 started_at=datetime.now().isoformat(),
                 finished_at=datetime.now().isoformat())
        return True
    return False


# =============================================================================
# 预置 Job 任务函数
# =============================================================================

def task_portfolio_indicator_snapshot():
    """对所有持仓+监测列表股票预算 MyTT 指标并存快照（盘后跑）。

    已并入(2026-06-12 任务整合):
      - 原 morning_warmup:监测列表股票一并算快照(盘后算好,次日盘前直接读,无需再预热)
      - 原 wf_portfolio_risk:VaR/回撤聚合预警(复用本轮已算数据,零额外取数)
      - 原 wf_daily_pattern_alert:TA-Lib 反转形态(复用同一 df) + 基本面E级(开关 wf_daily_pattern_alert)
    """
    job = 'portfolio_indicator_snapshot'
    if _skip_if_not_trading(job):
        return
    if not _wait_kline_prefetch(job):
        _log_run(job, 'skipped', error='dependency kline_prefetch not ready',
                 started_at=datetime.now().isoformat(), finished_at=datetime.now().isoformat())
        return
    started = datetime.now().isoformat()
    try:
        from portfolio_db import portfolio_db
        from stock_data import StockDataFetcher

        # 持仓 + 监测列表（原 morning_warmup 的覆盖范围）
        targets = {}  # sym -> name
        stocks = portfolio_db.get_all_stocks() if hasattr(portfolio_db, 'get_all_stocks') else []
        for s in stocks:
            sym = s.get('code') if isinstance(s, dict) else s
            if sym:
                targets[str(sym)] = (s.get('name', '') if isinstance(s, dict) else '')
        holding_syms = set(targets)
        try:
            from monitor_db import monitor_db
            for s in monitor_db.get_monitored_stocks() or []:
                sym = s.get('symbol') if isinstance(s, dict) else None
                if sym and str(sym) not in targets:
                    targets[str(sym)] = s.get('name', '')
        except Exception:
            pass
        if not targets:
            _log_run(job, 'skipped', error='no portfolio/monitor stocks', started_at=started,
                     finished_at=datetime.now().isoformat())
            return

        # 形态告警开关（重操作:逐只 TA-Lib + 基本面打分）
        pattern_on = False
        try:
            from automation_config import is_enabled
            pattern_on = is_enabled('wf_daily_pattern_alert')
        except Exception:
            pass
        REVERSAL_HIGH = {
            'morning_star', 'morning_doji_star', 'evening_star', 'evening_doji_star',
            'abandoned_baby_bull', 'abandoned_baby_bear',
            'three_white_soldiers', 'three_black_crows',
            'engulfing_bull', 'engulfing_bear',
            'hammer', 'shooting_star', 'hanging_man', 'inverted_hammer',
        }
        _pat_det = None
        if pattern_on:
            try:
                from pattern_recognition import PatternDetector
                _pat_det = PatternDetector()
            except Exception:
                _pat_det = None

        # ⭐ 2026-06-18: portfolio_snapshot 提到主循环之前先落地
        # 之前在循环末尾(line 366), 任何一只股票卡死都会让 save_snapshot 不执行
        # → stock_portfolio_snapshots 当日缺 row → 22:30 daily_pnl 推送显示"股票 0 元(0 只)"。
        # save_snapshot 本身只读 quotes 算市值, 跟下面 K 线大循环无依赖, 提前到这里成本 0。
        try:
            import portfolio_snapshot as _ps
            _ps.save_snapshot(datetime.now().strftime('%Y-%m-%d'))
        except Exception as e:
            print(f'[portfolio_indicator_snapshot] save_snapshot 失败: {type(e).__name__}: {str(e)[:80]}')

        fetcher = StockDataFetcher()
        ok, fail = 0, 0
        risk_rows = []      # (name, sym, var95, mdd) 仅持仓
        pattern_alerts = []
        for sym, name in targets.items():
            try:
                df = fetcher.get_stock_data(sym, '6mo', adjust='qfq')  # 指标快照+缠论用前复权
                if isinstance(df, dict) and df.get('error'):
                    fail += 1
                    continue
                df_ind = fetcher.calculate_technical_indicators(df)
                if isinstance(df_ind, dict) and df_ind.get('error'):
                    fail += 1
                    continue
                latest = fetcher.get_latest_indicators(df_ind)
                # 加强(借鉴新模块):缠论买卖点 + 量化风险(VaR/最大回撤),并入快照(JSON blob,安全)
                try:
                    from chan_theory import analyze_chan
                    ch = analyze_chan(df, sym)
                    if isinstance(ch, dict) and ch.get('available'):
                        latest['chan_signal'] = (ch.get('buy_sell_point') or {}).get('signal')
                        latest['chan_direction'] = ch.get('current_direction')
                except Exception:
                    pass
                try:
                    from stress_testing import analyze_risk
                    rk = analyze_risk(df)
                    if isinstance(rk, dict) and rk.get('available'):
                        latest['var95'] = rk.get('var_hist')
                        latest['max_drawdown'] = (rk.get('max_drawdown') or {}).get('max_drawdown')
                        if sym in holding_syms:
                            risk_rows.append((name or sym, sym, latest['var95'], latest['max_drawdown']))
                except Exception:
                    pass
                # 阶段连涨后的转弱基准：盘后保存“10日7涨且累计15%”上涨段，
                # 次日早/尾盘只用实时价评估，不增加逐只 K 线请求。
                try:
                    from strategy_signals import rise_rollover_setup, rise_rollover_warning
                    latest['rise_rollover_setup'] = rise_rollover_setup(df)
                    latest['rise_rollover'] = rise_rollover_warning(df)
                    # 用 K 线最后日期而不是任务运行日期：盘中手动补跑时 K 线可能只到昨日。
                    _last_bar = df.index[-1]
                    latest['rise_rollover_as_of'] = (
                        _last_bar.strftime('%Y-%m-%d') if hasattr(_last_bar, 'strftime')
                        else str(_last_bar)[:10]
                    )
                except Exception:
                    pass
                # 反转形态扫描（原 wf_daily_pattern_alert,复用同一 df,零额外取数）
                if _pat_det is not None and sym in holding_syms:
                    try:
                        results = _pat_det.detect_all(df, lookback=2)
                        hits = []
                        for pid, r in results.items():
                            if pid == 'support_resistance' or not isinstance(r, dict):
                                continue
                            if r.get('found') and pid in REVERSAL_HIGH and r.get('days_ago', 99) <= 1:
                                hits.append(f"{r.get('type', '')} {r.get('name', pid)}")
                        if hits:
                            pattern_alerts.append(f"⚡ {sym} {name}: {' | '.join(hits)}")
                    except Exception:
                        pass
                save_indicator_snapshot(sym, latest)
                ok += 1
            except Exception:
                fail += 1
        # 2026-06-18: save_snapshot 已挪到循环开头先执行(防循环卡死导致当日 row 不写),
        # 这里不再重复调。

        # ── 风险聚合预警（原 wf_portfolio_risk）:VaR95>5% 或 半年最大回撤<-40% ──
        # 2026-07-02 通俗化改版(memory: 通知要通俗/直接/结论先行):
        # ① 结论先行:第一句说"几只异常+该干什么",不再上来一堵 VaR 术语墙;
        # ② 每只一句人话:"单日可能亏超X%/近半年最深跌过X%",标明触发的是哪条;
        # ③ 删"VaR 排名 Top10"段(与预警段同一批票出现两遍,纯重复);预警按风险从高到低排。
        try:
            hits = [(nm, c, v, d) for nm, c, v, d in risk_rows
                    if (v is not None and v > 0.05) or (d is not None and d < -0.40)]
            if hits:
                hits.sort(key=lambda x: -(x[2] or 0))
                body = [f"持仓 {len(holding_syms)} 只里有 {len(hits)} 只波动/回撤异常偏高,"
                        f"建议优先设好止损、反弹时考虑减仓:", '']
                for nm, c, v, d in hits[:10]:
                    why = []
                    if v is not None and v > 0.05:
                        why.append(f"波动大,单日可能亏超 {v*100:.1f}%")
                    if d is not None and d < -0.40:
                        why.append(f"近半年最深跌过 {abs(d)*100:.0f}%")
                    body.append(f"• {nm} {c} — " + ';'.join(why))
                if len(hits) > 10:
                    body.append(f"…另有 {len(hits)-10} 只未展示")
                body.append('')
                body.append('(口径:按近6个月日K估算;单日95%风险值>5% 或 半年最大回撤>40% 才触发,其余持仓正常)')
                _push_error('🛡️ 持仓量化风险预警', '\n'.join(body))
        except Exception:
            pass

        # ── 形态/基本面告警（原 wf_daily_pattern_alert,开关控制）──
        if pattern_on:
            e_grade_alerts = []
            try:
                from fundamental_scoring import score_one
                for sym in holding_syms:
                    try:
                        fv = score_one(sym) or {}
                        if (fv.get('grade') or '')[:1] == 'E' and not fv.get('low_coverage'):
                            e_grade_alerts.append(
                                f"❌ {sym} {targets.get(sym, '')}: 基本面 E 级 (score={fv.get('score')}) → 建议清仓评估")
                    except Exception:
                        continue
            except Exception:
                pass
            if pattern_alerts or e_grade_alerts:
                try:
                    from notification_router import send
                    body_lines = [f'⚠️ 持仓预警 — {datetime.now().strftime("%Y-%m-%d %H:%M")}', '']
                    if pattern_alerts:
                        body_lines.append('━━━ 反转形态告警 ━━━')
                        body_lines.extend(pattern_alerts)
                    if e_grade_alerts:
                        body_lines.append('\n━━━ 基本面 E 级告警 ━━━')
                        body_lines.extend(e_grade_alerts)
                    send('alert', '⚡ 持仓预警', '\n'.join(body_lines))
                except Exception:
                    pass

        status = 'error' if fail > ok and ok == 0 else 'success'
        _log_run(job, status, error=f'ok={ok} fail={fail} risk_alerts={len(risk_rows)} patterns={len(pattern_alerts)}',
                 started_at=started, finished_at=datetime.now().isoformat())
    except Exception as e:
        _log_run(job, 'error', error=str(e), started_at=started,
                 finished_at=datetime.now().isoformat())


def _latest_job_run_today(job_name: str, *, prefer_success: bool = False) -> Optional[Dict]:
    """依赖调度、任务内等待及手动队列共用上海业务日和任务完成判定。"""
    conn = db_connect(_SNAPSHOT_DB_PATH)
    try:
        return scheduled_today(conn.cursor(), job_name, postgres=USE_POSTGRES, prefer_success=prefer_success)
    finally:
        conn.close()


def _latest_job_run_since(job_name: str, started_at: str) -> Optional[Dict]:
    """Read the task's own outcome so the outer runner does not print false success."""
    conn = None
    try:
        conn = db_connect(_SNAPSHOT_DB_PATH)
        cur = conn.cursor()
        cur.execute(
            """SELECT started_at, finished_at, status, error FROM job_runs
               WHERE job_name=? AND started_at>=? ORDER BY id DESC LIMIT 1""",
            (job_name, started_at),
        )
        row = cur.fetchone()
        if not row:
            return None
        return {
            'started_at': row[0], 'finished_at': row[1],
            'status': str(row[2]), 'error': row[3],
        }
    except Exception:
        return None
    finally:
        if conn is not None:
            conn.close()


def _wait_task_dependency(job: str, dependency: str,
                          max_wait: int = None, poll: int = 10) -> bool:
    """任务内依赖 barrier，主要兜住 Agent 手动触发和调度器重启竞态。

    定时任务的正常路径在 worker 外 deferred，不会走这里长等；直接调用任务函数时，
    barrier 会等当日上游成功。返回 True=上游今日成功或明确关闭，False=失败/超时。
    """
    if max_wait is None:
        max_wait = _dependency_wait_seconds(job)
    try:
        from automation_config import is_enabled
        if not is_enabled(dependency):
            return True    # 明确关闭依赖时允许下游自己取数
    except Exception:
        pass
    waited = 0
    # 定时调度会在 worker 外 deferred；这里仍保留 barrier，兜住 Agent 手动触发、
    # 单函数调用和调度器重启竞态。让超时层知道当前是在等依赖，而不是执行任务主体。
    with _TASK_LOCK:
        _TASK_WAITING_ON[job] = dependency
        cancel_event = _TASK_CANCEL_EVENTS.get(job)
    try:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                print(f'[{job}] 等 {dependency} 被任务超时层取消，下游跳过', flush=True)
                return False
            try:
                # 任意一次成功已足以说明今日缓存可用；之后的手动重跑即使失败，也不应
                # 抹掉此前成功产物、误阻塞所有下游。
                row = _latest_job_run_today(dependency, prefer_success=True)
                if dependency_satisfied(row):
                    return True
                with _TASK_LOCK:
                    dependency_running = dependency in _TASK_START_TS
            except Exception:
                return True    # 观测库不可用不误杀业务任务
            if row and not dependency_running:
                print(f'[{job}] {dependency} 当日状态={row["status"]}，下游跳过: '
                      f'{str(row.get("error"))[:120]}', flush=True)
                return False
            if waited >= max_wait:      # 等够仍未完(还在跑/未起) → 下游显式跳过
                print(f'[{job}] 等 {dependency} 超 {max_wait}s 仍未结束，下游跳过',
                      flush=True)
                return False
            time.sleep(poll)
            waited += poll
    finally:
        with _TASK_LOCK:
            if _TASK_WAITING_ON.get(job) == dependency:
                _TASK_WAITING_ON.pop(job, None)


def _wait_kline_prefetch(job: str, max_wait: int = None, poll: int = 10) -> bool:
    """盘后读暖缓存任务的兼容入口。"""
    return _wait_task_dependency(job, 'kline_prefetch', max_wait=max_wait, poll=poll)


# 首次策略扫描还要逐股取数和深度分析。留出 15 分钟，另留 1 分钟收尾。
_SCAN_RESERVE_SECONDS = 900
_BACKTEST_WRAP_SECONDS = 60


def task_daily_backtest(*, retry_only=False):
    """盘后批量回测 + 策略基因组进化：全股池回测 → 横截面评分 → 变异 → 反哺AI。

    每个交易日 19:30 起、K线预热完成后运行。受开关 daily_backtest 控制（默认开）。

    v2 进化版：
      1. 池子：持仓 + 昨日强势股 TOP20 → 扩容到 30+
      2. 策略：取所有活跃变体（含默认 + 新生变异体）
      3. 回测后：横截面聚合 → strategy_scores，更新 variant fitness
      4. 个股适配度更新 → stock_strategy_affinity
      5. 触发进化：突变 + 交叉 → 新变体入库
      6. 推送进化日报（替换旧纯文本）
    """
    job = 'daily_backtest'
    deadline = time.monotonic() + _TASK_HARD_TIMEOUTS[job]
    try:
        from automation_config import is_enabled
        if not is_enabled(job):
            return
    except Exception:
        pass
    if _skip_if_not_trading(job):
        return
    current = datetime.now(_RUN_TIMEZONE)
    started = current.isoformat()
    day_start = current.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    if retry_only:
        latest = _latest_job_run_since(job, day_start) or {}
        detail = latest.get('error') or ''
        if not (detail.startswith('execution_timeout:') or 'resume_pending' in detail):
            return
    # 部分扫描也可能已经写入信号，回测续跑不得再次分析和入库。
    scan_result = _latest_job_run_since('wf_daily_strategy_scan', day_start) if retry_only else None
    scan_done = (scan_result or {}).get('status') in {'success', 'skipped', 'partial'}
    # NAS 最重的“全池 × 全变体”进化无需每天重复。默认一/三/五跑完整进化，
    # 二/四仍执行当日策略命中扫描，交易决策不断档，CPU/发热显著下降。
    try:
        full_days = {
            int(x) for x in os.getenv('DAILY_BACKTEST_FULL_WEEKDAYS', '1,3,5').split(',')
            if x.strip()
        }
    except Exception:
        full_days = {1, 3, 5}
    if current.isoweekday() not in full_days:
        try:
            status = scan_result['status'] if scan_done else _daily_strategy_scan()
            # 轻扫描没有其他工作，终态沿用子任务，异常由子任务负责告警。
            _log_run(job, status, error=f'light_mode=strategy_scan_only scan={status}',
                     started_at=started, finished_at=datetime.now(_RUN_TIMEZONE).isoformat(),
                     notify=False)
        except Exception as e:
            _log_run(job, 'error', error=f'light_mode scan failed: {e}',
                     started_at=started, finished_at=datetime.now(_RUN_TIMEZONE).isoformat())
        return
    try:
        from portfolio_db import portfolio_db
        from stock_data import StockDataFetcher
        from analysis.strategy_genome import (
            init_genome_tables, seed_default_variants,
            get_variants_for_eval, save_strategy_score,
            update_variant_fitness, update_stock_affinity,
            evolve_generation, compute_strategy_score,
            build_evolution_report, STRATEGY_PARAM_SPACE,
            FIXED_STRATEGIES, evolve_composed, ensure_composed_population,
            cull_variants,
        )

        # 确保表 + 种子就绪(含组合策略种群保底)
        init_genome_tables()
        seed_default_variants()
        try:
            ensure_composed_population(min_active=12)
        except Exception:
            pass

        fetcher = StockDataFetcher()

        # ── 1. 构建股票池：持仓 ∪ 固定多元基准样本(进化适应度去偏) ──
        # 原来补"昨日强势股 TOP20":这些是被近期涨幅选出来的,在其上回测"买强势"类策略 = 选择偏差,
        # 样本本身已经涨过 → 系统性高估所有动量类策略的胜率/收益,使变体适应度不可比。
        # 改用固定、跨行业、非按近期表现筛选的基准样本(EVOLUTION_FITNESS_UNIVERSE),适应度无偏。
        day = current.date().isoformat()
        plan_key = '_genome_backtest_plan'
        plan = get_indicator_snapshot(plan_key, day) or {}
        if plan.get('day') == day:
            pool = dict(plan['stocks'])
            market_regime = plan['market_regime']
        else:
            plan = {}
            market_regime = None
            for index_frame in (lambda: datahub.index_kline('000300', '1y'),
                                lambda: fetcher.get_stock_data('510300', '1y')):
                try:
                    frame = index_frame()
                    if frame is not None and not isinstance(frame, dict) and len(frame) > 60:
                        from strategy_signals import detect_regime
                        market_regime = detect_regime(frame)
                        break
                except Exception:
                    continue
            pool = {s['code']: s.get('name', '') for s in portfolio_db.get_all_stocks()
                    if s.get('code')}
            try:
                from analysis.strategy_genome import evolution_fitness_pool
                pool = evolution_fitness_pool(
                    pool, as_of=(current.date() - timedelta(days=730)).isoformat(),
                )
            except Exception:
                pass

        if not pool:
            _log_run(job, 'success', error='empty pool',
                     started_at=started, finished_at=datetime.now().isoformat())
            return

        # Freeze the first usable frame per symbol and session. A later quote
        # provider change must not invalidate all of the same batch's checkpoints.
        from io import StringIO
        import pandas as pd

        valid_stocks = []
        stale_skipped = 0
        for code, name in pool.items():
            key = f'_genome_backtest_bars:{code}'
            try:
                saved = get_indicator_snapshot(key, day) or {}
                if saved.get('day') == day:
                    frame_json = saved['frame']
                else:
                    df = fetcher.get_stock_data(code, "2y", adjust='qfq')
                    if not isinstance(df, pd.DataFrame) or len(df) <= 60:
                        continue
                    if not datahub.kline_quality(df, max_stale_days=3).get('actionable', True):
                        stale_skipped += 1
                        continue
                    frame_json = df.to_json(orient='split', date_format='iso', double_precision=15)
                    frame_json = save_indicator_snapshot(
                        key, {'day': day, 'frame': frame_json}, freeze_on=day,
                    )['frame']
                frame = pd.read_json(StringIO(frame_json), orient='split', precise_float=True)
                valid_stocks.append((code, name, frame))
            except Exception as exc:
                print(f'[daily_backtest] {code} input unavailable: {type(exc).__name__}', flush=True)

        if stale_skipped:
            print(f'[daily_backtest] 跳过 {stale_skipped} 只超过 3 天的陈旧 K 线，'
                  '不参与适应度和交易信号', flush=True)

        n_pool = len(pool) if plan else len(valid_stocks)
        if n_pool == 0:
            _log_run(job, 'degraded', error='no valid stock data; resume_pending',
                     started_at=started, finished_at=datetime.now().isoformat())
            return

        # ── 3. 获取本轮要评估的变体:每策略 高分top5 + 未评估新生5;组合策略 top6+新生10 ──
        # (修复:原全局 LIMIT 100 按分排,新生变体 NULLS LAST 永远轮不到评估)
        if plan:
            all_variants = plan['variants']
        else:
            all_variants = []
            for sid, top_n, fresh_n in [
                *((sid, 5, 5) for sid in STRATEGY_PARAM_SPACE), ('composed', 6, 10)
            ]:
                try:
                    all_variants.extend(get_variants_for_eval(sid, top_n=top_n, fresh_n=fresh_n))
                except Exception:
                    continue
            # Only persist the fields used by the worker and the result aggregator.
            all_variants = [{k: v[k] for k in ('id', 'base_strategy', 'params')} for v in all_variants]
        if not all_variants:
            _log_run(job, 'success', error='no active variants',
                     started_at=started, finished_at=datetime.now().isoformat())
            return

        if not plan:
            plan = {
                'day': day,
                'stocks': [(code, name) for code, name, _ in valid_stocks],
                'variants': all_variants,
                'split_date': (current.date() - timedelta(days=120)).isoformat(),
                'market_regime': market_regime,
            }
            save_indicator_snapshot(plan_key, plan)

        # ── 4. 批量回测 ──
        # 结构: {strategy_id: {variant_id, params, results: [{code, name, win_rate, avg_ret, ...}]}}
        strategy_results = {}
        for v in all_variants:
            sid = v['base_strategy']
            vid = v['id']
            params = v['params'] if isinstance(v['params'], dict) else json.loads(v['params'])
            key = f"{sid}:{vid}"
            strategy_results[key] = {
                'strategy_id': sid, 'variant_id': vid, 'params': params,
                'results': [],
            }

        # 完整持仓窗口须落在同一段。跨切分点的交易不参与拟合或样本外评估。
        from analysis.genome_bt_worker import pooled_returns, portfolio_batch
        tasks = [(code, name, df, all_variants, plan['split_date'], n_pool)
                 for code, name, df in valid_stocks]
        cancel_event = _TASK_CANCEL_EVENTS.get(job)
        reserve = 420 if scan_done else _SCAN_RESERVE_SECONDS + _BACKTEST_WRAP_SECONDS
        _per_stock = portfolio_batch(
            tasks, get_indicator_snapshot, save_indicator_snapshot,
            deadline=min(time.monotonic() + 3000, deadline - reserve),
            cancelled=cancel_event.is_set if cancel_event else lambda: False,
        )
        completed = len(_per_stock)
        coverage = (f'completed={completed}/{n_pool} universe={len(pool)} '
                    f'inputs_missing={n_pool - len(valid_stocks)}')
        if completed < n_pool:
            from postmarket_digest import add_section

            evaluated = {rows[0][1].get('code') for rows in _per_stock if rows}
            outstanding = sorted(dict(plan['stocks']).keys() - evaluated)
            save_indicator_snapshot('_genome_backtest_pending', {
                'day': day, 'completed': completed, 'universe': n_pool, 'remaining': outstanding,
            })
            add_section('strategy_evolution', '🧬 策略回测',
                        f'已完成 {completed}/{n_pool} 只，剩余 {n_pool - completed} 只。'
                        '本轮策略评分暂未更新。', max_chars=900, day=day)
            if not scan_done and time.monotonic() <= deadline - _SCAN_RESERVE_SECONDS:
                _daily_strategy_scan()
            _log_run(job, 'partial', error=f'{coverage} resume_pending stale_skipped={stale_skipped}',
                     started_at=started, finished_at=datetime.now(_RUN_TIMEZONE).isoformat(),
                     notify=False)
            return
        total_backtests = 0
        for _stock_out in _per_stock:
            for key, res in (_stock_out or []):
                if key in strategy_results:
                    strategy_results[key]['results'].append(res)
                    total_backtests += 1

        # ── 5. 横截面聚合 & 入库 ──
        # 变体适应度逐个更新;strategy_scores/个股适配 每策略只写"最优变体"的结果
        # (修复:原对同策略多变体逐个 upsert 同一行(strategy_id,eval_date) → 后写覆盖先写,
        #  留在表里的是"最后迭代到的"而非"最好的"变体)
        per_strategy_best = {}  # sid -> {'score','sr','agg'}
        for key, sr in strategy_results.items():
            results = sr['results']
            if not results:
                continue
            n_triggered = sum(1 for r in results if r['trigger_count'] > 0)

            # 聚合统计(dd 同样只算有触发的股票:零交易股 max_dd=0,混入会把 avg_dd 稀释到近 0,
            # 20% 回撤风险项被架空、进化重新偏好深回撤变体;2026-07-16 修,与 wr/ar 口径对齐)
            dd_all = [r['max_dd'] for r in results if r['trigger_count'] > 0]
            best_all = [r['best_ret'] for r in results if r['trigger_count'] > 0]
            worst_all = [r['worst_ret'] for r in results if r['trigger_count'] > 0]

            avg_wr, avg_ar, total_trades = pooled_returns(results)
            avg_wr, avg_ar = avg_wr or 0, avg_ar or 0
            avg_dd = sum(dd_all) / len(dd_all) if dd_all else 0
            best_ret = max(best_all) if best_all else 0
            worst_ret = min(worst_all) if worst_all else 0

            holdout_wr, holdout_ar, ho_trig = pooled_returns(results, holdout=True)
            ho_avg_wr = round(holdout_wr, 1) if holdout_wr is not None else None
            ho_avg_ar = round(holdout_ar, 2) if holdout_ar is not None else None

            update_variant_fitness(
                sr['variant_id'], avg_wr, avg_ar, avg_dd,
                trigger_count=n_triggered, sample_stocks=len(results),
                holdout_win_rate=ho_avg_wr, holdout_avg_ret=ho_avg_ar, holdout_trigger=ho_trig,
                confidence_n=total_trades,
            )
            if n_triggered == 0:
                continue

            # confidence_n=总交易笔数(置信收缩按笔数立论;trigger_count 仍传触发股票数供触发率项)
            v_score = compute_strategy_score(avg_wr, avg_ar, n_triggered,
                                             max_trigger=n_pool, sample_stocks=len(results),
                                             max_dd=avg_dd, confidence_n=total_trades)
            prev = per_strategy_best.get(sr['strategy_id'])
            if prev is None or v_score > prev['score']:
                per_strategy_best[sr['strategy_id']] = {
                    'score': v_score, 'sr': sr,
                    'agg': (n_triggered, avg_wr, avg_ar, avg_dd, best_ret, worst_ret, len(results)),
                }

        for sid_best, info in per_strategy_best.items():
            sr = info['sr']
            n_triggered, avg_wr, avg_ar, avg_dd, best_ret, worst_ret, n_samples = info['agg']
            save_strategy_score(
                sid_best, sr['variant_id'],
                stock_pool_n=n_pool, triggered_n=n_triggered,
                win_rate=avg_wr, avg_ret=avg_ar, max_dd=avg_dd,
                best_ret=best_ret, worst_ret=worst_ret,
                sample_stocks=n_samples,
                market_regime=market_regime,
            )
            # 个股适配度(用最优变体的结果)
            for r in sr['results']:
                if r['trigger_count'] > 0:
                    update_stock_affinity(
                        r['code'], sid_best,
                        r['win_rate'], r['avg_ret'],
                        r['trigger_count'], r['score'],
                    )

        # ── 6. 三层进化(2026-06-12 重构) ──
        #   FIXED(经典4套): 只小步微调,变体少,保稳定
        #   DYNAMIC(其余9套): 大步动态调整(原列表漏了 climax_limitdown/high_tight_flag,现全覆盖)
        #   COMPOSED: 条件积木组合产出全新策略(结构进化+随机新血)
        # ⚠️ 生成量对齐评估量(2026-07-16 再校准):每策略每天只评 fresh 5 个(composed 10 个),
        # 原 DYNAMIC 每天生成 ~18 个(3精英+10中游变异+5交叉)→ 七成子代评不上就被 cull 退役,
        # 纯属"插入即丢弃"的 DB churn(表膨胀的另一半根源,与淘汰缺口叠加成 2900+ 行)。
        # 现 FIXED ~5/日(2+2变异+1交叉)、DYNAMIC ~7/日(3+3+1)、composed ~10/日(6变异+2交叉+2随机),
        # 与评估吞吐持平 → 生成的变体基本都能被评估,进化不再靠"骰子灌库"。
        new_variant_count = 0
        for sid in STRATEGY_PARAM_SPACE:
            try:
                if sid in FIXED_STRATEGIES:
                    new_ids = evolve_generation(sid, population_size=10, elites=2,
                                                mutants=2, mutation_strength=0.10, keep_top=15)
                else:
                    new_ids = evolve_generation(sid, population_size=20, elites=3,
                                                mutants=3, mutation_strength=0.30, keep_top=30)
                new_variant_count += len(new_ids)
            except Exception:
                continue
        try:
            new_variant_count += len(evolve_composed(mutants=6, randoms=2, keep_top=40))
        except Exception as ce:
            print(f'[daily_backtest] 组合策略进化失败: {ce}')

        # ── 6b. 无条件淘汰兜底(2026-07-16 修复种群膨胀) ──
        # evolve_generation 无达标父代时提前 return、走不到内部 cull → 那些策略只生不汰;
        # 且 cull 现会退役"永远排不到评估的老未评估变体"。故对全部策略(+composed)显式再 cull 一遍,
        # 保证每策略活跃种群有界(≤ keep_top 已评分 + keep_unevaluated 新生 + 种子),不再堆 1500+ 垃圾。
        culled = 0
        for _sid in list(STRATEGY_PARAM_SPACE) + ['composed']:
            try:
                # composed 与 evolve_composed(keep_top=40) 对齐,否则兜底每天把组合策略
                # 排 31-40 名的已评分变体再砍一刀,主路径参数被静默覆盖(2026-07-16 修)
                _kt = 40 if _sid == 'composed' else 30
                culled += cull_variants(_sid, keep_top=_kt, keep_unevaluated=20)
            except Exception:
                continue
        if culled:
            print(f'[daily_backtest] 淘汰兜底退役 {culled} 个变体(超额已评分/score<=0/老未评估)')

        try:
            from instock_strategy_runner import invalidate_live_cache
            invalidate_live_cache()
        except Exception:
            pass

        # ── 7. 推送进化日报 ──
        report = build_evolution_report()
        from postmarket_digest import add_section
        add_section('strategy_evolution', '🧬 策略进化', report, max_chars=900)

        # The scan owns its own job_runs record. Finish this run after the
        # downstream call so an outer timeout cannot follow a premature success.
        if not scan_done:
            _daily_strategy_scan()
        save_indicator_snapshot('_genome_backtest_pending', {
            'day': day, 'completed': completed, 'universe': n_pool, 'remaining': [],
        })
        _log_run(job, 'success',
                 error=(f'{coverage} backtests={total_backtests} '
                        f'variants={len(all_variants)} new_variants={new_variant_count} '
                        f'stale_skipped={stale_skipped}'),
                 started_at=started, finished_at=datetime.now(_RUN_TIMEZONE).isoformat())
    except Exception as exc:
        _log_run(job, 'error', error=str(exc), started_at=started,
                 finished_at=datetime.now(_RUN_TIMEZONE).isoformat())


def task_ai_eval_weekly():
    """每周日 20:30：对过去 30 天 AI 推荐做评估，推送报告（开关 ai_eval_weekly，默认开;2026-06-29 从周一09:30挪开早高峰）"""
    job = 'ai_eval_weekly'
    try:
        from automation_config import is_enabled
        if not is_enabled(job):
            _log_run(job, 'skipped', error='disabled by automation_config',
                     started_at=datetime.now().isoformat(),
                     finished_at=datetime.now().isoformat())
            return
    except Exception:
        pass
    started = datetime.now().isoformat()
    try:
        from ai_evaluation import (evaluate_by_source, evaluate_all, format_report,
                                    format_unowned_picks, evaluate_by, format_buckets)
        overall = evaluate_all(days=30)
        by_src = evaluate_by_source(days=30)
        report_text = (
            f'📊 AI 推荐评估周报 — {datetime.now().strftime("%Y-%m-%d")}\n'
            f'\n样本: {overall.sample_size}  综合得分: {overall.score}  等级: {overall.grade}\n'
            f'\n{format_report(by_src)}\n'
        )

        # ⭐ 维度分桶:信心度 / 持有周期 — 看"高信心是否真更准""短线 vs 中长线哪个赚"
        try:
            for _dim in ('confidence', 'horizon'):
                report_text += '\n' + format_buckets(evaluate_by(_dim, days=30), _dim) + '\n'
        except Exception as de:
            print(f'[ai_eval_weekly] 维度分桶拼接失败: {type(de).__name__}: {str(de)[:80]}')

        # ⭐ 追加"推荐但未持仓"明细(具体票名 + 真实收益), 让用户看错过的机会 / 幸亏没买的雷
        try:
            from portfolio_db import portfolio_db
            held = {str(s.get('code') or '').zfill(6)
                    for s in (portfolio_db.get_all_stocks() or [])
                    if s.get('code')}
            unowned_section = format_unowned_picks(held, days=30, top_winners=10, top_losers=5)
            if unowned_section:
                report_text += '\n' + unowned_section + '\n'
        except Exception as ue:
            print(f'[ai_eval_weekly] 未持仓明细拼接失败: {type(ue).__name__}: {str(ue)[:80]}')

        try:
            from notification_router import send
            send('archive', 'AI 推荐周报', report_text)
        except Exception as ne:
            print(f'[ai_eval_weekly] 推送失败: {ne}\n{report_text}')

        _log_run(job, 'success',
                 error=f'samples={overall.sample_size} score={overall.score}',
                 started_at=started, finished_at=datetime.now().isoformat())
    except Exception as e:
        _log_run(job, 'error', error=str(e),
                 started_at=started, finished_at=datetime.now().isoformat())


def task_strategy_policy_weekly():
    """周日 21:00：一次 LLM 提案 + 确定性控制器，调整本地多赛道使用政策。"""
    job = 'strategy_policy_weekly'
    started = datetime.now().isoformat()
    try:
        from automation_config import is_enabled
        if not is_enabled(job):
            _log_run(job, 'skipped', error='disabled', started_at=started,
                     finished_at=datetime.now().isoformat())
            return
        from schedule_policy import weekend_llm_allowed
        if not weekend_llm_allowed(estimated_minutes=10):
            _log_run(job, 'skipped', error='weekend LLM blackout', started_at=started,
                     finished_at=datetime.now().isoformat())
            return
    except Exception:
        pass
    try:
        from strategy_policy_controller import run_weekly_committee
        from jobs.decision_loop_jobs import weekly_research_cycle
        weekly_research_cycle()
        result = run_weekly_committee()
        status = str(result.get('status') or 'unknown')
        reason = str(result.get('reason') or '')
        if status in {'applied', 'rejected'}:
            try:
                from notification_router import send
                title = '本地选股策略政策已更新' if status == 'applied' else '本地选股策略提案被拒绝'
                send('archive', title, f'状态:{status}\n{reason or "详见策略政策记录"}')
            except Exception:
                pass
        _log_run(job, 'success' if status not in {'llm_unavailable', 'invalid_llm_json'} else 'error',
                 error=f'status={status} {reason}'[:500], started_at=started,
                 finished_at=datetime.now().isoformat(), notify=False)
    except Exception as exc:
        _log_run(job, 'error', error=str(exc), started_at=started,
                 finished_at=datetime.now().isoformat(), notify=False)


def task_closing_trade_plans():
    """Prepare next-session plans from local closing bars without notifications."""
    job = 'closing_trade_plans'
    if _skip_if_not_trading(job):
        return
    started = datetime.now().isoformat()
    try:
        from jobs.closing_trade_plans import refresh_closing_plans
        result = refresh_closing_plans()
        status = result.get('status')
        run_status = {'complete': 'success', 'degraded': 'degraded',
                      'skipped': 'skipped'}.get(status, 'error')
        detail_prefix = 'degraded ' if status == 'degraded' else ''
        _log_run(job, run_status,
                 error=f"{detail_prefix}closing_plans={status} "
                       f"available={result.get('available_count', 0)} "
                       f"requested={result.get('requested_count', 0)}",
                 started_at=started, finished_at=datetime.now().isoformat(), notify=False)
    except Exception as exc:
        _log_run(job, 'error', error=f'closing_plan_error={type(exc).__name__}',
                 started_at=started, finished_at=datetime.now().isoformat(), notify=False)


def task_eod_outcomes():
    """🎯 盘后后验合并(18:50 起)—— 推荐池、信号与外部独立研究后验:
    收盘 K线焐热后,①推荐池收盘价回填胜率(check_all_active,喂 ai_eval_weekly；只记账不发持仓止盈止损)
    ②决策信号过 horizon 判 hit/miss(run_outcomes)。正式选股后验在 18:05 研究行情入库后更新。
    盘后链。四段各自 try 包裹:一段失败不拖其他段。开关 eod_outcomes(默认开)。非交易日跳过。"""
    job = 'eod_outcomes'
    try:
        from automation_config import is_enabled
        if not is_enabled(job):
            _log_run(job, 'skipped', error='disabled', started_at=datetime.now().isoformat(),
                     finished_at=datetime.now().isoformat())
            return
    except Exception:
        pass
    if _skip_if_not_trading(job):   # 非交易日不跑(K线无新 bar)
        return
    if not _wait_kline_prefetch(job):
        _log_run(job, 'skipped', error='dependency kline_prefetch not ready',
                 started_at=datetime.now().isoformat(), finished_at=datetime.now().isoformat())
        return
    started = datetime.now().isoformat()
    parts = []
    fails = 0
    # ① 推荐池收盘价回填(原 ai_rec_check)
    try:
        from ai_recommendation_monitor import check_all_active
        s = check_all_active()
        parts.append(f"rec: checked={s['checked']} tp={s['hit_target']} sl={s['hit_stop']}")
    except Exception as e:
        fails += 1
        parts.append(f"rec_err={type(e).__name__}:{str(e)[:50]}")
    # ② 决策信号后验(原 decision_signal_outcomes)
    try:
        from decision_signal import run_outcomes
        r = run_outcomes(days=35)   # 35天足覆盖最长 horizon(long=20交易日)+缓冲
        parts.append(f"signals: eval={r.get('evaluated')} hit={r.get('hit')} miss={r.get('miss')}")
    except Exception as e:
        fails += 1
        parts.append(f"signal_err={type(e).__name__}:{str(e)[:50]}")
    try:
        from jobs.decision_loop_jobs import daily_decision_loop
        loop_result = daily_decision_loop()
        from jobs.task_health import format_eod_models
        parts.append(format_eod_models(loop_result))
        if loop_result.get('status') not in ('complete', 'success'):
            fails += 1
    except Exception as e:
        fails += 1
        parts.append(f"decision_loop_err={type(e).__name__}")
    try:
        from application.external_research import ExternalIndependentResearchService

        external = ExternalIndependentResearchService().settle_outcomes()
        parts.append(
            f"external: matured={external.get('inserted', 0)} "
            f"pending={external.get('pending', 0)}"
        )
    except Exception as e:
        fails += 1
        parts.append(f"external_err={type(e).__name__}")
    status = 'error' if fails >= 4 else 'partial' if fails else 'success'
    _log_run(job, status, error=' | '.join(parts), started_at=started,
             finished_at=datetime.now().isoformat(), notify=False)


def task_revision_replay():
    from application.results import payload_hash
    from application.revision_replay import exhausted_replay_groups, process_revision_impacts
    from data.research_store import ResearchStore

    job = 'revision_replay'
    started = datetime.now(_RUN_TIMEZONE).isoformat()
    store = ResearchStore(ensure_schema=False)
    result = process_revision_impacts(store, now=started)
    queue = result["queue"]
    pending, exhausted = queue.get('pending', 0), queue.get('exhausted', 0)
    groups = exhausted_replay_groups(store) if exhausted else []
    reason = (f"completed={result['completed']} excluded={result['excluded']} "
              f"pending={pending} exhausted={exhausted}")
    status = 'partial' if pending or exhausted else 'success'
    if groups:
        fingerprint = payload_hash(groups)
        previous = (_latest_job_run_since(job, '2000-01-01T00:00:00+08:00') or {}).get('error') or ''
        changed = f'blockers={fingerprint}' not in previous
        reason += f' blocked_manifests={len({row["manifest_id"] for row in groups})} blockers={fingerprint}'
        if changed:
            print(f'[{job}] exhausted replay groups: {json.dumps(groups)}', flush=True)
        elif not pending and not result['completed']:
            status = 'skipped'
            reason = f'awaiting_frozen_inputs {reason}'
    _log_run(job, status, error=reason, started_at=started,
             finished_at=datetime.now(_RUN_TIMEZONE).isoformat(), notify=False)


def _fund_gate(job: str) -> bool:
    """基金任务统一开关 + 交易日守卫。返回 True 表示应跳过。"""
    try:
        from automation_config import is_enabled
        if not is_enabled(job):
            return True
    except Exception:
        pass
    return _skip_if_not_trading(job)


def task_fund_nav_refresh(*, backfill_only=False):
    """🏦 盘后拉基金净值 + 计算基金单日总收益存表(开关 fund_nav_refresh,需手动开启)。"""
    from zoneinfo import ZoneInfo
    job = 'fund_nav_backfill' if backfill_only else 'fund_nav_refresh'
    if backfill_only:
        # Delayed disclosures can arrive on a closed day. Keep the trading-day
        # workflow (snapshot, target checks and notifications) separate.
        from automation_config import is_enabled
        if not is_enabled(job) or not is_enabled('fund_nav_refresh'):
            return
    elif _fund_gate('fund_nav_refresh'):
        return
    started = datetime.now(ZoneInfo('Asia/Shanghai')).isoformat()
    snap_date = started[:10]
    try:
        import fund_db, fund_data
        fund_db.init_db()
        codes = {h['code'] for h in fund_db.get_holdings()}
        codes |= {p['code'] for p in fund_db.get_plans(only_enabled=True)}
        from fund.fund_ledger import list_saved, save as save_fund_workspace
        import time as fund_refresh_time
        ordered=sorted(codes)
        from data.research_store import ResearchStore
        from fund.nav_disclosure import absence, diagnostics, recent_sessions
        store = ResearchStore(ensure_schema=False)
        target_day = snap_date
        if backfill_only:
            state = store.calendar_consensus(snap_date, inclusive=True)
            target_day = None
            if state.get('ready'):
                if state.get('latest_confirmed_open_date') == snap_date:
                    target_day = store.expected_market_as_of(snap_date, inclusive=False)
                else:
                    target_day = store.closed_session_reference(snap_date)
        if not target_day:
            detail = 'target_calendar_unavailable'
            _log_run(job, 'partial', error=detail, started_at=started,
                     finished_at=datetime.now(_RUN_TIMEZONE).isoformat(), notify=False)
            return {'status': 'partial', 'error': detail}
        cursor_key = 'premarket' if backfill_only else 'default'
        checkpoints = {row.get('slot', 'default'): row for row in list_saved('nav_refresh_cursor')}
        checkpoint = checkpoints.get(cursor_key, {})
        offset=int(checkpoint.get('offset',0))%len(ordered) if ordered else 0
        ordered=ordered[offset:]+ordered[:offset]
        current_navs = fund_db.get_nav_pairs(codes, upto_date=target_day)
        missing_nav = {code for code in codes
                       if (current_navs.get(code) or {}).get('nav_date') != target_day
                       or not current_navs[code].get('prev_nav')
                       or current_navs[code].get('actions_status') != 'ready'}
        # Skip complete date/previous-NAV/action triples. Advance the cursor in
        # the stable code order, including when the next run has different gaps.
        pending = [code for code in ordered if code in missing_nav]
        code_offsets = {code: index + 1 for index, code in enumerate(sorted(codes))}
        budget = 420 if backfill_only else 600
        deadline = fund_refresh_time.monotonic() + budget
        saved = attempted = 0
        gaps = {}
        recent_hk = {}
        profiles = {p['code']: p for p in list_saved('profile')} if pending else {}
        sessions = recent_sessions(store, snap_date) if pending else []
        fetched = {}
        for code in pending:
            if fund_refresh_time.monotonic() >= deadline:
                break
            attempted += 1
            try:
                df = fund_data.get_nav_history(code, require_date=target_day)
            except Exception as exc:
                print(f"[fund_nav] read failed: {type(exc).__name__}", flush=True)
                df = None
            if df is None or df.empty:
                gaps[code] = 'source_unavailable'
            else:
                if backfill_only and df.attrs.get('source') == 'eastmoney_hk_nav':
                    recent_hk[code] = df
                from fund.fund_contracts import audit_nav
                audit = audit_nav(df)
                dates = df['date'].astype(str).str[:10] if 'date' in df else None
                if audit['status'] != 'ready':
                    gaps[code] = 'nav_anomaly'
                else:
                    saved += fund_db.save_nav(code, df, refresh_through=target_day)
                    if not dates.eq(target_day).any():
                        gaps[code] = absence(code, profiles.get(code), audit['end'], target_day, snap_date, sessions)
                    else:
                        fetched[code] = float(df.loc[dates.eq(target_day), 'unit_nav'].iloc[0])
            save_fund_workspace('nav_refresh_cursor', cursor_key,
                                {'slot': cursor_key, 'offset': code_offsets[code]})
        if fetched:
            written = fund_db.get_nav_pairs(fetched, upto_date=target_day)
            for code, value in fetched.items():
                pair = written.get(code) or {}
                if pair.get('nav_date') != target_day or pair.get('unit_nav') != value or not pair.get('prev_nav'):
                    gaps[code] = 'nav_anomaly'
                elif pair.get('actions_status') != 'ready':
                    gaps[code] = 'actions_pending'
        counts = diagnostics(gaps, pending[attempted:])
        classification = ' '.join(f"{k}={v}" for k, v in counts.items() if k != 'deferred')
        def record_gaps(fresh, total):
            save_fund_workspace('nav_backfill_diagnostics', target_day, {
                'target': target_day, 'observed_at': started, 'source_gaps': gaps,
                'deferred_codes': pending[attempted:], 'fresh': fresh, 'total': total, 'counts': counts})

        progress = (f"attempted={attempted}/{len(codes)} already_ready={len(codes) - len(pending)} "
                    f"deferred={len(pending) - attempted} budget_s={budget}")
        from portfolio.daily_pnl import reconcile_fund_pnl, retry_historical_nav
        if backfill_only:
            retry_historical_nav(list_saved("pnl_retry"), deadline, recent_hk=recent_hk)
        corrected = reconcile_fund_pnl(snap_date)
        if backfill_only:
            from portfolio.daily_pnl import get_pnl
            snapshot = (get_pnl(target_day) or {}) if target_day else {}
            total = snapshot.get('fund_total_count')
            fresh = snapshot.get('fund_fresh_count')
            complete = not codes or (total is not None and fresh == total
                                     and not gaps and attempted == len(pending))
            status = 'success' if complete else 'partial'
            detail = (f"nav_rows={saved} {progress} "
                      f"target={target_day} fresh={fresh}/{total} {classification} "
                      f"corrected_dates={','.join(corrected) or 'none'}")
            record_gaps(fresh, total)
            _log_run(job, status, error=detail, started_at=started,
                     finished_at=datetime.now(_RUN_TIMEZONE).isoformat(), notify=False)
            return {'status': status, 'error': detail}
        # 网络局部失败时沿用库内最近净值计市值；只有净值日期=今天且存在上一期
        # 净值的基金才进入当日收益，避免把滞后 QDII/失联源冒充成今日涨跌。
        nav_cache = fund_db.get_nav_pairs(codes)
        # 落组合净值快照
        snap = fund_db.save_portfolio_snapshot(
            datetime.now(ZoneInfo('Asia/Shanghai')).strftime('%Y-%m-%d'),
            nav_lookup=lambda c: nav_cache.get(c))
        # ─── 计算基金单日总收益并写入 daily_pnl_snapshots ───
        # 只纳入当日净值已出的基金，避免混入不同日期的日增长率
        from fund.fund_ledger import valuation_profiles
        holdings = valuation_profiles(fund_db.get_holdings())
        from portfolio.daily_pnl import calculate_fund_pnl, upsert_fund_pnl
        from fund.fund_ledger import read as read_fund_ledger
        book = read_fund_ledger()
        events = book['transactions']
        for holding in holdings:
            holding['positions'] = [{k: p[k] for k in ('account','channel','shares')} for p in book.get('positions', []) if p['code'] == holding['code']]
            holding['day_transactions']=[e for e in events if e['code']==holding['code'] and e['confirmation_date']==snap_date]
        fund_result = calculate_fund_pnl(holdings, nav_cache, snap_date)
        flow_fields = ("txn_type", "delta_shares", "cash_paid", "cash_received", "nav_date", "account", "channel", "amount", "nav")
        basis = [{"code": holding["code"], "shares": holding["shares"], "positions": holding["positions"],
                  "day_transactions": [{field: event.get(field) for field in flow_fields}
                                       for event in holding["day_transactions"]]}
                 for holding in holdings]
        upsert_fund_pnl(snap_date, **fund_result, basis=basis)
        status = ('success' if fund_result['fund_fresh_count'] == fund_result['fund_total_count']
                  and not gaps and attempted == len(pending) else 'partial')
        if codes:
            record_gaps(fund_result['fund_fresh_count'], fund_result['fund_total_count'])
        detail = (f'funds={len(codes)} nav_rows={saved} {progress} snap={snap} '
                  f'fund_pnl={fund_result["fund_daily_pnl"]:.0f} '
                  f'fresh={fund_result["fund_fresh_count"]}/{fund_result["fund_total_count"]} {classification}')
        _log_run(job, status, error=detail, started_at=started,
                 finished_at=datetime.now(ZoneInfo('Asia/Shanghai')).isoformat())
        return {'status': status, 'error': detail}
    except Exception as e:
        _log_run(job, 'error', error=str(e), started_at=started,
                 finished_at=datetime.now(ZoneInfo('Asia/Shanghai')).isoformat())
        return {'status': 'error', 'error': str(e)}


def task_fund_nav_backfill():
    return task_fund_nav_refresh(backfill_only=True)


def task_fund_dca_reminder():
    """🏦 到期定投处理：生成计划级待确认事项，按计划与日期幂等；
    到期只创建待确认事项，确认实际成交后更新持仓。"""
    from zoneinfo import ZoneInfo
    job = 'fund_dca_reminder'
    if _fund_gate(job):
        return
    started = datetime.now(ZoneInfo('Asia/Shanghai')).isoformat()
    try:
        import fund_db
        fund_db.init_db()
        today = datetime.now(ZoneInfo('Asia/Shanghai'))
        from fund.fund_service import process_due_plans, render_due
        from fund.fund_contracts import fingerprint
        created = process_due_plans(today)
        text = render_due(created)
        if text:
            from notification_router import send
            send('report','基金定投待确认',text,source='fund.plan_due',
                 idempotency_key='fund-due:'+fingerprint([r['occurrence_id'] for r in created]),
                 business_as_of=today.date().isoformat(),original_body=text,compact=False)
        _log_run(job,'success',error=f'pending={len(created)} confirmed=0',
                 started_at=started,finished_at=datetime.now(ZoneInfo('Asia/Shanghai')).isoformat())
    except Exception as e:
        _log_run(job, 'error', error=str(e),
                 started_at=started, finished_at=datetime.now(ZoneInfo('Asia/Shanghai')).isoformat())


def task_daily_pnl_snapshot():
    """💰 22:30 盘后合并：读股票快照的 daily_mv_change + 基金日收益 → 落 daily_pnl_snapshots"""
    job = 'daily_pnl_snapshot'
    if _skip_if_not_trading(job):   # 非交易日无当日快照:跳过,免空跑(原靠 merge_save 返 None 兜底)
        return
    started = datetime.now(_RUN_TIMEZONE).isoformat()
    snap_date = started[:10]
    try:
        from portfolio.daily_pnl import merge_save, get_summary
        r = merge_save(snap_date)
        fund_total = r.get('fund_total_count', r.get('fund_count', 0)) if r else 0
        fund_fresh = r.get('fund_fresh_count', 0) if r else 0
        fund_missing = max(0, fund_total - fund_fresh)
        partial = bool(r and (r.get('fund_pending') or fund_missing))
        status = 'success' if r else 'skipped'
        if partial:
            status = 'partial'
        err = (f'stock={r["stock_count"]}/{r["stock_daily_pnl"]:.0f} '
               f'fund={fund_fresh}/{fund_total}'
               f'/{r["fund_daily_pnl"]:.0f}') if r else 'no data'
        # Run the optional review after the upsert and before rendering the single nightly digest.
        from automation_config import is_enabled
        if r and is_enabled('mx_daily_analysis'):
            task_mx_daily_analysis()
        try:
            from postmarket_digest import render_digest

            title = '🌙 盘后汇总｜收益数据待补'
            if r:
                try:
                    baseline = get_indicator_snapshot('_fund_pnl_report') or {}
                    if baseline.get('date') != snap_date:
                        save_indicator_snapshot('_fund_pnl_report', {
                            'date': snap_date, 'fresh': r.get('fund_fresh_count', 0),
                        })
                except Exception as exc:
                    print(f'[daily_pnl_snapshot] 基金晚报覆盖记录失败: {type(exc).__name__}')
                tp = r.get('total_daily_pnl', 0) or 0
                tpct = r.get('total_daily_pct', 0) or 0
                # A 股惯例:红涨绿跌(盈利红, 亏损绿)
                emoji = '🔴' if tp > 0 else ('🟢' if tp < 0 else '⚪')
                s = get_summary(60) or {}
                _fund_note = ' ⚠️基金数据缺失未计入' if r.get('fund_pending') else ''
                _stock_note = ''
                if r.get('stock_fallback_count'):
                    _stock_note = f" ⚠️{r['stock_fallback_count']}只股票未采用实时价"
                    if r.get('stock_anomaly_count'):
                        _stock_note += f"（含{r['stock_anomaly_count']}只异常报价）"
                coverage_note = f'，另有 {fund_missing} 只未计入' if fund_missing else ''
                if fund_missing:
                    from fund.nav_disclosure import snapshot_disclosure
                    note, metrics = snapshot_disclosure(snap_date, fund_fresh, fund_total)
                    if note:
                        coverage_note += '，' + note
                        err += ' ' + metrics
                pnl_label = '已更新部分盈亏' if partial else '今日盈亏'
                lines = [
                    f"{emoji} {pnl_label} {tp:+,.0f} 元 ({tpct:+.2f}%){_fund_note}{_stock_note}",
                    f"  股票 {r.get('stock_daily_pnl', 0):+,.0f}({r.get('stock_count', 0)}只) · "
                    f"基金 {r.get('fund_daily_pnl', 0):+,.0f}"
                    f"({fund_fresh}/{fund_total}只已计入收益{coverage_note})",
                ]
                if s.get('mtd_pnl') is not None:
                    lines.append(f"  本月累计 {s['mtd_pnl']:+,.0f} · 近{s.get('period_days', 0)}日 {s.get('period_pnl', 0):+,.0f}(胜率{s.get('win_rate', 0)}%)")
                from postmarket_digest import add_section
                add_section('pnl', '💰 ' + pnl_label, '\n'.join(lines), max_chars=600, day=snap_date)
                title = f'🌙 盘后汇总｜{pnl_label} {tp:+,.0f}'
            body, original = render_digest(snap_date)
            if body:
                from notification_router import send
                from notify.notification_router import report_delivery_issue

                deliveries = send('report', title, body, original_body=original,
                                  idempotency_key='postmarket:' + snap_date, business_as_of=snap_date)
                issue = report_delivery_issue(deliveries)
                if issue:
                    status = 'partial'
                    err += f' {issue}'
        except Exception as exc:
            print(f'[daily_pnl_snapshot] 盘后汇总处理失败: {type(exc).__name__}')
            status = 'partial'
            err += ' notification_failed'
        _log_run(job, status, error=err, started_at=started,
                 finished_at=datetime.now(_RUN_TIMEZONE).isoformat())
        return {'status': status, 'error': err}
    except Exception as e:
        _log_run(job, 'error', error=str(e), started_at=started,
                 finished_at=datetime.now(_RUN_TIMEZONE).isoformat())
        return {'status': 'error', 'error': str(e)}


def task_fund_target_check():
    """🏦 对设了止盈目标的定投计划,按最新净值算持有浮盈,达标则提醒赎回(开关 fund_target_check,默认开)。"""
    job = 'fund_target_check'
    if _fund_gate(job):
        return
    started = datetime.now().isoformat()
    try:
        import fund_db, fund_data
        fund_db.init_db()
        holdings = {h['code']: h for h in fund_db.get_holdings()}
        hits = []
        for p in fund_db.get_plans(only_enabled=True):
            target = p.get('target_profit_pct')
            h = holdings.get(p['code'])
            if not target or not h or not h.get('cost_nav'):
                continue
            latest = fund_data.latest_nav(p['code'])
            if not latest or not latest.get('unit_nav'):
                continue
            pnl = (latest['unit_nav'] - h['cost_nav']) / h['cost_nav']
            if pnl >= float(target):
                hits.append(f"· {p['code']} {p.get('name') or ''} 浮盈 {pnl:+.2%} ≥ 目标 {float(target):+.0%}")
        if hits:
            text = "🏦 定投止盈提醒(达标)\n" + "\n".join(hits) + "\n建议结合估值与计划评估是否止盈赎回。"
            try:
                from notification_router import send
                send('report', '基金止盈提醒', text)
            except Exception as ne:
                print(f'[fund_target_check] 推送失败: {ne}\n{text}')
        detail = f'hits={len(hits)}'
        _log_run(job, 'success', error=detail, started_at=started,
                 finished_at=datetime.now().isoformat())
        return {'status': 'success', 'error': detail}
    except Exception as e:
        _log_run(job, 'error', error=str(e), started_at=started,
                 finished_at=datetime.now().isoformat())
        return {'status': 'error', 'error': str(e)}


def task_fund_evening():
    """Run NAV refresh, target checks and weekly reviews; preserve every outcome."""
    job = 'fund_evening'
    if _fund_gate(job):
        return
    started = datetime.now().astimezone().isoformat()
    outcomes = []
    for name, task in (('fund_nav_refresh', task_fund_nav_refresh),
                       ('fund_target_check', task_fund_target_check)):
        try:
            outcome = task()
            if outcome is not None:
                outcomes.append((name, outcome))
        except Exception as exc:
            # A failed step must not prevent the remaining independent checks.
            detail = f'{type(exc).__name__}: {str(exc)[:240]}'
            outcomes.append((name, {'status': 'error', 'error': detail}))
            _log_run(name, 'error', error=detail, started_at=started,
                     finished_at=datetime.now().astimezone().isoformat(), notify=False)
    try:
        import fund_db
        from fund.fund_service import review_week
        from fund.fund_contracts import now as fund_now
        fund_db.init_db()
        reviews = review_week(fund_now()[:10])
        if reviews:
            status = 'partial' if any(r['status'] != 'ready' for r in reviews) else 'success'
            detail = f'reviewed={len(reviews)}'
            outcomes.append(('fund_weekly_review', {'status': status, 'error': detail}))
            _log_run('fund_weekly_review', status, error=detail, started_at=started,
                     finished_at=datetime.now().astimezone().isoformat())
    except Exception as exc:
        detail = type(exc).__name__
        outcomes.append(('fund_weekly_review', {'status': 'partial', 'error': detail}))
        _log_run('fund_weekly_review', 'partial', error=detail, started_at=started,
                 finished_at=datetime.now().astimezone().isoformat())
    states = {outcome['status'] for _, outcome in outcomes}
    status = ('error' if 'error' in states else
              'partial' if states & {'partial', 'degraded'} else
              'success' if outcomes else 'skipped')
    detail = '; '.join(f"{name}={outcome['status']} {outcome.get('error') or ''}"
                       for name, outcome in outcomes) or 'no_enabled_fund_steps'
    _log_run(job, status, error=detail, started_at=started,
             finished_at=datetime.now().astimezone().isoformat(), notify=False)
    return {'status': status, 'error': detail}


def task_fund_valuation_signal():
    """🏦 宽基指数估值分位播报:扫常用指数,低估(分位<50%,倍数≥1.5)的提示加投(开关 fund_valuation_signal,默认开)。"""
    job = 'fund_valuation_signal'
    if _fund_gate(job):
        return
    started = datetime.now().isoformat()
    try:
        import fund_valuation
        rows = []
        # 加进度日志: 每个指数耗时 / 成败, 卡死时一眼能看出卡在哪只
        for idx in fund_valuation.COMMON_INDEXES:
            _t0 = time.time()
            try:
                v = fund_valuation.index_pe_percentile(idx)
                if v:
                    rows.append(v)
                    print(f'[fund_valuation] ✅ {idx} 耗时 {time.time()-_t0:.1f}s', flush=True)
                else:
                    print(f'[fund_valuation] ⚠️ {idx} 返回空 ({time.time()-_t0:.1f}s)', flush=True)
            except Exception as e:
                print(f'[fund_valuation] ❌ {idx} {type(e).__name__}: {str(e)[:80]} ({time.time()-_t0:.1f}s)', flush=True)
        cheap = [v for v in rows if v['multiplier'] >= 1.5]
        if rows:
            from notify.stock_report import report
            lines = [f"• {v['index']}：{v['level']}（历史分位{v['percentile']:.0f}%），"
                     f"定投参考 {v['multiplier']:g} 倍。"
                     for v in sorted(rows, key=lambda x: x['percentile'])]
            text = report('估值参考', datetime.now().strftime('%Y-%m-%d %H:%M'), [
                ('本期定投参考', lines),
            ], ['倍数以原定投金额为基准；估值偏低不代表短期会上涨。'], fund=True)
            try:
                from notification_router import send
                # The morning valuation report goes to QQ with all five indexes.
                send('report', '基金估值分位', text, only_channels=['qq'], fallback=None)
            except Exception as ne:
                print(f'[fund_valuation_signal] 推送失败: {ne}\n{text}')
        _log_run(job, 'success', error=f'indexes={len(rows)} cheap={len(cheap)}',
                 started_at=started, finished_at=datetime.now().isoformat())
    except Exception as e:
        _log_run(job, 'error', error=str(e),
                 started_at=started, finished_at=datetime.now().isoformat())


def task_fund_premarket():
    """🏦 基金盘前合并(08:55)—— 合 fund_dca_reminder + fund_valuation_signal 为一个调度入口:
    顺序跑 ①定投到期提醒/自动记账 → ②宽基指数估值分位播报。两子任务各自开关(fund_dca_reminder/
    fund_valuation_signal)+ 交易日守卫 + 日志仍独立有效、可单独关;本任务只统一顺序调度。
    开关 fund_premarket(默认开;关掉则两步都不跑)。两段各自 try:一段异常不拖另一段。"""
    job = 'fund_premarket'
    try:
        from automation_config import is_enabled
        if not is_enabled(job):
            return
    except Exception:
        pass
    try:
        task_fund_dca_reminder()        # ① 定投到期提醒(内含 _fund_gate + _log_run)
    except Exception as e:
        print(f'[fund_premarket] 定投提醒异常(继续估值): {type(e).__name__}: {str(e)[:80]}')
    try:
        task_fund_valuation_signal()    # ② 宽基估值分位
    except Exception as e:
        print(f'[fund_premarket] 估值分位异常: {type(e).__name__}: {str(e)[:80]}')


def task_rag_ingest():
    """🔎 可选 RAG 摄取；默认关闭，须同时启用全局开关和任务开关。"""
    job = 'rag_ingest'
    try:
        from rag_config import is_rag_enabled
        if not is_rag_enabled():
            _log_run(job, 'skipped', error='RAG_ENABLED=false',
                     started_at=datetime.now().isoformat(),
                     finished_at=datetime.now().isoformat())
            return
    except Exception:
        return
    try:
        from automation_config import is_enabled
        if not is_enabled(job):
            return
    except Exception:
        pass
    started = datetime.now().isoformat()
    try:
        import sys, os as _os
        sys.path.insert(0, _os.path.join(_bootstrap.ROOT, 'rag'))
        import service
        r = service.ingest_all(news_limit=1000)
        _log_run(job, 'success', error=str(r),
                 started_at=started, finished_at=datetime.now().isoformat())
    except Exception as e:
        _log_run(job, 'error', error=str(e),
                 started_at=started, finished_at=datetime.now().isoformat())


def task_daily_market_snapshot():
    """采集龙虎榜市场快照（盘后跑）。"""
    job = 'daily_market_snapshot'
    if _skip_if_not_trading(job):
        return
    started = datetime.now().isoformat()
    try:
        payload = {}
        try:
            payload['dragon_tiger'] = datahub.dragon_tiger()
        except Exception as e:
            payload['dragon_tiger_error'] = str(e)
        save_market_snapshot(payload)
        _log_run(job, 'success', error=None, started_at=started,
                 finished_at=datetime.now().isoformat())
    except Exception as e:
        _log_run(job, 'error', error=str(e), started_at=started,
                 finished_at=datetime.now().isoformat())


# =============================================================================
# Jobs Hub 单例
# =============================================================================

# 任务失败通知限频:同一任务的错误通知至少间隔此秒数,避免 30min 级任务每轮刷屏(进程内,重启重置)
_ERR_NOTIFY_LAST: Dict[str, float] = {}
_ERR_NOTIFY_COOLDOWN = 7200  # 2h


def _notify_task_error(name: str):
    """任务失败 → 推一条告警(默认 QQ),便于第一时间发现+后续修复。同任务 2h 内限一条。"""
    try:
        now = time.time()
        if now - _ERR_NOTIFY_LAST.get(name, 0) < _ERR_NOTIFY_COOLDOWN:
            return
        _ERR_NOTIFY_LAST[name] = now
        cn = name
        try:
            from automation_config import REGISTRY
            cn = REGISTRY.get(name, {}).get('cn', name)
        except Exception:
            pass
        body = f"任务「{cn}」({name}) 执行失败，详情见任务运行记录。"
        from notification_router import send
        send('system_error', f"⚠️ 任务失败: {name}", body)
    except Exception:
        pass  # 通知失败绝不影响主流程


def _current_unhealthy_sources() -> List[str]:
    """返回当前明确处于超时/熔断状态的外部源；空列表不等于外部源故障。"""
    bad_srcs = []
    try:
        import datahub
        bad_srcs.extend(datahub.unhealthy_sources())
    except Exception:
        pass
    try:
        from data.sources.pywencai import breaker_open as _pw_break
        if _pw_break():
            bad_srcs.append('问财熔断')
    except Exception:
        pass
    return list(dict.fromkeys(str(src) for src in bad_srcs if src))


def _notify_data_unavailable(name: str, detail: str = '', *, source: str = ''):
    """全靠外部数据的任务因数据源不可用/超时而结束 → 推一条平和提示(非告警, 不带 traceback)。
    按用户要求:"外部接口失败了就提示, 然后任务结束"。同任务 2h 内限一条(复用告警限频表)。"""
    try:
        now = time.time()
        if now - _ERR_NOTIFY_LAST.get(name, 0) < _ERR_NOTIFY_COOLDOWN:
            return
        _ERR_NOTIFY_LAST[name] = now
        cn = name
        try:
            from automation_config import REGISTRY
            cn = REGISTRY.get(name, {}).get('cn', name)
        except Exception:
            pass
        # 具体到源:列出当前卡死/冷却中的外部源(datahub _route 各源 + 问财熔断),
        # 让通知不只是笼统的"数据源暂不可用"。
        bad_srcs = [source] if source else _current_unhealthy_sources()
        src_line = (f"\n数据源：{', '.join(bad_srcs)}" if bad_srcs
                    else "\n具体数据源尚未定位，请查看任务日志。")
        title_hint = f" ({bad_srcs[0].split(':')[0].split('×')[0]})" if bad_srcs else ""
        body = (f"任务「{cn}」({name})\n"
                f"{detail}\n"
                f"本次因必需数据暂不可用跳过，下个周期重试。{src_line}")
        from notification_router import send
        send('report', f"📡 数据源暂不可用: {cn}{title_hint}", body)
    except Exception:
        pass


def _notify_dependency_wait(name: str, dependency: str, detail: str = ''):
    """依赖等待超限是编排降级，不伪装成子任务执行失败或数据源故障。"""
    try:
        now = time.time()
        cooldown_key = f'dependency:{dependency}'
        if now - _ERR_NOTIFY_LAST.get(cooldown_key, 0) < _ERR_NOTIFY_COOLDOWN:
            return
        _ERR_NOTIFY_LAST[cooldown_key] = now
        cn = name
        dep_cn = dependency
        try:
            from automation_config import REGISTRY
            cn = REGISTRY.get(name, {}).get('cn', name)
            dep_cn = REGISTRY.get(dependency, {}).get('cn', dependency)
        except Exception:
            pass
        body = (f"任务「{cn}」({name}) 尚未进入执行阶段；它等待的上游"
                f"「{dep_cn}」({dependency}) 未在依赖窗口内完成。"
                f"{(' ' + detail) if detail else ''}\n"
                "本次按依赖未就绪记为 skipped，不算子任务异常；上游恢复后下个周期重试。")
        from notification_router import send
        send('report', f"⏳ 上游任务未就绪: {cn}", body)
    except Exception:
        pass


def _notify_execution_timeout(name: str, elapsed: float, timeout: int):
    """Only the failing task can attribute its own timeout to a data source."""
    try:
        now = time.time()
        if now - _ERR_NOTIFY_LAST.get(name, 0) < _ERR_NOTIFY_COOLDOWN:
            return
        _ERR_NOTIFY_LAST[name] = now
        cn = name
        try:
            from automation_config import REGISTRY
            cn = REGISTRY.get(name, {}).get('cn', name)
        except Exception:
            pass
        from notification_router import send
        minutes = timeout / 60
        if name == 'wf_weekly_backtest':
            send('system_error', '周末回测超时',
                 f'周末回测运行超过 {minutes:g} 分钟，本次未生成报告。')
        else:
            send('system_error', f'任务超时｜{cn}',
                 f'{cn}运行超过 {minutes:g} 分钟，本次执行已停止。')
    except Exception:
        pass


# ─── 任务运行时长追踪 + deadman switch (2026-06-15, 06-17 调方案) ─────────────
# 背景:6/14 夜里 pywencai 卡死, 整个线程池被 6 个僵尸任务堵满, 调度器主线程还活着
#       但 supervisor 看 PID 在不重启 → 09:45 选股没跑。
# 方案(06-17 改):
#   软超时 SOFT_DEADLINE_SEC(默认 30min): 只打 ⚠️, 不杀进程。
#     原始方案 30 分钟就 hard exit 整个 jobs_hub, 连带杀其它正在跑的任务 → 选股/回测
#     这种本身就慢的任务(InStock 取因子 + 大量 K 线)会反复被误杀, 永远出不来结果。
#   硬超时 HARD_DEADLINE_SEC(默认 90min): 任意单任务超这个时间 → os._exit, 真正失控才杀。
#   僵尸检测:thread pool 全部 6 slot 都被超软超时的任务占据 → 也 os._exit(真僵尸)。
_TASK_START_TS: Dict[str, float] = {}                     # task name -> 开始时间戳
_TASK_ALERTED: 'set[tuple[str, float]]' = set()           # 已告警过的 (name, ts), 防刷屏
_TASK_LOCK = threading.Lock()
_TASK_WAITING_ON: Dict[str, str] = {}                     # 子任务当前等待的上游
_TASK_CANCEL_EVENTS: Dict[str, threading.Event] = {}      # 外层超时通知内部 barrier 收尾
import os as _os
SOFT_DEADLINE_SEC = int(_os.environ.get('JOBS_HUB_TASK_DEADLINE_SEC', '1800'))   # 默认 30min: 软告警
HARD_DEADLINE_SEC = int(_os.environ.get('JOBS_HUB_TASK_HARD_DEADLINE_SEC',
                                        str(SOFT_DEADLINE_SEC * 3)))             # 默认 90min: 硬杀
# 兼容旧变量名(配置 / 文档引用过 TASK_DEADLINE_SEC, 不破坏)
TASK_DEADLINE_SEC = SOFT_DEADLINE_SEC

# ─── 全局任务硬超时: 每个可变任务在可终止子进程中执行 ──────────────────────
# 超时先发协作取消信号，宽限期后 terminate/kill；返回前保证子进程不再存活，
# 避免旧线程在任务已标记失败后继续写数据库或占满调度线程池。
#
# 配置默认每任务 10 分钟(_DEFAULT_TASK_TIMEOUT), 慢任务用 _TASK_HARD_TIMEOUTS 单独
# 调高(rag_ingest / daily_backtest 等)。可通过 env JOBS_HUB_DEFAULT_TASK_TIMEOUT 覆盖。
_DEFAULT_TASK_TIMEOUT = int(_os.environ.get('JOBS_HUB_DEFAULT_TASK_TIMEOUT', '600'))   # 10 分钟
_TASK_HARD_TIMEOUTS: Dict[str, int] = {
    # 慢任务的专属超时(秒)
    'rag_ingest':                3600,   # 嵌入入库 ~13 分钟历史值, 给 1 小时
    'daily_backtest':            3600,   # 历史回测
    'wf_weekly_backtest':        1500,   # 周末策略回测与组合对照
    'strategy_policy_weekly':     600,   # 一次有界 LLM + 策略政策校验
    'factor_collection':         1200,
    # 估值有内部 480s/120s 预算；外层还需容纳主数据、行情、财务和入库收尾。
    'research_data_sync':        1200,
    'research_data_sync_retry':   900,
    'research_data_sync_premarket_retry': 600,
    'kline_prefetch':            2700,   # 焐 raw+qfq 两套 K线 + 因子/海选;源况差实测 K线段 33min(7-2),
                                         # 1800→2700 给足;任务内另有循环截止(预算剩5min干净收尾,不靠切断)
    'revision_replay':           720,    # bounded overnight evidence replay
    'mx_daily_analysis':         1500,   # LLM 慢
    'mx_selection_review':       1500,
    'iwencai_openapi_shadow_premarket': 240,
    'iwencai_openapi_shadow':    240,
    'iwencai_openapi_shadow_afternoon': 240,
    'iwencai_openapi_shadow_postclose': 240,
    'sector_rotation':           900,    # 📈 题材轮动雷达:智策多 agent LLM 分析,给 15 分钟
    'overnight_strategy':        2400,   # 隔夜大批 AI 分析
    'announcement_scan':         1500,   # 三合一(解禁+公告+研报,2026-06-24),含多次 LLM
    'strategy_prefetch':          240,   # 五组逐进程隔离；4×45s+主力20s+收尾，整体硬上限
    'strategy_prefetch_retry':    240,   # 同顺序独立补缓存；不与09:45本地主链长期重叠
    'unified_selection':         1800,   # 本地多赛道选股 + 正式TOP5红蓝参考
    'morning_portfolio':         900,
    'intraday_decision_monitor': 180,
    'closing_trade_plans':       180,
    'afternoon_portfolio':       900,
    'portfolio_indicator_snapshot': 1200,
    'selection_debate':          900,
    'fund_valuation_signal':     300,    # 6 个指数, 5 分钟够
    'fund_dca_reminder':         300,
    'fund_premarket':            900,    # E 合并:定投提醒(300) + 估值分位(300),串行给足
    'fund_target_check':         600,
    'research_calendar_refresh': 1200,
    'fund_nav_refresh':          900,
    'fund_evening':              1200,   # B 合并:净值入库(900) + 止盈检查,串行给足
    'weekend_portfolio':         5400,   # F 合并:压力AI(快) + 周报(run_once 深度批量,筛选后排 ETF+Top-N 个股,
                                         # 默认 Top-20,见 PORTFOLIO_DEEP_TOP_N)。5400s 给降级日(每股~300s)足量头量(2026-06-28)
    'eod_outcomes':             1800,    # 三段后验闭环；18:50 起仍须在 20:45 前完成
}
def _run_with_log(name, func, *a, **kw):
    """Run task in thread pool and log result (module-level, usable by _wrap)。

    1. 进 / 出 / 失败时都在 stdout 打一行带耗时的标识, 方便 grep 出某任务的执行窗口。
    2. 套可终止子进程硬超时(_DEFAULT_TASK_TIMEOUT, 慢任务单独覆盖)。
    3. 异常 → 记 job_runs(带 traceback 尾) + 推 alert 告警(限频)。
    """
    t0 = time.time()
    pool_busy = len(_TASK_START_TS) + 1
    timeout = _TASK_HARD_TIMEOUTS.get(name, _DEFAULT_TASK_TIMEOUT)
    print(f'[jobs_hub] ▶ {name} 开始 (active={pool_busy}, 超时{timeout}s)', flush=True)
    cancel_event = threading.Event()
    with _TASK_LOCK:
        if name in {'daily_backtest', 'losna_research'} and name in _TASK_START_TS:
            return {'status': 'skipped', 'error': 'already_running'}
        _TASK_START_TS[name] = t0
        _TASK_CANCEL_EVENTS[name] = cancel_event
        _TASK_WAITING_ON.pop(name, None)
    try:
        from jobs.isolated_runtime import run_isolated_task

        isolated = run_isolated_task(
            name, func, tuple(a), dict(kw), timeout_seconds=timeout,
            cancel_grace_seconds=15,
        )
        elapsed = time.time() - t0
        if isolated.get('status') in {'timeout', 'deadline_exceeded'}:
            waiting_on = str(isolated.get('waiting_on') or '')
            if waiting_on:
                msg = f'dependency {waiting_on} not ready before task deadline'
                print(f'[jobs_hub] ⏭️ {name} 依赖等待超时: {waiting_on}', flush=True)
                _log_run(name, 'skipped', error=msg,
                         started_at=datetime.fromtimestamp(t0).astimezone().isoformat(),
                         finished_at=datetime.now().astimezone().isoformat(), notify=False)
                _notify_dependency_wait(name, waiting_on, msg)
                return {'status': 'skipped', 'error': msg}
            msg = f'execution_timeout: exceeded {timeout}s; child_terminated=true'
            print(f'[jobs_hub] ⏱️ {name} 执行阶段超时 '
                  f'(耗时 {elapsed:.1f}s, 阈值 {timeout}s)', flush=True)
            _log_run(name, 'error', error=msg,
                     started_at=datetime.fromtimestamp(t0).astimezone().isoformat(),
                     finished_at=datetime.now().astimezone().isoformat(), notify=False)
            _notify_execution_timeout(name, elapsed, timeout)
            return {'status': 'timeout', 'error': msg}
        if isolated.get('status') == 'error':
            category = str(isolated.get('error_category') or 'execution_failed')[:80]
            reason = str(isolated.get('error_message') or '')[:240]
            suffix = f':{reason}' if reason else ''
            print(f'[jobs_hub] ❌ {name} 失败 (耗时 {elapsed:.1f}s): '
                  f'{category}{suffix}', flush=True)
            msg = f'isolated_task_failed:{category}{suffix}'
            _log_run(name, 'error', error=msg,
                     started_at=datetime.fromtimestamp(t0).astimezone().isoformat(),
                     finished_at=datetime.now().astimezone().isoformat(), notify=False)
            _notify_task_error(name)
            return {'status': 'error', 'error': msg}
        outcome = isolated.get('outcome') or _latest_job_run_since(
            name, datetime.fromtimestamp(t0).astimezone().isoformat()
        )
        outcome = scheduled_outcome({'job_name': name, **(outcome or {'status': 'success'})})
        status = outcome['status']
        detail = str(outcome.get('error') or '')
        if status in {'error', 'failed', 'timeout', 'interrupted'}:
            print(f'[jobs_hub] ⚠️ {name} 已降级收尾 (耗时 {elapsed:.1f}s): '
                  f'{detail[:120]}', flush=True)
        elif status == 'skipped':
            print(f'[jobs_hub] ⏭️ {name} 已跳过 (耗时 {elapsed:.1f}s): '
                  f'{detail[:120]}', flush=True)
        elif status in {'partial', 'degraded'} or detail.lower().startswith('degraded'):
            print(f'[jobs_hub] ⚠️ {name} 降级完成 (耗时 {elapsed:.1f}s): '
                  f'{detail[:120]}', flush=True)
        else:
            print(f'[jobs_hub] ✅ {name} 完成 (耗时 {elapsed:.1f}s)', flush=True)
        return outcome
    except Exception as e:
        elapsed = time.time() - t0
        print(f'[jobs_hub] ❌ {name} 失败 (耗时 {elapsed:.1f}s): '
              f'{type(e).__name__}: {str(e)[:120]}', flush=True)
        msg = f'task_runtime_failed:{type(e).__name__}'
        _log_run(name, 'error', error=msg,
                 started_at=datetime.fromtimestamp(t0).astimezone().isoformat(),
                 finished_at=datetime.now().astimezone().isoformat(), notify=False)
        _notify_task_error(name)
        return {'status': 'error', 'error': msg}
    finally:
        with _TASK_LOCK:
            _TASK_START_TS.pop(name, None)
            _TASK_WAITING_ON.pop(name, None)
            if _TASK_CANCEL_EVENTS.get(name) is cancel_event:
                _TASK_CANCEL_EVENTS.pop(name, None)


def _job_dependencies(name: str) -> tuple:
    """任务依赖声明统一来自 automation_config，供 Web/Agent 和调度器共享。"""
    try:
        from automation_config import REGISTRY
        deps = REGISTRY.get(name, {}).get('depends_on') or ()
        if isinstance(deps, str):
            deps = (deps,)
        return tuple(str(dep) for dep in deps if dep)
    except Exception:
        return ()


def _dependency_state(dependency: str) -> Dict:
    """判断一个上游今天是否已满足；成功产物优先于之后的失败重跑。"""
    try:
        from automation_config import is_enabled
        if not is_enabled(dependency):
            return {'state': 'ready', 'dependency': dependency, 'reason': 'disabled'}
    except Exception:
        pass
    try:
        latest = _latest_job_run_today(dependency, prefer_success=True)
        if dependency_satisfied(latest):
            return {'state': 'ready', 'dependency': dependency, 'run': latest}
        with _TASK_LOCK:
            running = dependency in _TASK_START_TS
        if running:
            return {'state': 'pending', 'dependency': dependency, 'reason': 'running'}
        if latest:
            return {
                'state': 'blocked', 'dependency': dependency,
                'reason': latest.get('status'), 'run': latest,
            }
        return {'state': 'pending', 'dependency': dependency, 'reason': 'not_started'}
    except Exception as exc:
        # 依赖观测库不可用时 fail-open；任务内部 barrier 仍会做最后一道检查。
        return {
            'state': 'ready', 'dependency': dependency,
            'reason': f'state_unavailable:{type(exc).__name__}',
        }


def _dependency_decision(name: str) -> Dict:
    deps = _job_dependencies(name)
    states = [_dependency_state(dep) for dep in deps]
    blocked = [state for state in states if state['state'] == 'blocked']
    pending = [state for state in states if state['state'] == 'pending']
    if blocked:
        return {'state': 'blocked', 'dependencies': deps, 'details': blocked}
    if pending:
        return {'state': 'pending', 'dependencies': deps, 'details': pending}
    return {'state': 'ready', 'dependencies': deps, 'details': states}


def _dependency_wait_seconds(name: str = '') -> int:
    """worker 外 deferred 的最长窗口；沿用既有 KLINE_PREFETCH_WAIT_SEC 配置。"""
    raw = None
    if name:
        try:
            from automation_config import REGISTRY
            raw = REGISTRY.get(name, {}).get('dependency_wait_sec')
        except Exception:
            pass
    if raw is None:
        raw = os.getenv('JOB_DEPENDENCY_WAIT_SEC',
                        os.getenv('KLINE_PREFETCH_WAIT_SEC', '2700'))
    try:
        return max(60, int(raw))
    except (TypeError, ValueError):
        return 2700


class _JobsHub:
    def __init__(self):
        self._registered: List[Dict] = []
        self._thread: Optional[threading.Thread] = None
        self._running = False
        # Each scheduled job owns an isolated Python process. Keep overlapping
        # warehouse/portfolio work bounded on small hosts; the loop stays free.
        self._executor = concurrent.futures.ThreadPoolExecutor(max_workers=2)
        # Agent/Web 手动任务走独立持久队列。默认单 worker，避免与盘中/盘后自动任务
        # 同时猛烈拉外部数据；可用 MANUAL_TASK_WORKERS=1..2 调整。
        try:
            manual_workers = max(1, min(int(os.getenv('MANUAL_TASK_WORKERS', '1')), 2))
        except (TypeError, ValueError):
            manual_workers = 1
        self._manual_worker_count = manual_workers
        self._manual_executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=manual_workers, thread_name_prefix='manual-task')
        self._manual_futures = set()
        self._manual_worker_id = f'jobs_hub:{os.getpid()}'
        # 定时子任务等待依赖时先放这里，不提交 worker、不消耗自身执行超时。
        self._deferred: Dict[str, Dict] = {}

    def register(self, name: str, when: str, func: Callable, *args, **kwargs):
        """注册定时任务

        when: 'HH:MM' 每日时间，或 'every:N:minutes' 间隔
        """
        wrapped = self._wrap(name, func)
        if when.startswith('every:'):
            _, n, unit = when.split(':')
            unit_method = getattr(schedule.every(int(n)), unit, None)
            if unit_method is None:
                raise ValueError(f'unsupported unit: {unit}')
            job = unit_method.do(wrapped, *args, **kwargs)
        else:
            # TZ=Asia/Shanghai 已设，schedule 内部用 datetime.now() 即 CST，直接传
            job = schedule.every().day.at(when).do(wrapped, *args, **kwargs)
        self._registered.append({
            'name': name, 'when': when, 'job': job,
            'func': func, 'args': args, 'kwargs': kwargs,
        })

    def _wrap(self, name: str, func: Callable):
        """包装任务函数为异步执行，不阻塞调度线程。
        2026-06-12:在唯一调度入口加开关闸门 —— 凡在 automation_config.REGISTRY 里登记的任务,
        开关关闭则静默跳过(不进线程池、不刷日志,避免 30min 级任务刷屏);未登记的任务照常运行;
        开关系统异常 → 照常运行(绝不因配置层故障误杀定时任务)。这样 webui 的开关对核心任务真正生效。"""
        def runner(*a, **kw):
            if name == 'intraday_decision_monitor':
                # 午休和盘外不为每次轮询启动独立进程。子进程仍要重新核验时段与交易日。
                from jobs.intraday_decision_monitor import trading_session
                if not trading_session():
                    return
            try:
                from automation_config import is_enabled, REGISTRY
                if name in REGISTRY and not is_enabled(name):
                    return
            except Exception:
                pass
            decision = _dependency_decision(name)
            if decision['state'] == 'pending':
                if name not in self._deferred:
                    now = time.time()
                    self._deferred[name] = {
                        'name': name, 'func': func, 'args': a, 'kwargs': kw,
                        'scheduled_at': datetime.now().astimezone().isoformat(),
                        'created_ts': now,
                        'deadline_ts': now + _dependency_wait_seconds(name),
                        'dependencies': decision['dependencies'],
                    }
                    waiting = ','.join(
                        state['dependency'] for state in decision['details'])
                    print(f'[jobs_hub] ⏸️ {name} 等待依赖 {waiting}，'
                          '已 deferred(不占 worker)', flush=True)
                return
            if decision['state'] == 'blocked':
                details = '; '.join(
                    f"{state['dependency']}={state.get('reason')}"
                    for state in decision['details'])
                now_iso = datetime.now().astimezone().isoformat()
                _log_run(name, 'skipped', error=f'dependency_failed: {details}',
                         started_at=now_iso, finished_at=now_iso, notify=False)
                print(f'[jobs_hub] ⏭️ {name} 上游未成功，按 skipped 收尾: {details}',
                      flush=True)
                return
            try:
                self._executor.submit(_run_with_log, name, func, *a, **kw)
            except Exception as e:
                _log_run(name, 'error', error=f'提交线程池失败: {e}')
        return runner


    def list_jobs(self) -> List[Dict]:
        return [{'name': j['name'], 'when': j['when'],
                 'next_run': str(j['job'].next_run),
                 'depends_on': list(_job_dependencies(j['name'])),
                 'deferred': j['name'] in self._deferred}
                for j in self._registered]

    def list_recent_runs(self, limit: int = 50) -> List[Dict]:
        conn = db_connect(_SNAPSHOT_DB_PATH)
        cur = conn.cursor()
        cur.execute('''
            SELECT job_name, started_at, finished_at, status, error
            FROM job_runs ORDER BY id DESC LIMIT ?
        ''', (limit,))
        rows = cur.fetchall()
        conn.close()
        return [
            {'job_name': r[0], 'started_at': r[1], 'finished_at': r[2],
             'status': r[3], 'error': r[4]} for r in rows
        ]

    def _poll_manual_tasks(self):
        """从 PostgreSQL 原子领取 Agent/Web 任务并交给专用 worker。"""
        self._manual_futures = {f for f in self._manual_futures if not f.done()}
        capacity = self._manual_worker_count - len(self._manual_futures)
        if capacity <= 0:
            return
        from jobs.task_control import (
            claim_next_task, execute_claimed_task, requeue_claimed_task,
        )
        for _ in range(capacity):
            run = claim_next_task(self._manual_worker_id)
            if not run:
                break
            try:
                future = self._manual_executor.submit(
                    execute_claimed_task, run, _run_with_log)
                self._manual_futures.add(future)
                print(f'[jobs_hub] ▶ 手动任务已领取: {run["task_name"]} '
                      f'run_id={run["run_id"][:8]} attempt={run.get("attempts")}', flush=True)
            except Exception as exc:
                requeue_claimed_task(run, f'提交 worker 失败: {exc}')
                raise

    def _poll_deferred_tasks(self):
        """依赖完成后再提交定时子任务；等待期间完全不占 6 个业务 worker。"""
        for name, item in list(self._deferred.items()):
            decision = _dependency_decision(name)
            if decision['state'] == 'ready':
                self._deferred.pop(name, None)
                waited = time.time() - item['created_ts']
                print(f'[jobs_hub] ▶ {name} 依赖已满足，deferred {waited:.0f}s 后提交',
                      flush=True)
                try:
                    self._executor.submit(
                        _run_with_log, name, item['func'],
                        *item['args'], **item['kwargs'])
                except Exception as exc:
                    _log_run(name, 'error', error=f'依赖满足后提交线程池失败: {exc}')
                continue
            if decision['state'] == 'blocked':
                self._deferred.pop(name, None)
                details = '; '.join(
                    f"{state['dependency']}={state.get('reason')}"
                    for state in decision['details'])
                _log_run(
                    name, 'skipped', error=f'dependency_failed: {details}',
                    started_at=item['scheduled_at'],
                    finished_at=datetime.now().astimezone().isoformat(),
                    notify=False)
                print(f'[jobs_hub] ⏭️ {name} deferred 结束，上游未成功: {details}',
                      flush=True)
                continue
            if time.time() >= item['deadline_ts']:
                self._deferred.pop(name, None)
                dependencies = ','.join(item['dependencies'])
                waited = time.time() - item['created_ts']
                _log_run(
                    name, 'skipped',
                    error=f'dependency_wait_timeout: {dependencies}; waited={waited:.0f}s',
                    started_at=item['scheduled_at'],
                    finished_at=datetime.now().astimezone().isoformat(),
                    notify=False)
                dependency = item['dependencies'][0] if item['dependencies'] else 'unknown'
                _notify_dependency_wait(
                    name, dependency, f'调度器已等待 {waited:.0f}s。')
                print(f'[jobs_hub] ⏳ {name} deferred 等待 {dependencies} 超限，'
                      '按 skipped 收尾', flush=True)

    def _recover_due_dependencies(self):
        """重启后只恢复仍在依赖窗口内的链，不做无边界的历史任务补跑。"""
        now = datetime.now().astimezone()
        for item in self._registered:
            name = item['name']
            if not _job_dependencies(name) or name in self._deferred:
                continue
            when = str(item.get('when') or '')
            try:
                hour, minute = (int(part) for part in when.split(':', 1))
                scheduled = now.replace(
                    hour=hour, minute=minute, second=0, microsecond=0)
            except (TypeError, ValueError):
                continue
            if now < scheduled:
                continue
            if (now - scheduled).total_seconds() > _dependency_wait_seconds(name):
                continue
            try:
                if _latest_job_run_today(name):
                    continue
            except Exception:
                pass
            print(f'[jobs_hub] ↻ 恢复今日依赖链: {name} '
                  f'(计划 {when}, 重启于 {now.strftime("%H:%M:%S")})', flush=True)
            self._wrap(name, item['func'])(*item['args'], **item['kwargs'])

    def start(self):
        if self._running:
            return
        self._running = True
        self._recover_due_dependencies()

        def _loop():
            last_manual_poll = 0.0
            consecutive_errors = 0
            last_error_log = 0.0
            while self._running:
                try:
                    schedule.run_pending()
                    self._poll_deferred_tasks()
                    now = time.monotonic()
                    if now - last_manual_poll >= 2:
                        self._poll_manual_tasks()
                        last_manual_poll = now
                except Exception as e:
                    consecutive_errors += 1
                    now_wall = time.time()
                    if consecutive_errors == 1 or now_wall - last_error_log >= 60:
                        print(f'[jobs_hub] 调度依赖暂不可用，{min(30, 2 ** min(consecutive_errors - 1, 5))}s 后重试: '
                              f'{type(e).__name__}: {str(e)[:180]}', flush=True)
                        last_error_log = now_wall
                    time.sleep(min(30, 2 ** min(consecutive_errors - 1, 5)))
                    continue
                if consecutive_errors:
                    print(f'[jobs_hub] ✅ 调度依赖已恢复（连续失败 {consecutive_errors} 次）',
                          flush=True)
                    consecutive_errors = 0
                time.sleep(1)

        self._thread = threading.Thread(target=_loop, daemon=True)
        self._thread.start()

        # ⭐ deadman switch(06-17 改方案):
        #   - 软超时 > SOFT_DEADLINE_SEC: 每个 (name, ts) 只打一次 ⚠️ + 记 job_runs, 不杀进程
        #     (任务可能本身就慢, 如 InStock 取因子, 让它继续跑完)
        #   - 硬超时 > HARD_DEADLINE_SEC 任一任务: 真失控, 整体退出由 supervisor 拉起
        #   - 僵尸: 线程池所有 slot 都超软超时 → 进程死锁, 也整体退出
        def _deadman():
            pool_size = self._executor._max_workers
            while self._running:
                try:
                    now = time.time()
                    new_alerts = []      # 本轮新增的软告警(去重)
                    over_soft = []       # 当前所有超软超时的任务
                    over_hard = []       # 当前所有超硬超时的任务
                    with _TASK_LOCK:
                        for n, ts in list(_TASK_START_TS.items()):
                            age = now - ts
                            # ⭐ 软阈值按任务取大(2026-07-02):专属预算 > 全局 30min 的任务
                            # (daily_backtest 3600 / kline_prefetch 2700 / rag_ingest 3600),
                            # 在自己预算内跑着不算异常 —— 此前 daily_backtest 跑到 30min 就被
                            # 推"⚠️任务异常"吓人告警(soft→_log_run('error') 自动推),纯误报。
                            _soft_n = max(SOFT_DEADLINE_SEC, _TASK_HARD_TIMEOUTS.get(n, 0))
                            if age > _soft_n:
                                over_soft.append((n, ts, int(age)))
                                if (n, ts) not in _TASK_ALERTED:
                                    new_alerts.append((n, int(age)))
                                    _TASK_ALERTED.add((n, ts))
                            if age > HARD_DEADLINE_SEC:
                                over_hard.append((n, int(age)))
                        # 清理已结束任务的告警记录, 防内存泄漏
                        live = {(n, ts) for n, ts in _TASK_START_TS.items()}
                        _TASK_ALERTED.intersection_update(live)

                    # 软告警: 每任务只打一次 ⚠️, 不杀
                    if new_alerts:
                        msg = ', '.join(f'{n}({d}s)' for n, d in new_alerts)
                        print(f'[jobs_hub] ⚠️ 任务超时但继续等 (>{SOFT_DEADLINE_SEC}s): {msg}',
                              flush=True)

                    # 硬超时: 任一任务 > HARD_DEADLINE_SEC, 整体退出
                    if over_hard:
                        msg = ', '.join(f'{n}({d}s)' for n, d in over_hard)
                        print(f'[jobs_hub] 💀 任务硬超时 (>{HARD_DEADLINE_SEC}s): {msg} — '
                              f'os._exit(99), supervisor 重启', flush=True)
                        try:
                            for n, d in over_hard:
                                _log_run(n, 'error', error=f'hard_timeout {d}s')
                        except Exception:
                            pass
                        _os._exit(99)

                    # 僵尸检测: 线程池满 + 所有 slot 都超软超时 → 真死锁
                    if len(over_soft) >= pool_size:
                        msg = ', '.join(f'{n}({d}s)' for n, ts, d in over_soft)
                        print(f'[jobs_hub] 💀 线程池({pool_size}) 全部任务都超时, 死锁判定 — '
                              f'os._exit(99), supervisor 重启: {msg}', flush=True)
                        try:
                            for n, ts, d in over_soft:
                                _log_run(n, 'error', error=f'pool_deadlock {d}s')
                        except Exception:
                            pass
                        _os._exit(99)
                except Exception as e:
                    print(f'[jobs_hub] deadman 线程异常: {e}', flush=True)
                time.sleep(30)
        threading.Thread(target=_deadman, name='jobs_hub-deadman', daemon=True).start()

    def stop(self):
        self._running = False
        try:
            self._manual_executor.shutdown(wait=False)
        except Exception:
            pass


hub = _JobsHub()


# ── 妙想(可选独立模块) ──
def mx_second_opinion():
    """妙想第二意见 — 独立可选,异常静默不影响主流程"""
    try:
        from jobs.mx_advisor import mx_second_opinion as _mx
        _mx()
    except Exception as e:
        print(f'[jobs_hub] mx_second_opinion 跳过(独立模块不可用): {e}')

def mx_daily_wrap():
    """妙想每日综述 — 独立可选,异常静默不影响主流程"""
    try:
        from jobs.mx_advisor import mx_daily_wrap as _mx
        _mx()
    except Exception as e:
        print(f'[jobs_hub] mx_daily_wrap 跳过(独立模块不可用): {e}')


# =============================================================================
# 新增预置任务 — 盘前预热 / 选股扫描 / 龙虎榜归档 / 周清理
# =============================================================================

def task_dragon_tiger_archive():
    """龙虎榜归档：每个交易日盘后拉取并存库（不做 AI 分析）"""
    job = 'dragon_tiger_archive'
    if _skip_if_not_trading(job):
        return
    started = datetime.now().isoformat()
    try:
        from longhubang_data import LonghubangDataFetcher
        from longhubang_db import get_longhubang_db
        today = datetime.now().strftime('%Y-%m-%d')
        fetcher = LonghubangDataFetcher()
        data = fetcher.get_longhubang_data(today) or []
        if not data:
            _log_run(job, 'skipped', error=f'no data for {today}',
                     started_at=started, finished_at=datetime.now().isoformat())
            return
        db = get_longhubang_db()
        saved = db.save_longhubang_data(data) if hasattr(db, 'save_longhubang_data') else 0
        _log_run(job, 'success', error=f'fetched={len(data)} saved={saved}',
                 started_at=started, finished_at=datetime.now().isoformat())
    except Exception as e:
        _log_run(job, 'error', error=str(e), started_at=started,
                 finished_at=datetime.now().isoformat())


_STRATEGY_TIMEOUT_POOL: Optional[concurrent.futures.ThreadPoolExecutor] = None


def _call_with_hard_timeout(label: str, fn: Callable, timeout: int = 120):
    """套硬超时调 fn() — 不论内部 pywencai/akshare/socket 如何卡死, timeout 秒后必抛 TimeoutError。
    背景: pywencai_safe 内部已 90s 超时, 但实测 unified_selection 仍出现单策略卡 30 分钟,
    可能是底层 socket/lock/线程池死锁绕开了内层超时。在调用层加外层 future timeout 兜底,
    任何"莫名卡"都被切断 → 5 大策略中坏掉一两个也不拖死整个选股流程。"""
    global _STRATEGY_TIMEOUT_POOL
    if _STRATEGY_TIMEOUT_POOL is None:
        _STRATEGY_TIMEOUT_POOL = concurrent.futures.ThreadPoolExecutor(
            max_workers=16, thread_name_prefix='strategy-timeout')   # 16:strategy_prefetch 串行10个,卡死的孤儿留池里,5 worker 会让后续排队成假超时
    fut = _STRATEGY_TIMEOUT_POOL.submit(fn)
    try:
        return fut.result(timeout=timeout)
    except concurrent.futures.TimeoutError:
        fut.cancel()
        raise TimeoutError(f'{label} 超时 {timeout}s (孤儿线程留给底层自然结束)')


def _run_strategy_scans() -> dict:
    """执行5大策略扫描，返回汇总结果。单个问财策略失败只记降级，不单独推告警。
    每个策略调用都套 120s 硬超时(外层兜底, 防底层卡死绕过内部超时)。"""
    results = {}
    # 09:45 只读盘前 strategy_prefetch 写的当日缓存；未命中不再第三次现调问财。
    import strategy_cache as _sc
    try:
        from low_price_bull_selector import LowPriceBullSelector
        ok, df, msg = _call_with_hard_timeout(
            '低价擒牛',
            lambda: _sc.cached('低价擒牛',
                               lambda: LowPriceBullSelector().get_low_price_stocks(top_n=5),
                               cache_only=True),
            timeout=120)
        results['低价擒牛'] = (ok, df, msg)
    except Exception as e:
        results['低价擒牛'] = (False, None, str(e))
    try:
        from small_cap_selector import SmallCapSelector
        ok, df, msg = _call_with_hard_timeout(
            '小市值',
            lambda: _sc.cached('小市值',
                               lambda: SmallCapSelector().get_small_cap_stocks(top_n=5),
                               cache_only=True),
            timeout=120)
        results['小市值'] = (ok, df, msg)
    except Exception as e:
        results['小市值'] = (False, None, str(e))
    try:
        from profit_growth_selector import ProfitGrowthSelector
        ok, df, msg = _call_with_hard_timeout(
            '净利增长',
            lambda: _sc.cached('净利增长',
                               lambda: ProfitGrowthSelector().get_profit_growth_stocks(top_n=5),
                               cache_only=True),
            timeout=120)
        results['净利增长'] = (ok, df, msg)
    except Exception as e:
        results['净利增长'] = (False, None, str(e))
    try:
        from value_stock_selector import ValueStockSelector
        ok, df, msg = _call_with_hard_timeout(
            '低估值',
            lambda: _sc.cached('低估值',
                               lambda: ValueStockSelector().get_value_stocks(top_n=5),
                               cache_only=True),
            timeout=120)
        results['低估值'] = (ok, df, msg)
    except Exception as e:
        results['低估值'] = (False, None, str(e))
    try:
        from main_force_selector import MainForceStockSelector
        def _do_main_force():
            mf = MainForceStockSelector()
            # 只读盘前 strategy_prefetch 写的当日缓存；缓存冷则该策略缺席，
            # 绝不在 09:45 选股高峰现拉问财。
            r_ok, r_df, r_msg = mf.get_main_force_stocks_cached(
                days_ago=5, use_cache=True, cache_only=True)
            if r_ok and r_df is not None and len(r_df) > 0:
                r_df = mf.get_top_stocks(r_df, top_n=5)
            elif _sc.load_failure('主力资金'):
                failure = _sc.load_failure('主力资金') or {}
                r_msg = (f"{r_msg};last_failure={failure.get('failure_code')}:"
                         f"{failure.get('detail')}")
            return r_ok, r_df, r_msg
        ok, df, msg = _call_with_hard_timeout('主力资金', _do_main_force, timeout=120)
        results['主力资金'] = (ok, df, msg)
    except Exception as e:
        results['主力资金'] = (False, None, str(e))

    total = sum(len(df) for _, df, _ in results.values() if df is not None and len(df) > 0)
    degraded = [name for name, (ok, df, _msg) in results.items()
                if not ok or df is None or len(df) == 0]
    if degraded:
        print(f'[unified_selection] 问财参考层局部降级: {"、".join(degraded)}；不影响本地主链',
              flush=True)
    return {'results': results, 'total': total}


def _format_strategy_results(results: dict) -> str:
    """把策略扫描结果拼成Markdown表格，包含实时行情"""
    # 收集所有选中股票代码
    all_codes = []
    code_to_strategies = {}  # code -> [策略名列表]
    for strategy, (ok, df, msg) in results.items():
        if ok and df is not None and len(df) > 0:
            for _, row in df.iterrows():
                code = next((row[c] for c in ['股票代码', 'code'] if c in row.index), '')
                if code and len(all_codes) < 20:  # 最多20只
                    if code not in code_to_strategies:
                        all_codes.append(code)
                    code_to_strategies.setdefault(code, []).append(strategy)

    if not all_codes:
        return '━━ 📊 盘前策略扫描 ━━━\n  所有策略均无候选'

    # 一次批量获取实时行情
    quotes = {}
    try:
        raw = datahub.quotes([c for c in all_codes])
        if raw:
            quotes = raw
    except Exception:
        pass

    lines = ['━━ 📊 盘前策略扫描 ━━━']
    # Markdown 表格头
    lines.append('| # | 策略 | 代码 | 名称 | 价格 | PE | PB | 涨跌% | 换手% | 市值 |')
    lines.append('|---|------|------|------|------|-----|-----|-------|-------|------|')

    idx = 0
    for strategy, (ok, df, msg) in results.items():
        if not ok or df is None or len(df) == 0:
            continue
        for _, row in df.iterrows():
            code = next((row[c] for c in ['股票代码', 'code'] if c in row.index), '')
            if not code or idx >= 15:
                continue
            # dataapi基础数据
            name = next((row[c] for c in ['股票简称', 'name'] if c in row.index), '')
            price = next((row[c] for c in ['股价', 'price'] if c in row.index), '')
            pe = next((row[c] for c in ['pe', 'PE'] if c in row.index), '')
            pb = next((row[c] for c in ['pb', 'PB'] if c in row.index), '')

            # 实时行情补充
            q = (quotes.get(code) or quotes.get(str(code)[-6:]) or {})
            change = q.get('change_pct', '')
            turnover = q.get('turnover_pct', '')
            mcap = q.get('mcap_yi', '')
            price = q.get('price', price)  # 用实时价覆盖
            pe = q.get('pe_ttm', pe)
            pb = q.get('pb', pb)

            price_s = f'{float(price):.2f}' if price else '-'
            pe_s = f'{float(pe):.1f}' if pe and float(pe) > 0 else '-'
            pb_s = f'{float(pb):.2f}' if pb and float(pb) > 0 else '-'
            change_s = f'{float(change):+.2f}%' if change else '-'
            turnover_s = f'{float(turnover):.2f}%' if turnover else '-'
            mcap_s = f'{float(mcap):.0f}亿' if mcap else '-'
            idx += 1
            # 策略标签缩写
            tag = strategy[:2]
            lines.append(f'| {idx} | {tag} | {code} | {name} | {price_s} | {pe_s} | {pb_s} | {change_s} | {turnover_s} | {mcap_s} |')
        if idx >= 15:
            break

    if idx == 0:
        lines.append('| - | - | - | 所有策略均无候选 | - | - | - | - | - | - |')

    return '\n'.join(lines)


def _format_wencai_reference_notification(results: dict, *, max_per_strategy: int = 3) -> str:
    """通知中有界展示五组问财参考；不可用也必须显式可见。"""
    lines = ['🌐 问财选股参考（仅供对照，不参与正式排名）']
    order = _WENCAI_REFERENCE_ORDER
    for strategy in order:
        ok, frame, message = (results or {}).get(strategy, (False, None, '未执行'))
        if not ok or frame is None or len(frame) == 0:
            detail = '盘前缓存缺失' if '缓存' in str(message or '') else '外部源暂不可用'
            lines.append(f'{strategy}: ⚠️ 暂不可用（{detail}）')
            continue
        picks = []
        for _, row in frame.head(max(0, int(max_per_strategy))).iterrows():
            raw_code = next(
                (row[key] for key in ('股票代码', 'code', 'symbol') if key in row.index), ''
            )
            code = ''.join(ch for ch in str(raw_code or '') if ch.isdigit())[-6:]
            if len(code) != 6:
                continue
            name = ''
            for key in ('股票简称', 'name', '名称'):
                if key not in row.index:
                    continue
                text = str(row[key]).strip()
                if text.lower() not in ('', 'nan', 'none', '<na>'):
                    name = text
                    break
            picks.append(f'{code} {name}'.strip())
        lines.append(f'{strategy}: ' + ('、'.join(picks) if picks else '（无命中）'))
    return '\n'.join(lines)


def _format_wencai_overlap_notification(comparison: dict, names: dict = None) -> str:
    """Only compare formal and Wencai when both source sets are complete."""
    available = (comparison or {}).get('availability') or {}
    pair = ((comparison or {}).get('pairwise') or {}).get('formal_wencai')
    if not available.get('wencai') or not isinstance(pair, dict):
        return '正式TOP15↔问财五组：问财不可用，无法比较'
    overlap = [str(code) for code in (pair.get('intersection') or [])]
    name_map = names or {}
    if not overlap:
        return '正式TOP15↔问财五组：0只重合（仅供参考）'
    shown = [f'{code} {name_map.get(code, "")}'.strip() for code in overlap[:5]]
    suffix = f' 等{len(overlap)}只' if len(overlap) > 5 else ''
    return '正式TOP15↔问财五组：' + '、'.join(shown) + suffix + '（仅供参考）'


def _format_selection_reference_summary(final_rows: list, top15_rows: list,
                                        results: dict, comparison: dict,
                                        names: dict = None, data_note: str = '',
                                        independent: dict = None,
                                        three_way: dict = None,
                                        compact_failures: bool = True,
                                        wencai_reference: dict = None) -> str:
    """09:45 QQ 的固定八行摘要，保证五组状态不会被路由截断。"""
    def _label(row):
        code = str(row.get('code') or row.get('symbol') or '')
        name = str(row.get('name') or (names or {}).get(code) or '')
        price = _safe_float(row.get('price'))
        return f'{code} {name}'.strip() + (f' ¥{price:.2f}' if price else '')

    lines = ['正式TOP5：' + ('、'.join(_label(row) for row in (final_rows or [])[:5]) or '未产出')]
    independent = independent or {}
    if independent.get('status') == 'ready':
        independent_rows = independent.get('top5') or []
        formal_codes = {str(row.get('code') or row.get('symbol') or '') for row in top15_rows or []}
        independent_codes = {str(row.get('symbol') or row.get('code') or '')
                             for row in independent.get('top15') or []}
        overlap_count = len(formal_codes & independent_codes)
        source_date = str(independent.get('market_as_of') or '未知')[:10]
        lines.append('独立量化TOP5（PIT底座截至' + source_date + '）：'
                     + ('、'.join(_label(row) for row in independent_rows[:5]) or '未产出')
                     + f'｜独立TOP15↔正式TOP15重合{overlap_count}只')
    else:
        lines.append('独立TOP5：⚠️不可用（' + str(independent.get('reason') or '必要输入不完整')[:35] + '）')
    if wencai_reference is not None:
        from selection.wencai_notification import format_reference_lines
        from notify.plain_language import plain_text
        count = int(wencai_reference.get('ready_groups') or 0)
        as_of = str(wencai_reference.get('market_as_of') or '')
        lines.append(f'正式TOP15：{len(top15_rows or [])}只｜问财OpenAPI试运行：{count}/5组已核验'
                     + (f'｜截至{as_of}' if as_of else '') + '（仅供参考）'
                     + (f'｜{data_note}' if data_note else ''))
        # Reserve all five group lines through the shared 8-line/900-char renderer.
        return '\n'.join([plain_text(line, 140) for line in lines]
                         + format_reference_lines(wencai_reference))
    overlap = _format_wencai_overlap_notification(three_way or {}, names)
    note = re.sub(r'\s+', ' ', str(data_note or '')).strip()
    lines.append(f'正式TOP15：{len(top15_rows or [])}只｜{overlap}' + (f'｜{note[:70]}' if note else ''))
    order = _WENCAI_REFERENCE_ORDER
    failures = []
    for strategy in order:
        ok, frame, message = (results or {}).get(strategy, (False, None, '未执行'))
        if not ok or frame is None or len(frame) == 0:
            state = '缓存缺失' if '缓存' in str(message or '') else '外部源失败'
            if compact_failures:
                failures.append(f'{strategy}{state}')
            else:
                lines.append(f'问财参考·{strategy}：⚠️{state}（仅供参考）')
            continue
        picks = []
        for _, row in frame.head(3).iterrows():
            code = ''.join(ch for ch in str(next((row[k] for k in ('股票代码', 'code', 'symbol')
                                                  if k in row.index), '')) if ch.isdigit())[-6:]
            name = next((str(row[k]).strip() for k in ('股票简称', 'name', '名称')
                         if k in row.index and str(row[k]).strip().lower() not in ('', 'nan', 'none', '<na>')), '')
            if len(code) == 6:
                picks.append(f'{code} {name}'.strip())
        lines.append(f'问财参考·{strategy}：✅可用·' +
                     ('、'.join(picks) if picks else '无命中') + '（仅供参考）')
    if failures:
        lines.append(f'问财五组：{5-len(failures)}/5可用；'
                     + '、'.join(failures[:2])
                     + ('等失败详情见存档' if len(failures) > 2 else ''))
    return '\n'.join(lines[:8])


def _run_daily_signal_scan(mode: str, job_name: str):
    """通用 wrapper：调用 scripts/daily_signal_scan.py 的指定 mode

    用 subprocess 隔离调用，避免任务进程与脚本环境冲突
    """
    if _skip_if_not_trading(job_name):
        return
    started = datetime.now().isoformat()
    import subprocess
    project_dir = _bootstrap.ROOT
    script_path = os.path.join(project_dir, 'scripts', 'daily_signal_scan.py')
    env = os.environ.copy()
    env['PYTHONIOENCODING'] = 'utf-8'
    try:
        proc = subprocess.run(
            [sys.executable, script_path, mode],
            cwd=project_dir, env=env, capture_output=True, text=True, timeout=600,
            encoding='utf-8', errors='replace',
        )
        out = (proc.stdout or '') + '\n' + (proc.stderr or '')
        # returncode=0 但完全无输出 → 脚本可能静默崩溃/未产出,不当成功(避免"邮件没发也无告警")
        if proc.returncode == 0 and out.strip():
            status, tail = 'success', out[-500:]
        elif proc.returncode == 0:
            status, tail = 'error', f'returncode=0 but no output (mode={mode})'
        else:
            status, tail = 'error', (out[-500:] if out.strip() else f'returncode={proc.returncode}, no output')
        _log_run(job_name, status, error=tail, started_at=started,
                 finished_at=datetime.now().isoformat())
    except subprocess.TimeoutExpired:
        _log_run(job_name, 'error', error='timeout 600s',
                 started_at=started, finished_at=datetime.now().isoformat())
    except Exception as e:
        _log_run(job_name, 'error', error=str(e),
                 started_at=started, finished_at=datetime.now().isoformat())


def task_noon_report():
    """📊 午盘简报 — 12:00 推送邮件/Webhook"""
    _run_daily_signal_scan('noon_report', 'noon_report')


def task_morning_strategy():
    """📊 每日晨间市场报告（09:00，只推送一条通俗结论）。

    同 overnight_ai_strategy 原逻辑，更名为 morning_strategy，09:00 执行，
    新闻、龙虎榜等仍作为分析证据和网页详情，不再拆成多条即时通知。
    """
    job = 'morning_strategy'
    # 非交易日跳过(节假日感知,见 _is_trading_day)
    if _skip_if_not_trading(job):
        return

    started = datetime.now().isoformat()
    try:
        from datetime import timedelta
        # 找上个交易日(节假日感知:回退到最近的交易日,跳过周末+法定假日)
        yesterday = datetime.now() - timedelta(days=1)
        for _ in range(15):  # 最多回退 15 天(覆盖春节/国庆长假),兜底防死循环
            if _is_trading_day(yesterday):
                break
            yesterday -= timedelta(days=1)
        lookback_date = yesterday.strftime('%Y-%m-%d')

        # ─── 1. 龙虎榜数据（昨日） — 增强版 ───
        dragon_tiger_summary = '（无数据）'
        try:
            dt_data = datahub.dragon_tiger_detail(lookback_date)
            if dt_data:
                # AI prompt 用简版摘要
                lines = []
                for row in dt_data[:15]:
                    code = row.get('SECURITY_CODE', '')
                    name = row.get('SECURITY_NAME_ABBR', '')[:8]
                    net = (row.get('BILLBOARD_NET_AMT') or 0) / 10000
                    chg = round(float(row.get('CHANGE_RATE') or 0), 2)
                    if abs(net) > 100:
                        lines.append(f'  {code} {name} 净{net:.0f}万 涨{chg}%')
                dragon_tiger_summary = '\n'.join(lines) if lines else '（无数据）'

        except Exception as e:
            dragon_tiger_summary = f'(拉取失败: {e})'

        # Overseas closes are informational and use provider dates.
        import requests
        import config as market_config
        from analysis.morning_strategy_report import format_us_daily_reference
        from data.fred_economic_data import eastmoney_sp500_close, us_index_closes
        from zoneinfo import ZoneInfo

        new_york_date = datetime.now(ZoneInfo('America/New_York')).date()
        tickers = {'%5EDJI': '道琼斯', '%5EGSPC': '标普500', '%5EIXIC': '纳斯达克'}
        lines, outcomes = {}, {}
        for ticker, name in tickers.items():
            try:
                response = requests.get(
                    f'https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?range=5d&interval=1d',
                    headers={'User-Agent': 'Mozilla/5.0'}, proxies=market_config.PROXIES,
                    timeout=(3, 4),
                )
                if response.status_code != 200:
                    outcomes[name] = f'yahoo_http_{response.status_code}'
                    continue
                result = response.json()['chart']['result'][0]
                line = format_us_daily_reference(name, result, as_of=new_york_date)
                if line:
                    lines[name] = line
                outcomes[name] = 'yahoo' if line else 'yahoo_close_unverified'
            except Exception as exc:
                outcomes[name] = f'yahoo_{type(exc).__name__}'
        yahoo_days = {line.split()[1].rstrip(':') for line in lines.values()}
        if len(lines) < len(tickers) or len(yahoo_days) > 1:
            try:
                for name, line in us_index_closes(new_york_date).items():
                    previous = lines.get(name)
                    if not previous or line.split()[1] > previous.split()[1]:
                        lines[name] = line
                        outcomes[name] = outcomes.get(name, 'yahoo_missing') + '+fred'
            except Exception as exc:
                print(f'[morning_strategy] FRED closes: {type(exc).__name__}')
        sp500 = lines.get('标普500', '')
        latest_us_close = max((line.split()[1] for line in lines.values()), default='')
        if not sp500 or sp500.split()[1] < latest_us_close:
            try:
                fallback = eastmoney_sp500_close(new_york_date)
                if fallback and (not sp500 or fallback.split()[1] > sp500.split()[1]):
                    lines['标普500'] = fallback
                    outcomes['标普500'] = 'eastmoney_daily_close'
            except Exception as exc:
                print(f'[morning_strategy] Eastmoney SPX: {type(exc).__name__}')
        us_summary = '\n'.join(lines[name] for name in tickers.values() if name in lines) or '（无数据）'
        try:
            prior = (get_indicator_snapshot('_morning_us_indices') or {}).get('last_verified_at', {})
            observed = datetime.now(_RUN_TIMEZONE).isoformat(timespec='seconds')
            save_indicator_snapshot('_morning_us_indices', {
                'observed_at': observed, 'outcomes': outcomes,
                'last_verified_at': {**prior, **{name: observed for name in lines}},
            })
        except Exception as exc:
            print(f'[morning_strategy] 外盘记录失败: {type(exc).__name__}')

        # ─── 3. 隔夜事实流 ───
        # CLS 加红电报走稳定源 ID、A 股双时间窗口和本地结构化标签；只给晨报补证据，
        # 不映射股票、不产生候选、不修改正式选股。抓取/存储失败时继续走原 market_news。
        news_summary = '（无数据）'
        premarket_news_meta = {'status': 'fallback', 'run_id': '', 'events': 0, 'warnings': []}
        try:
            from news_flow.premarket_facts import generate_premarket_facts
            # 本任务已通过 _skip_if_not_trading，显式传递报告日确认；研究 PIT
            # 日历在盘前只覆盖上一交易日也不应阻断事实流。
            _fact_result = generate_premarket_facts(
                datetime.now().strftime('%Y-%m-%d'), report_date_confirmed=True
            )
            _fact_brief = _fact_result.get('brief') or {}
            _fact_rows = _fact_brief.get('facts') or []
            premarket_news_meta = {
                'status': _fact_result.get('status', 'unknown'),
                'run_id': _fact_result.get('run_id', ''),
                'events': len(_fact_rows),
                'warnings': (_fact_result.get('warnings') or [])[:5],
            }
            if _fact_rows and _fact_brief.get('text'):
                news_summary = str(_fact_brief['text'])
        except Exception as e:
            premarket_news_meta = {
                'status': 'failed', 'run_id': '', 'events': 0,
                'warnings': [f'{type(e).__name__}: {str(e)[:120]}'],
            }
        if news_summary == '（无数据）':
            try:
                news = datahub.market_news(15)
                if news:
                    lines = []
                    for n in news[:10]:
                        title = (n.get('title') or n.get('content', ''))[:60]
                        t = n.get('time') or ''
                        lines.append(f'  [{t}] {title}')
                    news_summary = '\n'.join(lines)
                    premarket_news_meta['fallback_source'] = 'market_news'
            except Exception as e:
                news_summary = f'(拉取失败: {type(e).__name__})'

        # ─── 4. 当日强势股 + 题材热度榜（同花顺热点） ───
        hot_summary = '（无数据）'
        themes_summary = '（无数据）'
        try:
            from agent_tool_groups import _aggregate_hot_themes
            hot_df = datahub.hot_stocks(lookback_date)
            if hot_df is not None and hasattr(hot_df, 'empty') and not hot_df.empty:
                lines = []
                for _, r in hot_df.head(10).iterrows():
                    code = r.get('代码', r.get('code', ''))
                    name = r.get('名称', r.get('name', ''))
                    pct = r.get('涨幅%', r.get('zhangfu', 0))
                    reason = r.get('题材归因', r.get('reason', ''))[:50]
                    lines.append(f'  {code} {name} +{pct}% — {reason}')
                hot_summary = '\n'.join(lines)
                themes = _aggregate_hot_themes(hot_df, top_n=15)
                if themes:
                    themes_summary = '\n'.join(f"  {t['theme']} ({t['count']} 只)" for t in themes)
        except Exception as e:
            hot_summary = f'(拉取失败: {e})'

        # ─── 5c. A股大盘指数 + 板块强弱（原晨报 briefing 并入） ───
        cn_index_summary = '（无数据）'
        sector_summary = '（无数据）'
        # 09:02 的行情接口可能返回零值或昨收，尚无当日价格发现。
        # 不把它们输入方向判断，也不补写成 0.00%。
        from application.market_risk_notice import current_indices, index_lines, SHANGHAI
        cn_index_summary = '\n'.join(index_lines(current_indices(datetime.now(SHANGHAI), prior_close=True)))
        cn_index_summary += '\n盘前仅列已核收盘，开盘后确认方向。'
        sector_summary = '盘前数据未形成；开盘后确认'

        # ─── 5d. 持仓逐只扫描（共用 _scan_holdings_with_snapshot,零逐只接口）───
        # 仅供 AI 第8维研判;详细买卖列表已移至 10:05 早盘持仓分析推送
        hold_summary = '（无持仓扫描数据）'
        try:
            _scans = _scan_holdings_with_snapshot()
            _sell = sorted([s for s in _scans if s['sell_score'] > 0],
                           key=lambda x: x['sell_score'], reverse=True)[:5]
            _buy = [s for s in _scans if s['buy_signal']][:8]
            _hl = []
            if _sell:
                _hl.append('建议关注卖出: ' + '; '.join(
                    f"{s['name']}{s['code']}风险分{s['sell_score']}({'/'.join(s['sell_reasons'])}"
                    + (f",浮盈{s['pnl']}%" if s['pnl'] is not None else '') + ')' for s in _sell))
            if _buy:
                _hl.append('出现买点: ' + '; '.join(
                    f"{s['name']}{s['code']}({s['buy_reason']})" for s in _buy))
            # 仓位层(position_sizer):结构诊断+约束建议,连同市场环境一起喂给 AI
            try:
                from analysis.position_sizer import analyze as _ps_analyze, format_for_ai as _ps_fmt
                _regime = None
                try:
                    from analysis.strategy_genome import get_strategy_intelligence
                    _mk = get_strategy_intelligence(days=7).get('market', [])
                    _regime = next((m.get('market_regime') for m in _mk if m.get('market_regime')), None)
                except Exception:
                    pass
                _ps_text = _ps_fmt(_ps_analyze(_scans, regime=_regime))
                if _ps_text:
                    _hl.append(_ps_text)
            except Exception:
                pass
            if _hl:
                hold_summary = '\n'.join(_hl)
            elif _scans:
                hold_summary = f'扫描 {len(_scans)} 只持仓(盘后快照),无显著买卖信号'
        except Exception as e:
            hold_summary = f'(扫描失败: {e})'

        # ─── 5e. 昨日收益（原 08:50 morning_pnl 并入,只读 daily_pnl_snapshots,零接口） ───
        pnl_text = ''
        try:
            from portfolio.daily_pnl import get_pnl as _get_pnl
            _p = _get_pnl(lookback_date) or _get_pnl()
            pnl_day = str(_p['snap_date']) if _p else ''
            if pnl_day and pnl_day < datetime.now(_RUN_TIMEZONE).date().isoformat():
                from analysis.morning_strategy_report import format_previous_pnl
                pnl_text = format_previous_pnl(_p)
                baseline = get_indicator_snapshot('_fund_pnl_report', pnl_day) or {}
                if baseline.get('date') == pnl_day:
                    gained = int(_p.get('fund_fresh_count') or 0) - int(baseline.get('fresh') or 0)
                    if gained > 0:
                        pnl_text += f"｜比晚报多计入 {gained} 只基金"
        except Exception:
            pass
        if pnl_text:
            hold_summary = pnl_text + '\n' + hold_summary  # AI 也能看到昨日盈亏

        # ─── 6. 美国宏观面板（FRED API + Yahoo V8 fallback） ───
        fred_summary = '（无数据）'
        try:
            from fred_economic_data import get_fed_snapshot, format_snapshot
            snap = get_fed_snapshot()
            fred_summary = format_snapshot(snap)
        except Exception as e:
            fred_summary = f'(拉取失败: {e})'
        # ─── 7. 拼 prompt 调 AI 一次（优先走 prompt_manager 模板，便于运行时编辑） ───
        prompt_vars = {
            'lookback_date': lookback_date,
            'dragon_tiger_summary': dragon_tiger_summary,
            'us_summary': us_summary,
            'news_summary': news_summary,
            'hot_summary': hot_summary,
            'themes_summary': themes_summary,
            'fred_summary': fred_summary,
            'cn_index_summary': cn_index_summary,
            'sector_summary': sector_summary,
            'hold_summary': hold_summary,
        }
        try:
            from prompt_manager import render as _render_prompt
            # 兼容服务器数据库中尚未更新的旧模板参数，随后明确剔除整个北向段落，
            # 绝不让陈旧净流入值进入模型上下文。
            prompt = _render_prompt('overnight_strategy', north_summary='', **prompt_vars)
            prompt = re.sub(
                r'【4\.\s*北向资金[^】]*】.*?(?=【5\.|\Z)', '', prompt or '',
                flags=re.S,
            )
            # DB 里的旧模板(6维)没有 A股大盘/板块/持仓维度 → 运行时补齐,保证 AI 能看到
            if prompt and 'A股大盘指数' not in prompt:
                prompt += (
                    f"\n\n【补充数据维度】\n"
                    f"【7. A股大盘指数】\n{cn_index_summary}\n\n"
                    f"【7b. 行业板块强弱】\n{sector_summary}\n\n"
                    f"【8. 我的持仓技术扫描（含昨日盈亏/浮盈/破位/缠论信号）】\n{hold_summary}\n\n"
                    f"请在输出 JSON 中额外加四个字段: "
                    f"\"market_direction\"(只能是看涨/看跌/震荡); "
                    f"\"position_action\"(只能是加仓/减仓/不动); "
                    f"\"lazy_summary\"(不超过2句口语化操作要点); "
                    f"\"position_advice\"(针对第8维持仓逐只口语化建议:卖/减/留/可加+一句理由)。"
                )
        except Exception as _pme:
            print(f'[jobs_hub] prompt_manager render 失败，使用硬编码兜底: {_pme}')
            prompt = ''
        if not prompt:
            prompt = (
                f"你是一名 A 股策略分析师。请基于以下 7 类数据，判断今日涨跌和是否加减仓。\n\n"
                f"【1. 昨日 ({lookback_date}) 龙虎榜 TOP 15（按净买入排序）】\n{dragon_tiger_summary}\n\n"
                f"【2. 美股隔夜收盘】\n{us_summary}\n\n"
                f"【3. 隔夜国内新闻头条】\n{news_summary}\n\n"
                f"【4. 昨日强势股】\n{hot_summary}\n\n"
                f"【5. 题材热度】\n{themes_summary}\n\n"
                f"【6. 海外宏观】\n{fred_summary}\n\n"
                f"【7. A股大盘和板块】\n{cn_index_summary}\n{sector_summary}\n\n"
                f"【8. 我的持仓】\n{hold_summary}\n\n"
                f'请综合以上信息严格按 JSON 输出: '
                f'{{"market_direction": "看涨/看跌/震荡三选一", '
                f'"position_action": "加仓/减仓/不动三选一", '
                f'"lazy_summary": "不超过2句，只说涨跌和加减仓", '
                f'"open_strategy": "...", "external_impact": "...", '
                f'"hot_sectors": [...], "risk_warning": "...", '
                f'"candidate_stocks": [...], '
                f'"position_advice": "针对第8维持仓逐只口语化建议(卖/减/留/可加+一句理由)", "confidence": "高/中/低"}}'
            )
        prompt += (
            '\n\n【输出质量要求】只输出一个合法 JSON 对象，不要 Markdown 代码块或说明文字；'
            'market_direction、position_action、open_strategy、external_impact、hot_sectors、risk_warning、confidence 必须存在且非空；'
            'market_direction 只能是看涨/看跌/震荡，position_action 只能是加仓/减仓/不动；'
            '使用普通话，不使用 VaR、ATR、Alpha、Beta、IC、缠论等术语；'
            'hot_sectors 至少给出一项，数据不足时明确写“暂无可靠板块信号”，不得用“（无）”或“未知”占位。'
            '\n【新闻事实边界】隔夜新闻中的证据 ID 只用于事实追溯；新闻和题材线程均为 reference_only。'
            '不得根据新闻自行编造股票代码、目标价、仓位或买卖指令，也不得让新闻改变正式选股结果。'
        )

        from deepseek_client import DeepSeekClient
        client = DeepSeekClient()
        messages = [
            {'role': 'system', 'content': '你是资深 A 股策略分析师，擅长综合多维数据给出实操开盘建议。'},
            {'role': 'user', 'content': prompt},
        ]
        # 晨报已有规则兜底，不让单一 LLM 两次 40s 超时拖慢整个盘前链路。
        raw = client.call_api(messages, temperature=0.3, max_tokens=1600,
                              timeout=25, call_type='morning')

        # 严格校验结构化结果；模型空响应/超时/半截 JSON 时，用已采集行情补齐，绝不推空壳。
        from analysis.morning_strategy_report import build_diagnosis
        diagnosis, diagnosis_meta = build_diagnosis(raw, prompt_vars)
        if diagnosis_meta['mode'] != 'ai':
            _cov = diagnosis_meta['coverage']
            print('[morning_strategy] LLM 分析降级: '
                  f"mode={diagnosis_meta['mode']} reason={diagnosis_meta['reason']} "
                  f"data={_cov['available']}/{_cov['total']}")

        # ─── 8. 构建一条通俗即时通知；详细证据只落库/留在网页 ───
        now_str = (datetime.utcnow() + timedelta(hours=8)).strftime('%Y-%m-%d %H:%M')
        from analysis.morning_strategy_report import format_plain_morning_notification
        notify_title, notify_body = format_plain_morning_notification(
            diagnosis,
            market=cn_index_summary,
            holdings=hold_summary,
            as_of=now_str,
            premarket=True,
            sources=prompt_vars,
            diagnosis_meta=diagnosis_meta,
        )
        mod_a = [notify_title, notify_body]

        try:
            from notification_router import send as _nr_send
            result = _nr_send('report', notify_title, notify_body, fallback=None)
            if result and not any(ok for ok, _ in result.values()):
                _nr_send('report', notify_title, notify_body,
                         only_channels=['email'], fallback=None)
        except Exception as qe:
            print(f'[morning_strategy] 模块推送失败: {qe}')

        # 保存到 PG analysis_records（精简）
        try:
            from database_pg import db
            db.save_analysis(
                symbol='_OVERNIGHT_STRATEGY_',
                stock_name='晨间市场报告',
                period='1d',
                stock_info={'date': lookback_date, 'premarket_news': premarket_news_meta},
                agents_results={'strategy_agent': {
                    'agent_name': '晨间策略 AI',
                    # 修复:原引用未定义的 content 变量,NameError 被静默吞掉导致从不落库
                    'analysis': '\n'.join(mod_a)[:400],
                }},
                discussion_result={'summary': diagnosis.get('open_strategy', '')},
                final_decision=diagnosis,
            )
        except Exception:
            pass

        # ─── 9. 工作流 A：candidate_stocks → AI 推荐池（开关 wf_overnight_to_rec） ───
        rec_summary = ''
        try:
            from automation_config import is_enabled
            if is_enabled('wf_overnight_to_rec'):
                from ai_recommendation_monitor import save_recommendation, enable_monitor
                inserted = 0
                for s in diagnosis.get('candidate_stocks', []) or []:
                    if not isinstance(s, dict):
                        continue
                    code = s.get('code')
                    if not code:
                        continue
                    try:
                        # C(门控一致性,2026-06-26):A 路对齐 B/final_decision 的盈亏比硬约束 —— 此前晨间
                        # 候选直接入池+监控,无止损/无 R:R 校验(全项目唯一漏网)。现:买入必须有止损
                        # (缺则按进场×0.92兜底),(目标-进场)/(进场-止损)<2:1 → 性价比不足,跳过不入池。
                        _el, _eh = _safe_float(s.get('entry_low')), _safe_float(s.get('entry_high'))
                        _entry = (_el + _eh) / 2 if (_el and _eh) else (_el or _eh)
                        _tp = _safe_float(s.get('target_price'))
                        _is_buy = ('buy' in str(s.get('rating', 'buy')).lower()
                                   or '买' in str(s.get('rating', '')))
                        if _is_buy and _entry:
                            _sl = _safe_float(s.get('stop_loss'))
                            if not _sl or _sl <= 0 or _sl >= _entry:
                                _sl = round(_entry * 0.92, 2)
                                s['stop_loss'] = _sl   # 兜底止损回写,save 时带上
                            if _tp and _sl and _tp > _entry > _sl > 0 and (_tp - _entry) / (_entry - _sl) < 2.0:
                                continue   # 盈亏比 < 2:1,不入池(与 B 路/final_decision 一致)
                        rid = save_recommendation(
                            symbol=str(code),
                            name=s.get('name', ''),
                            source='overnight_strategy',
                            rating=s.get('rating', 'buy'),
                            confidence=diagnosis.get('confidence', '中'),
                            target_price=_safe_float(s.get('target_price')),
                            entry_low=_safe_float(s.get('entry_low')),
                            entry_high=_safe_float(s.get('entry_high')),
                            take_profit=_safe_float(s.get('target_price')),
                            stop_loss=_safe_float(s.get('stop_loss')),
                            reason=s.get('reason', '')[:500],
                        )
                        if rid:
                            enable_monitor(rid)
                            inserted += 1
                    except Exception as e:
                        print(f'[wf_overnight_to_rec] {code} 入库失败: {e}')
                rec_summary = f' wf_to_rec={inserted}'
        except Exception as wfe:
            print(f'[wf_overnight_to_rec] 工作流失败: {wfe}')

        # 后台预热 webui 晨报文件缓存(用户开页只读缓存秒回,不再每次冷算~88s)
        try:
            import briefing
            briefing.cached_briefing(force=True)
        except Exception as _be:
            print(f'[morning_strategy] 晨报缓存预热失败: {_be}')

        _cov = diagnosis_meta['coverage']
        _log_run(job, 'success',
                 error=(f"analysis={diagnosis_meta['mode']}/{diagnosis_meta['reason']} "
                        f"data={_cov['available']}/{_cov['total']} "
                        f"news={premarket_news_meta.get('status')}/"
                        f"{premarket_news_meta.get('events', 0)} "
                        f'candidates={len(diagnosis.get("candidate_stocks", []) or [])}{rec_summary}'),
                 started_at=started, finished_at=datetime.now().isoformat())
    except Exception as e:
        _log_run(job, 'error', error=str(e),
                 started_at=started, finished_at=datetime.now().isoformat())


def _source_feedback(source: str, days: int = 90, min_samples: int = 10):
    """读取某 source 近 N 天的真实盈亏表现,回喂给决策(闭合反馈环)。

    返回 {n, win_rate, avg_ret, text, conservative}:
      - text: 注入 AI prompt 的一行历史战绩(样本不足则提示"样本不足")
      - conservative: 样本够(≥min_samples)且平均收益明显为负(<-3%) → True,
        调用方应收紧门槛(只收 strong_buy / 降置信 / 不自动监控)。
    失败返回中性值(不影响主流程)。"""
    out = {'n': 0, 'win_rate': None, 'avg_ret': None, 'text': '', 'conservative': False}
    try:
        from ai_evaluation import evaluate_by_source
        res = evaluate_by_source(days=days).get(source)
        if not res or res.sample_size == 0:
            out['text'] = f'(本策略近{days}天无历史战绩样本)'
            return out
        m = res.metrics
        n = m.get('n_with_return', 0)
        wr, ar = m.get('win_rate_pct'), m.get('avg_return_pct')
        out.update(n=n, win_rate=wr, avg_ret=ar)
        out['text'] = (f'本策略近{days}天历史战绩:真实胜率 {wr}%、平均收益 {ar:+}%、'
                       f'盈亏比 {m.get("profit_factor")}(样本 {n});请据此校准信心,战绩差则提高买入门槛。')
        if n >= min_samples and ar is not None and ar < -3:
            out['conservative'] = True
    except Exception as e:
        print(f'[_source_feedback] {source} 读取失败: {e}')
    return out


def _parse_tp_sl(text: str, ref_price=None):
    """从 AI 自由文本里解析 (take_profit, stop_loss, target_price)。

    止盈优先取「止盈」,无则用「目标价」;止损取「止损」。
    有 ref_price 时做合理性校验:止盈须>现价、止损须<现价,且不偏离现价 5 倍以上,否则丢弃。
    """
    import re

    def _grab(labels):
        for lab in labels:
            # 标签后只允许典型分隔符(冒号/约/为/¥/元/空格),数字后不得跟 %(挡"涨幅30%"这类干扰)
            m = re.search(lab + r'[价位]{0,2}[：:约为\s¥元]{0,4}(\d+\.?\d*)(?!\s*[%％])', text)
            if m:
                try:
                    return float(m.group(1))
                except ValueError:
                    continue
        return None

    tp = _grab(['止盈', '目标'])
    target = _grab(['目标']) or tp
    sl = _grab(['止损'])
    if ref_price:
        ref = float(ref_price)
        # 合理性:止盈在现价之上且不离谱;止损在现价之下且不离谱
        if tp is not None and not (ref < tp <= ref * 5):
            tp = None
        if sl is not None and not (ref * 0.2 <= sl < ref):
            sl = None
        if target is not None and not (ref * 0.2 <= target <= ref * 5):
            target = None
    return tp, sl, target


@share_macro_us_for_scan()
def _daily_strategy_scan() -> str:
    """🔗 工作流 B：盘后 InStock 13 策略扫描 → 命中股深度 AI 分析 → 入推荐池

    股票池：正式 TOP5 + 正式 TOP15其余 + 持仓 + 强势股 TOP30 + 龙虎榜 TOP20（去重）
    命中策略 ≥1 套的股票按命中数排序，对 TOP N 跑 plan_execute AI 分析
    AI 给出 "buy/strong_buy" 评级时入 ai_recommendations + 启用监控
    受开关 wf_daily_strategy_scan 控制（默认开;生产以 DB automation_switches 为准）。
    （2026-06-12 整合:并入 daily_backtest 之后执行——回测进化完基因组,再用最新策略情报扫描,不再独立调度）
    """
    job = 'wf_daily_strategy_scan'
    try:
        from automation_config import is_enabled
        if not is_enabled(job):
            _log_run(job, 'skipped', error='disabled', started_at=datetime.now().isoformat(),
                     finished_at=datetime.now().isoformat())
            return 'skipped'
    except Exception:
        pass
    if _skip_if_not_trading(job):
        return 'skipped'

    started = datetime.now().isoformat()
    try:
        # 1. 组装股票池（去重）
        pool: dict = {}
        # 正式候选优先占据扫描预算：TOP5 在前、TOP15 其余随后。即使外部热门池很大，
        # 也不能在 100 只截断时把当天正式候选悄悄丢掉。
        formal_rows = _formal_selection_rows('top15')
        formal_top5 = _formal_selection_rows('top5')
        formal_by_code = {
            str(row.get('code') or row.get('symbol') or ''): row for row in formal_rows
        }
        for row in [*formal_top5, *formal_rows]:
            code = str(row.get('code') or row.get('symbol') or '').strip()
            if code and code not in pool:
                pool[code] = str(row.get('name') or formal_by_code.get(code, {}).get('name') or '')
        try:
            from portfolio_db import portfolio_db
            for s in portfolio_db.get_all_stocks() or []:
                code = s.get('code') if isinstance(s, dict) else getattr(s, 'code', None)
                name = s.get('name') if isinstance(s, dict) else getattr(s, 'name', '')
                if code:
                    pool[code] = name or ''
        except Exception as e:
            print(f'[wf_daily_strategy_scan] 持仓加载失败: {e}')

        try:
            hot_df = datahub.hot_stocks()
            if hot_df is not None and hasattr(hot_df, 'empty') and not hot_df.empty:
                for _, r in hot_df.head(30).iterrows():
                    code = str(r.get('代码', r.get('code', '')) or '').strip()
                    name = str(r.get('名称', r.get('name', '')) or '').strip()
                    if code and code not in pool:
                        pool[code] = name
        except Exception as e:
            print(f'[wf_daily_strategy_scan] 强势股加载失败(池子可能偏小): {e}')

        try:
            lhb = datahub.dragon_tiger()
            if isinstance(lhb, list):
                for r in lhb[:20]:
                    if isinstance(r, dict):
                        code = str(r.get('stock_code', r.get('代码', '')) or '').strip()
                        name = str(r.get('stock_name', r.get('名称', '')) or '').strip()
                        if code and code not in pool:
                            pool[code] = name
        except Exception as e:
            print(f'[wf_daily_strategy_scan] 龙虎榜加载失败(池子可能偏小): {e}')

        if not pool:
            _log_run(job, 'success', error='empty_pool',
                     started_at=started, finished_at=datetime.now().isoformat())
            return 'success'

        # 2. 对池内逐只跑 InStock 13 策略(基因组最优参数 + 组合新策略)
        from instock_strategy_runner import run_one
        from analysis.strategy_genome import get_live_strategy_set
        from stock_data import StockDataFetcher
        fetcher = StockDataFetcher()
        live_set = get_live_strategy_set() or {}

        scan_results = []
        scan_pool = list(pool.items())[:100]
        limited = len(pool) - len(scan_pool)
        scan_fail = incomplete = 0
        for code, name in scan_pool:
            try:
                df = fetcher.get_stock_data(code, '2y', adjust='qfq')
                if df is None or len(df) == 0:
                    scan_fail += 1
                    continue
                r = run_one(code, df, name=name, evolved=True, live_set=live_set)
                if r['matched_count'] > 0:
                    scan_results.append(r)
                if r.get('errors'):
                    incomplete += 1
            except Exception:
                scan_fail += 1
        scanned = len(scan_pool) - scan_fail
        coverage = (f'pool={len(pool)} scanned={scanned} limited={limited} '
                    f'failed={scan_fail} incomplete={incomplete}')
        print(f'[wf_daily_strategy_scan] {coverage}', flush=True)

        scan_results.sort(key=lambda x: (x.get('match_score', 0), x['matched_count']), reverse=True)
        top_n = scan_results[:5]  # 仅 TOP 5 跑 AI

        # 3. AI 深度分析（plan_execute）—— 闭合反馈环:注入本策略历史真实战绩 + 决策信号后验
        fb = _source_feedback('wf_daily_strategy_scan')
        try:
            from decision_signal import feedback_text as _ds_feedback
            _ds_fb = _ds_feedback(days=120)
        except Exception:
            _ds_fb = ''
        ai_inserted = 0
        for r in top_n:
            try:
                from agent_router import run as agent_run
                from ai_recommendation_monitor import save_recommendation, enable_monitor, _current_price
                hits = ', '.join([m['cn'] for m in r['matched']])
                q = (f'{r["symbol"]} {r["name"]} 当日命中策略：{hits}。'
                     f'请全面分析其投资价值（技术/资金/基本面/情绪/筹码），'
                     f'给出 buy/strong_buy/hold 评级 + 目标价 + 止损价。')
                if fb['text']:
                    q += f'\n【历史反馈】{fb["text"]}'
                if _ds_fb:   # 决策信号后验回喂(全 source 各动作历史方向命中率),闭合 decision_signal 反馈环
                    q += f'\n{_ds_fb}'
                # 注入策略基因组情报（跨股横截面 + 个股适配度）
                try:
                    from analysis.strategy_genome import get_strategy_intelligence, format_intelligence_for_ai
                    intel = get_strategy_intelligence(stock_code=r['symbol'], days=60)
                    intel_text = format_intelligence_for_ai(intel)
                    if intel_text and '尚无策略情报' not in intel_text:
                        q += f'\n\n{intel_text}'
                except Exception:
                    pass
                ar = agent_run(q, symbol=r['symbol'], prefer_mode='plan_execute')
                answer = ar.get('answer', '')
                # 买入判定:弃用脆弱的 'buy' 子串(会把"不建议买/avoid buy/选项回显 buy/strong_buy/hold"全误判为买入,
                # 污染推荐池与真实胜率反馈)。plan_execute 输出以中文结论为主 → 用中文正向词 + 否定优先门。
                import re as _re2
                _neg = bool(_re2.search(r'不建议买|不宜买|不要买|回避|规避|观望|暂不|avoid', answer, _re2.I))
                is_strong = bool(_re2.search(r'强烈买入|强买|strong[\s_]?buy', answer, _re2.I))
                is_buy = (not _neg) and (is_strong or bool(
                    _re2.search(r'买入|买进|逢低买|逢低吸|建仓|增持|加仓', answer)))
                ref = _current_price(r['symbol'])
                tp, sl, tgt = _parse_tp_sl(answer, ref)

                # ── 决策信号(统一信号层):捕获 TOP5 的**完整结论**(含非买入),source_type='selection' ──
                # 与推荐池分工:推荐池只装被监控的买入+真实P&L;信号层是"广度索引",存全 8 态结论 + 方向后验,
                # 让"扫到但 AI 说别买"的否决也可回溯,并支持 selection vs analysis 跨来源胜率对比。失败不影响主流程。
                try:
                    from decision_signal import create_signal, normalize_action
                    _act = 'buy' if is_buy else normalize_action('hold', answer)
                    _score = 85 if is_strong else (70 if is_buy else (40 if _act == 'avoid' else 50))
                    create_signal(
                        code=r['symbol'], name=r['name'], action=_act,
                        source_type='selection', source_ref=f'strat:{hits[:60]}',
                        confidence=('低' if fb['conservative'] else '中'), score=_score,
                        horizon='swing', ref_price=ref,
                        stop_loss=sl if is_buy else None,
                        target_price=(tp or tgt) if is_buy else None,
                        reason=f'命中 {len(r["matched"])} 策略({hits[:100]}) + AI 研判')
                except Exception as _se:
                    print(f'[wf_daily_strategy_scan] 决策信号落库跳过: {type(_se).__name__}: {str(_se)[:60]}')

                # 反馈门槛:本策略历史战绩差(conservative)时,只收 strong_buy 且不自动启用监控
                if fb['conservative'] and not is_strong:
                    continue
                if is_buy:
                    # 买入无止损 → 按默认止损(现价×0.92,即8%)兜底:确保有风险边界 + 监控能触发止损,杜绝"无止损绕过盈亏比"
                    if ref and (not sl or sl <= 0 or sl >= ref):
                        sl = round(ref * 0.92, 2)
                    # 盈亏比硬约束:目标/止损齐全且 (目标-现价)/(现价-止损) < 2:1 → 性价比不足,不入库
                    if ref and tp and sl and tp > ref > sl > 0:
                        if (tp - ref) / (ref - sl) < 2.0:
                            continue
                    rid = save_recommendation(
                        symbol=r['symbol'], name=r['name'],
                        source='wf_daily_strategy_scan',
                        rating='strong_buy' if is_strong else 'buy',
                        confidence='低' if fb['conservative'] else '中',
                        target_price=tgt, take_profit=tp, stop_loss=sl, ref_price=ref,
                        reason=f'命中 {len(r["matched"])} 策略({hits[:120]}) + AI 综合分析',
                    )
                    if rid:
                        # conservative 的买入也启监控:让带 tp/sl 的买入统一走"监控止盈止损了结"分支,
                        # 否则它落入 candidate 分支只按 90 天浮盈了结、忽略止损 → 同 source 两套了结口径、
                        # 扭曲 evaluate_by_source 真实胜率(_source_feedback 的输入)。监控≠推送(AI推荐本就不推)。
                        enable_monitor(rid)
                        ai_inserted += 1
            except Exception as e:
                print(f'[wf_daily_strategy_scan] {r["symbol"]} AI 失败: {e}')

        # 摘要写入失败不能记作完整成功，也不能为修复摘要重复写入交易信号。
        status = 'partial' if scan_fail or incomplete else 'success'
        try:
            summary = [f'股票池: {len(pool)}只', f'已扫{scanned}只']
            if limited:
                summary.append(f'限额未扫{limited}只')
            if scan_fail:
                summary.append(f'失败{scan_fail}只')
            if incomplete:
                summary.append(f'策略缺项{incomplete}只')
            summary.extend([f'命中{len(scan_results)}只', f'新增推荐{ai_inserted}只'])
            lines = [
                f'🔍 盘后策略扫描报告 — {datetime.now().strftime("%Y-%m-%d %H:%M")}',
                '',
                '｜'.join(summary),
                '',
            ]
            if scan_results:
                lines.append('━━━ 命中策略 TOP 5 ━━━')
                for i, r in enumerate(scan_results[:5], 1):
                    matched_cn = [m["cn"] for m in r.get("matched", [])]
                    lines.append(f"{i}. {r['symbol']} {r['name']} — 质量分 {r.get('match_score', 0):.2f}，"
                                 f"命中 {r['matched_count']} 策略: {', '.join(matched_cn)}")
            if ai_inserted > 0:
                lines.extend(['', f'✅ {ai_inserted} 只入选AI推荐池（已启用监控）'])
            from postmarket_digest import add_section
            add_section('strategy_scan', '🔍 策略扫描', '\n'.join(lines), max_chars=900)
        except Exception as ne:
            status = 'partial'
            coverage += f' digest_failed={type(ne).__name__}'

        _log_run(job, status,
                 error=f'{coverage} matched={len(scan_results)} ai_inserted={ai_inserted}',
                 started_at=started, finished_at=datetime.now().isoformat())
        return status
    except Exception as e:
        _log_run(job, 'error', error=str(e),
                 started_at=started, finished_at=datetime.now().isoformat())
        return 'error'


def _safe_float(v):
    if v is None or v == '':
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _daily_candidate_pool():
    """🧪 个人口味候选实验（仅手动，不属于正式选股链）。

    筛选条件 (来自 user_strategy_config，可在 UI 调)：
      价格 ≤ price_max (默认 20 元)
      + 非 ST / 非退市风险
      + 资产负债率 ≤ 70%（pywencai 过滤）
      + 基本面打分 ≥ fundamental_min_score
      + 所属概念在最近 5 日强势榜 TOP N (hot_sector_top_n)
      + 同时满足任一买点：
        - 当日跌幅 > drop_trigger_pct_today
        - 离 60 日低点 ≤ short_term_low_pct
        - 离 1 年低点 ≤ historical_low_pct
        - TA-Lib 看涨反转形态(需放量确认)
      + ⭐企稳确认(防接飞刀)：价格收回 5 日线 或 有放量反转;
        纯"低位/下跌"而仍在 MA5 下、无放量反转 → 剔除
    推送：当日候选 TOP 10（按基本面打分排序）
    """
    job = 'wf_daily_candidate_pool'
    try:
        from automation_config import is_enabled
        if not is_enabled(job):
            _log_run(job, 'skipped', error='disabled', started_at=datetime.now().isoformat(),
                     finished_at=datetime.now().isoformat())
            return
    except Exception:
        pass
    if _skip_if_not_trading(job):
        return

    started = datetime.now().isoformat()
    try:
        import user_strategy_config as cfg
        price_max = cfg.get('price_max', 20.0)
        fund_min = cfg.get('fundamental_min_score', 50.0)
        short_low_pct = cfg.get('short_term_low_pct', 5.0)
        hist_low_pct = cfg.get('historical_low_pct', 10.0)
        drop_today = cfg.get('drop_trigger_pct_today', 2.0)

        # 1. 获取候选股票池 — pywencai(主) → 东财 dataapi(兜底)
        base = None
        try:
            from data.pywencai_safe import pywencai_get
            query = (f'股价小于{price_max}，'
                     f'非st，非退市风险股，资产负债率小于70%，'
                     f'按当日成交额由大到小排名')
            base = pywencai_get(query, timeout=90)
            if base is not None and len(base) == 0:
                base = None
        except Exception:
            print('[wf_daily_candidate_pool] pywencai 不可用，尝试 dataapi 兜底')
            base = None

        if base is None:
            # dataapi fallback: 低价 + 非 ST (东财选股器不支负债率过滤)
            try:
                from selection.data_source_config import fetch_stocks_dataapi
                res = fetch_stocks_dataapi(price_max=price_max, top_n=200)
                if res.get('success') and res.get('data'):
                    base = res['data']
                    print(f'[wf_daily_candidate_pool] dataapi 兜底成功: {len(base)} 只')
            except Exception as e:
                print(f'[wf_daily_candidate_pool] dataapi 也失败: {e}')

        if not base or (isinstance(base, (list, tuple)) and len(base) == 0):
            _log_run(job, 'error', error='pywencai + dataapi 均失败',
                     started_at=started, finished_at=datetime.now().isoformat())
            return

        # 2. 拿强势板块名单（行业 + 概念）TOP N
        hot_sectors = set()
        try:
            hot_n = int(cfg.get('hot_sector_top_n', 30))
            for sector_type in ('industry', 'concept'):
                rows = datahub.sector_fund_flow(sector_type, hot_n)
                for r in (rows or [])[:hot_n]:
                    if r.get('name'):
                        hot_sectors.add(r['name'])
        except Exception as e:
            print(f'[wf_daily_candidate_pool] 强势板块获取失败: {e}')

        # 3. 对每只候选股做"买点 + 基本面 + 板块"筛选
        from fundamental_scoring import score_one
        from stock_data import StockDataFetcher
        from pattern_recognition import PatternDetector

        fetcher = StockDataFetcher()
        det = PatternDetector()
        BULLISH_REVERSAL = {
            'hammer', 'inverted_hammer', 'morning_star', 'morning_doji_star',
            'engulfing_bull', 'piercing', 'three_white_soldiers',
            'three_inside_up', 'three_outside_up', 'dragonfly_doji',
            'abandoned_baby_bull',
        }

        candidates = []
        sector_err = scan_err = knife_skip = 0  # 板块/买点失败数 + 无企稳确认被剔除数(末尾汇总)
        # 兼容 pywencai(DataFrame) 和 dataapi(list[dict])
        # 2026-06-25: 200→60。候选池盘中(09:45)逐只拉 qfq K线(东财主源)是雪崩高危点,
        # 200 只×限流 ≈ 数百秒;粗筛 60 只足够(后续还有形态/企稳过滤),且 qfq 已有 sina 真非东财兜底。
        if isinstance(base, (list, tuple)):
            rows_iter = base[:60]
        else:
            rows_iter = (row for _, row in base.head(60).iterrows())
        for row in rows_iter:
            if isinstance(row, dict):
                code = str(row.get('code', row.get('股票代码', '')) or '').strip()
                name = str(row.get('name', row.get('股票简称', '')) or '').strip()
            else:
                code = str(row.get('股票代码', row.get('code', '')) or '').strip()
                name = str(row.get('股票简称', row.get('name', '')) or '').strip()
            if not code:
                continue

            # 板块归属（如果该股能映射到强势板块，加分）
            in_hot = False
            try:
                blocks = datahub.concept_blocks(code)
                if blocks and isinstance(blocks, dict):
                    own = (blocks.get('industry', []) or []) + (blocks.get('concept', []) or [])
                    for tag in own:
                        if isinstance(tag, dict):
                            tag = tag.get('name', '')
                        if tag and tag in hot_sectors:
                            in_hot = True; break
            except Exception:
                sector_err += 1

            # 买点判断
            buy_points = []
            try:
                df = fetcher.get_stock_data(code, '1y', adjust='qfq')  # 买点判断(均线/形态)用前复权
                if df is None or len(df) < 60:
                    continue
                close_col = 'Close' if 'Close' in df.columns else 'close'
                closes = df[close_col].astype('float64')
                last = float(closes.iloc[-1])
                yest = float(closes.iloc[-2]) if len(closes) >= 2 else last
                today_chg = (last - yest) / yest * 100 if yest else 0

                # —— 趋势/量能确认所需指标 ——
                ma5 = float(closes.tail(5).mean())
                turned_up = last >= ma5  # 价格收回 5 日线 → 短期动量转头(非自由落体)
                vol_col = 'Volume' if 'Volume' in df.columns else ('volume' if 'volume' in df.columns else None)
                vol_ok = True  # 无量数据时不卡
                if vol_col is not None and len(df) >= 20:
                    vols = df[vol_col].astype('float64')
                    avg_vol20 = float(vols.tail(20).mean())
                    vol_ok = avg_vol20 > 0 and float(vols.iloc[-1]) >= avg_vol20  # 当日量 ≥ 20日均量

                if today_chg <= -drop_today:
                    buy_points.append(f'当日跌{abs(today_chg):.1f}%')

                low_60 = float(closes.tail(60).min())
                if low_60 > 0 and (last - low_60) / low_60 * 100 <= short_low_pct:
                    buy_points.append('短期低位')

                low_1y = float(closes.min())
                if low_1y > 0 and (last - low_1y) / low_1y * 100 <= hist_low_pct:
                    buy_points.append('历史低位')

                has_reversal = False
                if det.available and len(df) >= 120:
                    r = det.detect_all(df, lookback=2)
                    for pid, info in (r or {}).items():
                        if pid == 'support_resistance' or not isinstance(info, dict):
                            continue
                        # 反转形态需放量确认(缩量反转多为假反弹)
                        if (info.get('found') and pid in BULLISH_REVERSAL
                                and info.get('days_ago', 99) <= 1 and vol_ok):
                            buy_points.append(f"反转形态:{info.get('name', pid)}(放量)")
                            has_reversal = True
                            break

                # —— 强确认:缩量回踩 / 底部放量(借 strategy_signals,更严谨的反转判定)——
                strong_confirm = False
                try:
                    from strategy_signals import shrink_pullback, bottom_volume
                    if shrink_pullback(df).get('signal'):
                        buy_points.append('✓缩量回踩'); strong_confirm = True
                    elif bottom_volume(df).get('signal'):
                        buy_points.append('✓底部放量'); strong_confirm = True
                except Exception:
                    pass

                # —— 企稳确认门槛:纯"低位/下跌"而价格仍在 5 日线下、无放量反转、无强确认 → 接飞刀,剔除 ——
                if buy_points:
                    if turned_up:
                        buy_points.append('✓站上MA5')
                    if not (turned_up or has_reversal or strong_confirm):
                        knife_skip += 1
                        continue
            except Exception:
                scan_err += 1
                continue

            if not buy_points:
                continue

            # 基本面打分
            fv = score_one(code) or {}
            fs = fv.get('score')
            if fs is None or fs < fund_min:
                continue

            candidates.append({
                'code': code, 'name': name,
                'price': last,
                'today_chg_pct': today_chg,
                'buy_points': buy_points,
                'fundamental_score': fs,
                'fundamental_grade': fv.get('grade', '?'),
                'in_hot_sector': in_hot,
            })
            if len(candidates) >= 30:
                break

        candidates.sort(key=lambda x: (x['in_hot_sector'], x['fundamental_score']), reverse=True)
        top = candidates[:10]

        # 4. 推送
        if top:
            lines = [f'🎯 每日候选池 — {datetime.now().strftime("%Y-%m-%d")}',
                     f'共 {len(candidates)} 只过审，按基本面 + 板块强弱推 TOP 10', '']
            for i, x in enumerate(top, 1):
                hot_tag = ' 🔥' if x['in_hot_sector'] else ''
                lines.append(
                    f"{i}. {x['code']} {x['name']}  ¥{x['price']:.2f}{hot_tag}\n"
                    f"   基本面: {x['fundamental_grade']} ({x['fundamental_score']})  "
                    f"今日 {x['today_chg_pct']:+.2f}%\n"
                    f"   买点: {', '.join(x['buy_points'])}"
                )
            report = '\n'.join(lines)
            try:
                from notification_router import send
                send('report', '🎯 每日候选池', report)
            except Exception:
                print(report)

        _log_run(job, 'success',
                 error=f'pool_total={len(candidates)} pushed={len(top)} '
                       f'knife_skip={knife_skip} sector_err={sector_err} scan_err={scan_err}',
                 started_at=started, finished_at=datetime.now().isoformat())
    except Exception as e:
        _log_run(job, 'error', error=str(e),
                 started_at=started, finished_at=datetime.now().isoformat())


def _position_profit_text():
    """持仓止盈阶梯/破位减仓信号 → (text, critical, warning, n)。**只算不推送**,供
    尾盘总结合并 + 独立 alert(_position_profit_check)共用。开关 wf_position_profit_check 关 / 无信号 → ('',0,0,0)。
    方案 A:涨 ≥30/60/100% 各"减30%";跌破 MA20→"减50%";跌破 MA60→"清仓"。"""
    job = 'wf_position_profit_check'
    try:
        from automation_config import is_enabled
        if not is_enabled(job):
            return '', 0, 0, 0
    except Exception:
        pass
    try:
        from position_profit_taker import evaluate_all, format_alert
        items = evaluate_all()
    except Exception as e:
        print(f'[position_profit] 计算失败: {e}')
        return '', 0, 0, 0
    if not items:
        return '', 0, 0, 0
    text = format_alert(items)
    critical = sum(1 for x in items if any(a['severity'] == 'critical' for a in x['actions']))
    warning = sum(1 for x in items if any(a['severity'] == 'warning' for a in x['actions']))
    return text, critical, warning, len(items)


def _position_profit_check():
    """🔗 工作流 H：持仓减仓信号 —— **独立 alert 推送入口**(供 webui 手动触发 / 旧路径)。
    （2026-06-12 并入 afternoon_portfolio 执行;2026-06-27 计算抽到 `_position_profit_text`,
      并入尾盘总结**一条**推送降噪;本函数保留供手动单推 alert;开关 wf_position_profit_check 仍有效）"""
    job = 'wf_position_profit_check'
    if _skip_if_not_trading(job):
        return
    started = datetime.now().isoformat()
    try:
        text, critical, warning, n = _position_profit_text()
        if text:
            try:
                from notification_router import send
                send('alert', '💰 持仓减仓信号', text)
            except Exception:
                print(text)
        _log_run(job, 'success',
                 error=f'triggered={n} critical={critical} warning={warning}',
                 started_at=started, finished_at=datetime.now().isoformat())
    except Exception as e:
        _log_run(job, 'error', error=str(e),
                 started_at=started, finished_at=datetime.now().isoformat())


def _position_guard_check():
    """🔗 工作流 G：盘中扫持仓加仓信号（仅交易时段执行）
    （2026-06-12 整合:并入 stock_monitor_check 每30分钟执行,不再独立调度;开关 wf_position_guard_check 仍有效）

    对持仓股做加仓审核 (position_guardian.evaluate_all_triggered)：
      ✅ 通过 → 推"建议加仓"
      ⚠️ 拒绝 → 推"加仓警告"（反建议止损）
    """
    job = 'wf_position_guard_check'
    try:
        from automation_config import is_enabled
        if not is_enabled(job):
            return
    except Exception:
        pass
    if _skip_if_not_trading(job):
        return
    now = datetime.now()
    # datetime.now() 已是 CST（TZ=Asia/Shanghai）
    minutes = now.hour * 60 + now.minute
    if minutes < (9 * 60 + 30) or minutes > (15 * 60):
        return

    started = datetime.now().isoformat()
    try:
        from position_guardian import evaluate_all_triggered, format_alert
        # 限市值 top15 + 跳过慢的基本面评分(2026-06-25):原无 limit+含基本面,外网全挂时全持仓逐只
        # 吃满 quote60s+kline135s+基本面 → 加仓审核 1813s 拖垮 stock_monitor_check + 推残缺信号。
        items = evaluate_all_triggered(limit=15, with_fundamental=False)
        if items:
            text = format_alert(items)
            try:
                from notification_router import send
                send('alert', '📊 持仓加仓信号', text)
            except Exception:
                print(text)
        _log_run(job, 'success',
                 error=f"triggered={len(items)} approve={sum(1 for x in items if x['verdict']=='approve')} "
                       f"reject={sum(1 for x in items if x['verdict']=='reject')}",
                 started_at=started, finished_at=datetime.now().isoformat())
    except Exception as e:
        _log_run(job, 'error', error=str(e),
                 started_at=started, finished_at=datetime.now().isoformat())


def task_factor_collection():
    """📊 每日收盘后采集因子快照 — OHLCV + 技术指标 + 估值打分"""
    job = 'factor_collection'
    if _skip_if_not_trading(job):   # 非交易日无新行情:跳过,免采集重复/陈旧因子快照
        return
    if not _wait_kline_prefetch(job):
        _log_run(job, 'skipped', error='dependency kline_prefetch not ready',
                 started_at=datetime.now().isoformat(), finished_at=datetime.now().isoformat())
        return
    started = datetime.now().isoformat()
    try:
        import factor_collector
        factor_collector.collect(do_score=True)
        _log_run(job, 'success', started_at=started, finished_at=datetime.now().isoformat())
    except Exception as e:
        _log_run(job, 'error', error=str(e), started_at=started, finished_at=datetime.now().isoformat())


def _research_sync_detail(result, master):
    """Render the fields that actually participate in the formal quality gate."""
    return (
        f"market={result.get('providers', {}).get('zzshare', 0)} "
        f"market_coverage={float(result.get('coverage') or 0):.1%} "
        f"market_quality={result.get('market_quality_status') or 'unknown'} "
        f"valuation={result.get('valuation_rows', 0)} "
        f"valuation_coverage={float(result.get('valuation_coverage') or 0):.1%} "
        f"valuation_quality={result.get('valuation_quality_status') or 'unknown'} "
        f"valuation_fields={result.get('valuation_field_coverage') or {}} "
        f"master={master.get('rows', 0)} "
        f"master_quality={master.get('quality_status') or 'unknown'} "
        f"master_scope={master.get('universe_scope') or 'legacy'} "
        f"industry_coverage={float(master.get('industry_coverage') or 0):.1%} "
        f"fund_flow={result.get('fund_flow_rows', 0)}(optional) "
        f"calendar={result.get('calendar_quality_status') or 'unknown'}"
    )


def _valuation_release_pending(result):
    """Core market ready, but multi-source valuation coverage is still insufficient."""
    try:
        minimum_market = float(os.getenv('RESEARCH_DAILY_MIN_COVERAGE', '0.90'))
    except (TypeError, ValueError):
        minimum_market = 0.90
    market_quality = str(result.get('market_quality_status') or 'unknown')
    valuation_quality = str(result.get('valuation_quality_status') or 'unknown')
    return bool(
        result.get('quality_status') != 'ok'
        and int(result.get('providers', {}).get('zzshare') or 0) > 0
        and float(result.get('coverage') or 0) >= minimum_market
        and market_quality not in {'failed', 'unknown', 'unknown_unit', 'possibly_truncated'}
        and float(result.get('valuation_coverage') or 0) < max(
            .70, float(os.getenv('RESEARCH_DAILY_MIN_VALUATION_COVERAGE', '.70')))
        and valuation_quality in {'ok', 'unavailable', 'empty', 'source_unavailable'}
    )


def _valuation_unavailable_detail(trade_date, result, *, next_retry):
    fields = result.get('valuation_field_coverage') or {}
    field_detail = (
        f"字段覆盖：PE {float(fields.get('pe_ttm') or 0):.1%}、"
        f"PB {float(fields.get('pb') or 0):.1%}、"
        f"市值 {float(fields.get('market_cap') or 0):.1%}\n"
    ) if fields else ''
    return (
        f"日K {trade_date}：覆盖 {float(result.get('coverage') or 0):.1%}，已达标\n"
        f"多源估值：{trade_date} 尚未补齐（可用 {int(result.get('valuation_rows') or 0)} 行）\n"
        f"{field_detail}"
        "未找到时效和覆盖均达标的估值快照，暂不能选股\n"
        f"next_retry={next_retry}"
    )


def _research_unavailable_detail(trade_date, exc, *, next_retry):
    if exc.source == 'zzshare/daily_market':
        return (f"日K {trade_date}：全市场前复权行情未返回记录，暂不能选股。\n"
                f"next_retry={next_retry}")
    return _valuation_unavailable_detail(trade_date, exc.result, next_retry=next_retry)


def _research_repair_detail(trade_date, result):
    detail = (
        f"daily_market {trade_date} mode={result.get('repair_mode', 'unknown')} "
        f"market_coverage={float(result.get('coverage') or 0):.1%} "
        f"valuation={result.get('valuation_rows', 0)} "
        f"valuation_fields={result.get('valuation_field_coverage') or {}} "
        f"valuation_coverage={float(result.get('valuation_coverage') or 0):.1%}"
    )
    if result.get('data_degraded'):
        used = result.get('selection_valuation') or {}
        detail += (
            f" selection_ready=true data_complete=false "
            f"valuation_as_of={used.get('valuation_as_of')} "
            f"valuation_lag={used.get('valuation_stale_trading_days')} "
            f"usable_valuation_coverage={float(used.get('valuation_coverage') or 0):.1%}"
        )
    return detail


def _selection_data_note(metadata):
    from data.selection_quality import quality_warnings
    notes = quality_warnings(metadata)
    if metadata.get('valuation_status') == 'lagged' or (
            metadata.get('data_degraded') and metadata.get('valuation_stale_trading_days')):
        notes = [note for note in notes if note != "选股输入存在降级，请核对数据日期与覆盖"]
        notes.append(f"估值晚到：行情 {metadata.get('market_as_of')}，"
                     f"使用 {metadata.get('valuation_as_of')} 估值"
                     f"（晚 {metadata.get('valuation_stale_trading_days')} 个交易日）")
    return ('⚠️ ' + '；'.join(notes) + '\n') if notes else ''


def _preopen_research_context(syncer, selection_date=None):
    """Build the same PIT boundary for the 08:35 repair and 09:45 selection."""
    from analysis.local_stock_selector import LocalStockSelector
    from core.decision_context import DecisionContext

    selected = selection_date or datetime.now().strftime('%Y-%m-%d')
    selector = LocalStockSelector()
    context = DecisionContext.build(
        selected,
        mode='preopen',
        policy_version=selector.policy.version,
        policy_hash=selector.policy.policy_hash,
    )
    # Trade-calendar evidence is known independently of market bars. Refresh it
    # through the selection day so same-day readers can prove whether today is
    # open, while the PIT market boundary remains ``context.market_cutoff``.
    syncer.refresh_calendar_for_day(selected)
    master_repair = syncer.repair_master_if_missing(selected)
    if master_repair.get('input_quality', {}).get('ready') is False:
        raise RuntimeError('stage=security_master input quality gate failed')
    calendar_date, calendar_inclusive = context.calendar_boundary()
    effective_market_date = syncer.store.expected_market_as_of(
        calendar_date, inclusive=calendar_inclusive
    )
    if not effective_market_date:
        raise RuntimeError(
            "stage=calendar latest confirmed open market date unavailable"
        )
    return selector, context, effective_market_date


def task_research_calendar_refresh():
    """Maintain same-day evidence even when market-data jobs skip a holiday."""
    job = 'research_calendar_refresh'
    started = datetime.now(_RUN_TIMEZONE).isoformat()
    try:
        from data.research_sync import ResearchSynchronizer
        day = started[:10]
        syncer = ResearchSynchronizer()
        syncer.refresh_calendar_for_day(day)
        consensus = syncer.store.calendar_consensus(day, inclusive=True)
        if not consensus.get('ready'):
            raise RuntimeError('two_source_calendar_consensus_incomplete')
        detail = f"date={day};providers={consensus['covered_provider_count']}"
        if consensus.get('latest_confirmed_open_date') != day:
            reference = syncer.store.closed_session_reference(day)
            if not reference:
                raise RuntimeError('closed_session_reference_unavailable')
            from core.research_health import refresh_closed_session
            refresh_closed_session(syncer.store, reference)
            detail += f";closed_session_reference={reference}"
        _log_run(job, 'success', error=detail, started_at=started,
                 finished_at=datetime.now(_RUN_TIMEZONE).isoformat(), notify=False)
    except Exception as exc:
        _log_run(job, 'error', error=f'{type(exc).__name__}:calendar_refresh_failed',
                 started_at=started, finished_at=datetime.now().isoformat(), notify=False)


def task_selection_benchmark_refresh():
    """Maintain the review cache separately from formal selection and trading."""
    from data.datahub import index_kline
    from data.research_store import ResearchStore

    job = 'selection_benchmark_refresh'
    started = datetime.now(_RUN_TIMEZONE).isoformat()
    today = started[:10]
    store = ResearchStore(ensure_schema=False)
    state = store.calendar_consensus(today, inclusive=True)
    target = state.get('latest_confirmed_open_date') if state.get('ready') else None
    if target and target != today:
        target = store.closed_session_reference(today)
    status, detail = 'partial', 'target_calendar_unavailable'
    if target:
        sessions = sorted(set(store.trade_days_through(target)[-250:]) | {target})
        def read(*, cache_only):
            return index_kline('000300', '2y', cache_only=cache_only, required_dates=sessions)
        cached = read(cache_only=True)
        if cached.empty:
            read(cache_only=False)
            cached = read(cache_only=True)
        status = 'success' if not cached.empty else 'partial'
        detail = f'target={target} required_sessions={len(sessions)} cached_rows={len(cached)}'
    _log_run(job, status, error=detail, started_at=started,
             finished_at=datetime.now(_RUN_TIMEZONE).isoformat(), notify=False)
    return {'status': status, 'error': detail}


def task_research_data_sync():
    """盘后同步全市场本地研究快照，并在新行情入库后更新正式选股后验。"""
    job = 'research_data_sync'
    if _skip_if_not_trading(job):
        return
    started = datetime.now().isoformat()
    stage = 'initialization'
    try:
        from data.research_sync import ResearchSourceUnavailable, ResearchSynchronizer
        syncer = ResearchSynchronizer()
        stage = 'security_master'
        master = syncer.sync_master()
        stage = 'daily_market'
        trade_date = datetime.now().strftime('%Y-%m-%d')
        from jobs.decision_loop_jobs import refresh_quality
        master_incomplete = (master.get('quality_status') != 'ok'
                             or float(master.get('industry_coverage') or 0) < .90)
        try:
            result = syncer.sync_day(trade_date, fundamentals=True)
        except ResearchSourceUnavailable as exc:
            detail = _research_unavailable_detail(trade_date, exc, next_retry='20:05')
            if master_incomplete:
                detail = 'security_master_unavailable; ' + detail
            _log_run(job, 'partial' if master_incomplete else 'degraded',
                     error=f'source_unavailable: {detail}', started_at=started,
                     finished_at=datetime.now().isoformat(), notify=False)
            _notify_data_unavailable(job, detail, source=exc.source)
            refresh_quality(syncer.store)
            return
        refresh_quality(syncer.store)
        stage = 'quality_gate'
        detail = _research_sync_detail(result, master)
        if result.get('quality_status') == 'ok':
            try:
                stage = 'selection_outcomes'
                outcome = syncer.store.update_selection_candidate_outcomes()
                detail += (f" outcomes={outcome.get('updated', 0)}"
                           f" pending={outcome.get('pending', 0)}")
            except Exception as outcome_error:
                detail += f" outcome_error={type(outcome_error).__name__}"
                raise RuntimeError(f'{stage} quality gate failed: {detail}') from outcome_error
            # job_runs uses success/error/skipped; preserve partial details
            # without writing an unsupported enum value and losing the record.
            _log_run(job, 'error' if master_incomplete else 'success',
                     error=('partial: ' if master_incomplete else '') + detail,
                     started_at=started, finished_at=datetime.now().isoformat(),
                     notify=not master_incomplete)
            return
        if _valuation_release_pending(result):
            _log_run(
                job, 'error' if master_incomplete else 'success',
                error=('partial: security_master_unavailable; ' if master_incomplete else '')
                      + f'degraded: valuation_source_not_ready; {detail}; retry=20:05',
                started_at=started, finished_at=datetime.now().isoformat(), notify=False,
            )
            return
        raise RuntimeError(f'{stage} quality gate failed: {detail}')
    except Exception as e:
        raise RuntimeError(
            f'{job} stage={stage} failed ({type(e).__name__}): {str(e)[:240]}'
        ) from e


def task_research_data_sync_retry():
    """20:05 轻量补跑：只修复正式选股所需的行情与估值。"""
    job = 'research_data_sync_retry'
    if _skip_if_not_trading(job):
        return
    started = datetime.now().isoformat()
    from data.research_sync import ResearchSourceUnavailable, ResearchSynchronizer
    syncer = ResearchSynchronizer()
    today = datetime.now().strftime('%Y-%m-%d')
    master_repair = syncer.repair_master_if_missing(today)
    master_unready = master_repair.get('input_quality', {}).get('ready') is False
    if syncer.store.completed_sync('daily_market', today):
        syncer.store.update_selection_candidate_outcomes(repaired_day=today)
        from jobs.decision_loop_jobs import refresh_quality
        refresh_quality(syncer.store)
        _log_run(job, 'error' if master_unready else (
                     'success' if master_repair.get('repaired') else 'skipped'),
                 error=('partial: security_master_unavailable; ' if master_unready else '')
                       + 'daily_market already complete; master_repaired=' + str(bool(master_repair.get('repaired'))),
                 started_at=started, finished_at=datetime.now().isoformat())
        return
    try:
        result = syncer.repair_daily_market_if_missing(today)
        outcome = syncer.store.update_selection_candidate_outcomes(repaired_day=today)
    except ResearchSourceUnavailable as exc:
        detail = _research_unavailable_detail(
            today, exc, next_retry='next_trading_day_08:35'
        )
        _log_run(
            job, 'error' if master_unready else 'skipped',
            error=('partial: security_master_unavailable; ' if master_unready else '')
                  + f'source_unavailable: {detail}',
            started_at=started, finished_at=datetime.now().isoformat(), notify=False,
        )
        _notify_data_unavailable(job, detail, source=exc.source)
        return
    except Exception as exc:
        raise RuntimeError(
            f'{job} stage=lightweight_repair failed ({type(exc).__name__}): '
            f'{str(exc)[:320]}'
        ) from exc
    _log_run(
        job, 'error' if master_unready else 'success',
        error=('partial: security_master_unavailable; ' if master_unready else '')
              + _research_repair_detail(today, result) + f" outcomes={outcome.get('updated', 0)}",
        started_at=started, finished_at=datetime.now().isoformat(),
    )
    from jobs.decision_loop_jobs import refresh_quality
    refresh_quality(syncer.store)


def task_research_data_sync_premarket_retry():
    """08:35 retry for the latest confirmed open day before formal selection."""
    job = 'research_data_sync_premarket_retry'
    if _skip_if_not_trading(job):
        return
    started = datetime.now().isoformat()
    from data.research_sync import ResearchSourceUnavailable, ResearchSynchronizer

    syncer = ResearchSynchronizer()
    stage = 'preopen_boundary'
    try:
        _, _, trade_date = _preopen_research_context(syncer)
        if syncer.store.completed_sync('daily_market', trade_date):
            syncer.store.update_selection_candidate_outcomes(repaired_day=trade_date)
            from jobs.decision_loop_jobs import refresh_quality
            refresh_quality(syncer.store)
            _log_run(
                job, 'skipped', error=f'daily_market {trade_date} already complete',
                started_at=started, finished_at=datetime.now().isoformat(),
            )
            return
        stage = 'lightweight_repair'
        result = syncer.repair_daily_market_if_missing(trade_date)
        outcome = syncer.store.update_selection_candidate_outcomes(repaired_day=trade_date)
    except ResearchSourceUnavailable as exc:
        detail = _research_unavailable_detail(
            getattr(exc, 'result', {}).get('trade_date') or locals().get('trade_date', 'unknown'),
            exc,
            next_retry='unified_selection_09:45',
        )
        _log_run(
            job, 'skipped', error=f'source_unavailable: {detail}; formal_selection=fail_closed',
            started_at=started, finished_at=datetime.now().isoformat(), notify=False,
        )
        _notify_data_unavailable(job, detail, source=exc.source)
        return
    except Exception as exc:
        raise RuntimeError(
            f'{job} stage={stage} failed ({type(exc).__name__}): {str(exc)[:320]}'
        ) from exc
    _log_run(
        job, 'success',
        error=_research_repair_detail(trade_date, result) + f" outcomes={outcome.get('updated', 0)}",
        started_at=started, finished_at=datetime.now().isoformat(),
    )
    from jobs.decision_loop_jobs import refresh_quality
    refresh_quality(syncer.store)


def task_weekly_backtest():
    """🔗 工作流 C：周日晚 InStock 13 策略回测 → 推送"最有效策略"周报

    池：持仓 + 强势股 TOP 20（轻量化避免太重）
    每只跑 10 套策略过去 30 天回测，汇总胜率 → 推送 TOP 5 策略
    受开关 wf_weekly_backtest 控制（默认开）。
    """
    job = 'wf_weekly_backtest'
    try:
        from automation_config import is_enabled
        if not is_enabled(job):
            _log_run(job, 'skipped', error='disabled', started_at=datetime.now().isoformat(),
                     finished_at=datetime.now().isoformat())
            return
    except Exception:
        pass

    started = datetime.now().isoformat()
    try:
        from datetime import timedelta
        from backtest_engine import backtest_batch
        from instock_strategy_runner import STRATEGIES

        # 1. 组装股票池
        stocks = []
        try:
            from portfolio_db import portfolio_db
            for s in portfolio_db.get_all_stocks() or []:
                code = s.get('code') if isinstance(s, dict) else getattr(s, 'code', None)
                name = s.get('name') if isinstance(s, dict) else getattr(s, 'name', '')
                if code:
                    stocks.append((code, name or ''))
        except Exception:
            pass

        try:
            hot_df = datahub.hot_stocks()
            if hot_df is not None and hasattr(hot_df, 'empty') and not hot_df.empty:
                for _, r in hot_df.head(20).iterrows():
                    code = str(r.get('代码', r.get('code', '')) or '').strip()
                    name = str(r.get('名称', r.get('name', '')) or '').strip()
                    if code and not any(s[0] == code for s in stocks):
                        stocks.append((code, name))
        except Exception:
            pass

        if not stocks:
            _log_run(job, 'success', error='empty_pool',
                     started_at=started, finished_at=datetime.now().isoformat())
            return

        end_date = datetime.now().strftime('%Y-%m-%d')
        start_date = (datetime.now() - timedelta(days=30)).strftime('%Y-%m-%d')

        # 取基因组进化后的 live 最优参数(2026-06-12:原来评的是出厂默认,跟实盘用的参数脱节)
        live_params = {}
        try:
            from analysis.strategy_genome import get_live_strategy_set
            live_params = (get_live_strategy_set() or {}).get('base', {})
        except Exception:
            pass

        # Share the same input bars across strategies, including unavailable symbols.
        from functools import lru_cache
        from stock_data import StockDataFetcher
        fetcher = StockDataFetcher()

        @lru_cache(maxsize=len(stocks))
        def weekly_bars(code, period):
            try:
                return fetcher.get_stock_data(code, period)
            except Exception as exc:
                print(f'[wf_weekly_backtest] 行情 {code}: {type(exc).__name__}', flush=True)
                return None

        print(f'[wf_weekly_backtest] 逐策略回测 pool={len(stocks)}', flush=True)
        results = []
        for sid in STRATEGIES:
            try:
                bp = live_params.get(sid) or None
                hd = int((bp or {}).get('hold_days') or 10)
                # 双收益:带 8% 止损 / 15% 止盈,评估"有纪律 vs 持有到期"的差异
                r = backtest_batch(stocks, sid, start_date, end_date, hold_days=hd,
                                   df_fetcher=weekly_bars, stop_pct=8, target_pct=15, params=bp)
                summary = r.get('summary', {})
                if summary.get('count', 0) >= 3:  # 至少 3 个样本才有统计意义
                    results.append({
                        'strategy_id': sid,
                        'cn': STRATEGIES[sid]['cn'],
                        'count': summary['count'],
                        'win_rate': summary['win_rate'],
                        'avg_ret_pct': summary['avg_ret_pct'],
                        'max_dd_pct': summary['avg_max_dd_pct'],
                        'disc_ret_pct': summary.get('avg_ret_disciplined_pct'),
                        'disc_impact': summary.get('discipline_impact_pct'),
                        'stop_rate': summary.get('stop_trigger_rate'),
                        'tgt_rate': summary.get('target_trigger_rate'),
                    })
            except Exception as e:
                print(f'[wf_weekly_backtest] {sid} 失败: {e}')

        # 3. 按胜率排序 + 推送
        results.sort(key=lambda x: (x['win_rate'], x['avg_ret_pct']), reverse=True)
        lines = [f'📊 InStock 13 策略 30 天回测周报 — {end_date}',
                 f'股票池: {len(stocks)} 只  期间: {start_date} ~ {end_date}  持有: 10 天', '']
        if results:
            lines.append('━━━ 最有效策略 TOP 5(含8%止损/15%止盈纪律对比)━━━')
            for i, r in enumerate(results[:5], 1):
                lines.append(f"{i}. {r['cn']:>12s} 胜率={r['win_rate']}% "
                             f"avg_ret={r['avg_ret_pct']}% 触发{r['count']}次"
                             f"{'（小样本，仅描述）' if r['count'] < 30 else ''} "
                             f"avg_max_dd={r['max_dd_pct']}%")
                if r.get('disc_ret_pct') is not None:
                    lines.append(f"     纪律收益={r['disc_ret_pct']}%(差{r.get('disc_impact')}%)"
                                 f" 止损触发{r.get('stop_rate')}% 止盈触发{r.get('tgt_rate')}%")
            if len(results) > 5:
                lines.append('')
                lines.append('其余策略：')
                for r in results[5:]:
                    lines.append(f"  {r['cn']:>12s} 胜率={r['win_rate']}% 触发{r['count']}次")
        else:
            lines.append('（无足够样本）')

        # ── 进化效果闭环 A/B:进化集 vs 全默认集(同池,过去 180 天更稳),结果入库 evolution_ab ──
        # 这是"进化到底有没有让选股变好"唯一的可证伪度量;超额持续为负时 get_live_strategy_set 会自动回退默认。
        try:
            from analysis.strategy_genome import init_genome_tables
            from analysis.portfolio_backtest import run_evolution_ab
            init_genome_tables()  # 确保 evolution_ab 表就绪(幂等)
            ab_start = (datetime.now() - timedelta(days=180)).strftime('%Y-%m-%d')
            print('[wf_weekly_backtest] 开始组合策略对照', flush=True)
            ab = run_evolution_ab(stocks, ab_start, end_date, persist=True,
                                  hold_days=10, stop_pct=8, target_pct=15, max_positions=5)
            ex = (ab.get('excess') or {}).get('return_pct')
            ev_r = (ab.get('evolved') or {}).get('total_return_pct')
            df_r = (ab.get('default') or {}).get('total_return_pct')
            if ex is not None and ev_r is not None and df_r is not None:
                tag = '历史模拟差异；时间切分与同口径尚待核验，不能据此认定跑赢'
                lines.append('')
                lines.append(f'🧬 进化 vs 默认 A/B（{ab_start}~{end_date}）：'
                             f'进化集 {ev_r:+.2f}% vs 默认集 {df_r:+.2f}% → 超额 {ex:+.2f}% {tag}')
            else:
                lines.append('')
                lines.append('🧬 进化 vs 默认 A/B：本期样本不足(进化/默认任一臂无成交)')
        except Exception as abe:
            print(f'[wf_weekly_backtest] 进化A/B失败: {abe}')

        report = '\n'.join(lines)
        try:
            from notification_router import send
            send('archive', '📊 InStock 策略周度回测', report)
        except Exception as ne:
            print(f'[wf_weekly_backtest] 推送失败: {ne}\n{report}')

        _log_run(job, 'success',
                 error=f'pool={len(stocks)} strategies_evaluated={len(results)}',
                 started_at=started, finished_at=datetime.now().isoformat())
    except Exception as e:
        _log_run(job, 'error', error=str(e),
                 started_at=started, finished_at=datetime.now().isoformat())


def task_weekly_db_cleanup():
    """每周日晚清理过期业务分析记录；数据库空间由 PG autovacuum 管理。"""
    job = 'weekly_db_cleanup'
    started = datetime.now().isoformat()
    try:
        cleaned = 0
        notes = []
        # 清理 90 天前的持仓分析历史
        try:
            from portfolio_db import portfolio_db
            if hasattr(portfolio_db, 'delete_old_analysis'):
                cleaned += portfolio_db.delete_old_analysis(days=90) or 0
        except Exception as e:
            notes.append(f'cleanup_err={e}')
        notes.append('storage=pg_autovacuum')
        _log_run(job, 'success', error=f'cleaned_rows={cleaned}; ' + '; '.join(notes),
                 started_at=started, finished_at=datetime.now().isoformat())
    except Exception as e:
        _log_run(job, 'error', error=str(e), started_at=started,
                 finished_at=datetime.now().isoformat())


def _today_formal_prefetch_symbols(formal, day):
    if str((formal or {}).get('selection_date') or '')[:10] != day:
        return []
    from jobs.intraday_decision_monitor import build_monitor_pool
    return [row['symbol'] for row in build_monitor_pool(formal, [])]


def task_kline_prefetch():
    """📥 盘后预热 K线缓存(开关 kline_prefetch,默认开)。
    全量预拉 持仓 + 监测 + 当日正式候选 + 指数成分 的日线写入共享磁盘缓存(db/kline_cache),
    在 BaoStock 日线和复权因子完成后刷新，让回测 / 因子IC / 晨报 / 持仓守卫
    命中暖缓存(0ms),避免逐只冷拉外部源。
    实测主源每次返回的是已按当日复权因子重算的完整序列 → 全量拉即天然无复权漂移,
    故无需增量追加/锚点校验/周末特判:每个交易日盘后跑一次就是一次完整且正确的刷新。"""
    job = 'kline_prefetch'
    if _skip_if_not_trading(job):
        return
    started = datetime.now().isoformat()
    try:
        import datahub
        codes: dict = {}

        def _add(c):
            if c:
                s = str(c).strip().zfill(6)
                if s.isdigit() and len(s) == 6:
                    codes[s] = 1

        # 1) 持仓
        try:
            from portfolio_db import portfolio_db
            for s in portfolio_db.get_all_stocks() or []:
                _add(s.get('code') if isinstance(s, dict) else getattr(s, 'code', None))
        except Exception as e:
            print(f'[kline_prefetch] 持仓加载失败: {e}')
        holding_codes = set(codes)
        holding_gaps = {}
        # 2) 监测
        try:
            from monitor_db import monitor_db
            for s in monitor_db.get_monitored_stocks() or []:
                _add(s.get('symbol') if isinstance(s, dict) else getattr(s, 'symbol', None))
        except Exception as e:
            print(f'[kline_prefetch] 监测加载失败: {e}')
        # 正式候选可能不在持仓、监测或指数成分里。收盘计划也依赖
        # 同一份 qfq 缓存，须在大范围指数预热之前优先覆盖它们。
        try:
            from data.research_store import ResearchStore
            formal = ResearchStore(ensure_schema=False).latest_formal_selection() or {}
            for symbol in _today_formal_prefetch_symbols(
                formal, datetime.now().strftime('%Y-%m-%d')
            ):
                _add(symbol)
        except Exception as e:
            print(f'[kline_prefetch] 正式候选加载失败: {type(e).__name__}')
        # 3) 选股池指数成分(默认中证A500,随 config.SELECTION_INDEX_UNIVERSE)——焐这些票的K线,
        #    保证次日早盘多因子对新 universe 的因子读取是暖的(A500 含 300 外的中盘龙头需预焐)
        try:
            from multi_factor_screener import get_index_universe
            for c in get_index_universe() or []:
                _add(c)
        except Exception as e:
            print(f'[kline_prefetch] 指数成分加载失败: {e}')

        pool = list(codes)
        # ⏳ 循环内截止(2026-07-02):源况差的日子(东财封禁+新浪超时+baostock 反复重登)581 只
        # K线焐热单独就能吃 33min(超 1800s 硬超时),切断后孤儿线程还在继续磨(7-2 实锤:17:00 切断,
        # 17:03 才焐完,17:03-17:17+ 孤儿继续跑因子)。现在留 5min 余量提前收尾:已焐的全有效,
        # 余下明天再焐(kline 缓存有历史回退,不至于裸奔)。
        _t0k = time.time()
        _hard = _TASK_HARD_TIMEOUTS.get(job, 1800)

        def _left():
            return _hard - (time.time() - _t0k)

        expected_day = datetime.now(_RUN_TIMEZONE).date().isoformat()
        ok = qfq_ok = bars = attempted = 0
        for c in pool:
            if _left() < 300:
                print(f'[kline_prefetch] ⏳ 预算剩 {_left():.0f}s,K线焐热提前收尾({attempted}/{len(pool)} 已试)', flush=True)
                break
            attempted += 1
            try:
                r = datahub.prefetch_kline(c, expected_day=expected_day)
                qfq_ok += int(bool(r.get('qfq_warmed')))
                if c in holding_codes and not r.get('qfq_warmed'):
                    holding_gaps[c] = r.get('qfq_last_seen', 'no_bar')
                if r.get('bars'):
                    ok += 1
                    bars += r['bars']
            except Exception:
                if c in holding_codes:
                    holding_gaps[c] = 'prefetch_failed'
        msg = f'universe={len(pool)} attempted={attempted} warmed={ok} total_bars={bars} qfq_warmed={qfq_ok}'
        for c in pool[attempted:]:
            if c in holding_codes:
                holding_gaps[c] = 'not_attempted'
        if holding_gaps:
            gaps = ','.join(f'{code}@{last}' for code, last in list(holding_gaps.items())[:10])
            msg += f' expected={expected_day} holding_qfq_missing={len(holding_gaps)} last_seen={gaps}'
        print(f'[kline_prefetch] {msg}')
        # 优化(2026-06-29):K线焐热命中率过低 = 外部源整体不可达 → **跳过**后面更慢的因子焐热 + 多因子海选。
        # 它们注定也焐不上(同样的源),硬跑只会:①磨到 1800s 硬超时 ②占着源/_ROUTE_POOL 拖垮并发跑的
        # factor_collection/portfolio_indicator。健康时(命中≈95%)照常跑;<30% 才判定源挂、提前干净收尾。
        # (分母用 attempted:截止提前收尾时不把"没轮到的"算成失败,防误判"源挂")
        _warm_rate = (ok / attempted) if attempted else 0.0
        if attempted and _warm_rate < 0.3:
            print(f'[kline_prefetch] ⚠️ K线仅焐热 {ok}/{attempted}({_warm_rate:.0%}),源疑全挂 → '
                  f'跳过因子焐热+多因子海选(免磨满超时、免拖垮并发任务)', flush=True)
            _log_run(job, 'error', error=f'sources_down? {msg}; 已跳过因子/海选',
                     started_at=started, finished_at=datetime.now().isoformat(), notify=False)
            return
        # K线阶段已把预算吃得只剩收尾余量 → 因子/海选没时间了,干净收尾(别撞硬超时留孤儿)
        if _left() < 300:
            _log_run(job, 'success', error=f'{msg}; 预算不足已跳过因子/海选',
                     started_at=started, finished_at=datetime.now().isoformat(), notify=False)
            return
        # 优化 2026-07-01:问财已熔断 → 直接跳过因子焐热+多因子海选(都依赖问财)。
        # 之前 6-30 17:00 现象:K线焐完 572/583 后 collect_factors 逐只撞问财熔断日志刷 5 分钟到 1800s 硬顶。
        # 现在:检测到 pywencai.breaker_open() → 干净收尾,不再无意义空磨。
        try:
            from data.sources.pywencai import breaker_open as _pw_open
            if _pw_open():
                print(f'[kline_prefetch] ⚡ 问财已熔断 → 跳过因子焐热+多因子海选(都依赖问财) → 干净收尾', flush=True)
                # status 必须是 success/error/skipped(PG job_runs.status 是枚举,'ok' 会 INSERT 失败被吞 →
                # 当日无运行记录,下游 _wait_kline_prefetch 空等满 300s;2026-07-16 修)
                _log_run(job, 'success', error=f'{msg}; 问财熔断,已跳过 factor+mf',
                         started_at=started, finished_at=datetime.now().isoformat(), notify=False)
                return
        except Exception:
            pass

        # 顺便焐 collect_factors(内部含 full_valuation 同花顺 + pywencai 问财,都是慢源,TTL 1天)→
        # 盘中选股/取因子读暖缓存、0 调慢源,不再 09:45 逐只现调把线程池打满(雪崩的真主因)。
        # 盘后非高峰 + 全源熔断保护,慢源失败快速跳过。
        vwarm = 0
        _pw_seen_open = 0
        try:
            from fundamental_scoring import collect_factors as _cf
            try:
                from data.sources.pywencai import breaker_open as _pw_open2
            except Exception:
                def _pw_open2():
                    return False
            for c in pool:
                if _left() < 180:
                    print(f'[kline_prefetch] ⏳ 预算剩 {_left():.0f}s,因子焐热提前收尾', flush=True)
                    break
                # ⚠️ 问财熔断是瞬时状态(120s 冷却会过期),入口单点检查有时序漏洞(7-2 实锤:
                # 17:03 入口检查时冷却恰好过期没跳过 → 进循环逐只再撞、熔断反复重开磨 15min+)。
                # → 循环内持续检查:累计 3 次见它开着,断定问财今天不行,整段收尾。
                if _pw_open2():
                    _pw_seen_open += 1
                    if _pw_seen_open >= 3:
                        print(f'[kline_prefetch] ⚡ 问财熔断循环内反复触发 → 因子焐热提前收尾(已焐 {vwarm})', flush=True)
                        break
                try:
                    f = _cf(c)
                    if f and any(v is not None for v in f.values()):
                        vwarm += 1
                except Exception:
                    pass
        except Exception as e:
            print(f'[kline_prefetch] 因子焐热不可用: {e}')
        print(f'[kline_prefetch] 因子(含估值/问财)焐热 {vwarm}/{len(pool)}')

        # 盘后焐多因子选股结果(mf_screen Redis 缓存):盘后算好选股池(默认中证A500)横截面排名,写长 TTL(到次日早盘)。
        # → 09:45 综合选股/晨报用 cache_only 只读暖缓存,**本步失败(缓存冷)就跳过,绝不在选股高峰现拉全池**。
        # index_code 不显式传 → 继承 DEFAULT_INDEX(config.SELECTION_INDEX_UNIVERSE),与早盘读用同一键。
        if _left() < 300:
            print(f'[kline_prefetch] ⏳ 预算剩 {_left():.0f}s,跳过多因子海选焐热(早盘将跳过多因子,不现拉)', flush=True)
        else:
            # ⚠️ screen_index_cached 是无界调用(2026-07-06 修):源况差时实测跑 44min —— 7-3 检查点
            # 剩 13min 预算放行后,它把任务顶穿 2700s 切断+发"数据源暂不可用"误报,孤儿 17:46 才完。
            # 套硬超时=剩余预算-60s:超时留孤儿给底层,任务自身按时干净收尾。
            try:
                from multi_factor_screener import screen_index_cached as _mfs
                _mfr = _call_with_hard_timeout(
                    '多因子海选焐热',
                    lambda: _mfs(n=25, add_sector_leaders=True, workers=1,
                                 force=True, ttl=24 * 3600),   # 24h:盘后焐,次日早盘读得到;每日盘后覆盖刷新
                    timeout=max(60, int(_left()) - 60))
                print(f'[kline_prefetch] 多因子选股焐热 {len(_mfr.get("top", []))} 只')
            except TimeoutError:
                print('[kline_prefetch] ⏳ 多因子海选焐热超预算,放弃(早盘将跳过多因子,不现拉)', flush=True)
            except Exception as e:
                print(f'[kline_prefetch] 多因子选股焐热失败(早盘将跳过多因子,不现拉): {type(e).__name__}: {str(e)[:60]}')
        _log_run(job, 'success' if ok else 'error',
                 error=f'{msg} fv={vwarm}' if ok else f'no_kline_warmed; {msg}',
                 started_at=started, finished_at=datetime.now().isoformat())
    except Exception as e:
        _log_run(job, 'error', error=str(e), started_at=started,
                 finished_at=datetime.now().isoformat())


def _push_report(title: str, body: str):
    """日常报告推送(默认 QQ webhook,主渠道全挂自动兜底邮件)。"""
    try:
        from notification_router import send
        send('report', title, body)
    except Exception:
        print(f'{title}\n{body}')


def _push_archive(title: str, body: str):
    """存档类长文推送(周报/AI评估等):邮件+QQ,邮件留档。"""
    try:
        from notification_router import send
        send('archive', title, body)
    except Exception:
        print(f'{title}\n{body}')


def _push_error(title: str, body: str):
    """告警推送(监控触发/任务失败/风险预警 → QQ 即时)"""
    try:
        from notification_router import send
        send('alert', title, body)
    except Exception:
        print(f'[ERROR PUSH FAILED] {title}\n{body}')


def _push_daily(title: str, body: str):
    """每日推送 — 与 _push_report 同路由(默认 QQ),保留别名兼容旧调用点。"""
    _push_report(title, body)


def _holdings_codes():
    """取持仓代码列表 [(code, name)],失败返回 []。"""
    try:
        from portfolio_db import portfolio_db
        out = []
        for s in (portfolio_db.get_all_stocks() or []):
            if isinstance(s, dict):
                c = s.get('code') or s.get('symbol')
                if c:
                    out.append((str(c), s.get('name', '')))
            elif s:
                out.append((str(s), ''))
        return out
    except Exception:
        return []


def _scan_holdings_with_snapshot():
    """持仓逐只扫描(零逐只K线接口):盘后指标快照 + 持仓成本 + 批量实时行情。

    晨报AI(09:00)/早盘持仓(10:05)/尾盘持仓(14:30)共用。
    返回 [{'code','name','price','change','pnl','sell_score','sell_reasons',
           'buy_signal','buy_reason','rollover_level','rollover_reason'}],失败返回 []。
    卖出风险分: 破MA60(+2)/破MA20(+1)/VaR95>5%(+1)/年回撤>40%(+1)/浮亏>10%(+1)/
               缠论卖点(+1)/盘中大跌>5%(+1)/连涨转弱确认(+1~2)
    买点: 缠论 一买/二买/三买/底背驰
    """
    try:
        from portfolio_db import portfolio_db as _pdb
        holds = [h for h in (_pdb.get_all_stocks() or []) if isinstance(h, dict) and h.get('code')]
    except Exception as e:
        print(f'[_scan_holdings] 读取持仓失败: {type(e).__name__}: {str(e)[:80]}', flush=True)
        return []
    codes = [str(h['code']) for h in holds]
    print(f'[_scan_holdings] 持仓 {len(codes)} 只, 开始批量拉行情', flush=True)
    quotes = {}
    _qt0 = time.time()
    try:
        for i in range(0, len(codes), 20):
            quotes.update(datahub.quotes(codes[i:i + 20]) or {})
    except Exception as e:
        print(f'[_scan_holdings] 批量行情失败: {type(e).__name__}', flush=True)
    print(f'[_scan_holdings] 行情拿到 {len(quotes)} 只, 耗时 {time.time()-_qt0:.1f}s, 开始逐只算指标', flush=True)

    def _snapf(snap, *keys):
        for k in keys:
            v = snap.get(k)
            if v not in (None, ''):
                try:
                    return float(v)
                except (TypeError, ValueError):
                    return None
        return None

    scans = []
    for h in holds:
        try:
            code = str(h['code'])
            snap = get_indicator_snapshot(code) or {}
            nosnap = not snap  # 冷启动/快照断档:技术指标缺失,只剩行情维度
            q = quotes.get(code) or {}
            price = float(q.get('price') or 0)
            change = float(q.get('change_pct') or 0)
            cost = float(h.get('cost_price') or h.get('cost') or 0)
            pnl = round((price - cost) / cost * 100, 1) if (price > 0 and cost > 0) else None
            ma20, ma60 = _snapf(snap, 'ma20', 'MA20'), _snapf(snap, 'ma60', 'MA60')
            var95, mdd = _snapf(snap, 'var95'), _snapf(snap, 'max_drawdown')
            chan = str(snap.get('chan_signal') or '')
            score, reasons = 0, []
            if price > 0 and ma60 and price < ma60 * 0.98:
                score += 2; reasons.append(f'破MA60({ma60:.2f})')
            elif price > 0 and ma20 and price < ma20:
                score += 1; reasons.append(f'破MA20({ma20:.2f})')
            if var95 is not None and var95 > 0.05:
                score += 1; reasons.append(f'VaR95 {var95 * 100:.1f}%')
            if mdd is not None and mdd < -0.40:
                score += 1; reasons.append(f'年回撤{mdd * 100:.0f}%')
            if pnl is not None and pnl <= -10:
                score += 1; reasons.append(f'浮亏{pnl}%')
            if '卖' in chan or '顶背驰' in chan:
                score += 1; reasons.append(f'缠论{chan}')
            if change <= -5:
                score += 1; reasons.append(f'盘中大跌{change:.1f}%')
            rollover = {'level': 0, 'reason': ''}
            try:
                from strategy_signals import evaluate_rise_rollover
                # 当日盘后快照已经把“今日”作为触发日算过，直接读结果；
                # 盘前/盘中读昨日快照时，才用今日实时价评估，避免同一根 K 线既进上涨段又当触发日。
                if (snap.get('rise_rollover_as_of') == datetime.now().strftime('%Y-%m-%d')
                        and isinstance(snap.get('rise_rollover'), dict)):
                    rollover = snap['rise_rollover']
                else:
                    rollover = evaluate_rise_rollover(
                        snap.get('rise_rollover_setup') or {}, price, change,
                        float(q.get('vol_ratio') or 0),
                    )
                rr_score = int(rollover.get('risk_score') or 0)
                if rr_score:
                    score += rr_score
                    reasons.append(f"连涨后{rollover.get('level_name', '转弱')}")
            except Exception:
                rollover = {'level': 0, 'reason': ''}
            buy_sig = any(k in chan for k in ('一买', '二买', '三买', '底背驰'))
            qty = 0.0
            try:
                qty = float(h.get('quantity') or h.get('shares') or 0)
            except (TypeError, ValueError):
                pass
            scans.append({'code': code, 'name': q.get('name') or h.get('name', ''),
                          'price': price or None, 'change': change, 'pnl': pnl,
                          'mv': round(price * qty, 0) if (price > 0 and qty > 0) else None,
                          'var95': var95, 'nosnap': nosnap,
                          'sell_score': score, 'sell_reasons': reasons,
                          'buy_signal': buy_sig, 'buy_reason': f'缠论{chan}' if buy_sig else '',
                          'rollover_level': int(rollover.get('level') or 0),
                          'rollover_action': rollover.get('action') or 'hold',
                          'rollover_reason': rollover.get('reason') or '',
                          'rise_rollover': rollover})
        except Exception:
            continue
    return scans


# =====================================================================
# 🆕 整合后的新任务（原始任务函数保留不动，仅此为新的调度入口）
# =====================================================================

_WENCAI_PREFETCH_JOBS = [
    ('低价擒牛', 'low_price_bull_selector', 'LowPriceBullSelector', 'get_low_price_stocks'),
    ('小市值',   'small_cap_selector',      'SmallCapSelector',     'get_small_cap_stocks'),
    ('净利增长', 'profit_growth_selector',  'ProfitGrowthSelector', 'get_profit_growth_stocks'),
    ('低估值',   'value_stock_selector',    'ValueStockSelector',   'get_value_stocks'),
]

_WENCAI_REFERENCE_ORDER = (
    '低价擒牛', '低估值', '主力资金', '小市值', '净利增长',
)
_WENCAI_GROUP_TIMEOUTS = {
    '低价擒牛': 45, '小市值': 45, '净利增长': 45, '低估值': 45,
    '主力资金': 20,
}
_WENCAI_RETRY_BUDGETS = {
    '低价擒牛': 1, '小市值': 1, '净利增长': 1, '低估值': 1,
    '主力资金': 0,
}

_WENCAI_SOURCE_LABELS = {
    '主力资金': '问财·主力',
    '低价擒牛': '问财·低价',
    '小市值': '问财·小市值',
    '净利增长': '问财·净利',
    '低估值': '问财·低估值',
}

_WENCAI_STRATEGY_IDS = {
    '主力资金': 'wencai_main_force',
    '低价擒牛': 'wencai_low_price',
    '小市值': 'wencai_small_cap',
    '净利增长': 'wencai_profit_growth',
    '低估值': 'wencai_value',
}

_WENCAI_DEFINITION_TARGETS = {
    '主力资金': ('main_force_selector', 'MainForceStockSelector', 'get_main_force_stocks'),
    **{name: (module, class_name, method) for name, module, class_name, method
       in _WENCAI_PREFETCH_JOBS},
}


def _wencai_definition_hash(strategy_name: str) -> str:
    """Fingerprint actual selector implementation without pretending it is one fixed query."""
    import hashlib
    import inspect
    target = _WENCAI_DEFINITION_TARGETS.get(strategy_name)
    identity = ':'.join(target or (strategy_name, 'unknown'))
    try:
        module_name, class_name, method_name = target
        method = getattr(getattr(__import__(module_name), class_name), method_name)
        identity += ':' + inspect.getsource(method)
    except Exception:
        pass
    return hashlib.sha256(identity.encode('utf-8')).hexdigest()


def _prefetch_one_wencai_group(strategy_name: str, use_cache: bool) -> None:
    """Fetch and persist exactly one Wencai group inside its own process."""
    import strategy_cache as _sc

    if strategy_name == '主力资金':
        from main_force_selector import MainForceStockSelector

        def fetch():
            selector = MainForceStockSelector()
            ok, frame, message = selector.get_main_force_stocks_cached(
                days_ago=5, use_cache=use_cache,
            )
            if ok and frame is not None and len(frame) > 0:
                frame = selector.get_top_stocks(frame, top_n=5)
            return ok, frame, message
    else:
        target = next(
            (row for row in _WENCAI_PREFETCH_JOBS if row[0] == strategy_name),
            None,
        )
        if target is None:
            raise ValueError('unknown_wencai_strategy')
        _name, module_name, class_name, method_name = target
        module = __import__(module_name)
        selector = getattr(module, class_name)()
        fetch = lambda: getattr(selector, method_name)(top_n=5)

    ok, frame, message = _sc.cached(
        strategy_name, fetch, use_cache=use_cache,
    )
    if not ok or frame is None or not hasattr(frame, 'empty') or frame.empty:
        _sc.record_failure(strategy_name, message or 'empty_result')


def _prefetch_wencai_batch(*, use_cache: bool, log_job: str) -> dict:
    """Run five isolated groups in fixed order with a hard aggregate budget."""
    import time as _time
    import strategy_cache as _sc
    from jobs.isolated_runtime import run_isolated_task

    diagnostics = []
    results = {}
    for strategy_name in _WENCAI_REFERENCE_ORDER:
        started_at = datetime.now().astimezone()
        started = _time.monotonic()
        timeout = _WENCAI_GROUP_TIMEOUTS[strategy_name]
        isolated = run_isolated_task(
            f'wencai:{strategy_name}',
            _prefetch_one_wencai_group,
            (strategy_name, use_cache),
            {},
            timeout_seconds=timeout,
            cancel_grace_seconds=1,
        )
        elapsed = round(_time.monotonic() - started, 3)
        finished_at = datetime.now().astimezone()
        isolated_status = str(isolated.get('status') or 'error')
        if isolated_status != 'complete':
            failure_code = (
                'timeout' if isolated_status in {'timeout', 'deadline_exceeded'}
                else _sc.classify_failure(isolated.get('error_category') or isolated_status)
            )
            _sc.record_failure(strategy_name, isolated_status, code=failure_code)
        failure = _sc.load_failure(strategy_name) or {}
        cache = _sc.cache_status(strategy_name)
        frame = _sc.load(strategy_name) if cache.get('cache_present') else None
        cache_ready = bool(
            frame is not None and hasattr(frame, 'empty') and not frame.empty
        )
        failure_code = failure.get('failure_code')
        status = (
            'ready' if isolated_status == 'complete' and cache_ready and not failure_code else
            'cached_degraded' if cache_ready else 'failed'
        )
        if status == 'ready':
            _sc.clear_failure(strategy_name)
            failure_code = None
        elif failure_code is None:
            failure_code = failure.get('failure_code') or 'empty_result'
        diagnostic = {
            'strategy': strategy_name,
            'status': status,
            'started_at': started_at.isoformat(timespec='seconds'),
            'finished_at': finished_at.isoformat(timespec='seconds'),
            'elapsed_seconds': elapsed,
            'timeout_seconds': timeout,
            'retry_budget': _WENCAI_RETRY_BUDGETS[strategy_name],
            'failure_code': failure_code,
            'cache_key': cache.get('cache_key'),
            'cache_age_seconds': cache.get('cache_age_seconds'),
            'result_as_of': cache.get('result_as_of'),
            'circuit_scope': f'isolated_process:{_WENCAI_STRATEGY_IDS[strategy_name]}',
            'isolation': isolated.get('isolation') or 'spawn',
        }
        _sc.record_run(strategy_name, diagnostic)
        diagnostics.append(diagnostic)
        results[strategy_name] = (
            cache_ready, frame, status if cache_ready else str(failure_code or 'failed')
        )
        print(
            f'[{log_job}] {"✅" if cache_ready else "⚠️"} {strategy_name} '
            f'{len(frame) if cache_ready else 0}只 status={status} elapsed={elapsed:.1f}s '
            f'failure={failure_code or "none"}',
            flush=True,
        )
    return {
        'available': sum(1 for row in diagnostics if row['status'] in {'ready', 'cached_degraded'}),
        'diagnostics': diagnostics,
        'results': results,
        'max_elapsed_seconds': sum(_WENCAI_GROUP_TIMEOUTS.values()) + len(_WENCAI_REFERENCE_ORDER),
    }


def _openapi_trial_reference_enabled() -> bool:
    """Explicit rollback switch; default remains the legacy reference lane."""
    return os.getenv('WENCAI_REFERENCE_SOURCE', 'legacy').strip().lower() == 'openapi_trial'


def task_strategy_prefetch():
    """🏦 按固定顺序逐进程隔离预取五组问财参考。"""
    job = 'strategy_prefetch'
    if _skip_if_not_trading(job):
        return
    started = datetime.now().isoformat()
    if _openapi_trial_reference_enabled():
        _log_run(job, 'skipped', error='legacy_disabled_openapi_trial',
                 started_at=started, finished_at=datetime.now(_RUN_TIMEZONE).isoformat(),
                 notify=False)
        return
    batch = _prefetch_wencai_batch(use_cache=False, log_job=job)
    done, total = batch['available'], len(_WENCAI_REFERENCE_ORDER)
    _log_run(
        job, 'success' if done else 'skipped',
        error=(f'prefetched {done}/{total}' if done
               else 'source_unavailable 0/5(问财参考不可达;本地主链继续)'),
        started_at=started, finished_at=datetime.now().isoformat(), notify=False,
    )


def task_strategy_prefetch_retry():
    """09:30 软重试：按固定顺序逐组隔离补缓存，主力资金等待最短。"""
    job = 'strategy_prefetch_retry'
    if _skip_if_not_trading(job):
        return
    started = datetime.now().isoformat()
    if _openapi_trial_reference_enabled():
        _log_run(job, 'skipped', error='legacy_disabled_openapi_trial',
                 started_at=started, finished_at=datetime.now(_RUN_TIMEZONE).isoformat(),
                 notify=False)
        return
    batch = _prefetch_wencai_batch(use_cache=True, log_job=job)
    done = batch['available']
    _log_run(
        job, 'success' if done else 'skipped',
        error=(f'available {done}/5' if done
               else 'source_unavailable 0/5(问财仍不可达,非核心源)'),
        started_at=started,
        finished_at=datetime.now().isoformat(),
        notify=False,
    )


def _iwencai_shadow_group_to_file(
    name: str, filename: str, expected_market_as_of: str | None = None,
) -> None:
    """Child process persists only bounded diagnostics, never a credential."""
    import json as _json
    import os as _os
    from data.sources.iwencai_openapi import run_group

    result = run_group(name, expected_market_as_of=expected_market_as_of)
    fd = _os.open(filename, _os.O_CREAT | _os.O_EXCL | _os.O_WRONLY, 0o600)
    with _os.fdopen(fd, 'w', encoding='utf-8') as handle:
        _json.dump(result, handle, ensure_ascii=False)


def _iwencai_shadow_isolated(
    old_reference: dict, *, cached_verified=None,
    expected_market_as_of: str | None = None,
    current_market_as_of: str | None = None,
) -> dict:
    import json as _json
    import os as _os
    import tempfile as _tempfile
    from data.sources.iwencai_openapi import market_date_for_group, run_shadow
    from jobs.isolated_runtime import run_isolated_task

    with _tempfile.TemporaryDirectory(prefix='iwencai-shadow-') as directory:
        def group_runner(name):
            if name in (cached_verified or {}):
                return dict(cached_verified[name])
            filename = _os.path.join(directory, str(len(_os.listdir(directory))) + '.json')
            group_as_of = market_date_for_group(name, expected_market_as_of, current_market_as_of)
            isolated = run_isolated_task(
                'iwencai_openapi:' + name, _iwencai_shadow_group_to_file,
                (name, filename, group_as_of), {},
                timeout_seconds=35, cancel_grace_seconds=1,
            )
            if isolated.get('status') != 'complete':
                return {'name': name, 'status': (
                    'timeout' if isolated.get('status') == 'timeout' else 'isolated_error'),
                    'picks': [], 'pages_fetched': 0, 'schema_valid': False,
                    'data_as_of': None}
            try:
                with open(filename, encoding='utf-8') as handle:
                    return _json.load(handle)
            except (OSError, ValueError):
                return {'name': name, 'status': 'result_unavailable', 'picks': [],
                        'pages_fetched': 0, 'schema_valid': False, 'data_as_of': None}

        return run_shadow(
            old_reference, group_runner=group_runner,
            expected_market_as_of=expected_market_as_of,
            current_market_as_of=current_market_as_of,
        )


def _iwencai_shadow_premarket_path():
    """Private date-scoped cache; only bounded diagnostics, never the API key."""
    from pathlib import Path
    from _bootstrap import DB_DIR

    root = Path(os.getenv('FOLIANT_RUNTIME_DATA_DIR') or DB_DIR).expanduser().resolve()
    directory = root / 'iwencai_openapi_shadow'
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    return directory / (datetime.now(_RUN_TIMEZONE).date().isoformat() + '-premarket.json')


def _iwencai_quality_detail(result):
    missing_dates = [group['name'] for group in result.get('groups', [])
                     if 'as_of_not_verified' in (group.get('failure_reasons') or [])]
    detail = (f"status={result['status']};data={result['data_groups']}/5;"
              f"verified={result.get('semantic_verified_groups', 0)}/5")
    return detail + (';date_unverified=' + ','.join(missing_dates) if missing_dates else '')


def _iwencai_shadow_job_status(result: dict) -> str:
    if result.get('status') == 'complete' and result.get('semantic_verified_groups') == 5:
        return 'success'
    return 'skipped' if result.get('status') == 'credential_missing' else 'degraded'


def task_iwencai_openapi_shadow_premarket():
    """Sample before legacy prefetch; never waits for or changes formal selection."""
    job = 'iwencai_openapi_shadow_premarket'
    if _skip_if_not_trading(job):
        return
    started = datetime.now(_RUN_TIMEZONE).isoformat()
    try:
        from data.sources.iwencai_openapi import configured_key
        if not configured_key():
            _log_run(job, 'skipped', error='credential_missing', started_at=started,
                     finished_at=datetime.now(_RUN_TIMEZONE).isoformat(), notify=False)
            return
        path = _iwencai_shadow_premarket_path()
        if path.exists():
            _log_run(job, 'skipped', error='same_day_shadow_cached', started_at=started,
                     finished_at=datetime.now(_RUN_TIMEZONE).isoformat(), notify=False)
            return
        from data.research_store import ResearchStore
        expected_market_as_of = ResearchStore(ensure_schema=False).expected_market_as_of(
            datetime.now(_RUN_TIMEZONE).date().isoformat(), inclusive=False,
        )
        if not expected_market_as_of:
            _log_run(job, 'skipped', error='expected_market_as_of_unavailable',
                     started_at=started,
                     finished_at=datetime.now(_RUN_TIMEZONE).isoformat(), notify=False)
            return
        result = _iwencai_shadow_isolated(
            {}, expected_market_as_of=expected_market_as_of,
        )
        result['sampling_slot'] = 'premarket'
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            json.dump(result, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        _log_run(job, _iwencai_shadow_job_status(result),
                 error=_iwencai_quality_detail(result),
                 started_at=started, finished_at=datetime.now(_RUN_TIMEZONE).isoformat(),
                 notify=False)
    except Exception as exc:
        _log_run(job, 'error', error=f'{type(exc).__name__}:shadow_failed',
                 started_at=started, finished_at=datetime.now(_RUN_TIMEZONE).isoformat(),
                 notify=False)


def _iwencai_shadow_attach(slot: str, *, cache_only: bool = False):
    """Append diagnostic artifact to formal run; no ranking or notification side effect."""
    job = ('iwencai_openapi_shadow' if slot == 'premarket' else
           'iwencai_openapi_shadow_' + slot)
    if _skip_if_not_trading(job):
        return
    if slot == 'premarket' and not _wait_task_dependency(job, 'unified_selection'):
        now_iso = datetime.now(_RUN_TIMEZONE).isoformat()
        _log_run(job, 'skipped', error='dependency unified_selection not ready',
                 started_at=now_iso, finished_at=now_iso, notify=False)
        return
    started = datetime.now(_RUN_TIMEZONE).isoformat()
    try:
        from data.research_store import ResearchStore
        store = ResearchStore(ensure_schema=False)
        formal = store.latest_formal_selection() or {}
        if str(formal.get('selection_date') or '') != datetime.now(_RUN_TIMEZONE).date().isoformat():
            _log_run(job, 'skipped', error='formal_selection_not_current',
                     started_at=started, finished_at=datetime.now(_RUN_TIMEZONE).isoformat(),
                     notify=False)
            return
        artifacts = formal.get('artifacts') or {}
        artifact_type = ('iwencai_openapi_shadow' if slot == 'premarket' else
                         'iwencai_openapi_shadow_' + slot)
        if artifact_type in artifacts:
            _log_run(job, 'skipped', error='same_run_shadow_cached',
                     started_at=started, finished_at=datetime.now(_RUN_TIMEZONE).isoformat(),
                     notify=False)
            return
        old = (artifacts.get('wencai_strategy_runs') or {}).get('payload') or {}
        expected_market_as_of = str(
            (formal.get('metadata') or {}).get('market_as_of')
            or formal.get('market_as_of') or ''
        ) or None
        from data.sources.iwencai_openapi import configured_key, run_shadow
        cached = None
        if slot == 'premarket':
            path = _iwencai_shadow_premarket_path()
            if path.exists():
                with path.open(encoding='utf-8') as handle:
                    cached = json.load(handle)
                if (cached.get('sampling_slot') != 'premarket' or
                        str(cached.get('executed_at') or '')[:10] !=
                        datetime.now(_RUN_TIMEZONE).date().isoformat() or
                        len(cached.get('groups') or []) != 5):
                    raise ValueError('invalid_premarket_cache')
            elif cache_only:
                _log_run(job, 'skipped', error='premarket_cache_not_available',
                         started_at=started,
                         finished_at=datetime.now(_RUN_TIMEZONE).isoformat(),
                         notify=False)
                return
        current_market_as_of = started[:10] if slot in {'afternoon', 'postclose'} else None
        if cached:
            rows = {row['name']: row for row in cached['groups']}
            result = run_shadow(
                old, group_runner=lambda name: dict(rows[name]),
                expected_market_as_of=expected_market_as_of,
            )
            result['sampled_at'] = cached['executed_at']
        else:
            result = (_iwencai_shadow_isolated(
                          old, expected_market_as_of=expected_market_as_of,
                          current_market_as_of=current_market_as_of,
                      ) if configured_key() else
                      run_shadow(old, key='',
                                 expected_market_as_of=expected_market_as_of,
                                 current_market_as_of=current_market_as_of))
            result['sampled_at'] = result['executed_at']
        result['sampling_slot'] = slot
        result['selection_run_id'] = str(formal.get('run_id') or '')
        result['selection_date'] = str(formal.get('selection_date') or '')
        store.save_selection_artifact(formal['run_id'], artifact_type, result)
        _log_run(job, _iwencai_shadow_job_status(result),
                 error=_iwencai_quality_detail(result),
                 started_at=started, finished_at=datetime.now(_RUN_TIMEZONE).isoformat(),
                 notify=False)
    except Exception as exc:
        _log_run(job, 'error', error=f'{type(exc).__name__}:shadow_failed',
                 started_at=started, finished_at=datetime.now(_RUN_TIMEZONE).isoformat(),
                 notify=False)


def task_iwencai_openapi_shadow():
    _iwencai_shadow_open_retry()


def _iwencai_shadow_open_retry():
    """At 10:40 retry only unverified premarket groups, preserving verified evidence."""
    job = 'iwencai_openapi_shadow'
    if _skip_if_not_trading(job):
        return
    started = datetime.now(_RUN_TIMEZONE).isoformat()
    try:
        from data.research_store import ResearchStore
        from data.sources.iwencai_openapi import configured_key

        store = ResearchStore(ensure_schema=False)
        formal = store.latest_formal_selection() or {}
        if str(formal.get('selection_date') or '') != datetime.now(_RUN_TIMEZONE).date().isoformat():
            _iwencai_shadow_attach('premarket')
            return
        artifacts = formal.get('artifacts') or {}
        premarket = (artifacts.get('iwencai_openapi_shadow') or {}).get('payload') or {}
        if not premarket:
            _iwencai_shadow_attach('premarket')
            return
        if 'iwencai_openapi_shadow_open_retry' in artifacts:
            _log_run(job, 'skipped', error='same_run_retry_cached', started_at=started,
                     finished_at=datetime.now(_RUN_TIMEZONE).isoformat(), notify=False)
            return
        rows = {row.get('name'): row for row in (premarket.get('groups') or [])
                if isinstance(row, dict)}
        verified = {name: row for name, row in rows.items()
                    if row.get('semantic_verified')}
        retry_names = [name for name in ('低价擒牛', '低估值', '主力资金', '小市值', '净利增长')
                       if name in rows and name not in verified]
        if not retry_names or not configured_key():
            _log_run(job, 'skipped', error=('all_groups_verified' if not retry_names
                                           else 'credential_missing'), started_at=started,
                     finished_at=datetime.now(_RUN_TIMEZONE).isoformat(), notify=False)
            return
        old = (artifacts.get('wencai_strategy_runs') or {}).get('payload') or {}
        expected_market_as_of = str(
            (formal.get('metadata') or {}).get('market_as_of')
            or formal.get('market_as_of') or ''
        ) or None
        result = _iwencai_shadow_isolated(
            old, cached_verified=verified,
            expected_market_as_of=expected_market_as_of,
            current_market_as_of=started[:10],
        )
        result['sampled_at'] = result['executed_at']
        result['base_sampled_at'] = premarket.get('sampled_at')
        result['sampling_slot'] = 'open_retry'
        result['retry_group_names'] = retry_names
        result['selection_run_id'] = str(formal.get('run_id') or '')
        result['selection_date'] = str(formal.get('selection_date') or '')
        store.save_selection_artifact(formal['run_id'],
                                      'iwencai_openapi_shadow_open_retry', result)
        _log_run(job, _iwencai_shadow_job_status(result),
                 error=_iwencai_quality_detail(result),
                 started_at=started, finished_at=datetime.now(_RUN_TIMEZONE).isoformat(),
                 notify=False)
    except Exception as exc:
        _log_run(job, 'error', error=f'{type(exc).__name__}:shadow_retry_failed',
                 started_at=started, finished_at=datetime.now(_RUN_TIMEZONE).isoformat(),
                 notify=False)


def task_iwencai_openapi_shadow_afternoon():
    _iwencai_shadow_attach('afternoon')


def task_iwencai_openapi_shadow_postclose():
    _iwencai_shadow_attach('postclose')


def task_unified_selection():
    """本地 PIT/五策略/技术基因组产出 TOP15；外部源只作参考。"""
    job = 'unified_selection'
    if _skip_if_not_trading(job):
        return
    started = datetime.now().isoformat()
    main_error = None
    try:
        # 1. 本地 PIT 数据仓先独立产出并持久化。外部参考即使超时也不能延迟
        #    数据门槛判断，更不能在本地仓不完整时成为救援候选。
        #    交易日历是本地准入的一部分，可刷新到选择日以确认当天开闭市；
        #    行情与估值仍严格停在决策上下文的已完成市场截止日。瞬时失败时
        #    refresh_calendar_for_day 会复用同目标日的完整双源日历缓存。
        from data.research_sync import ResearchSourceUnavailable, ResearchSynchronizer
        from analysis.local_stock_selector import _normalize_reference
        selection_date = datetime.now().strftime('%Y-%m-%d')
        syncer = ResearchSynchronizer()
        selector, context, effective_market_date = _preopen_research_context(
            syncer, selection_date
        )
        try:
            repair = syncer.repair_daily_market_if_missing(effective_market_date)
        except ResearchSourceUnavailable as exc:
            detail = _research_unavailable_detail(
                effective_market_date, exc, next_retry='next_selection_cycle'
            )
            _log_run(job, 'skipped', error=f'source_unavailable: {detail}',
                     started_at=started, finished_at=datetime.now().isoformat(), notify=False)
            _notify_data_unavailable(job, detail, source=exc.source)
            return
        if repair.get('repaired'):
            print('[unified_selection] 🧰 ' + _research_repair_detail(effective_market_date, repair),
                  flush=True)
        local_result = selector.run(selection_date, persist=True)
        from jobs.decision_loop_jobs import refresh_quality
        refresh_quality(syncer.store)
        local_candidates = local_result.get('candidates', [])
        if not local_candidates:
            reason = local_result.get('metadata', {}).get('reason', 'local selector returned no candidates')
            raise RuntimeError(f'本地选股未产出: {reason}')
        local_strategy_reference = local_result.get('local_strategy_reference') or {}

        # 2. 问财继续保留一段时间，仅作外部发现/对照。独立短截止时间结束后，
        #    参考结果附着到已存在的本地 run，不重新计算正式分数。
        wencai_scan_error = ''
        if _openapi_trial_reference_enabled():
            # Trial OpenAPI attaches later as a separate, explicitly unverified
            # reference. Never call or silently reuse the legacy selector here.
            strategy_scan = {'results': {}}
            wencai_scan_error = 'legacy_disabled_openapi_trial'
        else:
            try:
                strategy_scan = _call_with_hard_timeout(
                    '问财参考', _run_strategy_scans, timeout=45
                )
            except Exception as _wre:
                wencai_scan_error = f'{type(_wre).__name__}:{str(_wre)[:240]}'
                print(f'[unified_selection] 问财参考放弃(不影响本地主链): '
                      f'{type(_wre).__name__}')
                strategy_scan = {'results': {}}
        wencai_reference = []
        wencai_strategy_runs = {
            'version': 'wencai-reference-v3',
            'executed_at': datetime.now().astimezone().isoformat(timespec='seconds'),
            'strategies': {},
            'reference_affects_membership': False,
        }
        import strategy_cache as _strategy_cache
        wencai_nominations = []
        for sname in _WENCAI_REFERENCE_ORDER:
            ok, df, msg = strategy_scan.get('results', {}).get(
                sname, (False, None, wencai_scan_error or 'strategy_result_missing')
            )
            strategy_picks = []
            strategy_id = _WENCAI_STRATEGY_IDS.get(
                sname, 'wencai_' + str(sname).strip().lower().replace(' ', '_')
            )
            definition_hash = _wencai_definition_hash(sname)
            strategy_version = f'{wencai_strategy_runs["version"]}:{definition_hash[:12]}'
            if ok and df is not None:
                for rank, (_, row) in enumerate(df.iterrows(), 1):
                    code = next((row[c] for c in ['股票代码', 'code', 'symbol'] if c in row.index), None)
                    if code:
                        pick = {
                            'symbol': code,
                            'name': next((row[c] for c in ['股票简称', 'name', '名称']
                                          if c in row.index), None),
                            'source_labels': [_WENCAI_SOURCE_LABELS.get(sname, sname)],
                        }
                        wencai_reference.append(pick)
                        strategy_picks.append(pick)
                        wencai_nominations.append({
                            'symbol': code, 'lane': 'reference',
                            'strategy_id': strategy_id,
                            'strategy_version': strategy_version,
                            'lane_rank': rank, 'lane_score_raw': 0,
                            'priority_weight': 0,
                            'evidence': {'source': 'wencai', 'reference_only': True},
                        })
            run_diagnostic = _strategy_cache.load_run(sname) or {}
            diagnostic_status = str(run_diagnostic.get('status') or '')
            reference_status = (
                'ready' if ok and diagnostic_status in {'', 'ready'} else
                'degraded' if ok else 'failed'
            )
            wencai_strategy_runs['strategies'][sname] = {
                'strategy_id': strategy_id,
                'strategy_version': strategy_version,
                'definition_hash': definition_hash,
                'status': reference_status,
                'failure_code': (
                    run_diagnostic.get('failure_code')
                    if reference_status == 'degraded' else
                    None if ok else _strategy_cache.classify_failure(msg)
                ),
                **{
                    key: run_diagnostic.get(key)
                    for key in (
                        'started_at', 'finished_at', 'elapsed_seconds',
                        'timeout_seconds', 'retry_budget', 'cache_key',
                        'cache_age_seconds', 'result_as_of', 'circuit_scope',
                    )
                },
                'message': str(msg or '')[:300],
                'picks': _normalize_reference(strategy_picks),
            }
        wencai_reference = _normalize_reference(wencai_reference)
        comparison = selector._comparison(local_candidates, wencai_reference)
        local_result['wencai_reference'] = wencai_reference
        local_result['comparison'] = comparison
        try:
            selector.store.attach_selection_reference(
                local_result.get('run_id'), wencai_reference, comparison
            )
            _strategy_cache.save_artifact(
                selector.store, local_result.get('run_id'), wencai_strategy_runs
            )
            if wencai_nominations:
                fusion_policy = local_result.get('metadata', {}).get('fusion_policy') or {}
                selector.store.save_selection_strategy_records(
                    local_result.get('run_id'), wencai_nominations,
                    policy=fusion_policy,
                    policy_hash=str(local_result.get('metadata', {}).get('policy_hash') or ''),
                    selection_date=str(local_result.get('selection_date') or ''),
                    input_snapshot_id=str(local_result.get('metadata', {}).get('snapshot_id') or ''),
                    persist_policy=False,
                )
        except Exception as _are:
            print(f'[unified_selection] 问财参考保存失败(不影响本地主链): '
                  f'{type(_are).__name__}')

        # 3. 独立通道只读上述正式 run 锁定的不可变 PIT manifest。
        #    它不接收正式/问财成员、排名或分数，失败也不回填候选。
        try:
            from analysis.independent_selector import build_and_persist
            independent_selection = build_and_persist(
                str(local_result.get('run_id') or ''), store=selector.store
            )
        except Exception as _independent_error:
            independent_selection = {
                'status': 'unavailable',
                'reason': f'build_error:{type(_independent_error).__name__}',
                'top15': [], 'top5': [],
            }
            print('[unified_selection] 独立选股通道不可用(不影响正式产物): '
                  f'{type(_independent_error).__name__}: {str(_independent_error)[:100]}')
        candidates = {}
        top_list = []
        for item in local_candidates:
            code = str(item.get('symbol') or '')
            if not code:
                continue
            top_list.append(code)
            candidates[code] = {
                'score': float(item.get('total_score') or 0),
                'src': list(item.get('source_labels') or ['本地PIT']),
                'industry': item.get('industry'),
                'state': item.get('state'),
                'data_coverage': item.get('data_coverage'),
                'assigned_lane': item.get('assigned_lane'),
                'primary_strategy': item.get('primary_strategy'),
                'primary_strategy_name': item.get('primary_strategy_name'),
                'lane_rank': item.get('lane_rank'),
                'supporting_nominations': item.get('supporting_nominations') or [],
                'score_components': {
                    key: item.get(key) for key in (
                        'fundamental_score', 'technical_60_score', 'industry_score',
                        'data_quality_score', 'correction_120', 'correction_250', 'event_correction'
                    )
                },
            }
        source_count = dict(local_result.get('metadata', {}).get('lane_counts') or {})
        print(f'[unified_selection] 本地融合 {len(top_list)} 只{source_count}', flush=True)
        held_codes = {c for c, _ in _holdings_codes()}

        # 批量拉行情（一次性比15次单独调快得多）
        quotes_cache = {}
        try:
            raw = datahub.quotes(top_list)
            if isinstance(raw, dict):
                quotes_cache = raw
        except Exception:
            pass
        # 名字:独立于行情解析(开盘抢数据时行情源可能抽风,但中文名走持久缓存,
        # 不至于退化成 "600595 600595" 代码当名字)
        try:
            name_map = datahub.stock_names(top_list)
        except Exception:
            name_map = {}

        formal_top5_codes = [
            str(row.get('symbol') or row.get('code') or '')
            for row in (local_result.get('formal_top5') or [])
            if row.get('symbol') or row.get('code')
        ]

        from selection.formal_display import frozen_pe_ttm
        frozen_pe = frozen_pe_ttm(selector.store, local_result.get('metadata') or {},
                                  set(top_list) | set(formal_top5_codes))

        # 红蓝对抗只复核权威 TOP5，结论直接并进展示，不改变任何正式成员或顺序。
        # (妙想第二意见 10:30 仍独立)。best-effort:LLM 挂了红蓝列留空,不影响选股表;
        # 决策信号在此写(record_signals=True),原 selection_debate 独立任务因此跳过不重复。
        # TOP5 仍设整体硬超时；外网/LLM 异常时放弃复核，优先发布正式本地结果。
        debate_map = {}
        review_status = {'status': 'unavailable', 'expected_count': len(formal_top5_codes),
                         'completed_count': 0, 'missing_codes': formal_top5_codes}
        try:
            from selection_debate import run_selection_debate
            # ⚠️ 不能用 `with ThreadPoolExecutor(...)`:result(timeout) 抛超时后,退出 with 会
            # shutdown(wait=True) 等 worker 跑完 → 护栏形同虚设(红蓝卡死照样拖满 1800s)。
            # 改走 _call_with_hard_timeout(常驻池+不 join,孤儿线程留给底层自然结束;2026-07-16 修)。
            _dres = _call_with_hard_timeout(
                '红蓝对抗',
                lambda: run_selection_debate(formal_top5_codes, len(formal_top5_codes), False, frozen_pe=frozen_pe),
                timeout=240,
            )
            review_status = {key: _dres.get(key) for key in review_status}
            for _it in (_dres.get('items') or []):
                debate_map[str(_it.get('code'))] = _it
        except Exception as _de:
            print(f'[unified_selection] 红蓝对抗放弃(不影响选股): {type(_de).__name__}: {str(_de)[:60]}')

        # 输出（Markdown 表格,含红蓝/来源列;💼=已持仓）
        body = f'## 🎯 量化排名 TOP {len(top_list)}\n'
        body += f'📅 {datetime.now().strftime("%Y-%m-%d %H:%M")}\n'
        body += '榜单仅表示当期量化排序，不是买入推荐；已持仓请以当期持仓风控动作和价格计划为准。\n'
        data_note = _selection_data_note(local_result.get('metadata') or {})
        if review_status.get('status') != 'complete':
            data_note = (f'AI复核{review_status.get("completed_count") or 0}/'
                         f'{len(formal_top5_codes)}，部分结论缺失'
                         + (f'｜{data_note}' if data_note else ''))
        body += data_note
        # 结论先行(2026-07-02):红蓝复核结果放最上面,不用滚到表格底部才知道几只可买
        if debate_map:
            _nb = sum(1 for v in debate_map.values() if v.get('verdict') == '买入')
            _nw = sum(1 for v in debate_map.values() if v.get('verdict') == '谨慎')
            _nr = sum(1 for v in debate_map.values() if v.get('verdict') == '否决')
            body += f'结论:红蓝复核 🔴可买{_nb}只 · 🟡观望{_nw}只 · 🟢避开{_nr}只(详见表格与文末)\n'
        body += '\n'
        body += '| # | 代码 名称 | 价格 | 涨跌 | PE | 赛道分 | 红蓝 | 本地提名 |\n'
        body += '|:-:|:---------|:---:|:---:|:---:|:-:|:--:|:----|\n'
        _debate_tag = {'买入': '🔴可买', '谨慎': '🟡观望', '否决': '🟢避开'}
        for i, code in enumerate(top_list, 1):
            cinfo = candidates.get(code) or {'score': 0, 'src': []}
            score = round(cinfo['score'], 1)
            src_s = '/'.join(cinfo['src'])[:24] or '-'
            # 行情优先用批量缓存，不再逐只调 get_stock_info（省 15 次网络请求）
            q = (quotes_cache.get(code) or quotes_cache.get(str(code)[-6:]) or {})
            name = q.get('name') or name_map.get(code) or code
            price = q.get('price', '?')
            pct = q.get('change_pct', '')
            pe = frozen_pe.get(code)
            # 涨跌 emoji
            try:
                fpct = float(pct) if pct and pct != 'N/A' and pct != '?' else None
            except (ValueError, TypeError):
                fpct = None
            # A 股惯例:红涨绿跌
            arrow = '🔴' if fpct and fpct > 0 else ('🟢' if fpct and fpct < 0 else '⚪')
            held = '💼' if code in held_codes else ''

            pct_s = f'{fpct:+.2f}%' if fpct is not None else '-'
            pe_s = f'{pe:.2f}' if pe is not None else '-'
            price_s = f'{price}' if price and price != 'N/A' and price != '?' else '-'
            _dv = debate_map.get(code)
            debate_s = _debate_tag.get(_dv['verdict'], '') if _dv else '-'

            body += f'| {i} | {arrow}{held} {code} {name} | ¥{price_s} | {pct_s} | {pe_s} | {score} | {debate_s} | {src_s} |\n'

        local_lines = []
        for strategy_name, strategy_result in (
            local_strategy_reference.get('strategies') or {}
        ).items():
            rows = strategy_result.get('rows') or []
            if rows:
                names = '、'.join(
                    str(row.get('name') or row.get('symbol') or '') for row in rows
                )
                local_lines.append(f'{strategy_name}:{names}')
            elif strategy_result.get('status') == 'unavailable':
                local_lines.append(f'{strategy_name}:数据暂缺')
        if local_lines:
            body += '\n\n🧭 本地策略提名（参与正式候选，受赛道配额约束）\n' + '\n'.join(local_lines)

        if independent_selection.get('status') == 'ready':
            independent_labels = '、'.join(
                f"{row.get('symbol')} {row.get('name') or ''}".strip()
                for row in (independent_selection.get('top5') or [])
            )
            body += ('\n\n🧪 Codex 独立TOP5（同一 PIT manifest，'
                     '不读正式/问财成员与排名）\n' + independent_labels)
        else:
            body += ('\n\n⚠️ Codex 独立选股不可用：'
                     + str(independent_selection.get('reason') or '必要输入不完整')[:100])

        body += '\n\n' + _format_wencai_reference_notification(
            strategy_scan.get('results', {})
        )

        # 红蓝对抗速览(结论先行):被否决的直接点名"避开"
        if debate_map:
            _rej = [debate_map[c] for c in formal_top5_codes
                    if debate_map.get(c, {}).get('verdict') == '否决']
            _pass_n = sum(1 for v in debate_map.values() if v.get('verdict') == '买入')
            body += (f'\n\n⚔️ 红蓝对抗:{_pass_n} 只可买、{len(_rej)} 只建议避开')
            if _rej:
                body += '\n🟢 避开:' + '、'.join((r.get('name') or r['code']) for r in _rej)

        # 红蓝对抗是独立 AI review，不得修改本地正式候选或后验样本。
        _vetoed = []

        # 正式产物与显示 overlay 分离。权威 TOP15/TOP5 只从追加式 artifact 读取；
        # 当日 indicator snapshot 仅保存展示兼容字段和 artifact 引用。
        artifact_rows = []
        local_formal_rows = []
        deterministic_rows = []
        final_rows = []
        selection_comparison = {
            'availability': {'formal': False,
                             'independent': independent_selection.get('status') == 'ready',
                             'wencai': False},
            'pairwise': {}, 'triple': None,
        }
        try:
            local_by_code = {
                str(item.get('symbol') or ''): item for item in local_candidates
            }
            for rank, code in enumerate(top_list, 1):
                cinfo = candidates.get(code) or {}
                local_item = local_by_code.get(code) or {}
                q = (quotes_cache.get(code) or quotes_cache.get(str(code)[-6:]) or {})
                debate = debate_map.get(code) or {}
                local_formal_rows.append({
                    'run_id': local_result.get('run_id'),
                    'snapshot_id': local_result.get('metadata', {}).get('snapshot_id'),
                    'selection_date': local_result.get('selection_date'),
                    'market_as_of': local_result.get('metadata', {}).get('market_as_of'),
                    'valuation_as_of': local_result.get('metadata', {}).get('valuation_as_of'),
                    'financial_as_of': local_result.get('metadata', {}).get('financial_as_of'),
                    'rank': rank,
                    'code': code,
                    'local_score': round(float(cinfo.get('score') or 0), 4),
                    'score_components': local_item.get('score_components') or {},
                    'technical_state': cinfo.get('state'),
                    'data_quality': cinfo.get('data_coverage'),
                    'rule_version': local_result.get('metadata', {}).get('rule_version'),
                    'policy_hash': local_result.get('metadata', {}).get('policy_hash'),
                    'manifest_id': local_result.get('metadata', {}).get('manifest_id'),
                    'assigned_lane': cinfo.get('assigned_lane'),
                    'primary_strategy': cinfo.get('primary_strategy'),
                    'primary_strategy_name': cinfo.get('primary_strategy_name'),
                    'lane_rank': cinfo.get('lane_rank'),
                    'supporting_nominations': cinfo.get('supporting_nominations') or [],
                })
                artifact_rows.append({
                    'rank': rank,
                    'code': code,
                    'name': q.get('name') or name_map.get(code) or code,
                    'score': round(float(cinfo.get('score') or 0), 2),
                    'sources': cinfo.get('src') or [],
                    'assigned_lane': cinfo.get('assigned_lane'),
                    'primary_strategy': cinfo.get('primary_strategy'),
                    'primary_strategy_name': cinfo.get('primary_strategy_name'),
                    'lane_rank': cinfo.get('lane_rank'),
                    'supporting_nominations': cinfo.get('supporting_nominations') or [],
                    'held': code in held_codes,
                    'price': _safe_float(q.get('price')),
                    'change_pct': _safe_float(q.get('change_pct')),
                    'pe_ttm': frozen_pe.get(code),
                    'industry': (q.get('industry') or q.get('sector')
                                 or cinfo.get('industry')),
                    'primary_theme': (q.get('primary_theme') or q.get('theme')
                                      or cinfo.get('primary_theme')),
                    'debate_verdict': debate.get('verdict'),
                    'debate_confidence': debate.get('confidence'),
                    'debate_reason': debate.get('reason') or debate.get('summary'),
                    'score_components': cinfo.get('score_components') or {},
                    'local_state': cinfo.get('state'),
                    'data_coverage': cinfo.get('data_coverage'),
                })
            persisted = selector.store.formal_selection(
                str(local_result.get('run_id') or '')
            ) or {}
            if str(persisted.get('run_id') or '') != str(local_result.get('run_id') or ''):
                raise RuntimeError('formal selection artifact for local run is unavailable')
            artifacts = persisted.get('artifacts') or {}
            local_formal_rows = (artifacts.get('formal_top15') or {}).get('payload') or []
            deterministic_rows = (artifacts.get('formal_top5') or {}).get('payload') or []
            if not local_formal_rows or not deterministic_rows:
                raise RuntimeError('formal TOP15/TOP5 artifact is unavailable')
            overlay_by_code = {row['code']: row for row in artifact_rows}
            final_rows = [
                {**overlay_by_code.get(row['code'], {}), **row}
                for row in deterministic_rows
            ]
            from analysis.independent_selector import comparison as compare_selection_lanes
            selection_comparison = compare_selection_lanes(
                local_formal_rows, independent_selection, wencai_strategy_runs
            )
            latest = selector.store.latest_formal_selection() or {}
            if str(latest.get('run_id') or '') == str(local_result.get('run_id') or ''):
                save_indicator_snapshot('_last_selection', {
                    'picks': top_list,
                    'rows': artifact_rows,
                    'final_picks': [row['code'] for row in deterministic_rows],
                    'final_rows': final_rows,
                    'formal_run_id': local_result.get('run_id'),
                    'formal_top15_artifact_id': (artifacts.get('formal_top15') or {}).get('artifact_id'),
                    'formal_top5_artifact_id': (artifacts.get('formal_top5') or {}).get('artifact_id'),
                    'display_overlay': artifact_rows,
                    'ai_review': list(debate_map.values()),
                    'external_reference': local_result.get('comparison', {}),
                    'local_strategy_reference': local_strategy_reference,
                    'independent_selection': independent_selection,
                    'selection_comparison': selection_comparison,
                    'generated_at': datetime.now().astimezone().isoformat(timespec='seconds'),
                    'vetoed': _vetoed,
                    'source_breakdown': source_count,
                })
            else:
                print('[unified_selection] 本 run 已被更新的正式 run 取代；'
                      '仅保存本 run 追加式附件，不覆盖最新展示快照', flush=True)
            for artifact_type, payload in (
                ('display_overlay', artifact_rows),
                ('ai_review', list(debate_map.values())),
                ('ai_review_status', review_status),
            ):
                try:
                    selector.store.save_selection_artifact(
                        local_result.get('run_id'), artifact_type, payload
                    )
                except Exception as _attachment_error:
                    print(f'[unified_selection] {artifact_type} 附件保存失败: '
                          f'{type(_attachment_error).__name__}')
        except Exception as _fe:
            print(f'[unified_selection] 最终TOP5生成/保存失败(不影响TOP15): '
                  f'{type(_fe).__name__}: {str(_fe)[:80]}')

        # ── 兼容战绩闭环：正式 TOP15 入推荐池记录(不启监控,零成本) ──
        # ai_eval_weekly 每周按 source 算真实胜率 → _source_feedback 反哺门槛。
        # 此前 TOP15 发完即消失,没人知道综合选股的真实命中率。开关 wf_selection_to_rec(默认开)。
        try:
            from automation_config import is_enabled
            if is_enabled('wf_selection_to_rec'):
                from ai_recommendation_monitor import save_recommendation
                rec_n = 0
                rec_fail = 0
                _rec_err = None
                for code in top_list:
                    if code in held_codes:
                        continue  # 已持仓的不算"新推荐"
                    q = (quotes_cache.get(code) or quotes_cache.get(str(code)[-6:]) or {})
                    cinfo = candidates.get(code) or {}
                    try:
                        rid = save_recommendation(
                            symbol=str(code), name=q.get('name') or name_map.get(code, ''),
                            source='unified_selection', rating='candidate',
                            confidence='中',
                            ref_price=_safe_float(q.get('price')),
                            reason=(str(cinfo.get('assigned_lane') or 'formal') + '赛道 '
                                    + str(cinfo.get('primary_strategy_name') or '本地融合')
                                    + ' 分' + str(round(cinfo.get('score', 0), 1))),
                        )
                        if rid:
                            rec_n += 1
                    except Exception as _re:
                        rec_fail += 1
                        if _rec_err is None:
                            _rec_err = _re
                        continue
                if rec_n:
                    print(f'[unified_selection] {rec_n} 只入推荐池追踪(source=unified_selection)')
                # 最终 TOP5 使用独立 source 记录纸面战绩，之后可与原 TOP10/15 做同周期对照。
                # 只追踪非持仓，不开启 monitor，不产生额外交易或价格提醒。
                final_rec_n = 0
                for row in final_rows:
                    code = row.get('code')
                    if not code or code in held_codes:
                        continue
                    try:
                        rid = save_recommendation(
                            symbol=str(code), name=row.get('name') or '',
                            source='unified_selection_final', rating='candidate',
                            confidence='中',
                            ref_price=_safe_float(row.get('price')),
                            reason=('正式本地融合TOP5 '
                                    + str(row.get('assigned_lane') or 'formal') + '赛道 '
                                    + str(row.get('primary_strategy_name') or '')
                                    + ' 规则版本:' + str(row.get('rule_version') or '')),
                        )
                        if rid:
                            final_rec_n += 1
                    except Exception as _fre:
                        rec_fail += 1
                        if _rec_err is None:
                            _rec_err = _fre
                if final_rec_n:
                    print(f'[unified_selection] {final_rec_n} 只最终优选入独立战绩追踪'
                          '(source=unified_selection_final)')
                # 全部写失败(PG 抖动等)不能无声无息:胜率闭环头部断供会静默失真数周(同已修的
                # eod_outcomes)。打日志 + 让 job_runs 备注带 rec_fail 标记(2026-07-17 修)。
                if rec_fail:
                    print(f'[unified_selection] ⚠️ 推荐池写入失败 {rec_fail} 只,'
                          f'首个异常: {type(_rec_err).__name__}: {str(_rec_err)[:80]}')
                    globals()['_UNIFIED_REC_FAIL'] = rec_fail
        except Exception as e:
            print(f'[unified_selection] 战绩闭环失败: {e}')
            globals()['_UNIFIED_REC_FAIL'] = -1   # -1=闭环整体异常(import/is_enabled)

        # 多源回喂:附本 source 近90天真实战绩(Y3.1 已让 candidate 能算战绩),闭合"选股→战绩→可见→校准"环
        try:
            _fb_us = _source_feedback('unified_selection')
            if _fb_us.get('text') and '无历史战绩' not in _fb_us['text']:
                body += f'\n\n📈 综合选股{_fb_us["text"]}'
        except Exception:
            pass

        delivery_note = '' if final_rows else ' notification_input_missing'
        if final_rows:
            try:
                notification_reference = wencai_strategy_runs
                if _openapi_trial_reference_enabled():
                    from selection.wencai_notification import load_premarket_reference
                    notification_reference = load_premarket_reference(
                        _iwencai_shadow_premarket_path(), selection_date=selection_date,
                        expected_market_as_of=str(effective_market_date),
                    )
                from notify.stock_report import selection_report
                from selection.reference_display import wencai_group_counts

                groups, verified = wencai_group_counts(notification_reference)
                unverified = {
                    name: group.get('failure_code') or 'unverified'
                    for name, group in (notification_reference.get('strategies') or {}).items()
                    if group.get('status') not in {'ready', 'trial_verified'}
                }
                print(f'[unified_selection] 问财 参与正式排名=0 返回组={groups}/5 '
                      f'已核验组={verified}/5 待核验={unverified}', flush=True)
                _final_body = selection_report(
                    final_rows, held_codes=held_codes, names=name_map,
                    as_of=datetime.now().strftime('%Y-%m-%d %H:%M'),
                    market_as_of=effective_market_date,
                    reference=notification_reference, data_note=data_note,
                    top15_rows=local_formal_rows,
                )
                _full_reference = _format_selection_reference_summary(
                    final_rows, local_formal_rows, strategy_scan.get('results', {}),
                    comparison, name_map, data_note,
                    independent=independent_selection, three_way=selection_comparison,
                    compact_failures=False,
                    wencai_reference=(notification_reference
                                      if _openapi_trial_reference_enabled() else None),
                )
                from notification_router import send
                deliveries = send(
                    'report', 'A股选股观察', _final_body,
                    original_body=_final_body + '\n\n' + _full_reference,
                    idempotency_key=f"selection:{local_result['run_id']}",
                    source_run_id=str(local_result['run_id']), business_as_of=selection_date,
                )
                from notify.notification_router import report_delivery_issue
                issue = report_delivery_issue(deliveries)
                delivery_note = f' {issue}' if issue else ''
            except Exception as _fpe:
                delivery_note = ' notification_failed'
                print(f'[unified_selection] 最终TOP5推送失败(正式产物已保存): '
                      f'{type(_fpe).__name__}: {str(_fpe)[:80]}')
        _rf = globals().pop('_UNIFIED_REC_FAIL', 0)
        _independent_count = len(independent_selection.get('top15') or [])
        _note = (f'picks={len(top_list)} final={len(final_rows)} '
                 f'independent={independent_selection.get("status")}/{_independent_count}'
                 + (f' rec_fail={_rf}' if _rf else '') + delivery_note)
        _log_run(job, 'partial' if delivery_note else 'success', error=_note,
                 started_at=started, finished_at=datetime.now().isoformat())
        if _openapi_trial_reference_enabled():
            # The 09:05 sample is already on disk. Attach it as soon as the
            # formal run exists, without another provider call or a 10:40 gap.
            # The scheduled 10:40 task remains a retry if this append fails.
            try:
                _iwencai_shadow_attach('premarket', cache_only=True)
            except Exception as shadow_error:
                print('[unified_selection] 问财盘前缓存附着失败(不影响正式选股): '
                      f'{type(shadow_error).__name__}', flush=True)

    except Exception as e:
        # Propagate formal-chain failure so scheduler output/job_runs can never
        # report a false success. External/manual experiments are not fallbacks.
        main_error = e
    if main_error is not None:
        raise main_error


def _morning_ai_review(n: int, sell_list, buy_list, movers, mkt_line: str = '', rollover_watch=None) -> str:
    """早盘持仓 AI 研判:**一次** LLM,只喂"风险/买点/异动"子集(控 token、不逐只、不雪崩)→
    整体基调 + 重点处理 1-2 只 + 一句早盘纪律。失败/无关注子集 → 返回 ''(不阻塞规则报告)。"""
    rollover_watch = rollover_watch or []
    if not (sell_list or buy_list or movers or rollover_watch):
        return ''

    def _row(s):
        pnl = f"浮盈{s['pnl']}%" if s.get('pnl') is not None else ''
        chg = f"{s.get('change'):+.1f}%" if s.get('change') is not None else ''
        rs = '/'.join((s.get('sell_reasons') or [])[:2]) or '—'
        return f"{s['code']} {s['name']} {chg} {pnl} 风险分{s.get('sell_score', 0)}({rs}){' 有买点' if s.get('buy_signal') else ''}"
    parts = []
    if sell_list:
        parts.append('【风险/该减】\n' + '\n'.join(_row(s) for s in sell_list))
    if buy_list:
        parts.append('【出现买点】\n' + '\n'.join(_row(s) for s in buy_list[:6]))
    if movers:
        parts.append('【盘中异动±3%】\n' + '\n'.join(_row(s) for s in movers))
    if rollover_watch:
        parts.append('【连涨后首次转弱·暂不急卖】\n' + '\n'.join(
            f"{s['code']} {s['name']} {s.get('rollover_reason', '')}" for s in rollover_watch[:4]))
    prompt = (f"你是早盘持仓顾问。账户共持有 {n} 只。现在是开盘后约 35 分钟(10:05),"
              f"下面是需要关注的子集(规则已算好风险分/买点/异动):\n"
              + chr(10).join(parts)
              + (f"\n大盘:{mkt_line}" if mkt_line else '')
              + "\n\n请给≤120字早盘研判,三句话:①整体基调(进攻/防守/观望,一句为什么);"
                "②今早最该先处理的 1-2 只(点名代码+动作);③一句早盘纪律(别追高/破位别扛/留子弹 等)。"
                "口语化、结论先行,不要逐只复述、不要免责声明。")
    try:
        from deepseek_client import DeepSeekClient
        ans = DeepSeekClient().call_api(
            [{'role': 'system', 'content': '你是冷静务实的早盘持仓顾问,只给可执行结论,不空话。'},
             {'role': 'user', 'content': prompt}], max_tokens=400,
            timeout=25, call_type='morning_portfolio') or ''
        if ans.startswith(('API调用失败:', '[LLM-Router]')):
            return ''
        return ans.strip()[:400]
    except Exception as e:
        print(f'[morning_portfolio] AI 研判失败: {type(e).__name__}: {str(e)[:50]}')
        return ''


def _run_scheduled_intraday(*, fixed: bool, holding_overrides: dict = None) -> dict:
    """各任务在独立进程中运行。固定节点等候写锁，轮询冲突时让行。"""
    import fcntl
    from jobs.intraday_decision_monitor import run_cycle

    os.makedirs(_bootstrap.DB_DIR, exist_ok=True)
    with open(_bootstrap.db_path('.intraday_decision.lock'), 'a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX if fixed else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {'status': 'skipped', 'reason': 'intraday_cycle_running'}
        current = datetime.now(_RUN_TIMEZONE)
        return run_cycle(
            allow_plan_build=fixed or (current.hour, current.minute) >= (10, 5),
            notify_changes=True,
            holding_overrides=holding_overrides or {},
        )


def _run_fixed_intraday(label: str, *, holding_overrides: dict = None) -> dict:
    return _run_scheduled_intraday(fixed=True, holding_overrides=holding_overrides)


def task_a500_constituents_refresh():
    """Verify the official A500 universe before fixed intraday reports."""
    job = 'a500_constituents_refresh'
    if _skip_if_not_trading(job):
        return
    started = datetime.now(_RUN_TIMEZONE).isoformat()
    from analysis.a500_universe import refresh
    result = refresh()
    status = 'success' if result.get('available') else 'error'
    detail = (f"source=csindex source_date={result.get('source_date')} "
              f"count={len(result.get('codes') or [])} "
              f"failure_code={result.get('failure_code')} "
              f"error_type={result.get('error_type')}")
    _log_run(job, status, error=detail,
             started_at=started, finished_at=datetime.now(_RUN_TIMEZONE).isoformat(),
             notify=False)
    print(f'[{job}] {status}: {detail}', flush=True)


def _refresh_market_gate(report_slot: str) -> dict:
    """Each fixed report owns a fresh core-index + A500 breadth snapshot."""
    from application.market_signal_refresh import refresh_market_add_signal

    return refresh_market_add_signal(
        report_slot, snapshot_saver=save_indicator_snapshot,
    )


def _intraday_job_log_status(result: dict) -> str:
    status = str((result or {}).get('status') or 'error')
    return status if status in {'success', 'error', 'skipped', 'degraded', 'partial'} else 'error'


def task_intraday_decision_monitor():
    """交易时段每轮只做一次全池批量报价和状态变化判断。"""
    job = 'intraday_decision_monitor'
    from jobs.intraday_decision_monitor import trading_session
    if not trading_session():
        return
    if _skip_if_not_trading(job):
        return
    started = datetime.now().isoformat()
    try:
        result = _run_scheduled_intraday(fixed=False)
        status = str(result.get('status') or 'error')
        quality = result.get('data_quality') or {}
        progress = (f"run={result.get('selection_run_id') or 'none'} "
                    f"plans={quality.get('plan_available', 0)}/{quality.get('plan_requested', 0)} "
                    f"quotes={quality.get('coverage', 0):.1%} "
                    f"events={len(result.get('events') or [])}")
        _log_run(
            job, _intraday_job_log_status(result),
            error=f"decision_status={status}; {result.get('reason') or progress}",
            started_at=started, finished_at=datetime.now().isoformat(),
        )
        return result
    except Exception as exc:
        _log_run(job, 'error', error=str(exc), started_at=started,
                 finished_at=datetime.now().isoformat())
        raise


def task_morning_portfolio():
    """🆕 早盘持仓分析（接住原晨报"持仓买卖提示":多因子风险分+浮盈,10:05 开盘后实时价比 9:00 盘前快照更准）
    2026-06-27:加早盘 AI 研判(一次 LLM,只喂风险/买点/异动子集,控 token、不逐只;开关 morning_portfolio_ai)。

    数据全部现成:盘后指标快照 + 持仓成本 + 一次批量实时行情(_scan_holdings_with_snapshot)。
    """
    job = 'morning_portfolio'
    if _skip_if_not_trading(job):
        return
    started = datetime.now().isoformat()
    try:
        _add_signal = _refresh_market_gate('10:15')
        scans = _scan_holdings_with_snapshot()
        if not scans:
            intraday = _run_fixed_intraday('10:05')
            if intraday.get('data_quality'):
                _publish_morning_intraday(intraday)
            _log_run(job, _intraday_job_log_status(intraday),
                     error=(f"decision_status={intraday.get('status')}; "
                            'no holdings; formal candidates covered'), started_at=started,
                     finished_at=datetime.now().isoformat())
            return

        sell_list = sorted([s for s in scans if s['sell_score'] > 0],
                           key=lambda x: x['sell_score'], reverse=True)[:5]
        buy_list = [s for s in scans if s['buy_signal'] and not s['sell_score']][:8]
        # 盘中异动(开盘40分钟):涨>3% 或 跌>3%
        movers = sorted([s for s in scans if abs(s.get('change') or 0) >= 3],
                        key=lambda x: x['change'], reverse=True)[:6]
        rollover_watch = [s for s in scans if int(s.get('rollover_level') or 0) == 1][:5]

        # 结论先行(2026-07-02):标题下第一行给动作汇总
        _hsum = (f'今日:需减/清 {len(sell_list)} 只 · 转弱观察 {len(rollover_watch)} 只 · '
                 f'买点 {len(buy_list)} 只 · 异动 {len(movers)} 只'
                 if (sell_list or rollover_watch or buy_list or movers) else '今日:持仓无预警,整体平稳')
        lines = [f'## ☀️ 早盘持仓分析 — {datetime.now().strftime("%Y-%m-%d %H:%M")}', _hsum, '']

        # 组合级加仓窗口：规则化而非 LLM。小跌忽略；连续大跌不接飞刀；只有非连续的全市场急跌才提示。
        from analysis.market_add_signal import format_text as _fmt_add_signal
        lines.append(_fmt_add_signal(_add_signal))
        lines.append('')

        # 大盘速览(轻量,新浪源)
        mkt_line = ''
        try:
            import briefing as _brief
            _mkt = _brief._market()
            if _mkt.get('indices'):
                mkt_line = '  '.join(f"{x['name']}{x['v']}" for x in _mkt['indices'])
                lines.append('【大盘】' + mkt_line)
            if _mkt.get('sector_top'):
                lines.append('强势板块: ' + '、'.join(f"{s['板块']}{s['涨跌幅']}%" for s in _mkt['sector_top']))
            lines.append('')
        except Exception:
            pass

        # 🧠 早盘 AI 研判(一次 LLM,只喂关注子集;开关 morning_portfolio_ai,默认开,可单独关)
        try:
            from automation_config import is_enabled as _ai_on
            _do_ai = _ai_on('morning_portfolio_ai')
        except Exception:
            _do_ai = True
        if _do_ai:
            _ai = _morning_ai_review(len(scans), sell_list, buy_list, movers, mkt_line, rollover_watch)
            if _ai:
                lines.append('### 🧠 早盘研判(AI)')
                lines.append(_ai)
                lines.append('')

        lines.append('### 🟢 该减/清的(结论先行,按紧迫度)')
        # 术语翻人话:用户看"跌破60日线"比"破MA60(12.3)"懂
        _RTERM = [('破MA60', '跌破60日线·中期破位'), ('破MA20', '跌破20日线·短期走弱'),
                  ('VaR95', '短期波动风险偏高'), ('年回撤', '一年内回撤大')]
        if sell_list:
            for s in sell_list:
                sc = s['sell_score']
                # 风险分 → 动作+减仓比例(破MA60=+2,故 ≥4 多为破位+多重风险)
                if int(s.get('rollover_level') or 0) == 2 and sc == 1:
                    act = '⚪ 锁利评估'
                else:
                    act = '🟢 清仓/大幅减' if sc >= 4 else ('🟢 减一半' if sc >= 2 else '⚪ 先关注')
                pnl_s = f"，浮盈{s['pnl']}%" if s['pnl'] is not None else ''
                price_s = f"¥{s['price']}" if s['price'] else ''
                why = '、'.join(next((h for k, h in _RTERM if r.startswith(k)), r)
                               for r in s['sell_reasons'])
                lines.append(f"  • {act} ｜ {s['name']} {s['code']} {price_s}{pnl_s}")
                lines.append(f"      为什么:{why}")
        else:
            lines.append('  （暂无预警）')

        if rollover_watch:
            lines.append('')
            lines.append('### ⚪ 连涨后首次转弱（先观察）')
            for s in rollover_watch:
                lines.append(f"  • {s['name']} {s['code']} — {s.get('rollover_reason', '')}")

        lines.append('')
        lines.append('### 🔴 持仓出现买点')
        if buy_list:
            for s in buy_list:
                price_s = f"¥{s['price']}" if s['price'] else ''
                lines.append(f"  • {s['name']} {s['code']} {price_s} — {s['buy_reason']}")
        else:
            lines.append('  （暂无信号）')

        if movers:
            lines.append('')
            lines.append('### ⚡ 盘中异动(±3%)')
            for s in movers:
                lines.append(f"  • {s['name']} {s['code']} {s['change']:+.1f}%"
                             + (f"  浮盈{s['pnl']}%" if s['pnl'] is not None else ''))

        # 仓位一行(超限/集中度提示)
        try:
            from analysis.position_sizer import analyze as _ps_analyze, format_brief as _ps_brief
            brief = _ps_brief(_ps_analyze(scans))
            if brief:
                lines.append('')
                lines.append(brief)
        except Exception:
            pass

        nosnap_n = sum(1 for s in scans if s.get('nosnap'))
        if nosnap_n:
            lines.append('')
            lines.append(f'⚠️ {nosnap_n}/{len(scans)} 只无盘后指标快照(等 15:45 快照任务跑过后完整)')

        from notify.plain_language import build_portfolio_message
        _title, _body = build_portfolio_message(
            label='早盘持仓', signal=_add_signal,
            sell_rows=sell_list, buy_rows=buy_list,
            market=mkt_line,
            as_of=datetime.now().strftime('%Y-%m-%d %H:%M'),
        )
        intraday = _run_fixed_intraday('10:05')
        if intraday.get('data_quality'):
            _publish_morning_intraday(intraday)
        else:
            _push_daily(_title, _body)

        _log_run(job, _intraday_job_log_status(intraday),
                 error=(f'decision_status={intraday.get("status")}; '
                        f'scanned={len(scans)} sell={len(sell_list)} buy={len(buy_list)} '
                        f'movers={len(movers)} rollover_watch={len(rollover_watch)} '
                        f'add={_add_signal.get("level")}'),
                 started_at=started, finished_at=datetime.now().isoformat())

    except Exception as e:
        _log_run(job, 'error', error=str(e), started_at=started,
                 finished_at=datetime.now().isoformat())


def task_losna_research(*, retry_only=False):
    job = "losna_research"
    if _skip_if_not_trading(job):
        return
    started = datetime.now(_RUN_TIMEZONE).isoformat()
    try:
        from application.losna_research import prepare_reviews
        result = prepare_reviews(selection_date=started[:10], retry_only=retry_only)
        if result.get("status") == "already_prepared":
            return
        if result.get("packet"):
            discovery = result.get("discovery_status", "unknown")
            status = "success" if discovery == "prepared" else "partial"
            detail = f"phase=prepared;directed=prepared;discovery={discovery}"
        else:
            status, detail = "degraded", result["status"]
        _log_run(job, status, error=detail, started_at=started,
                 finished_at=datetime.now(_RUN_TIMEZONE).isoformat(), notify=False)
    except Exception as exc:
        _log_run(job, "error", error=type(exc).__name__,
                 started_at=started, finished_at=datetime.now(_RUN_TIMEZONE).isoformat())


def task_losna_followups():
    started = datetime.now(_RUN_TIMEZONE).isoformat()
    try:
        from automation_config import is_enabled
        from application.losna_research import research_delivery
        if _is_trading_day(datetime.now(_RUN_TIMEZONE)) and is_enabled('losna_research'):
            receipts = research_delivery(started[:10], datetime.now(_RUN_TIMEZONE))
            status = 'success' if all(value == 'received' for value in receipts.values()) else 'degraded'
            _log_run('losna_research_delivery', status,
                     error=';'.join(f'{key}={value}' for key, value in receipts.items()),
                     started_at=started, finished_at=datetime.now(_RUN_TIMEZONE).isoformat(), notify=False)
    except Exception as exc:
        _log_run('losna_research_delivery', 'error', error=type(exc).__name__,
                 started_at=started, finished_at=datetime.now(_RUN_TIMEZONE).isoformat(), notify=False)
    try:
        from application.losna_research import prepare_followups
        prepare_followups()
    except Exception as exc:
        _log_run("losna_followups", "error", error=type(exc).__name__,
                 started_at=started, finished_at=datetime.now().isoformat())
    else:
        _log_run("losna_followups", "success", started_at=started, finished_at=datetime.now().isoformat())
    try:
        from application.weekly_paper_pair import freeze_latest_pair
        freeze_latest_pair()
    except Exception as exc:
        _log_run("losna_weekly_pair", "error", error=type(exc).__name__,
                 started_at=started, finished_at=datetime.now().isoformat())


def _publish_morning_intraday(snapshot):
    """One early report: excess-equity review and candidates share this snapshot."""
    from application.portfolio_daily import run_daily_exit
    from automation_config import is_enabled
    result = (run_daily_exit(snapshot=snapshot) if is_enabled('daily_equity_exit')
              else {"status": "not_required"})
    if result.get("status") == "not_required":
        from jobs.intraday_decision_monitor import format_fixed_summary
        _push_daily('A股早盘参考', format_fixed_summary(snapshot, '10:05'))
    return result


def task_daily_equity_exit():
    """Trading-day early review; retries share the same day's delivery identity."""
    from datetime import time as daytime
    from zoneinfo import ZoneInfo
    now = datetime.now(ZoneInfo('Asia/Shanghai'))
    if not daytime(10, 5) <= now.time().replace(tzinfo=None) < daytime(11, 30):
        return
    if _skip_if_not_trading('daily_equity_exit'):
        return
    started = now.isoformat()
    try:
        from application.portfolio_daily import run_daily_exit
        result = run_daily_exit()
        if result.get('status') == 'waiting_snapshot':
            result = run_daily_exit(snapshot=_run_fixed_intraday('10:05'))
        status = result.get('status')
        _log_run('daily_equity_exit', 'success' if status == 'not_required' or (
            status == 'accepted' and result.get('archive_status') == 'recorded') else 'degraded',
            error=f'delivery={status}', started_at=started, finished_at=datetime.now().isoformat())
    except Exception as exc:
        _log_run('daily_equity_exit', 'error', error=type(exc).__name__,
                 started_at=started, finished_at=datetime.now().isoformat())


def task_afternoon_portfolio():
    """🧹 尾盘持仓总结(14:30)—— 合并持仓分析、AI 体检和清仓助手。
    一次取数 + 一次 LLM → 逐只融合动作；通知只展示总览和最重要的 5 只，完整结果留给 Agent 查询；
    清仓/减仓写 decision_signal(source_type='eod_review')。详见 `portfolio/eod_review.py`。
    止盈阶梯/破位减仓不再重复拼进消息，webui 手动入口仍保留。"""
    job = 'afternoon_portfolio'
    if _skip_if_not_trading(job):
        return
    started = datetime.now().isoformat()
    try:
        _refresh_market_gate('14:35')
        from application.portfolio_daily import LIMIT
        target = LIMIT
        from eod_review import run_eod_review
        res = run_eod_review(target_positions=target, record_signals=True)
        _action_cn = {'add': '加仓', 'hold': '不动', 'reduce': '减仓', 'sell': '卖出'}
        overrides = {
            str(item.get('code')): {
                'action': item.get('action') or 'hold',
                'action_cn': _action_cn.get(item.get('action'), '不动'),
                'reason': item.get('reason') or item.get('rule_reason') or '尾盘统一风控结论',
                'holding_pnl_pct': item.get('pnl'),
                'decision_source': item.get('decision_source') or 'formal_signal',
                'action_guard': item.get('action_guard') or {},
                'original_action': item.get('original_action'),
                'original_reason': item.get('original_reason'),
                'original_source': item.get('original_source'),
                'reason_version': item.get('reason_version') or 'portfolio-action-reason-v2',
            }
            for item in (res.get('items') or []) if item.get('code')
        }
        intraday = _run_fixed_intraday('14:30', holding_overrides=overrides)
        if intraday.get('holdings'):
            save_indicator_snapshot('_portfolio_close_review', {
                'trade_date': intraday.get('trade_date'),
                'status': intraday.get('status'),
                'data_quality': intraday.get('data_quality'),
                'holdings': [{key: row.get(key) for key in ('symbol', 'name', 'action')}
                             for row in intraday['holdings']],
            })
        if intraday.get('data_quality'):
            from jobs.intraday_decision_monitor import format_fixed_summary
            _push_daily('🧹 尾盘持仓与候选动作', format_fixed_summary(intraday, '14:30'))
        elif res.get('ok') and res.get('text'):
            _push_daily('🧹 尾盘持仓总结', res['text'])
        _log_run(job, _intraday_job_log_status(intraday), error=(
            f"decision_status={intraday.get('status')}; {res.get('summary')}; intraday="
            f"{(intraday.get('data_quality') or {}).get('coverage', 0):.1%}"
        ),
                 started_at=started, finished_at=datetime.now().isoformat())
    except Exception as e:
        _log_run(job, 'error', error=str(e), started_at=started,
                 finished_at=datetime.now().isoformat())

def task_noon_portfolio():
    """🕦 午间复核：复用持仓 + 正式TOP5/TOP15 的统一盘中决策快照。"""
    job = 'noon_portfolio'
    if _skip_if_not_trading(job):
        return
    started = datetime.now().isoformat()
    try:
        _refresh_market_gate('11:25')
        intraday = _run_fixed_intraday('11:20')
        if intraday.get('data_quality'):
            from jobs.intraday_decision_monitor import format_fixed_summary
            _push_daily('🕦 午间持仓与候选复核', format_fixed_summary(intraday, '11:20'))
        _log_run(job, _intraday_job_log_status(intraday),
                 error=(f"decision_status={intraday.get('status')}; " + (intraday.get('reason') or
                        f"pool={len(intraday.get('monitor_pool') or [])} "
                        f"coverage={(intraday.get('data_quality') or {}).get('coverage', 0):.1%}")),
                 started_at=started, finished_at=datetime.now().isoformat())
    except Exception as e:
        _log_run(job, 'error', error=str(e),
                 started_at=started, finished_at=datetime.now().isoformat())

def task_portfolio_health_ai():
    """🧠 持仓 AI 体检官(14:35 尾盘):融合每只持仓的多维规则信号 → 单股 持有/减仓/清仓 动作 + 理由。
    动作写 decision_signal(source_type='portfolio_health')→ 16:10 自动方向后验,形成可验证胜率环。
    开关 portfolio_health_ai(默认开;只对风险/浮亏子集做,token 可控)。"""
    job = 'portfolio_health_ai'
    try:
        from automation_config import is_enabled
        if not is_enabled(job):
            _log_run(job, 'skipped', error='disabled', started_at=datetime.now().isoformat(),
                     finished_at=datetime.now().isoformat())
            return
    except Exception:
        pass
    if _skip_if_not_trading(job):
        return
    started = datetime.now().isoformat()
    try:
        scans = _scan_holdings_with_snapshot()
        if not scans:
            _log_run(job, 'success', error='no_holdings',
                     started_at=started, finished_at=datetime.now().isoformat())
            return
        from portfolio_health_ai import run_health_check
        res = run_health_check(scans, max_stocks=15, record_signals=True)
        if res.get('ok') and res.get('text'):
            try:
                from notification_router import send
                send('report', '🧠 持仓 AI 体检', res['text'])
            except Exception as ne:
                print(f'[portfolio_health_ai] 推送失败: {ne}')
        _log_run(job, 'success', error=res.get('summary'),
                 started_at=started, finished_at=datetime.now().isoformat())
    except Exception as e:
        _log_run(job, 'error', error=str(e),
                 started_at=started, finished_at=datetime.now().isoformat())


def task_portfolio_stress_ai():
    """🛡️ 组合压力情景叙事官(周日 12:05 合并任务第一步):跑全 8 宏观情景压力 + 集中度 → AI 风险预案
    (最脆弱情景/风险担当持仓/具体减仓对冲建议)。开关 portfolio_stress_ai(默认开)。周末照跑(静态分析)。"""
    job = 'portfolio_stress_ai'
    try:
        from automation_config import is_enabled
        if not is_enabled(job):
            _log_run(job, 'skipped', error='disabled', started_at=datetime.now().isoformat(),
                     finished_at=datetime.now().isoformat())
            return
    except Exception:
        pass
    started = datetime.now().isoformat()
    try:
        from portfolio_stress_ai import run_stress_narrative
        res = run_stress_narrative(include_funds=True)
        if res.get('ok') and res.get('text'):
            try:
                from notification_router import send
                send('report', '🛡️ 组合压力预案', res['text'])
            except Exception as ne:
                print(f'[portfolio_stress_ai] 推送失败: {ne}')
        _log_run(job, 'success', error=res.get('summary'),
                 started_at=started, finished_at=datetime.now().isoformat())
    except Exception as e:
        _log_run(job, 'error', error=str(e),
                 started_at=started, finished_at=datetime.now().isoformat())


def _holdings_plus_selection() -> list:
    """持仓 + 当日综合选股 代码并集(供事件/公告扫描)。"""
    codes = []
    try:
        from portfolio_db import portfolio_db
        codes += [str(s.get('code')) for s in (portfolio_db.get_all_stocks() or [])
                  if s.get('code') and float(s.get('quantity') or s.get('shares') or 0) > 0]
    except Exception:
        pass
    codes += _last_selection_picks()
    return list(dict.fromkeys([c for c in codes if c]))


def task_announcement_scan():
    """⚠️ 盘后风险预警(18:35 三合一,2026-06-24):解禁雷达 + 公告分级 + 研报解读 合并成一条推送
    (原 15:48 解禁 / 16:05 研报 已并入,不再单独推 → 盘后从 3 条变 1 条;三者各自仍写 decision_signal,
    16:10 后验不变)。有解禁/公告利空 → 走 alert(结论先行、优先看);否则中性内容走 report。
    开关 announcement_scan(默认开)。"""
    job = 'announcement_scan'
    try:
        from automation_config import is_enabled
        if not is_enabled(job):
            _log_run(job, 'skipped', error='disabled', started_at=datetime.now().isoformat(),
                     finished_at=datetime.now().isoformat())
            return
    except Exception:
        pass
    if _skip_if_not_trading(job):
        return
    started = datetime.now().isoformat()
    try:
        codes = _holdings_plus_selection()
        hold_codes = []
        try:
            from portfolio_db import portfolio_db
            hold_codes = [str(s.get('code')) for s in (portfolio_db.get_all_stocks() or [])
                          if s.get('code') and float(s.get('quantity') or s.get('shares') or 0) > 0]
        except Exception:
            pass
        if not codes:
            _log_run(job, 'success', error='no_codes', started_at=started,
                     finished_at=datetime.now().isoformat())
            return
        risk_parts, info_parts, summ = [], [], []
        # ① 解禁雷达(仅持仓,未来60天)
        try:
            if hold_codes:
                from lockup_radar import run_lockup_radar
                lr = run_lockup_radar(hold_codes, forward_days=60, min_ratio=0.03, record_signals=True)
                if lr.get('items'):
                    risk_parts.append('【⏳ 解禁风险】\n' + (lr.get('text') or ''))
                    summ.append(f"解禁{len(lr['items'])}")
        except Exception as e:
            print(f'[eod_risk] 解禁失败: {type(e).__name__}: {str(e)[:60]}')
        # ② 公告分级(持仓+选股,近5天)
        try:
            from announcement_scan import run_announcement_scan
            an = run_announcement_scan(codes, days=5, record_signals=False)
            confirmed_events = [
                item for item in (an.get('items') or [])
                if item.get('confirmation_status') == 'confirmed'
            ]
            if confirmed_events:
                from data.research_store import ResearchStore
                _direction = {'利好': 1.0, '利空': -1.0, '中性': 0.0}
                ResearchStore().save_events([{
                    'symbol': item.get('code'),
                    'event_type': item.get('type') or 'announcement',
                    'event_date': item.get('event_date'),
                    'effective_at': item.get('event_date'),
                    'direction': _direction.get(item.get('direction'), 0.0),
                    'confidence': float(item.get('strength') or 1) / 5.0,
                    'source': item.get('source') or 'cninfo',
                    'official': bool(item.get('official')),
                    'title': item.get('summary') or '',
                    'source_family': item.get('source_family'),
                    'source_origin': item.get('source_origin'),
                    'document_id': item.get('document_id'),
                    'event_cluster_id': item.get('event_cluster_id'),
                    'materiality': item.get('materiality'),
                    'surprise': item.get('surprise'),
                    'novelty': item.get('novelty'),
                    'confirmation_status': item.get('confirmation_status'),
                    'entity_impact': item.get('entity_impact'),
                    'original_values': item.get('original_values'),
                    'normalized_values': item.get('normalized_values'),
                } for item in confirmed_events])
            if an.get('alerts'):
                bad = '\n'.join(f"🟢{a['name']} {a['code']}[{a['type']}] {a['summary']}" for a in an['alerts'])
                risk_parts.append('【📢 公告标题风险初筛（待正文确认）】\n' + bad)
                summ.append(f"公告标题待核风险{len(an['alerts'])}")
            elif an.get('ok') and an.get('text'):
                info_parts.append('【📢 公告事件】\n' + an['text'])
        except Exception as e:
            print(f'[eod_risk] 公告失败: {type(e).__name__}: {str(e)[:60]}')
        # ③ 研报解读(持仓+选股,近10天)
        try:
            from research_digest import run_research_digest
            rd = run_research_digest(codes, days=10, max_llm=24, record_signals=True)
            if rd.get('ok') and rd.get('text'):
                info_parts.append('【📑 研报解读】\n' + rd['text'])
                summ.append('研报')
        except Exception as e:
            print(f'[eod_risk] 研报失败: {type(e).__name__}: {str(e)[:60]}')
        # 合并推送:结论先行——有风险走 alert 一条,否则中性走 report 一条
        try:
            from notification_router import send
            if risk_parts:
                body = '⚠️ 盘后风险预警 — 解禁/公告标题待核风险优先看\n\n' + '\n\n'.join(risk_parts)
                if info_parts:
                    body += '\n\n——以下中性参考——\n\n' + '\n\n'.join(info_parts)
                send('alert', '⚠️ 盘后风险预警', body)
            elif info_parts:
                from postmarket_digest import add_section
                add_section('eod_info', '📑 公告 / 研报', '\n\n'.join(info_parts),
                            max_chars=1000)
        except Exception as ne:
            print(f'[eod_risk] 推送失败: {ne}')
        _log_run(job, 'success', error='|'.join(summ) or 'no_risk', started_at=started,
                 finished_at=datetime.now().isoformat())
    except Exception as e:
        _log_run(job, 'error', error=str(e), started_at=started,
                 finished_at=datetime.now().isoformat())


def task_exit_advice():
    """🧹 清仓决策助手(已并入 14:30 afternoon_portfolio,不再单独定时;模块保留供 MCP 与前端"🧹清仓助手"页按需):对全部持仓打"清仓紧迫分"排序 + 过度分散瘦身建议 + AI 整体策略。
    清仓/减仓结论写 decision_signal(source_type='exit_advice')→ 16:10 方向后验。开关 exit_advice(默认开)。"""
    job = 'exit_advice'
    try:
        from automation_config import is_enabled
        if not is_enabled(job):
            _log_run(job, 'skipped', error='disabled', started_at=datetime.now().isoformat(),
                     finished_at=datetime.now().isoformat())
            return
    except Exception:
        pass
    if _skip_if_not_trading(job):
        return
    started = datetime.now().isoformat()
    try:
        import os as _os5
        target = int(_os5.getenv('EXIT_TARGET_POSITIONS', '20'))
        from exit_advisor import run_exit_advice
        res = run_exit_advice(target_positions=target, record_signals=True)
        if res.get('ok') and res.get('text'):
            try:
                from notification_router import send
                send('report', '🧹 清仓决策助手', res['text'])
            except Exception as ne:
                print(f'[exit_advice] 推送失败: {ne}')
        _log_run(job, 'success', error=res.get('summary'),
                 started_at=started, finished_at=datetime.now().isoformat())
    except Exception as e:
        _log_run(job, 'error', error=str(e),
                 started_at=started, finished_at=datetime.now().isoformat())


def task_mx_selection_review():
    """妙想外部参考：五组参考选股 + 对正式 TOP5 的逐股诊断。"""
    job = 'mx_selection_review'
    if _skip_if_not_trading(job):
        return
    if not _wait_task_dependency(job, 'unified_selection'):
        now_iso = datetime.now().astimezone().isoformat()
        _log_run(job, 'skipped', error='dependency unified_selection not ready',
                 started_at=now_iso, finished_at=now_iso, notify=False)
        return
    started = datetime.now().isoformat()
    try:
        formal_rows = _formal_selection_rows('top5')
        top_list = [
            str(row.get('code') or row.get('symbol') or '') for row in formal_rows
            if row.get('code') or row.get('symbol')
        ]

        if not top_list:
            _log_run(job, 'success', error='no selection cache', started_at=started,
                     finished_at=datetime.now().isoformat())
            return

        # 五组妙想选股与逐股诊断都只作参考，失败不会影响正式产物。
        mx_strategy_runs = {
            'version': 'miaoxiang-reference-v2',
            'executed_at': datetime.now().astimezone().isoformat(timespec='seconds'),
            'strategies': {}, 'reference_affects_membership': False,
        }
        mx_nominations = []
        try:
            import hashlib as _mx_hashlib
            from selection.mx_strategies import MX_STRATEGIES, run_all as run_mx_strategies
            mx_results = _call_with_hard_timeout(
                '妙想五策略参考', lambda: run_mx_strategies(use_cache=True, top_n=5), 180
            )
            query_by_name = {name: query for name, query, _ in MX_STRATEGIES}
            for strategy_name, (ok, frame, message) in mx_results.items():
                strategy_id = 'miaoxiang_' + strategy_name.replace('妙想·', '')
                query_hash = _mx_hashlib.sha256(
                    str(query_by_name.get(strategy_name) or '').encode('utf-8')
                ).hexdigest()
                strategy_version = f'{mx_strategy_runs["version"]}:{query_hash[:12]}'
                picks = []
                if ok and frame is not None:
                    for rank, (_, row) in enumerate(frame.iterrows(), 1):
                        code = next((row[key] for key in ('代码', '股票代码', 'code', 'symbol')
                                     if key in row.index), None)
                        if not code:
                            continue
                        name = next((row[key] for key in ('名称', '股票简称', 'name')
                                     if key in row.index), '')
                        picks.append({'symbol': str(code), 'name': str(name or '')})
                        mx_nominations.append({
                            'symbol': str(code), 'lane': 'reference',
                            'strategy_id': strategy_id,
                            'strategy_version': strategy_version,
                            'lane_rank': rank, 'lane_score_raw': 0, 'priority_weight': 0,
                            'evidence': {'source': 'miaoxiang', 'reference_only': True},
                        })
                mx_strategy_runs['strategies'][strategy_name] = {
                    'strategy_id': strategy_id,
                    'strategy_version': strategy_version,
                    'query_hash': query_hash,
                    'status': 'ready' if ok else 'failed',
                    'message': str(message or '')[:300], 'picks': picks,
                }
        except Exception as strategy_error:
            mx_strategy_runs['error'] = (
                f'{type(strategy_error).__name__}: {str(strategy_error)[:120]}'
            )

        from analysis.miaoxiang import diagnosis_verdict, stock_diagnosis
        try:
            name_map = datahub.stock_names(top_list)
        except Exception:
            name_map = {}

        agree, watch, avoid, failed, detail, review_rows = [], [], [], [], [], []
        for code in top_list:
            nm = name_map.get(code) or code
            try:
                result = stock_diagnosis(code)
                verdict, content = diagnosis_verdict(result)
                if verdict == '诊断失败':
                    raise ValueError('miaoxiang_diagnosis_empty')
                bucket = agree if verdict == '✅ 买入' else avoid if verdict == '❌ 规避' else watch
                bucket.append(f'{nm} {code}')
                detail.append(f'{nm} {code}: {verdict}')
                review_rows.append({
                    'symbol': code, 'name': nm, 'verdict': verdict,
                    'summary': content[:500], 'reference_affects_membership': False,
                })
            except Exception:
                detail.append(f'{nm} {code}: ⚠️ 诊断失败')
                failed.append(code)
                review_rows.append({
                    'symbol': code, 'name': nm, 'verdict': '诊断失败',
                    'reference_affects_membership': False,
                })

        try:
            from research_store import ResearchStore
            formal = ResearchStore(ensure_schema=False).latest_formal_selection() or {}
            if formal.get('run_id'):
                store = ResearchStore(ensure_schema=False)
                store.save_selection_artifact(formal['run_id'], 'miaoxiang_review', {
                        'version': 'miaoxiang-reference-v1',
                        'executed_at': datetime.now().astimezone().isoformat(timespec='seconds'),
                        'rows': review_rows,
                        'reference_affects_membership': False,
                    })
                store.save_selection_artifact(
                    formal['run_id'], 'miaoxiang_strategy_runs', mx_strategy_runs
                )
                if mx_nominations:
                    metadata = formal.get('metadata') or {}
                    store.save_selection_strategy_records(
                        formal['run_id'], mx_nominations,
                        policy=metadata.get('fusion_policy') or {},
                        policy_hash=str(metadata.get('policy_hash') or ''),
                        selection_date=str(formal.get('selection_date') or ''),
                        input_snapshot_id=str(metadata.get('snapshot_id') or ''),
                        persist_policy=False,
                    )
        except Exception as artifact_error:
            print(f'[mx_selection_review] 妙想参考附件保存跳过: {type(artifact_error).__name__}')

        # D: 只在"妙想与综合选股分歧"时才推 —— 妙想对 unified 选中的票判❌规避才算实质分歧;
        # 全是买入/观望则不打扰(意见仍记 job_runs 可查)。env MX_REVIEW_ALWAYS_PUSH=true 恢复每日推。
        import os as _osmx
        always = _osmx.getenv('MX_REVIEW_ALWAYS_PUSH', 'false').lower() in ('1', 'true', 'yes', 'on')
        if avoid or always:
            head = (f'## 🔍 妙想第二意见 — {datetime.now().strftime("%Y-%m-%d %H:%M")}\n'
                    '_东财妙想 AI 对今日入选股的独立看法,仅作交叉验证_\n')
            if avoid:
                head += f'\n⚠️ 与综合选股分歧({len(avoid)} 只妙想判规避):' + '、'.join(avoid) + '\n'
            _push_daily('🔍 妙想第二意见', head + '\n' + '\n'.join(detail))
        _log_run(job, 'success',
                 error=f'买入{len(agree)}/观望{len(watch)}/规避{len(avoid)}/失败{len(failed)}'
                       f'/妙想策略{sum(1 for row in mx_strategy_runs["strategies"].values() if row.get("status") == "ready")}/5'
                       + ('(分歧已推)' if avoid else '(一致,未推)'),
                 started_at=started, finished_at=datetime.now().isoformat())

    except Exception as e:
        _log_run(job, 'error', error=str(e), started_at=started,
                 finished_at=datetime.now().isoformat())

def task_mx_daily_analysis():
    """收盘后妙想复盘: run_daily_wrap 一站式完成(收集数据→调妙想→格式化)→推送"""
    job = 'mx_daily_analysis'
    if _skip_if_not_trading(job):   # 收盘复盘只在交易日有意义:非交易日跳过,免白调妙想AI/推无效复盘
        return
    started = datetime.now(_RUN_TIMEZONE).isoformat()
    try:
        from jobs.mx_advisor import run_daily_wrap

        result = run_daily_wrap()
        if result['report']:
            from postmarket_digest import add_section
            add_section('mx_close', '🌙 妙想收盘复盘', result['report'], max_chars=1200,
                        day=started[:10], reason=result['reason'])
        _log_run(job, result['status'], error=result['reason'], started_at=started,
                 finished_at=datetime.now().isoformat(), notify=False)

    except Exception as e:
        _log_run(job, 'error', error=str(e), started_at=started,
                 finished_at=datetime.now().isoformat())


def task_mx_weekend_outlook():
    """🔮 周末妙想研判(周日 08:00):本周复盘 + 下周展望 + 热点题材 + 重点行业。
    周末无盘、妙想空着 → 充分利用做前瞻研究(无交易日守卫:周日本就非交易日,照跑)。"""
    job = 'mx_weekend_outlook'
    started = datetime.now().isoformat()
    try:
        from analysis.miaoxiang import finance_ask, hotspot
        # 用最灵活的 ask(七合一)承载开放式展望,hotspot 用文档式问法(特化 skill 对问法挑剔)。各自 try 隔离。
        segments = [
            ('📅 本周复盘 · 下周展望', finance_ask,
             '回顾本周A股市场整体表现与资金动向(指数涨跌/风格切换/主力资金/市场情绪),并展望下周行情节奏与操作策略'),
            ('🔥 热点板块', hotspot,
             '本周A股有哪些热点板块'),
            ('📌 下周关注', finance_ask,
             '下周A股有哪些值得关注的重要事件、经济数据或政策面变化'),
        ]

        def _bad(content):
            c = (content or '').strip()
            return (len(c) < 40) or ('不支持' in c) or ('无内容' in c) or ('请选择其他' in c)

        parts, ok = [], 0
        for title, fn, q in segments:
            try:
                r = fn(q) or {}
                content = r.get('content')
                if not r.get('error') and not _bad(content):
                    parts.append(f'━━━ {title} ━━━\n{content.strip()}')
                    ok += 1
            except Exception as se:
                print(f'[mx_weekend_outlook] {title} 失败: {se}')
        if not ok:
            _log_run(job, 'success', error='妙想无有效返回(可能限流/key)',
                     started_at=started, finished_at=datetime.now().isoformat())
            return
        body = f'🔮 周末妙想研判 — {datetime.now().strftime("%Y-%m-%d")}\n\n' + '\n\n'.join(parts)
        from notification_router import send
        # The SaaS response exposes citation markers but no verifiable source
        # URLs. Preserve the complete text, while the instant message states
        # the evidence limitation instead of repeating unverified forecasts.
        send('report', '🔮 周末妙想研判',
             f'本周妙想返回{ok}/3段；缺少可核验来源链接，正文仅存档供研究，不作交易依据。',
             original_body=body)
        _log_run(job, 'success', error=f'segments={ok}/3',
                 started_at=started, finished_at=datetime.now().isoformat())
    except Exception as e:
        _log_run(job, 'error', error=str(e), started_at=started,
                 finished_at=datetime.now().isoformat())


def task_weekly_analysis():
    """🆕 周日持仓综合分析（真合并 weekly_portfolio_analysis + wf_weekly_portfolio_report，
    2026-06-12 整合:此前合并版丢了评级变化/浮盈明细/4象限体检,现补全后旧任务已删）
    2026-06-27:并入 weekend_portfolio(周日合并入口),故补内部开关守卫(原靠 _wrap,直调时也生效)。"""
    job = 'weekly_analysis'
    try:
        from automation_config import is_enabled
        if not is_enabled(job):
            _log_run(job, 'skipped', error='disabled', started_at=datetime.now().isoformat(),
                     finished_at=datetime.now().isoformat())
            return
    except Exception:
        pass
    started = datetime.now().isoformat()
    try:
        from portfolio_scheduler import portfolio_scheduler
        ok = portfolio_scheduler.run_once()

        lines = [f'━━━ 📊 本周持仓综合周报 — {datetime.now().strftime("%Y-%m-%d")} ━━━', '']

        # ─── 1. 持仓最新 AI 分析 ───
        from portfolio.portfolio_db import portfolio_db as pdb
        analysis = pdb.get_all_latest_analysis() or []
        sell_stocks, buy_stocks, hold_stocks = [], [], []
        for a in analysis:
            cost = float(a.get('cost_price', 0) or 0)
            price = float(a.get('current_price', 0) or 0)
            entry = {
                'code': a.get('code', ''), 'name': a.get('name', ''),
                'rating': a.get('rating', '持有'),
                'confidence': float(a.get('confidence', 0) or 0),
                'pnl': round((price - cost) / cost * 100, 1) if cost > 0 else 0,
                'cost': cost, 'price': price,
                'target': float(a.get('target_price', 0) or 0),
                'stop': float(a.get('stop_loss', 0) or 0),
                'stock_id': a.get('id', 0),
            }
            if entry['rating'] == '卖出':
                sell_stocks.append(entry)
            elif entry['rating'] in ('买入', '强烈买入'):
                buy_stocks.append(entry)
            else:
                hold_stocks.append(entry)

        # ─── 2. 评级变化追踪（近 8 天） ───
        lines.append('━━━ 📈 本周评级变化追踪 ━━━')
        changes_found = 0
        for s in analysis:
            try:
                for chg in pdb.get_rating_changes(s.get('id', 0), days=8):
                    t, old_r, new_r = chg
                    if changes_found < 15:
                        arrow = '⬆' if new_r in ('买入', '强烈买入') else '⬇'
                        lines.append(f"  {arrow} {s.get('code', '')} {s.get('name', '')}: {old_r} → {new_r}")
                        changes_found += 1
            except Exception:
                pass
        if changes_found == 0:
            lines.append('  （本周无评级变化）')
        lines.append('')

        # ─── 3. 建议减仓 Top5（信心+浮亏排序，带成本/现价/止损） ───
        lines.append('━━━ 🟢 建议减仓 Top5 ━━━')
        sell_stocks.sort(key=lambda x: (-x['confidence'], x['pnl'] if x['price'] > 0 else 999))
        sell_show = [s for s in sell_stocks
                     if s['confidence'] >= 8 or (s['price'] > 0 and s['pnl'] <= -5)] or sell_stocks[:5]
        for i, s in enumerate(sell_show[:5], 1):
            has_price = s['price'] > 0
            pnl_icon = '🟢' if (has_price and s['pnl'] < -10) else '🟡' if (has_price and s['pnl'] < -3) else '⚪'
            lines.append(f"  {i}. {pnl_icon} {s['code']} {s['name']}  信心{s['confidence']:.0f}  "
                         f"成本{s['cost']:.3f}→{s['price']:.3f}" if has_price else
                         f"  {i}. ⚪ {s['code']} {s['name']}  信心{s['confidence']:.0f}  （价格数据缺失）")
            if has_price:
                lines[-1] += f"  **{s['pnl']:+.1f}%**" + (f"  止损{s['stop']:.2f}" if s['stop'] else '')
        if not sell_show:
            lines.append('  （当前无卖出信号）')
        lines.append('')

        # ─── 4. 建议加仓 Top5 ───
        lines.append('━━━ 🔴 建议加仓 Top5 ━━━')
        buy_stocks.sort(key=lambda x: -x['confidence'])
        for i, s in enumerate(buy_stocks[:5], 1):
            price_display = f"{s['price']:.3f}" if s['price'] > 0 else '数据缺失'
            extra = (f" 目标{s['target']:.2f}" if s['target'] else '') + (f" 止损{s['stop']:.2f}" if s['stop'] else '')
            lines.append(f"  {i}. 🔴 {s['code']} {s['name']}  信心{s['confidence']:.0f}  现价{price_display} {extra}")
        if not buy_stocks:
            lines.append('  （当前无买入信号）')
        lines.append('')

        # ─── 5. 组合体检 X-Ray(规则引擎:集中度/质地/风险/结构) ───
        try:
            from portfolio_rules import run_check, format_text as _xray_fmt
            lines.append(_xray_fmt(run_check()))
            lines.append('')
        except Exception:
            pass

        # ─── 5a2. 组合绩效(TWR/XIRR/风险/归因)+ 基准对比 ───
        try:
            from portfolio.performance import summary as _perf_sum, format_text as _perf_fmt
            lines.append(_perf_fmt(_perf_sum()))
            from portfolio.benchmark import compare as _bench_cmp, format_text as _bench_fmt
            _bt = _bench_fmt(_bench_cmp("000300"))
            if _bt:
                lines.append(_bt)
            try:
                from analysis.monte_carlo import simulate as _mc, format_text as _mc_fmt
                _ms = _mc(horizon=60)
                if not _ms.get('error'):
                    lines.append(_mc_fmt(_ms))
            except Exception:
                pass
            lines.append('')
        except Exception:
            pass

        # ─── 5b. 已实现盈亏(本周 + 累计,来自真实成交记录) ───
        try:
            from portfolio.realized_pnl import backfill as _rp_backfill, summary as _rp_sum, format_text as _rp_fmt
            try:
                _rp_backfill()
            except Exception:
                pass
            # 交易行为诊断(影子账户)
            try:
                from analysis.shadow_account import run_diagnose as _sa_diag, format_text as _sa_fmt
                _sa = _sa_diag()
                if not _sa.get('error'):
                    lines.append(_sa_fmt(_sa))
                    lines.append('')
            except Exception:
                pass

            lines.append('━━━ 💰 已实现盈亏 ━━━')
            lines.append(_rp_fmt(_rp_sum(days=7), top_n=3))
            _all = _rp_sum()
            if _all.get('count'):
                lines.append(f"  (累计: {_all['total']:+,.0f}元 / {_all['count']}笔 / 胜率{_all['win_rate']}%)")
            lines.append('')
        except Exception:
            pass

        # ─── 6. 概览 + 周末新闻 ───
        lines.append('━━━ 📊 持仓概览 ━━━')
        lines.append(f"  共 {len(analysis)} 只持仓 | 🔴买入 {len(buy_stocks)} | "
                     f"⚪持有 {len(hold_stocks)} | 🟢卖出 {len(sell_stocks)}")
        lines.append('')
        lines.append('━━━ 📰 持仓相关新闻线索（官方链接；影响待核验） ━━━')
        try:
            from analysis.weekly_news import relevant_official_news
            news_lines = relevant_official_news(datahub.market_news(100), analysis)
            lines.extend(news_lines or ['  （本期没有与持仓直接相关且可核验的官方链接；不作影响判断）'])
        except Exception:
            lines.append('  （新闻拉取暂不可用；不作影响判断）')

        _push_archive('📊 本周持仓综合周报', '\n'.join(lines))
        _log_run(job, 'success' if ok else 'error',
                 error=f'buy={len(buy_stocks)} sell={len(sell_stocks)} changes={changes_found}'
                       + ('' if ok else ' (run_once False)'),
                 started_at=started, finished_at=datetime.now().isoformat())

    except Exception as e:
        _log_run(job, 'error', error=str(e), started_at=started,
                 finished_at=datetime.now().isoformat())


def task_weekend_portfolio():
    """📊 周末持仓深度合并(周日 12:05)—— 合 weekly_analysis + portfolio_stress_ai 为一个调度入口。
    ⚠️ 顺序(2026-06-28 调整):**先跑①压力叙事**(单次 LLM、静态分析、~40s、独立于持仓批量)→
    再跑②持仓综合周报(评级变化/减仓加仓Top5/4象限体检;内含 run_once 全持仓 ~83只多智能体 LLM,长)。
    调序原因:外部源降级日(东财封/问财熔断)②每股可达 ~300s、83只远超时,若②在前会**饿死**①;
    现①先出,即便②超时也已把压力预案推出、且②的周报读 get_all_latest_analysis 仍有部分产出。
    两子任务各自开关(weekly_analysis/portfolio_stress_ai)+ 日志独立有效、可单独关;本任务只统一调度。
    开关 weekend_portfolio(默认开)。两段各自 try。"""
    job = 'weekend_portfolio'
    try:
        from automation_config import is_enabled
        if not is_enabled(job):
            return
    except Exception:
        pass
    try:
        task_portfolio_stress_ai()      # ① 8 情景压力叙事(快、独立,先出防被周报批量饿死)
    except Exception as e:
        print(f'[weekend_portfolio] 压力情景异常(继续周报): {type(e).__name__}: {str(e)[:80]}')
    try:
        task_weekly_analysis()          # ② 持仓综合周报(全持仓批量 LLM,内含 is_enabled + _log_run)
    except Exception as e:
        print(f'[weekend_portfolio] 周报异常: {type(e).__name__}: {str(e)[:80]}')


# 默认注册一组适合大多数用户的任务时间表
_REGISTERED = False


def _format_sector_rotation(pred: dict) -> str:
    """把智策引擎 final_predictions 收成一条简洁的题材轮动推送(看多空/轮动潜力/热度/关键机会)。

    pred 形状(sector_strategy_engine.run_comprehensive_analysis 产出):
      long_short: {bullish:[{sector,confidence}], bearish:[...]}
      rotation:   {potential:[{sector,advice}]}
      heat:       {hottest:[{sector,score}]}
      summary:    {key_opportunity: str}
    无有效内容返回空串(调用方据此不推送)。"""
    if not pred:
        return ''
    lines = []
    ls = pred.get('long_short') or {}
    bull = [it for it in (ls.get('bullish') or []) if (it.get('confidence') or 0) >= 7][:3]
    bear = [it for it in (ls.get('bearish') or []) if (it.get('confidence') or 0) >= 7][:3]
    if bull or bear:
        lines.append('━━ 多空研判 ━━')
        if bull:
            lines.append('🔴 看多: ' + '、'.join(f"{it.get('sector')}({it.get('confidence')}分)" for it in bull))
        if bear:
            lines.append('🟢 看空: ' + '、'.join(f"{it.get('sector')}({it.get('confidence')}分)" for it in bear))
    rot = (pred.get('rotation') or {}).get('potential') or []
    if rot:
        lines.append('\n━━ 轮动潜力 ━━')
        for it in rot[:3]:
            adv = (it.get('advice') or '').strip()
            lines.append(f"• {it.get('sector')}: {adv[:60]}" if adv else f"• {it.get('sector')}")
    hot = (pred.get('heat') or {}).get('hottest') or []
    if hot:
        lines.append('\n━━ 热度榜 ━━')
        lines.append('、'.join(f"{i}.{it.get('sector')}({it.get('score', 0)}分)"
                              for i, it in enumerate(hot[:3], 1)))
    opp = ((pred.get('summary') or {}).get('key_opportunity') or '').strip()
    if opp:
        lines.append('\n💡 ' + (opp[:160] + '…' if len(opp) > 160 else opp))
    return '\n'.join(lines).strip()


def task_sector_rotation():
    """📈 题材轮动雷达(盘后 17:30)—— 智策板块引擎(原 sector agents 子系统,自带 schedule 线程,
    现并入 jobs 统一节奏):盘后看多/看空板块 + 轮动潜力 + 热度榜 + 关键机会,一条推送看清今日资金
    在哪些题材间轮动、明日关注谁。开关 sector_rotation(默认开)。非交易日跳过(板块资金流需交易日)。"""
    job = 'sector_rotation'
    try:
        from automation_config import is_enabled
        if not is_enabled(job):
            _log_run(job, 'skipped', error='disabled', started_at=datetime.now().isoformat(),
                     finished_at=datetime.now().isoformat())
            return
    except Exception:
        pass
    if _skip_if_not_trading(job):
        return
    started = datetime.now().isoformat()
    try:
        from sector_strategy_data import SectorStrategyDataFetcher
        from sector_strategy_engine import SectorStrategyEngine
        data = SectorStrategyDataFetcher().get_all_sector_data()
        if not data.get('success'):
            # 外部板块数据暂不可用:平和收尾,不推吓人告警(非代码 bug)
            _log_run(job, 'success', error='板块数据暂不可用,跳过推送',
                     started_at=started, finished_at=datetime.now().isoformat())
            return
        result = SectorStrategyEngine().run_comprehensive_analysis(data)
        if not result.get('success'):
            _log_run(job, 'success', error='AI 分析未产出,跳过推送',
                     started_at=started, finished_at=datetime.now().isoformat())
            return
        body = _format_sector_rotation(result.get('final_predictions', {}))
        if body:
            try:
                from postmarket_digest import add_section
                add_section('sector_rotation', '📈 题材轮动', body, max_chars=900)
            except Exception as ne:
                print(f'[sector_rotation] 推送失败: {ne}')
        _log_run(job, 'success', error=(None if body else '无有效轮动结论'),
                 started_at=started, finished_at=datetime.now().isoformat())
    except Exception as e:
        _log_run(job, 'error', error=str(e),
                 started_at=started, finished_at=datetime.now().isoformat())


def register_default_jobs():
    global _REGISTERED
    if _REGISTERED:
        return
    _REGISTERED = True

    """注册整合后的任务时间表（2026-06-12 二次整合，CST 时区）

    时间表（CST；盘后数据链按提供方完成时间留安全缓冲）：
      08:35 research_data_sync_premarket_retry — 🌅 前夜估值晚到时轻量补跑
      08:55 fund_premarket              — 🏦 基金盘前合并(E:定投提醒 + 宽基估值分位,原 08:55+09:05 两条)
      09:00 morning_strategy            — 📊 晨间市场报告(AI研判/新闻/数据快照,零逐只接口)
      09:15/09:30 strategy_prefetch     — 问财外部参考首取 / 仅补缓存缺口
      09:45 unified_selection           — 本地多赛道正式选股；问财只对照，红蓝只复核TOP5
      10:05 morning_portfolio           — ☀️ 持仓 + 正式TOP5/TOP15 早盘价格计划
      交易时段 intraday_decision_monitor— ⏱️ 仅批量报价，阈值穿越/动作升级才提醒
      10:30 mx_selection_review         — 妙想五组参考 + 正式TOP5诊断(D:分歧才推)
      11:20 noon_portfolio              — 🕦 持仓 + 正式TOP5/TOP15 午间复核
      12:00 noon_report                 — 📊 午盘简报(大盘)
      14:30 afternoon_portfolio         — 🧹 尾盘持仓统一动作 + 正式候选价格计划
      —— 盘后(日线17:30、复权因子18:00就绪;读暖缓存任务仍显式等依赖)——
      16:48 daily_market_snapshot       — 📷 龙虎榜市场快照
      18:05/20:05 research_data_sync    — 🗄️ 全市场复权日线/估值/PIT 首轮与轻量条件补跑
      18:30 dragon_tiger_archive        — 🐉 龙虎榜归档(晚间出全量)
      18:35 kline_prefetch/announcement — 📥 K线预热链头 / 📢 公告扫描（相互独立）
      18:40 factor_collection           — 🧬 因子采集(prefetch 成功后由 deferred 队列提交)
      18:45 portfolio_indicator_snapshot— 📸 持仓指标快照(prefetch 成功后提交;次日早盘读它)
      18:50 eod_outcomes                — 🎯 盘后后验合并(prefetch 成功后提交:推荐池回填+信号后验)
      19:30 daily_backtest              — 📐 预热完成后回测+基因组进化(尾接策略扫描→推荐池)
      22:30 mx_daily_analysis           — 🌙 盈亏快照后做妙想收盘复盘
      17:30 sector_rotation             — 📈 题材轮动雷达(智策板块引擎进每日节奏)
      20:15 rag_ingest                  — 🔎 可选 RAG 摄取(默认关闭;启用时也在 21:15 前结束)
      22:00 fund_evening                — 🏦 基金晚间合并(B:净值入库→定投止盈检查) · 22:30 daily_pnl_snapshot
      周日 23:15 weekly_db_cleanup      — 清理过期业务记录
      周日 08:00/12:05 mx_weekend_outlook / weekend_portfolio（高 token LLM，避开 09–12、14–18）
      周日 20:00/20:30 wf_weekly_backtest / ai_eval_weekly（无 LLM，保留原时间）
      ⚠️ 退役(不再注册):stock_monitor_check / 旧三点急跌推送（由统一状态机替代）；
         selection_debate/lockup_radar/research_digest(已并入 unified_selection / announcement_scan)。

    2026-06-12 整合说明:
      已删除(被覆盖): morning_briefing_push(并入 morning_strategy)、morning_warmup(并入快照)、
        strategy_screening/morning_picks(unified_selection)、
        dragon_tiger_report(morning_strategy 模块C)、afternoon_picks(afternoon_portfolio)、
        chan_scan(快照+早盘)、portfolio_risk/daily_pattern_alert(快照尾部)、
        multi_factor_screen(unified_selection 同缓存)、weekly_portfolio_report/
        weekly_portfolio_analysis(weekly_analysis)。
      改为子流程(开关仍有效): _daily_strategy_scan、
        _position_profit_check、_position_guard_check。
      _daily_candidate_pool 已改为只供手动实验，不再接在正式选股尾部。
      2026-06-12 二轮: morning_pnl(08:50昨日收益)并入 morning_strategy 模块D;
        持仓扫描改读盘后快照(不再逐只拉K线);AI 加 lazy_summary 口语化一句话。
    """
    for replay_time in REVISION_REPLAY_TIMES:
        hub.register('revision_replay', replay_time, task_revision_replay)
    # ---- 🟢 盘前 ----
    hub.register('research_calendar_refresh', MARKET_DATA_TIMES['research_calendar_refresh'],
                 task_research_calendar_refresh)
    hub.register(
        'research_data_sync_premarket_retry',
        MARKET_DATA_TIMES['research_data_sync_premarket_retry'],
        task_research_data_sync_premarket_retry,
    )
    hub.register('a500_constituents_refresh', MARKET_DATA_TIMES['a500_constituents_refresh'],
                 task_a500_constituents_refresh)
    hub.register('morning_strategy',            '09:00', task_morning_strategy)
    # 基金盘前合并(2026-06-27):fund_dca_reminder(08:55)+fund_valuation_signal(09:05)→ 一条 fund_premarket
    for slot in FUND_NAV_BACKFILL_TIMES:
        hub.register('fund_nav_backfill', slot, task_fund_nav_backfill)
    for slot in BENCHMARK_REFRESH_TIMES:
        hub.register('selection_benchmark_refresh', slot, task_selection_benchmark_refresh)
    hub.register('fund_premarket',              '08:55', task_fund_premarket)
    hub.register('iwencai_openapi_shadow_premarket', '09:05', task_iwencai_openapi_shadow_premarket)

    # ---- 09:45 整合选股 ----
    hub.register('strategy_prefetch',           '09:15', task_strategy_prefetch)  # 盘前预取 5 条问财外部参考
    hub.register('strategy_prefetch_retry',     '09:30', task_strategy_prefetch_retry)  # 只补09:15缺口；不阻断本地主链
    hub.register('unified_selection',           '09:45', task_unified_selection)
    # ---- 持仓+正式候选三点与轻轮询；红蓝对抗已并入 unified_selection。----
    hub.register('morning_portfolio',           '10:05', task_morning_portfolio)
    hub.register('intraday_decision_monitor',   f'every:{INTRADAY_POLL_MINUTES}:minutes',
                 task_intraday_decision_monitor)
    hub.register('mx_selection_review',         '10:30', task_mx_selection_review)
    hub.register('iwencai_openapi_shadow',      '10:40', task_iwencai_openapi_shadow)
    hub.register('iwencai_openapi_shadow_afternoon', '14:45', task_iwencai_openapi_shadow_afternoon)
    hub.register('iwencai_openapi_shadow_postclose', '16:30', task_iwencai_openapi_shadow_postclose)
    hub.register('noon_portfolio',              '11:20', task_noon_portfolio)

    # ---- 🟡 盘中 ----
    hub.register('noon_report',                 '12:00', task_noon_report)
    # stock_monitor_check 与三点急跌推送已退役；盘中只由统一状态机提醒。
    # ---- 14:30 尾盘持仓总结(eod_review 四合一:三合一 + 止盈/减仓信号并入一条推送)----
    hub.register('losna_followups', '17:20', task_losna_followups)
    hub.register('losna_research', '09:58', task_losna_research)
    for retry_time in ('10:20', '11:40', '13:20', '14:40'):
        hub.register('losna_research', retry_time, task_losna_research, retry_only=True)
    hub.register('daily_equity_exit', '10:06', task_daily_equity_exit)
    hub.register('daily_equity_exit_retry', 'every:10:minutes', task_daily_equity_exit)
    hub.register('afternoon_portfolio',          '14:30', task_afternoon_portfolio)

    # ---- 🔴 盘后：BaoStock 日线 17:30、复权因子 18:00 完成后再跑正式数据链 ----
    # ⚠️ PIT 同步优先于大批量预热，避免两者争 BaoStock 单会话/熔断器。
    # 硬依赖顺序(勿随手按字母/时间调序):kline_prefetch 焐 K线+因子缓存后，
    #    factor_collection / portfolio_indicator_snapshot / daily_backtest 都读这份暖缓存(顺序颠倒→冷拉雪崩);
    #    decision_signal_outcomes 需当日收盘 K线已入缓存;龙虎榜傍晚才出全量,故 dragon_tiger 押后到 18:30。
    hub.register('research_data_sync', MARKET_DATA_TIMES['research_data_sync'], task_research_data_sync)
    hub.register('research_data_sync_retry', MARKET_DATA_TIMES['research_data_sync_retry'], task_research_data_sync_retry)
    hub.register('kline_prefetch', MARKET_DATA_TIMES['kline_prefetch'], task_kline_prefetch)
    hub.register('factor_collection', MARKET_DATA_TIMES['factor_collection'], task_factor_collection)
    hub.register('portfolio_indicator_snapshot', MARKET_DATA_TIMES['portfolio_indicator_snapshot'], task_portfolio_indicator_snapshot)
    hub.register('daily_market_snapshot',       '16:48', task_daily_market_snapshot)
    # A 合并(2026-06-26):eod_outcomes = 原 ai_rec_check(16:35 推荐池回填)+ decision_signal_outcomes(信号后验)
    hub.register('eod_outcomes', MARKET_DATA_TIMES['eod_outcomes'], task_eod_outcomes)
    hub.register('closing_trade_plans', MARKET_DATA_TIMES['closing_trade_plans'], task_closing_trade_plans)
    hub.register('dragon_tiger_archive',        '18:30', task_dragon_tiger_archive)     # 龙虎榜晚间才出全量
    hub.register('announcement_scan',           '18:35', task_announcement_scan)        # 公告/研报/解禁三合一

    # ---- 📐 盘后回测(放最后:纯 CPU 重活,读全量暖缓存,不与焐缓存抢)----
    hub.register('daily_backtest', MARKET_DATA_TIMES['daily_backtest'], task_daily_backtest)
    for retry_time in DAILY_BACKTEST_RETRY_TIMES:
        hub.register('daily_backtest', retry_time, task_daily_backtest, retry_only=True)

    # ---- 🌙 夜间 ----
    # The P&L job runs mx_daily_analysis after persisting the same day's snapshot.
    hub.register('sector_rotation',             '17:30', task_sector_rotation)        # 📈 题材轮动雷达(盘后,智策引擎)
    hub.register('daily_pnl_snapshot', EVENING_TIMES['daily_pnl_snapshot'], task_daily_pnl_snapshot)
    # B 合并(2026-06-26):fund_evening = 原 fund_nav_refresh(22:00 净值入库)→ fund_target_check(止盈检查)
    hub.register('fund_evening', EVENING_TIMES['fund_evening'], task_fund_evening)       # 基金晚间合并(先刷净值再查止盈)
    hub.register('rag_ingest', EVENING_TIMES['rag_ingest'], task_rag_ingest)

    # ---- 📅 周日 ----
    try:
        wrapped = hub._wrap('mx_weekend_outlook', task_mx_weekend_outlook)
        job = schedule.every().sunday.at(WEEKEND_TIMES['mx_weekend_outlook'][1]).do(wrapped)
        hub._registered.append({
            'name': 'mx_weekend_outlook',
            'when': f"sun {WEEKEND_TIMES['mx_weekend_outlook'][1]} CST", 'job': job,
        })
    except Exception as e:
        print(f'[jobs_hub] mx_weekend_outlook 注册失败: {e}')

    # 周末持仓深度合并移到午间空档，避开用户指定的 14:00–18:00 高 token 禁用窗口。
    try:
        wrapped = hub._wrap('weekend_portfolio', task_weekend_portfolio)
        job = schedule.every().sunday.at(WEEKEND_TIMES['weekend_portfolio'][1]).do(wrapped)
        hub._registered.append({
            'name': 'weekend_portfolio',
            'when': f"sun {WEEKEND_TIMES['weekend_portfolio'][1]} CST", 'job': job,
        })
    except Exception as e:
        print(f'[jobs_hub] weekend_portfolio 注册失败: {e}')

    try:
        wrapped = hub._wrap('weekly_db_cleanup', task_weekly_db_cleanup)
        job = schedule.every().sunday.at(WEEKEND_TIMES['weekly_db_cleanup'][1]).do(wrapped)
        hub._registered.append({
            'name': 'weekly_db_cleanup',
            'when': f"sun {WEEKEND_TIMES['weekly_db_cleanup'][1]} CST", 'job': job,
        })
    except Exception as e:
        print(f'[jobs_hub] weekly_db_cleanup 注册失败: {e}')

    try:
        wrapped = hub._wrap('wf_weekly_backtest', task_weekly_backtest)
        job = schedule.every().sunday.at(WEEKEND_TIMES['wf_weekly_backtest'][1]).do(wrapped)
        hub._registered.append({
            'name': 'wf_weekly_backtest', 'when': 'sun 20:00 CST', 'job': job,
        })
    except Exception as e:
        print(f'[jobs_hub] wf_weekly_backtest 注册失败: {e}')

    # ---- 📅 ai_eval_weekly(2026-06-29 周一09:30→周日20:30)----
    # 纯报告任务(评估过去30天推荐+推周报),不喂选股(_source_feedback 按需现算 evaluate_by_source),
    # 故从周一早高峰(morning_strategy/strategy_prefetch/unified_selection 挤一堆)挪到周日晚、和周末批作伴。
    try:
        wrapped = hub._wrap('ai_eval_weekly', task_ai_eval_weekly)
        job = schedule.every().sunday.at(WEEKEND_TIMES['ai_eval_weekly'][1]).do(wrapped)
        hub._registered.append({
            'name': 'ai_eval_weekly', 'when': 'sun 20:30 CST', 'job': job,
        })
    except Exception as e:
        print(f'[jobs_hub] ai_eval_weekly 注册失败: {e}')

    try:
        wrapped = hub._wrap('strategy_policy_weekly', task_strategy_policy_weekly)
        job = schedule.every().sunday.at(
            WEEKEND_TIMES['strategy_policy_weekly'][1]
        ).do(wrapped)
        hub._registered.append({
            'name': 'strategy_policy_weekly', 'when': 'sun 21:00 CST', 'job': job,
        })
    except Exception as e:
        print(f'[jobs_hub] strategy_policy_weekly 注册失败: {e}')


def serve_forever():
    """独立运行模式：注册任务并保持主线程运行
    供 watchdog 或 entrypoint 直接启动，不依赖 Web 进程
    """
    import signal
    import time

    def _shutdown(_signum, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, _shutdown)
    register_default_jobs()
    print(f'[jobs_hub] 🚀 独立模式启动, {len(hub.list_jobs())} jobs 已注册', flush=True)
    hub.start()
    run_worker = None
    outbox_publisher = None
    if os.getenv('FOLIANT_RUN_WORKER_ENABLED', 'true').lower() == 'true':
        from application.run_worker import FoliantRunWorker

        run_worker = FoliantRunWorker()
        run_worker.start()
        print('[jobs_hub] durable Foliant Run worker started', flush=True)
    from application.event_sink import configured_http_publisher

    publish_event = configured_http_publisher()
    if publish_event is not None:
        from application.outbox import OutboxPublisher
        from application.run_repository import RunRepository

        outbox_publisher = OutboxPublisher(
            RunRepository(ensure_schema=False), publish_event
        )
        outbox_publisher.start()
        print('[jobs_hub] Foliant domain event publisher started', flush=True)
    # 主线程保持存活
    try:
        while True:
            time.sleep(60)
    except KeyboardInterrupt:
        print('[jobs_hub] 收到退出信号', flush=True)
        if run_worker is not None:
            run_worker.stop()
        if outbox_publisher is not None:
            outbox_publisher.stop()
        hub.stop()
    except BaseException as e:
        # SystemExit / C 扩展异常等 BaseException 子类: 不静默吞, 打 traceback 后
        # 抛出去, 让 supervisor 看到非 0 退出码并 autorestart。
        import traceback
        print(f'[jobs_hub] 主线程异常退出: {type(e).__name__}: {e}', flush=True)
        traceback.print_exc()
        if run_worker is not None:
            run_worker.stop()
        if outbox_publisher is not None:
            outbox_publisher.stop()
        raise


if __name__ == '__main__':
    import sys
    if '--serve' in sys.argv:
        serve_forever()
    else:
        print('=== Jobs Hub 自检 ===')
        print(f'snapshot db: {_SNAPSHOT_DB_PATH}')
        register_default_jobs()
        print('registered:', hub.list_jobs())
        print('recent runs:', hub.list_recent_runs(5))
        # 立即跑一次大盘快照
        print('\n触发 daily_market_snapshot...')
        task_daily_market_snapshot()
        snap = get_market_snapshot()
        if snap:
            print('  dragon_tiger rows:', len(snap.get('dragon_tiger', [])))
        print('OK')
