# -*- coding: utf-8 -*-
"""统一外部数据层(datahub)—— 全项目取外部数据的唯一门面。

设计(2026-06-12):
  上层(选股/分析/jobs/webui/AI工作流)只 import 本模块,永远拿到**同一套标准格式**;
  本层负责:① 按"数据域"组织接口 ② **自适应源路由**(_route:按成功率/延迟/冷却自动升降级源)
            ③ 把各源异构返回规整成标准格式。
  底下的真实取数源(保留各自实现,本层只编排,不重写):
    - a_stock_data_adapter   腾讯/东财(非push2)/新浪/同花顺/百度  —— A股主力 HTTP 直连
    - stock_data.StockDataFetcher  K线+技术指标(内部已多源:东财/akshare/Ashare/mootdx)
    - akshare / tushare / pywencai  兜底源(按需,装了才用)
    - data_source_manager 等专用编排(datahub 调它们,它们不回调 datahub,无循环)

自适应升降级(_route):
  每个数据域有一条"具名源链"。每次取数按各源**健康度**(成功率为主、延迟轻罚、连续失败进冷却重罚)
  动态排序后依次试,返回第一个非空结果,并记录本次成功/失败/延迟。于是:稳定快的源自动上位、
  老挂的源自动靠后(冷却期内基本不试),无需改代码。统计 `source_stats()` 可观测。
  注:统计是进程内的(重启后快速重新学习);跨进程不共享,够用。

标准返回格式(契约,上层只认这个):
  · 行情 quote/quotes : dict,键 = code/name/price/last_close/open/high/low/
      change_pct(%)/change_amt/amount/turnover_pct/pe_ttm/pb/mcap_yi/vol_ratio
  · K线 kline         : pandas.DataFrame,列 = date/open/high/low/close/volume/p_change(可含指标列)
  · 个股信息 stock_info: dict;指数 indices: list[{name,value,change_amt,change_pct}]
  · 列表类(龙虎榜/资金流/板块/新闻/财报): list[dict],键名见各函数 docstring
  取数失败统一返回"空值"(dict→{}, list→[], DataFrame→空 DF),绝不抛异常打断上层。

加新数据源:在对应域 _route(...) 的源链里加一个 (名, thunk) 即可,会自动纳入升降级竞争。

统一缓存层(2026-06-13,避免频繁外部调用):
  非实时数据域统一套三级缓存:L0 进程内存(最快)→ L1 Redis(跨进程,复用 core.cache,仅
  JSON 友好值)→ L2 本地文件 pickle(durable、含 DataFrame、重启/无 Redis 也在)。miss 才走
  _route 真取并回填各级。每"数据域"按数据时效性配 TTL(见 _CACHE_TTL);(盘中, 盘外) 二元组的
  域盘中用短 TTL、盘外拉长。实时域(报价/指数/分钟资金流)盘中秒级即足以削掉重复突发请求又不失鲜。
  · 任意取数函数加 `use_cache=False` 可绕过缓存只取本次实时;全局 env DATAHUB_CACHE=false 全关。
  · K线另有专用磁盘缓存(见 kline()),不在此层重复包。
  · 优雅降级:Redis 挂→只用内存+文件;文件不可写→只用内存;全挂→等价直算。
  · 观测/清理:datahub.cache_stats() / datahub.cache_clear(domain=None)。
  · 返回值视为只读(与项目惯例一致),勿对其原地修改(内存级命中是同一对象引用)。
"""
from __future__ import annotations

import math
import time as _time
import unicodedata
from typing import Any, Callable, Dict, List, Tuple
from zoneinfo import ZoneInfo

import _bootstrap  # noqa: F401

import pandas as pd


# ══════════════════════════════════════════════════════════
#  自适应源路由引擎(按使用情况自动升降级)
# ══════════════════════════════════════════════════════════

_COOLDOWN_SEC = 120        # 连续失败的源降级冷却时长
_COOLDOWN_FAILS = 2        # 连续失败达到此数 → 进入冷却(排到最后)


class _Stat:
    __slots__ = ('ok', 'fail', 'lat_sum', 'lat_n', 'last_ok', 'last_fail',
                 'streak_fail', 'failure_code', 'failure_category',
                 'http_status', 'request_id')

    def __init__(self):
        self.ok = 0
        self.fail = 0
        self.lat_sum = 0.0
        self.lat_n = 0
        self.last_ok = 0.0
        self.last_fail = 0.0
        self.streak_fail = 0
        self.failure_code = None
        self.failure_category = None
        self.http_status = None
        self.request_id = None


_STATS: Dict[str, _Stat] = {}


_UNKNOWN_SCORE = 0.5   # 未知/未试过的源评分(中性)


def _health(key: str, now: float) -> float:
    """源健康度评分(越高越优先)。
    ⚠️ 2026-06-24 关键修正:未知源给 0.5(中性), **不再给 1.0**。
    原先未知源=1.0 会盖过"已验证健康"的源(rate=1.0 但有延迟惩罚 → 仅 0.97),导致
    新加的源一上来就抢主位。正好踩上"新源把限流接口(东财)打到 IP 被封"的雷。
    改 0.5 后:已验证健康源(>0.5)稳居主位、未试源仅作兜底、连续失败源(冷却 -1.0)沉底,
    且静态源链顺序(列在前的)在同分时通过 stable sort 生效 —— 手动把可达源列前真正起作用。
    成功率为主导,平均延迟轻微扣分;连续失败且在冷却期 → 重罚沉底。"""
    s = _STATS.get(key)
    if s is None:
        return _UNKNOWN_SCORE
    total = s.ok + s.fail
    if total == 0:
        return _UNKNOWN_SCORE
    rate = s.ok / total
    avg_lat = (s.lat_sum / s.lat_n) if s.lat_n else 1.0
    score = rate - min(avg_lat, 10.0) / 50.0   # 延迟最多扣 0.2
    if s.streak_fail >= _COOLDOWN_FAILS and (now - s.last_fail) < _COOLDOWN_SEC:
        score -= 1.0
    return score


def _record(key: str, ok: bool, latency: float, diagnostic: dict = None):
    s = _STATS.get(key)
    if s is None:
        s = _STATS[key] = _Stat()
    now = _time.time()
    s.lat_sum += latency
    s.lat_n += 1
    if ok:
        s.ok += 1
        s.last_ok = now
        s.streak_fail = 0
    else:
        s.fail += 1
        s.last_fail = now
        s.streak_fail += 1
        diagnostic = diagnostic or {}
        s.failure_code = diagnostic.get('code')
        s.failure_category = diagnostic.get('failure_category')
        s.http_status = diagnostic.get('http_status')
        s.request_id = diagnostic.get('request_id')


def _failure_diagnostic(capability: str, source: str) -> dict:
    """Return allowlisted, non-secret provider diagnostics for routing telemetry."""
    if source != 'fuyao_aicubes':
        return {}
    endpoint = {
        'quotes': 'snapshot',
        'kline': 'historical',
        'kline_qfq': 'historical',
        'financials': 'financials',
        'valuation': 'valuation',
    }.get(capability)
    if not endpoint:
        return {}
    try:
        from data.sources import fuyao_aicubes as _source
        status = ((_source.capability_status().get('capabilities') or {})
                  .get(endpoint) or {})
    except Exception:
        return {}
    return {
        key: status.get(key)
        for key in ('code', 'failure_category', 'http_status', 'request_id')
        if status.get(key) is not None
    }


import os as _os_route
import concurrent.futures as _cf

# 每个源的调用方等待上限。线程超时不是网络请求被取消；运行中的请求仍持有
# provider 锁和 inflight 标记，直到真实退出，禁止重试叠加同源孤儿请求。
# 可用 env DATAHUB_SOURCE_TIMEOUT 调整。
_SOURCE_TIMEOUT = int(_os_route.getenv("DATAHUB_SOURCE_TIMEOUT", "20"))
# 独立线程池跑源调用; 不用 with(__exit__ 会 wait 卡死的孤儿线程)。
# ⭐ max_workers 给足(2026-06-24: 16→64): 外网整体抽风时, 死源每次挂满 timeout 秒,
# 选股因子循环(60 只)+ 多监控任务并发会把池占满 → 后续 submit 排队也被 result(timeout)
# 算成"假超时"级联。给到 64, 让"线程多到不排队"(线程只是 IO 等待, 廉价)。
_ROUTE_POOL = _cf.ThreadPoolExecutor(max_workers=64, thread_name_prefix="datahub-route")
# 超时日志限频: 同一 (域:源) 60s 内最多打一条, 避免外网全挂时刷几百行。
_TO_LOG_LAST: Dict[str, float] = {}
_TO_LOG_GAP = 60.0


import threading as _route_threading
_ROUTE_INFLIGHT = set()
_ROUTE_INFLIGHT_LOCK = _route_threading.Lock()


def _route(capability: str, sources: List[Tuple[str, Callable[[], Any]]], empty=None,
           timeout: float | None = None, *, accept: Callable[[Any], bool] | None = None):
    """稳定等级优先，同等级按健康度排序，返回第一个非空结果。
    sources: [(源名, 无参thunk), ...]。与缓存共用有效结果判定，结构性空字典也触发降级。
    有限等待和整条路由预算；底层超时线程不能强制取消，保留 inflight 防重入。"""
    to = timeout or _SOURCE_TIMEOUT
    deadline = _time.monotonic() + min(90., max(float(to), float(to) * 2))
    now = _time.time()
    # ⚡ 全源熔断(2026-06-25):该域所有源都在活跃冷却期(连续失败沉底,score<-0.5)→ 外网/该域整体
    # 不可达,直接返回 empty,不再逐源吃满超时。外网全挂时让 监控/选股/快照 等批量任务秒级降级而非
    # 每只吃 quotes60s+kline135s 拖到任务超时(1813s 加仓审核即此)。冷却 120s 后自动放行重试 → 自愈。
    if sources and all(_health(f"{capability}:{n}", now) < -0.5 for n, _ in sources):
        return empty
    from data.provider_governor import PROVIDERS, operational_priority
    aliases = {"east": "eastmoney", "em": "eastmoney", "em_datacenter": "eastmoney", "bkzj": "eastmoney",
               "east_qfq": "eastmoney", "bs": "baostock", "baostock_qfq": "baostock", "baostock_idx": "baostock",
               "sina_qfq": "sina", "sina_raw": "sina", "tickflow_qfq": "tickflow", "akshare_idx": "akshare",
               "a_stock": "default", "fetcher": "default", "dsm": "default"}
    def configured_tier(name: str) -> int:
        provider = aliases.get(name, name)
        return operational_priority(provider)

    ordered = sorted(sources, key=lambda ns: (
        configured_tier(ns[0]),
        -_health(f"{capability}:{ns[0]}", now)))
    for name, fn in ordered:
        key = f"{capability}:{name}"
        if _health(key, now) < -0.5:
            continue
        remaining = deadline - _time.monotonic()
        if remaining <= 0:
            break
        with _ROUTE_INFLIGHT_LOCK:
            if key in _ROUTE_INFLIGHT:
                continue
            _ROUTE_INFLIGHT.add(key)

        def invoke(call=fn, call_key=key, provider=aliases.get(name, name)):
            try:
                # Legacy adapters also receive process-wide admission. Native
                # quota-owning clients keep their stricter per-request guard.
                if provider in PROVIDERS and provider not in {"baostock", "zzshare", "tushare", "mairui", "moma", "eltdx", "tdx_python"}:
                    from data.provider_governor import provider_slot
                    with provider_slot(provider, wait_seconds=to):
                        return call()
                return call()
            finally:
                with _ROUTE_INFLIGHT_LOCK:
                    _ROUTE_INFLIGHT.discard(call_key)

        t0 = _time.time()
        fut = None
        try:
            fut = _ROUTE_POOL.submit(invoke)
            v = fut.result(timeout=min(to, remaining))
        except _cf.TimeoutError:
            if fut is None or fut.cancel():
                with _ROUTE_INFLIGHT_LOCK:
                    _ROUTE_INFLIGHT.discard(key)
            _record(key, False, _time.time() - t0,
                    {'failure_category': 'route_timeout'})
            _t = _time.time()
            if _t - _TO_LOG_LAST.get(key, 0) >= _TO_LOG_GAP:
                _TO_LOG_LAST[key] = _t
                print(f"[datahub] ⏱️ {key} 源超时 {to}s, 切下一个源(60s 内同源仅提示一次)", flush=True)
            continue
        except Exception:
            # 已执行的任务在 invoke 的 finally 中释放；此时同名槽可能已由另一请求占用。
            if fut is None or fut.cancelled():
                with _ROUTE_INFLIGHT_LOCK:
                    _ROUTE_INFLIGHT.discard(key)
            _record(key, False, _time.time() - t0,
                    _failure_diagnostic(capability, name)
                    or {'failure_category': 'route_exception'})
            continue
        good = _nonempty(v)
        _record(key, good, _time.time() - t0,
                None if good else _failure_diagnostic(capability, name))
        if good:
            if isinstance(v, pd.DataFrame):
                v.attrs['datahub_route_source'] = name
            if accept is None or accept(v):
                return v
    return empty


def source_stats() -> Dict[str, dict]:
    """各源运行统计(观测/调试用)。键 = '域:源名'。"""
    now = _time.time()
    out = {}
    for key, s in _STATS.items():
        total = s.ok + s.fail
        out[key] = {
            'ok': s.ok, 'fail': s.fail,
            'rate': round(s.ok / total, 3) if total else None,
            'avg_ms': round(s.lat_sum / s.lat_n * 1000) if s.lat_n else None,
            'streak_fail': s.streak_fail,
            'cooling': s.streak_fail >= _COOLDOWN_FAILS and (now - s.last_fail) < _COOLDOWN_SEC,
        }
        if s.failure_code is not None:
            out[key]['failure_code'] = s.failure_code
        if s.failure_category:
            out[key]['failure_category'] = s.failure_category
        if s.http_status is not None:
            out[key]['http_status'] = s.http_status
        if s.request_id:
            out[key]['request_id'] = s.request_id
    return out


def unhealthy_sources(window_sec: int = 600, max_n: int = 8) -> List[str]:
    """当前不健康的源(冷却中 / 近 window_sec 秒内连续失败过)。供任务超时通知"具体到哪个源",
    不再只说"数据源暂不可用"。返回如 ['quotes:a_stock×4', 'kline:east', 'full_valuation:a_stock×2'],
    最近失败的在前。⚠️ 只覆盖走 _route 的源;问财/妙想不走 _route,各自单独查(见 pywencai.breaker_open)。"""
    now = _time.time()
    bad = []
    for key, s in _STATS.items():
        if s.streak_fail <= 0 or s.last_fail <= 0:
            continue
        cooling = s.streak_fail >= _COOLDOWN_FAILS and (now - s.last_fail) < _COOLDOWN_SEC
        if cooling or (now - s.last_fail) < window_sec:
            bad.append((key, s.last_fail, s.streak_fail))
    bad.sort(key=lambda x: -x[1])   # 最近失败的排前
    return [(f"{k}×{sf}" if sf > 1 else k) for k, _, sf in bad[:max_n]]


# ══════════════════════════════════════════════════════════
#  统一缓存层(L0 内存 → L1 Redis → L2 文件 pickle;非实时域避免频繁外部调用)
# ══════════════════════════════════════════════════════════
import os as _os
import functools as _ft
import hashlib as _hashlib
import pickle as _pickle
import tempfile as _tempfile
import threading as _threading

_CACHE_ON = _os.getenv("DATAHUB_CACHE", "true").lower() not in ("false", "0", "no")
_CACHE_DIR = _os.path.join(_bootstrap.DB_DIR, "datahub_cache")
_MEM: Dict[str, Tuple[float, Any]] = {}
_MEM_LOCK = _threading.Lock()
_MEM_MAX = 4000
_CACHE_HITS: Dict[str, int] = {}
_CACHE_MISS: Dict[str, int] = {}

# 每"数据域"缓存 TTL(秒)。int=固定;(盘中, 盘外) 二元组=交易时段/非交易时段不同。
# 未列出的域用 _DEFAULT_TTL。设计依据=该域数据的真实更新频率(报价秒级、财报按天)。
_CACHE_TTL: Dict[str, Any] = {
    # —— 实时域:盘中秒级(削重复突发请求,不失鲜)、盘外拉长 ——
    "quotes": (10, 1800),
    "indices": (20, 1800),
    "capital_flow_minute": (30, 1800),
    # —— 盘中缓慢变化:板块/热点/题材 ——
    "hot_stocks": (1800, 21600),
    "sector_ranking": (1800, 21600),
    "sector_spot": (1800, 21600),
    "sector_fund_flow": (1800, 21600),
    # —— 日级(收盘后才更新):资金流/龙虎榜 ——
    "capital_flow": 21600,
    "dragon_tiger": 21600,
    "dragon_tiger_stock": 21600,
    "kline_with_indicators": (3600, 43200),
    # —— 低频(按天/更久):基本面/估值/股东/解禁/概念 ——
    "stock_info": 43200,
    "financials": 86400,
    # 估值/一致预期:EPS 是券商一致预期,几天才变,price 略旧对 PEG/前向PE 因子无所谓。
    # (2026-06-25)盘中也拉到 1 天:原盘中 1h → 09:45 选股 60 只候选缓存过期、逐只现调同花顺慢源,
    # 是池耗尽雪崩的一半。盘后 kline_prefetch 顺便焐热,盘中读缓存 0 调同花顺。
    "valuation": 86400,
    "full_valuation": 86400,
    "eps_forecast": 86400,
    "stock_reports": 86400,
    "industry_reports": 86400,
    "concept_blocks": 604800,
    "margin": 86400,
    "block_trade": 86400,
    "holder_num_change": 86400,
    "dividend_history": 86400,
    "lockup_expiry": 86400,
    # —— 新闻/公告/选股 ——
    "stock_news": 1800,
    "market_news": 900,
    "interactive_qa": 86400,
    "limit_performance": 21600,
    "auction_performance": 21600,
    "announcements": 3600,
    "screen": 1800,
    "convertible_bonds": (1800, 21600),
    # —— 基金:历史净值每天 17:00~21:00 公布一次, 收盘前不变 ——
    "fund_nav": (3600, 7200),
}
_DEFAULT_TTL = 3600


def _is_trading_hours() -> bool:
    """工作日 09:15–15:05 视为盘中(用于挑选实时域的短 TTL)。异常按非盘中。"""
    try:
        from datetime import datetime as _dt
        n = _dt.fromtimestamp(_time.time(), ZoneInfo("Asia/Shanghai"))
        if n.weekday() >= 5:
            return False
        m = n.hour * 60 + n.minute
        return (9 * 60 + 15) <= m <= (15 * 60 + 5)
    except Exception:
        return False


def _ttl_for(domain: str) -> int:
    spec = _CACHE_TTL.get(domain, _DEFAULT_TTL)
    if isinstance(spec, tuple):
        return spec[0] if _is_trading_hours() else spec[1]
    return int(spec)


def _mk_key(domain: str, args, kwargs) -> str:
    sig = repr(args) + "|" + repr(sorted(kwargs.items()))
    h = _hashlib.md5(sig.encode("utf-8", "replace")).hexdigest()[:16]
    return f"{domain}:{h}"


def _nonempty(v) -> bool:
    """是否值得缓存(空结果不缓存 → 下次自动重试真取)。"""
    if v is None:
        return False
    if isinstance(v, pd.DataFrame):
        return not v.empty
    if isinstance(v, dict):
        if {"top", "bottom", "total"} <= v.keys():
            return bool(v["total"] and v["top"] and v["bottom"])
        if "success" in v:                       # screen() 形态:失败不缓存
            return bool(v.get("success"))
        # 结构性空:键齐值空的 dict(如全源失败时 concept_blocks 的 {'industry':[],'concept':[]}、
        # sector_ranking 的 {'top':[],'bottom':[],'total':0})是 truthy,裸 bool 会当有效结果缓存
        # → 源瞬时抖动一次,空结果被毒化整个 TTL(concept_blocks 长达 7 天)。2026-07-17 修:
        # 至少有一个 truthy 值才算非空(0/''/None/[]/{} 都不算数据)。
        return any(bool(x) for x in v.values())
    return bool(v)


def _cache_file(key: str) -> str:
    domain, name = key.split(":", 1)
    return _os.path.join(_CACHE_DIR, domain, name + ".pkl")


def _remember(key: str, written_at: float, value):
    """L1/L2 回读和新数据使用相同的容量上限，不延长原始有效期。"""
    with _MEM_LOCK:
        if key not in _MEM and len(_MEM) >= _MEM_MAX:
            for old in sorted(_MEM, key=lambda k: _MEM[k][0])[:max(1, _MEM_MAX // 4)]:
                del _MEM[old]
        _MEM[key] = (written_at, value)


def _cache_get(key: str, ttl: int):
    now = _time.time()
    # L0 内存
    with _MEM_LOCK:
        ent = _MEM.get(key)
    if ent and (now - ent[0]) < ttl:
        v = ent[1]
        return v.copy() if isinstance(v, pd.DataFrame) else v
    # L1 保存写入时刻。开盘后按盘中 TTL 重新判断，不能沿用盘外 30 分钟。
    try:
        from core import cache as _rc
        entry = _rc.cache_get("dh:" + key + ":v2")
        if entry is not None and _time.time() - entry[0] < ttl:
            written_at, v = entry
            _remember(key, written_at, v)
            return v
    except Exception:
        pass
    # L2 本地文件(pickle,含 DataFrame;按 mtime 判 TTL)
    try:
        with open(_cache_file(key), "rb") as fh:
            written_at = _os.fstat(fh.fileno()).st_mtime
            if _time.time() - written_at < ttl:
                v = _pickle.load(fh)
                _remember(key, written_at, v)
                return v.copy() if isinstance(v, pd.DataFrame) else v
    except Exception:
        pass
    return None


def _atomic_pickle(path: str, value, *, written_at: float | None = None) -> None:
    """同目录写完后再替换，防止跨进程读取半份行情或写入失败损坏旧缓存。"""
    folder = _os.path.dirname(path)
    _os.makedirs(folder, exist_ok=True)
    tmp = _tempfile.NamedTemporaryFile(dir=folder, delete=False)
    try:
        with tmp:
            _pickle.dump(value, tmp, protocol=_pickle.HIGHEST_PROTOCOL)
        if written_at is not None:
            _os.utime(tmp.name, (written_at, written_at))
        _os.replace(tmp.name, path)
    finally:
        if _os.path.exists(tmp.name):
            _os.unlink(tmp.name)


def _cache_put(key: str, val, ttl: int):
    now = _time.time()
    _remember(key, now, val)
    if not isinstance(val, pd.DataFrame):   # DataFrame 只落文件
        try:
            from core import cache as _rc
            _rc.cache_set("dh:" + key + ":v2", [now, val], ttl)
        except Exception:
            pass
    try:
        _atomic_pickle(_cache_file(key), val, written_at=now)
    except Exception:
        pass


def _dh_cache(domain: str):
    """给非实时取数函数套统一缓存的装饰器。use_cache=False 或 DATAHUB_CACHE=false 绕过。"""
    def deco(fn):
        @_ft.wraps(fn)
        def wrap(*args, **kwargs):
            if not _CACHE_ON or kwargs.pop("use_cache", True) is False:
                kwargs.pop("use_cache", None)
                return fn(*args, **kwargs)
            ttl = _ttl_for(domain)
            if domain == "quotes":
                # 同样的代码只查一次。旧批次可能把停牌昨收记作现价，不能沿用。
                codes = _quote_codes(*args, **kwargs)
                args, kwargs = (codes,), {}
                key = _mk_key(domain, ("v2", codes), {})
            else:
                key = _mk_key(domain, args, kwargs)
            hit = _cache_get(key, ttl)
            if domain == "quotes" and hit is not None and len(hit) != len(codes):
                hit = None
            if hit is not None and (domain != "sector_ranking" or hit.get("status") == "ok"):
                _CACHE_HITS[domain] = _CACHE_HITS.get(domain, 0) + 1
                if domain == "quotes":
                    return {code: row.copy() for code, row in hit.items()}
                return hit
            _CACHE_MISS[domain] = _CACHE_MISS.get(domain, 0) + 1
            val = fn(*args, **kwargs)
            if domain == "quotes" and len(val) != len(codes):
                return val  # 本次保留可用行，缺失标的下次重试。
            if domain == "fund_nav" and isinstance(val, pd.DataFrame):
                if (val.attrs.get("quality") or {}).get("status") != "ready":
                    return val
            if _nonempty(val):
                # 调用方会在报价行上补充持仓等展示字段，不能污染后续读取。
                cached = {code: row.copy() for code, row in val.items()} if domain == "quotes" else val
                _cache_put(key, cached, ttl)
            return val
        return wrap
    return deco


def _clear_cache_files(root: str) -> int:
    removed = 0
    try:
        with _os.scandir(root) as files:
            for entry in files:
                if entry.name.endswith(".pkl") and entry.is_file(follow_symlinks=False):
                    try:
                        _os.unlink(entry.path)
                        removed += 1
                    except OSError:
                        continue
    except OSError:
        pass
    return removed


def cache_clear(domain: str = None) -> dict:
    """按域清理缓存，仅移除域目录下的普通 .pkl 文件。"""
    if domain is not None and (not isinstance(domain, str) or not domain.isidentifier()):
        raise ValueError("无效缓存域")
    n_mem = n_file = 0
    with _MEM_LOCK:
        for k in [k for k in _MEM if domain is None or k.startswith(domain + ":")]:
            _MEM.pop(k, None)
            n_mem += 1
    try:
        with _os.scandir(_CACHE_DIR) as entries:
            roots = [entry.path for entry in entries
                     if (domain is None or entry.name == domain) and entry.is_dir(follow_symlinks=False)]
        n_file = sum(_clear_cache_files(root) for root in roots)
    except OSError:
        pass
    try:
        from core import cache as _rc
        c = _rc._redis()
        if c:
            pat = _rc._NS + "dh:" + (domain + ":*" if domain else "*")
            for k in c.scan_iter(pat):
                c.delete(k)
    except Exception:
        pass
    return {"mem_cleared": n_mem, "file_cleared": n_file}


def cache_stats() -> dict:
    """缓存观测:开关/内存条目数/Redis 是否在线/各域命中与未命中。"""
    try:
        from core import cache as _rc
        redis_up = _rc.available()
    except Exception:
        redis_up = False
    with _MEM_LOCK:
        mem_n = len(_MEM)
    doms = sorted(set(_CACHE_HITS) | set(_CACHE_MISS))
    return {
        "enabled": _CACHE_ON,
        "redis": redis_up,
        "mem_entries": mem_n,
        "cache_dir": _CACHE_DIR,
        "by_domain": {d: {"hit": _CACHE_HITS.get(d, 0), "miss": _CACHE_MISS.get(d, 0)} for d in doms},
    }


def _norm_code(code: str) -> str:
    """规整 A 股代码为 6 位(去 sh/sz/bj 前缀、补零)。非数字代码原样返回。"""
    c = str(code).strip().lower()
    for p in ('sh', 'sz', 'bj'):
        if c.startswith(p):
            c = c[len(p):]
            break
    return c.zfill(6) if c.isdigit() and len(c) <= 6 else str(code).strip()


# 懒加载底层源(避免 import 期连锁加载/循环依赖)
_ADAPTER = None
_FETCHER = None


def _adapter():
    global _ADAPTER
    if _ADAPTER is None:
        from a_stock_data_adapter import adapter
        _ADAPTER = adapter
    return _ADAPTER


def _fetcher():
    global _FETCHER
    if _FETCHER is None:
        from stock_data import StockDataFetcher
        _FETCHER = StockDataFetcher()
    return _FETCHER


# ══════════════════════════════════════════════════════════
#  行情域:实时报价 / 个股信息 / K线 / 指数
# ══════════════════════════════════════════════════════════

def _quotes_zzshare(codes: List[str]) -> Dict[str, dict]:
    try:
        from data.sources import zzshare as _zz
        return _zz.get_quotes(codes)
    except Exception:
        return {}


def _quotes_tencent(codes: List[str]) -> Dict[str, dict]:
    try:
        from data.sources import tencent as _source
        return _source.quotes(codes)
    except Exception:
        return {}


def _quotes_eastmoney(codes: List[str]) -> Dict[str, dict]:
    try:
        from data.sources import eastmoney as _source
        return _source.ulist_quote(codes)
    except Exception:
        return {}


def _quotes_easy_tdx(codes: List[str]) -> Dict[str, dict]:
    try:
        from data.sources import easy_tdx as _tdx
        return _tdx.get_quotes(codes)
    except Exception:
        return {}


def _quotes_eltdx(codes: List[str]) -> Dict[str, dict]:
    try:
        from data.sources import eltdx as _tdx
        return _tdx.get_quotes(codes)
    except Exception:
        return {}


def _quotes_tdx_python(codes: List[str]) -> Dict[str, dict]:
    try:
        from data.sources import tdx_python as _tdx
        return _tdx.get_quotes(codes)
    except Exception:
        return {}


def _mairui_available() -> bool:
    try:
        from data.sources import mairui as _source
        return _source.available()
    except Exception:
        return False


def _moma_available() -> bool:
    try:
        from data.sources import moma as _source
        return _source.available()
    except Exception:
        return False


def _quotes_mairui(codes: List[str]) -> Dict[str, dict]:
    try:
        from data.sources import mairui as _source
        return _source.get_quotes(codes)
    except Exception:
        return {}


def _quotes_moma(codes: List[str]) -> Dict[str, dict]:
    try:
        from data.sources import moma as _source
        return _source.get_quotes(codes)
    except Exception:
        return {}


def _fuyao_available() -> bool:
    try:
        from data.sources import fuyao_aicubes as _source
        return _source.available()
    except Exception:
        return False


def _quotes_fuyao(codes: List[str]) -> Dict[str, dict]:
    try:
        from data.sources import fuyao_aicubes as _source
        return _source.get_quotes(codes)
    except Exception:
        return {}


def _fuyao_priority_tier() -> int:
    try:
        return min(3, max(0, int(_os.environ.get(
            "FUYAO_AICUBES_PRIORITY_TIER", "0"
        ))))
    except (TypeError, ValueError):
        return 0


def _quote_codes(codes) -> List[str]:
    normalized = (_norm_code(raw) for raw in (codes or []) if raw is not None)
    return list(dict.fromkeys(code for code in normalized if code))


def _quote_price(row) -> float | None:
    if not isinstance(row, dict) or isinstance(row.get("price"), bool):
        return None
    try:
        price = float(row.get("price"))
    except (TypeError, ValueError, OverflowError):
        return None
    return price if math.isfinite(price) and price > 0 else None


def quotes(codes: List[str]) -> Dict[str, dict]:
    """批量实时行情。返回 {code(6位): 标准quote dict}。
    datahub 级多源链(2026-08 增补正式 API 与 TDX 协议源):
      - a_stock:腾讯主 + 东财补缺(逐代码互补,处理"腾讯偶尔缺几只冷门票")
      - eastmoney:纯东财 ulist(腾讯整体卡死/被 _route 砍掉时的独立兜底,独立超时+健康度记账)
      - sina:纯新浪 hq(真·独立源,非东财非腾讯;腾讯+东财同公司都挂时的最后底。
        只有行情无 PE/PB/市值,这些字段 0,但 name/价/涨跌核心字段保住,报告不至全空)
      - zzshare:配置 Token 后加入；eltdx:兼容 Python 3.10+ 的已验证 TDX 协议兜底
      - tdx-python:Python 3.12+ 环境的增强 TDX 兜底
      - easy-tdx:仅在显式启用时加入旧协议兼容链
    _route 按健康度排序:某源连续卡死会降级,其余自动上位,不再让单点拖垮取数。"""
    codes = _quote_codes(codes)
    if not codes:
        return {}
    sources = [
        ("a_stock", lambda wanted: _adapter().get_quotes(wanted)),
        # a_stock is a composite Tencent/Eastmoney adapter with one shared
        # health bucket.  Keep both atomic sources independently routable so a
        # previous stock-only/timeout result cannot strand ETFs and LOFs.
        ("tencent", _quotes_tencent),
        ("eastmoney", _quotes_eastmoney),
        ("sina", lambda wanted: _adapter().get_quotes_sina(wanted)),
    ]
    if _fuyao_available():
        insert_at = {0: 0, 1: 1, 2: 3, 3: len(sources)}[_fuyao_priority_tier()]
        sources.insert(insert_at,
                       ("fuyao_aicubes", _quotes_fuyao))
    if _zzshare_available():
        sources.append(("zzshare", _quotes_zzshare))
    if _eltdx_available():
        sources.append(("eltdx", _quotes_eltdx))
    if _tdx_python_available():
        sources.append(("tdx_python", _quotes_tdx_python))
    if _easy_tdx_available():
        sources.append(("easy_tdx", _quotes_easy_tdx))
    # 两个额度独立但接口/上游高度相似，只作为既有独立行情链的末位补洞源。
    if _mairui_available():
        sources.append(("mairui", _quotes_mairui))
    if _moma_available():
        sources.append(("moma", _quotes_moma))

    # A non-empty partial batch is not a successful full-pool quote.  The old
    # generic router stopped at the first such response, so a stock-only source
    # could strand every ETF/fund in a mixed portfolio.  Keep one public batch
    # call while asking later providers only for the remaining symbols.
    try:
        budget = min(60.0, max(5.0, float(
            _os.environ.get("DATAHUB_QUOTES_BUDGET_SECONDS", "24")
        )))
    except (TypeError, ValueError):
        budget = 24.0
    deadline = _time.monotonic() + budget
    merged: Dict[str, dict] = {}
    for name, fetch in sources:
        missing = [code for code in codes if code not in merged]
        remaining = deadline - _time.monotonic()
        if not missing or remaining <= 0:
            break
        raw = _route(
            "quotes", [(name, lambda wanted=missing, call=fetch: call(wanted))],
            empty={}, timeout=min(_SOURCE_TIMEOUT, remaining),
        )
        if not isinstance(raw, dict):
            continue
        retrieved_at = pd.Timestamp.now(tz="Asia/Shanghai").isoformat()
        wanted = set(missing)
        for raw_code, raw_quote in raw.items():
            code = _norm_code(raw_code)
            if code not in wanted:
                continue
            price = _quote_price(raw_quote)
            if price is None:
                continue
            quote_row = dict(raw_quote, price=price)
            quote_row.setdefault("source", name)
            # Provider timestamps win. For live endpoints without a row time,
            # retain the bounded batch receipt time instead of dropping as-of.
            if not str(quote_row.get("quote_time") or "").strip():
                quote_row["retrieved_at"] = retrieved_at
                quote_row["quote_time_source"] = "batch_retrieved_at"
            else:
                quote_row["quote_time_source"] = "provider"
            merged[code] = quote_row
    _name_remember(merged)   # 顺带把中文名焐进持久缓存(见下:行情源挂了也能出名)
    return merged


def quote(code: str) -> dict:
    """单只实时行情(标准 quote dict)。"""
    return quotes([code]).get(_norm_code(code), {})


# ── 股票名称解析(独立于实时行情) ─────────────────────────────
# 中文名几乎是静态的。每次 quotes() 成功带名 → 落进持久 map(文件/Redis,TTL 默认30天)。
# 之后即便行情源临时不可达(如开盘抢数据时腾讯/东财抽风),综合选股 / 红蓝对抗 /
# 妙想第二意见 等仍能显示中文名,不再退化成 "600595 600595"(代码当名字)。
_NAME_TTL = int(_os.environ.get("DATAHUB_NAME_TTL", str(30 * 86400)))
_NAME_KEY = "names:_map"
_LISTED_NAME_KEY = "names:_listed_map"
_NAME_LOCK = _threading.Lock()


def _name_map() -> Dict[str, str]:
    m = _cache_get(_NAME_KEY, _NAME_TTL)
    return dict(m) if isinstance(m, dict) else {}


def cached_listed_names() -> Dict[tuple[str, str], str]:
    """Names from quotes that carried their exchange as well as their code."""
    names = _cache_get(_LISTED_NAME_KEY, _NAME_TTL)
    if not isinstance(names, dict):
        return {}
    return {(key[:2], key[2:]): name for key, name in names.items()
            if isinstance(key, str) and len(key) == 8}


def _name_remember(quote_map: Dict[str, dict]) -> None:
    """从一批 quote dict 收割 code→name,合并进持久 map。纯数字名(=把代码当名)丢弃。"""
    if not isinstance(quote_map, dict):
        return
    fresh: Dict[str, str] = {}
    for code, q in quote_map.items():
        if not isinstance(q, dict):
            continue
        nm = str(q.get("name") or "").strip()
        c = _norm_code(code)
        if nm and c and not nm.isdigit():
            fresh[c] = nm
    if not fresh:
        return
    from data.listed_security_names import quote_names

    listed = quote_names(quote_map)
    with _NAME_LOCK:
        m = _name_map()
        if any(m.get(k) != v for k, v in fresh.items()):   # 有变化才落盘
            m.update(fresh)
            _cache_put(_NAME_KEY, m, _NAME_TTL)
        if listed:
            qualified = cached_listed_names()
            if any(qualified.get(key) != name for key, name in listed.items()):
                qualified.update(listed)
                # Redis uses JSON and requires string keys.
                _cache_put(_LISTED_NAME_KEY, {
                    exchange + code: name for (exchange, code), name in qualified.items()
                }, _NAME_TTL)


def stock_names(codes: List[str]) -> Dict[str, str]:
    """批量解析中文名 {6位code: 名称}。优先持久缓存(行情源挂了也有名),
    缺的才触发一次 quotes() 现拉(顺带把名字焐进缓存)。解析不到的不在返回里。"""
    norm = [_norm_code(c) for c in (codes or []) if c]
    if not norm:
        return {}
    m = _name_map()
    out = {c: m[c] for c in norm if c in m}
    missing = [c for c in norm if c not in out]
    if missing:
        try:
            q = quotes(missing)   # quotes() 内部会 _name_remember
            for c in missing:
                nm = str(q.get(c, {}).get("name") or "").strip()
                if nm and not nm.isdigit():
                    out[c] = nm
        except Exception:
            pass
    return out


def cached_stock_names(codes: List[str]) -> Dict[str, str]:
    """Resolve names from persistent caches only; never performs a provider call."""
    norm = [_norm_code(c) for c in (codes or []) if c]
    if not norm:
        return {}
    master = _name_map()
    security_master = _cache_get(_SECURITY_MASTER_KEY, _SECURITY_MASTER_TTL)
    if isinstance(security_master, dict):
        master.update({str(k): str(v) for k, v in security_master.items() if k and v})
    return {
        code: str(master[code]).strip()[:40] for code in norm
        if code in master and str(master[code]).strip()
        and not str(master[code]).strip().isdigit()
    }


def stock_name(code: str) -> str:
    """单只中文名;解析不到返回 ''(调用方自行决定是否回退成代码)。"""
    return stock_names([code]).get(_norm_code(code), "")


_SECURITY_MASTER_KEY = "names:_security_master"
_SECURITY_MASTER_TTL = int(_os.environ.get("DATAHUB_SECURITY_MASTER_TTL", str(30 * 86400)))


def _security_master_akshare() -> Dict[str, str]:
    """一次取 A 股代码表，返回 code→name；只作为名称反查的冷缓存兜底。"""
    try:
        import akshare as ak
        from data.akshare_safe import call as ak_call
        df = ak_call(ak.stock_info_a_code_name, timeout=20)
        if df is None or getattr(df, 'empty', True):
            return {}
        code_col = next((c for c in ('code', '代码', '股票代码') if c in df.columns), None)
        name_col = next((c for c in ('name', '名称', '股票简称') if c in df.columns), None)
        if not code_col or not name_col:
            return {}
        out: Dict[str, str] = {}
        for _, row in df[[code_col, name_col]].iterrows():
            code = _norm_code(row.get(code_col))
            name = str(row.get(name_col) or '').strip()
            if code and name and not name.isdigit():
                out[code] = name
        return out
    except Exception:
        return {}


def stock_codes(names: List[str], allow_refresh: bool = True) -> Dict[str, str]:
    """按股票**精确名称**批量反查 6 位代码，供成交导入等低轮次 Agent 操作。

    优先使用日常行情已焐热的持久名称缓存；缺失时只批量加载一次 A 股代码表并缓存
    30 天，不会为每个名称各发一次外部请求。禁止刷新时读取已发布的证券主数据。
    忽略空格与字符宽度的展示差异，重名或无法解析的名称留给调用方核对。
    """
    requested = [str(name or '').strip() for name in (names or []) if str(name or '').strip()]
    if not requested:
        return {}

    master = _name_map()
    cached = _cache_get(_SECURITY_MASTER_KEY, _SECURITY_MASTER_TTL)
    if isinstance(cached, dict):
        master.update({str(k): str(v) for k, v in cached.items() if k and v})

    def name_key(name: str) -> str:
        return "".join(unicodedata.normalize("NFKC", name).split())

    reverse: Dict[str, set[str]] = {}

    def add_names(entries):
        for code, name in entries:
            label, symbol = name_key(str(name)), _norm_code(code)
            if label and symbol:
                reverse.setdefault(label, set()).add(symbol)

    add_names(master.items())
    if allow_refresh and any(len(reverse.get(name_key(name), ())) != 1 for name in requested):
        fresh = _route('security_master', [('akshare', _security_master_akshare)], empty={}) or {}
        if isinstance(fresh, dict) and fresh:
            _cache_put(_SECURITY_MASTER_KEY, fresh, _SECURITY_MASTER_TTL)
            _name_remember({code: {'name': name} for code, name in fresh.items()})
            reverse.clear()
            master.update(fresh)
            add_names(master.items())
    if not allow_refresh:
        from data.research_store import ResearchStore
        try:
            universe = ResearchStore(ensure_schema=False).load_latest_universe()
        except Exception:
            universe = pd.DataFrame()
        if not universe.empty:
            add_names(universe[["symbol", "name"]].itertuples(index=False, name=None))

    out: Dict[str, str] = {}
    for name in requested:
        codes = reverse.get(name_key(name), set())
        if len(codes) == 1:
            out[name] = next(iter(codes))
    return out


# ── K线磁盘缓存:日线日内不变,回测/因子/优化器反复拉同一批 → 缓存共享大幅提速 ──
# (_os 已在上方统一缓存层导入;此处自带专用缓存,不走通用 _dh_cache)
_KLINE_DIR = _os.path.join(_bootstrap.DB_DIR, "kline_cache")


def _kline_ttl(interval: str = "1d") -> int:
    """K线磁盘缓存有效期(秒)。2026-06-26 拉长到 3 天:年K(日线序列)的历史 bar 永不变、
    只今日最新一根会动,而盘中最新价一律走 quotes(腾讯)补 + 盘后 prefetch 每晚刷新缓存 →
    3 天容差对均线/形态判断无实质影响,却大幅减少对 K线源(尤其 qfq 主源东财 push2his)的回源。
    配合 kline() 的"取数失败回退历史缓存 + 缓存不主动过期删除":源全挂时永远有历史 K线可用。
    env DATAHUB_KLINE_TTL_DAYS 可调(默认 3)。"""
    if _is_intraday_interval(interval):
        try:
            return max(int(_os.environ.get('DATAHUB_INTRADAY_KLINE_TTL_SEC', '60')), 1)
        except (TypeError, ValueError):
            return 60
    try:
        days = float(_os.environ.get('DATAHUB_KLINE_TTL_DAYS', '3'))
    except (TypeError, ValueError):
        days = 3.0
    return int(max(days, 0.01) * 86400)


def _sanitize_kline(df: pd.DataFrame) -> pd.DataFrame:
    """K线数据质量护栏:丢弃违反 OHLC 不变量的脏行(会污染回测/因子/指标)。
    借鉴 Vibe-Trading 的 loader 边界校验:除收盘价 NaN/非正外,还查
      high>=low · high>=max(open,close) · low<=min(open,close) · 各价 >0,
    源断线重传偶发的错位/倒挂 bar(high<low、close 漂 0 等)一并清除。
    只清明确无效的行,不动复权跳变等正常波动;列名兼容大小写。任何异常原样返回。"""
    if not isinstance(df, pd.DataFrame) or df.empty:
        return df
    try:
        def _col(*names):
            for n in names:
                if n in df.columns:
                    return pd.to_numeric(df[n], errors="coerce")
            return None
        c = _col("close", "Close", "收盘")
        if c is None:
            return df
        good = c.notna() & (c > 0)
        o = _col("open", "Open", "开盘")
        h = _col("high", "High", "最高")
        lo = _col("low", "Low", "最低")
        for col in (o, h, lo):                      # 在场的 OHL 价也须 >0
            if col is not None:
                good &= col.notna() & (col > 0)
        if h is not None and lo is not None:
            good &= h >= lo                          # 最高 ≥ 最低
        if h is not None:                            # 最高须 ≥ 开/收
            if o is not None:
                good &= h >= o
            good &= h >= c
        if lo is not None:                           # 最低须 ≤ 开/收
            if o is not None:
                good &= lo <= o
            good &= lo <= c
        return df[good] if not good.all() else df
    except Exception:
        return df


# ── 东财历史K线原生源(2026-06-24 实测 push2his.eastmoney.com ~0.09s, 干净 JSON)──
# 作为 datahub 级 kline 第一兜底, 不依赖 StockDataFetcher 单体。输出格式严格对齐 fetcher:
# DatetimeIndex='Date' + 大写列 Open/Close/High/Low/Volume(177 处调用方依赖此格式)。
def _em_secid(code: str) -> str:
    """6 位代码 → 东财 secid('1.xxxxxx'=沪 / '0.xxxxxx'=深/京)。
    沪(1):6 开头股票(60 主板/68 科创)、5 开头基金(50-58 ETF/LOF)、11/13 开头债、900 B股。
    深/京(0):00/30(深股)、15/16/12(深基/债)、920/92/8x(北交所)、其余。
    ⚠️ '9' 单独有歧义:900xxx 是沪 B 股(→1), 920xxx 是北交所(→0), 故只把 '900' 归沪。"""
    c = _norm_code(code)
    if c[:1] in ('6', '5') or c[:2] in ('11', '13') or c[:3] == '900':
        return f'1.{c}'
    return f'0.{c}'


# 已知指数代码(与某些个股 6 位代码重码:000001=上证综指 vs 平安银行)。
# east 走个股 secid 会静默返回"重码个股"的 K线 → 当指数基准用就拿到错票。
# 对这些代码 east 直接放弃(返回空), 交回 fetcher / portfolio_backtest 的 akshare 指数路径。
_EM_INDEX_CODES = frozenset({
    '000001', '000010', '000016', '000300', '000688', '000852', '000903',
    '000905', '000906', '000688',
    '399001', '399005', '399006', '399300', '399905', '399852',
})


def _kline_eastmoney(code: str, period: str = "1y", interval: str = "1d",
                     adjust: str = "raw") -> pd.DataFrame:
    """东财 push2his 日线(kline raw/qfq 源)。2026-06-27 阶段3:归位 data/sources/eastmoney.py
    (push2his fqt=0 raw / fqt=1 qfq;成交量「手」×100 对齐「股」;指数重码放弃;解析<80% 弃用)。
    返回 fetcher 同款格式(DatetimeIndex='Date' + 大写 OCHLV)或空 DF。仅日线。"""
    try:
        from data.sources import eastmoney as _em
        return _em.kline(code, period, interval, adjust)
    except Exception:
        return pd.DataFrame()


_INTRADAY_MINUTES = {
    '1m': 1, '1min': 1,
    '5m': 5, '5min': 5,
    '15m': 15, '15min': 15,
    '30m': 30, '30min': 30,
    '60m': 60, '60min': 60, '1h': 60,
}


def _is_intraday_interval(interval: str) -> bool:
    return str(interval).strip().lower() in _INTRADAY_MINUTES


def _normalize_kline_interval(interval: str):
    key = str(interval).strip().lower()
    if key in _INTRADAY_MINUTES:
        return key
    if key in ('1d', 'daily', 'day', 'd', '101'):
        return 'day'
    return None


def _kline_bar_count(period: str, interval: str) -> int:
    """按 A 股每交易日 240 分钟估算 bar 数，并约束单次历史请求规模。"""
    try:
        max_bars = max(int(_os.environ.get('MARKET_DATA_MAX_BARS', '3200')), 1)
    except (TypeError, ValueError):
        max_bars = 3200
    if _is_intraday_interval(interval):
        minutes = _INTRADAY_MINUTES[str(interval).strip().lower()]
        trading_days = max(int(_period_days(period) * 250 / 365) + 2, 1)
        return min(trading_days * max(240 // minutes, 1), max_bars)
    return min(max(int(_period_days(period) * 250 / 365) + 20, 30), max_bars)


def _provider_kline_to_contract(df: pd.DataFrame, period: str, interval: str) -> pd.DataFrame:
    """原子源小写 OHLCV → datahub 的 Date index + 大写列契约。"""
    if df is None or getattr(df, 'empty', True):
        return pd.DataFrame()
    required = {'date', 'open', 'high', 'low', 'close', 'volume'}
    if not required.issubset(df.columns):
        return pd.DataFrame()
    try:
        dates = pd.to_datetime(df['date'], errors='coerce')
        if not _is_intraday_interval(interval):
            dates = dates.dt.normalize()
        out = pd.DataFrame({
            'Date': dates,
            'Open': pd.to_numeric(df['open'], errors='coerce'),
            'Close': pd.to_numeric(df['close'], errors='coerce'),
            'High': pd.to_numeric(df['high'], errors='coerce'),
            'Low': pd.to_numeric(df['low'], errors='coerce'),
            'Volume': pd.to_numeric(df['volume'], errors='coerce'),
        }).dropna(subset=['Date']).drop_duplicates(subset=['Date'], keep='last')
        out = out.set_index('Date').sort_index()
        return _slice_by_days(out, _period_days(period))
    except Exception:
        return pd.DataFrame()


def _easy_tdx_available() -> bool:
    try:
        from data.sources import easy_tdx as _tdx
        return _tdx.available()
    except Exception:
        return False


def _eltdx_available() -> bool:
    try:
        from data.sources import eltdx as _tdx
        return _tdx.available()
    except Exception:
        return False


def _tdx_python_available() -> bool:
    try:
        from data.sources import tdx_python as _tdx
        return _tdx.available()
    except Exception:
        return False


def _zzshare_available() -> bool:
    try:
        from data.sources import zzshare as _zz
        return _zz.available()
    except Exception:
        return False


def _kline_fuyao(code: str, period: str = '1y', interval: str = '1d',
                  adjust: str = 'raw') -> pd.DataFrame:
    try:
        from data.sources import fuyao_aicubes as _source
        return _source.get_kline(code, period=period, interval=interval, adjust=adjust)
    except Exception:
        return pd.DataFrame()


def _kline_easy_tdx(code: str, period: str = '1y', interval: str = '1d') -> pd.DataFrame:
    freq = _normalize_kline_interval(interval)
    if freq is None:
        return pd.DataFrame()
    try:
        from data.sources import easy_tdx as _tdx
        raw = _tdx.get_kline(
            _norm_code(code), frequency=freq, count=_kline_bar_count(period, interval),
            bar_time='end',
        )
        return _provider_kline_to_contract(raw, period, interval)
    except Exception:
        return pd.DataFrame()


def _kline_eltdx(code: str, period: str = '1y', interval: str = '1d') -> pd.DataFrame:
    freq = _normalize_kline_interval(interval)
    if freq is None:
        return pd.DataFrame()
    try:
        from data.sources import eltdx as _tdx
        raw = _tdx.get_kline(
            _norm_code(code), frequency=freq, count=_kline_bar_count(period, interval)
        )
        return _provider_kline_to_contract(raw, period, interval)
    except Exception:
        return pd.DataFrame()


def _kline_tdx_python(code: str, period: str = '1y', interval: str = '1d') -> pd.DataFrame:
    freq = _normalize_kline_interval(interval)
    if freq is None:
        return pd.DataFrame()
    try:
        from data.sources import tdx_python as _tdx
        raw = _tdx.get_kline(
            _norm_code(code), frequency=freq, count=_kline_bar_count(period, interval)
        )
        return _provider_kline_to_contract(raw, period, interval)
    except Exception:
        return pd.DataFrame()


def _kline_zzshare(code: str, period: str = '1y', interval: str = '1d',
                   adjust: str = 'raw') -> pd.DataFrame:
    freq = _normalize_kline_interval(interval)
    if freq is None:
        return pd.DataFrame()
    try:
        from data.sources import zzshare as _zz
        raw = _zz.get_kline(
            _norm_code(code), period_days=_period_days(period), frequency=freq,
            adjust=adjust, count=_kline_bar_count(period, interval),
        )
        return _provider_kline_to_contract(raw, period, interval)
    except Exception:
        return pd.DataFrame()


def _kline_mairui(code: str, period: str = '1y', interval: str = '5m') -> pd.DataFrame:
    try:
        from data.sources import mairui as _source
        raw = _source.get_kline(
            _norm_code(code), interval=interval,
            count=_kline_bar_count(period, interval),
        )
        return _provider_kline_to_contract(raw, period, interval)
    except Exception:
        return pd.DataFrame()


def _kline_moma(code: str, period: str = '1y', interval: str = '5m') -> pd.DataFrame:
    try:
        from data.sources import moma as _source
        raw = _source.get_kline(
            _norm_code(code), interval=interval,
            count=_kline_bar_count(period, interval),
        )
        return _provider_kline_to_contract(raw, period, interval)
    except Exception:
        return pd.DataFrame()


def _kline_mootdx(code: str, period: str = "1y", interval: str = "1d") -> pd.DataFrame:
    """mootdx 通达信公网日线(raw)——真·独立协议源:东财/新浪等 HTTP 源全被机房墙时的最后兜底
    (走通达信二进制协议、非 HTTP)。返回 fetcher 同款格式(DatetimeIndex='Date' + 大写 OCHLV,
    Volume 单位"股")或空 DF。仅日线。
    ⚠️ 需 `pip install mootdx`(httpx pin 与 mcp 冲突,已移出主依赖);未装/连不上 → 返回空 DF
       让 _route 跳过,无害。
    ⚠️ 成交量单位自适应:通达信日线 volume 多为"手",但为防版本差异污染**三方共享的 K线缓存**,
       用 amount/volume/close 反推均价倍率(≈100=手→×100, ≈1=股→×1),不靠外部源对比。"""
    freq = _normalize_kline_interval(interval)
    if freq is None:
        return pd.DataFrame()
    try:
        from data.sources.mootdx import get_kline as _tdx_k
        df = _tdx_k(_norm_code(code), frequency=freq,
                    count=min(_kline_bar_count(period, interval), 800), adjust='')
    except Exception:
        return pd.DataFrame()
    if df is None or len(df) == 0 or not {'date', 'open', 'high', 'low', 'close', 'volume'}.issubset(df.columns):
        return pd.DataFrame()
    vol_mult = 100.0   # 默认"手"→"股"
    if 'amount' in df.columns:
        try:
            v = pd.to_numeric(df['volume'], errors='coerce')
            a = pd.to_numeric(df['amount'], errors='coerce')
            c = pd.to_numeric(df['close'], errors='coerce')
            m = (v > 0) & (a > 0) & (c > 0)
            if int(m.sum()) >= 5:
                ratio = float((a[m] / v[m] / c[m]).median())   # 手≈100, 股≈1
                vol_mult = 1.0 if abs(ratio - 1) < abs(ratio - 100) else 100.0
        except Exception:
            vol_mult = 100.0
    try:
        out = pd.DataFrame({
            # ⚠️ 通达信日线 date 带收盘时间 15:00:00,必须 normalize 到纯日期(00:00:00)对齐
            # 新浪/东财,否则 DatetimeIndex 对不上 → 污染三方共享 K线缓存、回测按日期取值错位
            'Date': (pd.to_datetime(df['date'], errors='coerce')
                     if _is_intraday_interval(interval)
                     else pd.to_datetime(df['date'], errors='coerce').dt.normalize()),
            'Open': pd.to_numeric(df['open'], errors='coerce'),
            'Close': pd.to_numeric(df['close'], errors='coerce'),
            'High': pd.to_numeric(df['high'], errors='coerce'),
            'Low': pd.to_numeric(df['low'], errors='coerce'),
            'Volume': pd.to_numeric(df['volume'], errors='coerce') * vol_mult,
        }).dropna(subset=['Date']).set_index('Date').sort_index()
    except Exception:
        return pd.DataFrame()
    return _slice_by_days(out, _period_days(period))


def _sina_symbol(code: str) -> str:
    """6位代码 → 新浪带交易所前缀(sh600519/sz000001/bj830799)。qfq 主用个股(6/0/3)。"""
    c = _norm_code(code)
    if c[:3] in ('920',) or c[0] in ('4', '8'):
        return 'bj' + c
    if c[0] in ('0', '2', '3'):
        return 'sz' + c
    return 'sh' + c   # 6/9/5 开头(沪)及兜底


def _kline_baostock(code: str, period: str = "1y", interval: str = "1d",
                    adjust: str = "raw") -> pd.DataFrame:
    """baostock(证券宝)日线 —— 免费全历史(1990至今)+ 独立兜底源(非腾讯/新浪/东财)。
    源在 data/sources/baostock.py(惰性登录 + 全局锁串行 + 未装返空)。raw=不复权 / qfq=前复权。"""
    try:
        from data.sources import baostock as _bao
        return _bao.kline(code, period, interval, adjust)
    except Exception:
        return pd.DataFrame()


def _kline_sina_qfq(code: str, period: str = "1y", interval: str = "1d") -> pd.DataFrame:
    """新浪前复权(qfq)日线 —— **唯一真非东财** qfq 源,直连 data/sources/sina.py(免 akshare/py_mini_racer)。

    原 qfq 链 east_qfq(东财 push2his fqt=1)+ akshare_qfq(stock_zh_a_hist 也走东财)**全是东财**,
    机房 IP 被封时整个 qfq 取不到 → 技术分析只能退 raw(除权跳空毁形态/缠论/因子)。
    现取数 = 新浪 getKLineData 清洁 JSON(不复权)÷ qfq.js 复权因子(股票保留两位小数，场内基金三位),与原 akshare
    stock_zh_a_daily(adjust='qfq') **逐字段一致**(2026-06-27 阶段2 实测 沪/深/创业/科创 4 票 241 行
    OHLC max|Δ|=0、Volume 全等),是 qfq 的真跨公司兜底,且免去 akshare 的 JS 解密依赖。
    返回 fetcher 同款格式(DatetimeIndex='Date' + 大写 OCHLV, Volume 单位'股')或空 DF。仅日线。
    返回全历史(≈period), 由 _slice_by_days 截到 period。"""
    try:
        from data.sources import sina as _sina
        df = _sina.kline(code, period, interval, adjust='qfq')
    except Exception:
        return pd.DataFrame()
    if not isinstance(df, pd.DataFrame) or df.empty:
        return pd.DataFrame()
    return _slice_by_days(df, _period_days(period))


_TF_CLIENT = None


def _tickflow_client():
    """TickFlow 免费客户端(模块级懒加载单例)。抑制其初始化 banner 噪音。"""
    global _TF_CLIENT
    if _TF_CLIENT is None:
        import io as _io
        import contextlib as _cl
        from tickflow import TickFlow
        with _cl.redirect_stdout(_io.StringIO()):
            _TF_CLIENT = TickFlow.free()
    return _TF_CLIENT


def _tickflow_symbol(code: str) -> str:
    """6位代码 → TickFlow 格式(600519.SH / 000001.SZ / 830799.BJ)。"""
    c = _norm_code(code)
    if c[:3] in ('920',) or c[0] in ('4', '8'):
        return c + '.BJ'
    if c[0] in ('0', '2', '3'):
        return c + '.SZ'
    return c + '.SH'


def _kline_tickflow_qfq(code: str, period: str = "1y", interval: str = "1d") -> pd.DataFrame:
    """TickFlow 免费日K前复权 —— qfq **末位**真非东财兜底(`free-api.tickflow.org`,独立第三方)。

    实测前复权(最新价对齐 raw、历史价下移),与东财/新浪 qfq 同口径。⚠️ 限流严(免费版 10次/分、
    1标的/次、盘中不实时)→ `throttle('tickflow')` 6s,且**只作 east_qfq/akshare_qfq/sina_qfq 全挂时的
    现调兜底,不进盘后预热**(预热用 sina 足够)。返回 fetcher 同款格式(DatetimeIndex='Date' + 大写
    OCHLV,Volume 单位'股')或空 DF。仅日线。⚠️ TickFlow volume 单位'手' → ×100 对齐'股'。"""
    if interval not in ('1d', 'daily', '101'):
        return pd.DataFrame()
    need = ('trade_date', 'open', 'high', 'low', 'close', 'volume')
    try:
        from rate_limiter import throttle
        throttle('tickflow')
        cnt = max(int(_period_days(period) * 0.7) + 15, 30)
        df = _tickflow_client().klines.get(_tickflow_symbol(code), period='1d', count=cnt, as_dataframe=True)
    except Exception:
        return pd.DataFrame()
    if df is None or getattr(df, 'empty', True) or not all(c in df.columns for c in need):
        return pd.DataFrame()
    try:
        out = pd.DataFrame({
            'Date': pd.to_datetime(df['trade_date'], errors='coerce').dt.normalize(),
            'Open': pd.to_numeric(df['open'], errors='coerce'),
            'Close': pd.to_numeric(df['close'], errors='coerce'),
            'High': pd.to_numeric(df['high'], errors='coerce'),
            'Low': pd.to_numeric(df['low'], errors='coerce'),
            'Volume': pd.to_numeric(df['volume'], errors='coerce') * 100,  # 手→股
        }).dropna(subset=['Date']).set_index('Date').sort_index()
    except Exception:
        return pd.DataFrame()
    return _slice_by_days(out, _period_days(period))


# ── 摊平后的 raw 原子源(2026-06-28 阶段3⑤:直连 sources/*,无 fetcher/manager 嵌套)──
def _kline_sina_raw(code: str, period: str = "1y", interval: str = "1d") -> pd.DataFrame:
    """新浪不复权日线 —— 摊平后 raw 主源(直连 sources/sina.kline(raw);datalen 兜底 365 对齐旧行数)。"""
    try:
        from data.sources import sina as _sina
        return _sina.kline(code, period, interval, adjust='raw')
    except Exception:
        return pd.DataFrame()


def _kline_tencent_raw(code: str, period: str = "1y", interval: str = "1d") -> pd.DataFrame:
    """腾讯 fqkline 不复权日线 —— 真·独立公司兜底(直连 sources/tencent.kline(raw);深市 ETF 补 sina 盲区)。"""
    try:
        from data.sources import tencent as _tx
        return _tx.kline(code, period, interval, adjust='raw')
    except Exception:
        return pd.DataFrame()


def _kline_akshare_raw(code: str, period: str = "1y", interval: str = "1d") -> pd.DataFrame:
    """akshare 不复权日线 —— 末位整合库兜底(直连 sources/akshare.kline(raw))。"""
    try:
        from data.sources import akshare as _ak
        return _ak.kline(code, period, interval, adjust='raw')
    except Exception:
        return pd.DataFrame()


def _kline_tushare_raw(code: str, period: str = "1y", interval: str = "1d") -> pd.DataFrame:
    """tushare 不复权日线 —— 可选源(直连 sources/tushare.kline(raw);无 token 不调,见 _tushare_available)。"""
    try:
        from data.sources import tushare as _ts
        return _ts.kline(code, period, interval, adjust='raw')
    except Exception:
        return pd.DataFrame()


def _tushare_available() -> bool:
    """tushare 是否可用(有 token 且初始化成功)。无 token → False,不进 raw 源链(不空转)。"""
    try:
        from data.sources import tushare as _ts
        return _ts.available()
    except Exception:
        return False


def _tag_kline(df: pd.DataFrame, source: str, *, stale: bool = False,
               cache_age_days: float = 0.0, interval: str = '1d',
               cache_written_at: float | None = None) -> pd.DataFrame:
    """把来源/新鲜度附在 DataFrame.attrs，不改变既有列和索引契约。"""
    if isinstance(df, pd.DataFrame):
        actual_source = df.attrs.get('datahub_route_source') if source == 'live' else None
        df.attrs.update({
            'datahub_source': actual_source or source,
            'datahub_stale': bool(stale),
            'datahub_cache_age_days': float(cache_age_days or 0),
            'datahub_interval': interval,
        })
        if cache_written_at is not None:
            df.attrs['datahub_cache_written_at'] = cache_written_at
        else:
            df.attrs.pop('datahub_cache_written_at', None)
    return df


def kline_quality(df: pd.DataFrame, max_stale_days: float = 3.0) -> dict:
    """返回可供决策/回测使用的新鲜度结论；未知旧对象保持兼容，不误判为陈旧。"""
    if not isinstance(df, pd.DataFrame) or df.empty:
        return {'usable': False, 'actionable': False, 'reason': 'empty'}
    stale = bool(df.attrs.get('datahub_stale', False))
    try:
        age = float(df.attrs.get('datahub_cache_age_days', 0) or 0)
    except (TypeError, ValueError):
        age = 0.0
    interval = str(df.attrs.get('datahub_interval', '1d'))
    allowed_age_days = max_stale_days
    if _is_intraday_interval(interval):
        allowed_age_days = min(max_stale_days, 10 / 1440)
    actionable = age <= allowed_age_days
    stale = stale or not actionable
    return {'usable': True, 'actionable': actionable, 'stale': stale,
            'cache_age_days': age, 'source': df.attrs.get('datahub_source', 'unknown'),
            'reason': '' if actionable else f'stale_cache_{age:.1f}d'}


def _read_kline_cache(path: str, interval: str, *, allow_stale: bool) -> pd.DataFrame:
    """只读、常规和降级取数统一以实际打开的文件为准，保留精确年龄。"""
    try:
        with open(path, 'rb') as cached:
            written_at = _os.fstat(cached.fileno()).st_mtime
            age = _time.time() - written_at
            stale = age >= _kline_ttl(interval)
            if stale and not allow_stale:
                return pd.DataFrame()
            frame = pd.read_pickle(cached)
        if isinstance(frame, pd.DataFrame) and not frame.empty:
            return _tag_kline(
                frame, 'stale_cache' if stale else 'fresh_cache',
                stale=stale, cache_age_days=age / 86400, interval=interval,
                cache_written_at=written_at,
            )
    except Exception:
        pass
    return pd.DataFrame()


def kline(code: str, period: str = "1y", interval: str = "1d", use_cache: bool = True,
          adjust: str = "raw", cache_only: bool = False) -> pd.DataFrame:
    """K线 DataFrame(DatetimeIndex='Date', 列 Open/Close/High/Low/Volume)。
    ⭐ 两套复权缓存(2026-06-24):
      adjust='raw'(默认):不复权,真实成交价 —— 回测/持仓盈亏/决策后验/显示真实价 用。
        日线在既有 HTTP/baostock 链中加入 zzshare、eltdx 与 tdx-python 独立兜底；缓存键无后缀。
      adjust='qfq':前复权,消除除权跳空 —— InStock/形态/缠论/因子/技术指标 用(行业标准)。
        在新浪/baostock/东财既有链中加入 zzshare qfq；全部失败才 fallback raw，且不写 qfq 缓存。
        分钟线独立使用 zzshare → eltdx → tdx-python → 显式兼容源链，不混入日线复权逻辑。
    健康度路由自动把可达源排前。磁盘缓存日线提速。失败返回空 DF。
    use_cache=False 强制实时拉(需要今日最新 bar 时用)。cache_only=True 只读取已有
    磁盘缓存，绝不进入外部源；用于已明确依赖盘后预热的有界批处理。"""
    adjust = 'qfq' if str(adjust) == 'qfq' else 'raw'
    suffix = '_qfq' if adjust == 'qfq' else ''
    cache_f = _os.path.join(_KLINE_DIR, f"{_norm_code(code)}_{period}_{interval}{suffix}.pkl")
    if use_cache:
        cached = _read_kline_cache(cache_f, interval, allow_stale=cache_only)
        if not cached.empty or cache_only:
            return cached
    elif cache_only:
        return pd.DataFrame()

    # 分钟线使用 zzshare → Python 3.10+ eltdx → Python 3.12+ tdx-python → 旧协议兼容链。
    # 分钟 bar 不在这里做前复权；公司行动因子应由更高层显式处理。
    if _is_intraday_interval(interval):
        intraday_sources = []
        if _zzshare_available():
            intraday_sources.append(
                ('zzshare', lambda: _kline_zzshare(code, period, interval, 'raw'))
            )
        if _eltdx_available():
            intraday_sources.append(
                ('eltdx', lambda: _kline_eltdx(code, period, interval))
            )
        if _tdx_python_available():
            intraday_sources.append(
                ('tdx_python', lambda: _kline_tdx_python(code, period, interval))
            )
        if _mairui_available():
            intraday_sources.append(
                ('mairui', lambda: _kline_mairui(code, period, interval))
            )
        if _moma_available():
            intraday_sources.append(
                ('moma', lambda: _kline_moma(code, period, interval))
            )
        if _easy_tdx_available():
            intraday_sources.append(
                ('easy_tdx', lambda: _kline_easy_tdx(code, period, interval))
            )
        intraday_sources.append(
            ('mootdx', lambda: _kline_mootdx(code, period, interval))
        )
        df = _route('kline_intraday', intraday_sources, empty=pd.DataFrame(), timeout=20)
        df = _sanitize_kline(df)
        if isinstance(df, pd.DataFrame) and not df.empty:
            if use_cache:
                _write_kline_cache(code, period, interval, df, adjust)
            return _tag_kline(df, 'live', interval=interval)
        return _read_kline_cache(cache_f, interval, allow_stale=True) if use_cache else pd.DataFrame()

    # baostock(证券宝)免费全历史(1990至今)+ 稳定(不像东财常被反爬封):
    #   · 长周期(≥2y)居首拿全历史(解新浪~365根回测深度限制);
    #   · 短周期排**新浪之后、东财之前** —— 新浪(实测可达+支持并发+有当日bar)当主源,baostock 作首选兜底
    #     **优先于常被封的东财**(用户诉求:东财老被限,稳定免费源能用就先用)。
    #   ⚠️ baostock 不放第一:它(a)不可并发(全局锁串行,批量会卡)(b)当日K线 17:30 才入库(16:30 预热缺今日)。
    _long_hist = period in ('2y', '3y', '5y')
    # 长历史(≥2y)**直调 baostock**(绕过健康路由):只有 baostock 能给全量(新浪/东财日K均~365根上限),
    # 而 _route 按健康度排序会让健康的新浪抢先返回 365 根 → 静态把 baostock 放第一也没用。故长历史直接
    # 优先调 baostock,非空即用、写缓存返回;未装/失败/空 再落下面常规多源链(只能~365,有数据胜无)。
    if _long_hist:
        # ⚠️ 套硬超时:baostock 登录握手偶发卡死(实测可挂 2min+),而这条是绕过 _route 的直调、
        # 无超时保护 → 卡死会拖垮回测任务。60s 切断后落下面常规多源链(只能~365根,胜过卡死)。
        _bl = pd.DataFrame()
        try:
            _bfut = _ROUTE_POOL.submit(_kline_baostock, code, period, interval, adjust)
            _bl = _sanitize_kline(_bfut.result(timeout=60))
        except _cf.TimeoutError:
            _bfut.cancel()   # 孤儿线程留底层自然结束
        except Exception:
            pass
        if isinstance(_bl, pd.DataFrame) and not _bl.empty:
            if use_cache:
                _write_kline_cache(code, period, interval, _bl, adjust)
            return _tag_kline(_bl, 'live', interval=interval)

    if adjust == 'raw':
        # 摊平 8 源链(2026-06-28 阶段3⑤):直连原子源,**无 fetcher 嵌套**——根治旧 east/mootdx
        # 在 fetcher 内层降级链 + 外层 _route **双重出现**的重复路由,链路从 4-5 跳压成 1 层。
        # 顺序:新浪→baostock→配置后的 zzshare→Python 3.10+ eltdx→Python 3.12+ tdx-python
        #   → 显式 easy-tdx 兼容 → 东财 → mootdx → 腾讯。
        #   → akshare(末位整合库)→ tushare(可选,无 token 不入链)。健康度路由自动把可达源排前。
        _srcs_raw = [
            ("sina_raw", lambda: _kline_sina_raw(code, period, interval)),
            ("baostock", lambda: _kline_baostock(code, period, interval, 'raw')),
        ]
        if _fuyao_available():
            _srcs_raw.insert(0, ("fuyao_aicubes", lambda: _kline_fuyao(
                code, period, interval, 'raw')))
        if _zzshare_available():
            _srcs_raw.append(("zzshare", lambda: _kline_zzshare(code, period, interval, 'raw')))
        if _eltdx_available():
            _srcs_raw.append(("eltdx", lambda: _kline_eltdx(code, period, interval)))
        if _tdx_python_available():
            _srcs_raw.append(("tdx_python", lambda: _kline_tdx_python(code, period, interval)))
        if _easy_tdx_available():
            _srcs_raw.append(("easy_tdx", lambda: _kline_easy_tdx(code, period, interval)))
        _srcs_raw.extend([
            ("east", lambda: _kline_eastmoney(code, period, interval, 'raw')),
            ("mootdx", lambda: _kline_mootdx(code, period, interval)),
            ("tencent", lambda: _kline_tencent_raw(code, period, interval)),
            ("akshare", lambda: _kline_akshare_raw(code, period, interval)),
        ])
        if _tushare_available():
            _srcs_raw.append(("tushare", lambda: _kline_tushare_raw(code, period, interval)))
        df = _route("kline", _srcs_raw, empty=pd.DataFrame(), timeout=45)
    else:  # qfq:east 走东财,sina_qfq/baostock_qfq 真非东财兜底
        # ⚡ 健康度短路(2026-06-25 修):qfq 源在**活跃冷却期**(连续失败,冷却额外 -1.0 → score<-0.5)
        # 时每只吃满源超时(原 45s×2=90s)会拖垮 unified_selection 等批量任务 → 直接走 raw,0 成本降级。
        # ⚠️ 必须**全部 qfq 源都冷却**才退 raw:east_qfq 是东财,sina_qfq/baostock_qfq 是真非东财——
        #    东财被封时 east 冷却但 sina/baostock 仍健康(0.5> -0.5)→ 不短路 → _route 走它们拿真 qfq。
        #    漏掉真非东财源会让"东财一封就退 raw"白白浪费可达源(2026-06-25 补 sina 源时同步修)。
        # ⚠️ 阈值用 -0.5 不用 0:冷却期(120s内)score≈-1.2 才短路;冷却过期后 score≈-0.2(不短路)
        # → 每 120s 自动重试,网络/东财恢复即自愈(用 0 会因 rate=0 永久短路、死锁不恢复)。
        # ⚠️ 2026-06-27 阶段1重构:删 akshare_qfq(ak.stock_zh_a_hist 实走东财 push2his,是 east_qfq 的
        #    二道贩子冗余,东财封时与 east 同死、不封时被 east 覆盖,纯多打一次东财)。短路判断同步去掉它。
        _now = _time.time()
        if (_health('kline_qfq:east_qfq', _now) < -0.5
                and _health('kline_qfq:sina_qfq', _now) < -0.5
                and _health('kline_qfq:tickflow_qfq', _now) < -0.5
                and _health('kline_qfq:baostock_qfq', _now) < -0.5
                and (not _fuyao_available()
                     or _health('kline_qfq:fuyao_aicubes', _now) < -0.5)
                and (not _zzshare_available()
                     or _health('kline_qfq:zzshare_qfq', _now) < -0.5)):
            return kline(code, period, interval, use_cache=use_cache, adjust='raw')
        # 短超时 10s。**优先真非东财源**(用户诉求:东财常被封):sina_qfq(新浪,快)→ baostock_qfq(稳,全历史)
        # → east_qfq(东财,降级)→ tickflow_qfq(限流慢,末位)。东财封时前两个非东财源顶上,
        # 技术分析仍有真 qfq、不必退 raw。长周期(≥2y)baostock_qfq 居首拿全历史。
        _sina_q = ("sina_qfq", lambda: _kline_sina_qfq(code, period, interval))
        _bao_q = ("baostock_qfq", lambda: _kline_baostock(code, period, interval, 'qfq'))
        _east_q = ("east_qfq", lambda: _kline_eastmoney(code, period, interval, 'qfq'))
        _tick_q = ("tickflow_qfq", lambda: _kline_tickflow_qfq(code, period, interval))
        # 长历史(≥2y)已在上面直调 baostock,这里只管常规多源(短周期/长历史 baostock 失败的兜底)
        _qfq_sources = [_sina_q, _bao_q]
        if _fuyao_available():
            _qfq_sources.insert(0, ("fuyao_aicubes", lambda: _kline_fuyao(
                code, period, interval, 'qfq')))
        if _zzshare_available():
            _qfq_sources.append(
                ("zzshare_qfq", lambda: _kline_zzshare(code, period, interval, 'qfq'))
            )
        _qfq_sources.extend([_east_q, _tick_q])
        df = _route("kline_qfq", _qfq_sources,
                    empty=pd.DataFrame(), timeout=10)
    df = _sanitize_kline(df)
    # 取数成功 → 写缓存(刷新 mtime)返回
    if isinstance(df, pd.DataFrame) and not df.empty:
        if use_cache:
            _write_kline_cache(code, period, interval, df, adjust)
        return _tag_kline(df, 'live', interval=interval)
    # ① 外部源不可用时可回读历史缓存，决策侧仍须遵守 kline_quality 年龄门槛。
    if use_cache:
        cached = _read_kline_cache(cache_f, interval, allow_stale=True)
        if not cached.empty:
            age = cached.attrs['datahub_cache_age_days']
            print(f'[datahub.kline] {_norm_code(code)} {period}{suffix} 取数失败,'
                  f'回退历史缓存(age {age:.2f}d)', flush=True)
            return cached
    # ② qfq 且无历史缓存可兜 → 退回 raw(技术分析有数据胜过无;raw 自身也走①历史兜底)。绝不写 qfq 缓存防污染。
    if adjust == 'qfq':
        return kline(code, period, interval, use_cache=use_cache, adjust='raw')
    return df   # raw 也失败且无历史缓存 → 空 DF


# ── K线缓存预热(每日盘后焐热目标股票池,供回测/因子/晨报/持仓守卫命中暖缓存)──
# 主源(新浪日K / 东财 push2his)均返回**不复权(raw)**完整日线序列(2026-06-24 实测两源
# 同票同日 raw 价一致, 见 _kline_eastmoney 注释)。全项目 K线统一 raw 口径。
# 主拉 1y 写缓存,6mo/1mo 由切片派生(零额外外部调用),命名与 kline() 读路径一致即被其命中。
_PERIOD_DAYS = {"1mo": 30, "3mo": 90, "6mo": 180, "1y": 365, "2y": 730, "3y": 1095,
                "5y": 1825}   # 5y 缺失曾让 baostock 失败时 5y 请求被兜底源截成 365 天还写 *_5y_* 缓存


def _period_days(period: str) -> int:
    return _PERIOD_DAYS.get(period, 365)


def _slice_by_days(df: pd.DataFrame, days: int) -> pd.DataFrame:
    """按 DatetimeIndex 截取最近 days 自然日(保留索引与列结构不变)。"""
    if not isinstance(df, pd.DataFrame) or df.empty:
        return df
    try:
        from datetime import datetime as _dt, timedelta as _td
        cutoff = pd.Timestamp(_dt.now() - _td(days=days))
        return df[df.index >= cutoff]
    except Exception:
        return df


def _write_kline_cache(code: str, period: str, interval: str, df: pd.DataFrame,
                       adjust: str = "raw") -> bool:
    if not isinstance(df, pd.DataFrame) or df.empty:
        return False
    try:
        suffix = '_qfq' if adjust == 'qfq' else ''
        _atomic_pickle(_os.path.join(_KLINE_DIR, f"{_norm_code(code)}_{period}_{interval}{suffix}.pkl"), df)
        return True
    except Exception:
        return False


def latest_daily_bar_date(frame: pd.DataFrame) -> str | None:
    """Only an ordered, unambiguous daily series establishes its last session."""
    if not isinstance(frame, pd.DataFrame) or frame.empty or not isinstance(frame.index, pd.DatetimeIndex):
        return None
    dates = frame.index
    if dates.tz is not None:
        dates = dates.tz_convert('Asia/Shanghai')
    if dates.hasnans or not dates.is_monotonic_increasing or dates.normalize().has_duplicates:
        return None
    return dates[-1].date().isoformat()


def last_bar_traded(frame: pd.DataFrame) -> bool:
    """A dated but zero-volume fund mark cannot establish a traded daily bar."""
    try:
        volume = float(frame["Volume" if "Volume" in frame else "volume"].iloc[-1])
        return math.isfinite(volume) and volume > 0
    except (KeyError, IndexError, TypeError, ValueError):
        return False


def prefetch_kline(code: str, periods=("1y", "6mo", "1mo"), interval: str = "1d",
                   adjust: str = "both", *, expected_day: str | None = None) -> dict:
    """盘后按交易日核对清洗后的末根日线。日期不符则继续路由，保留原缓存时间。"""
    base = max(periods, key=_period_days) if periods else "1y"
    out = {"code": code, "bars": 0, "wrote": 0, "qfq_warmed": False}

    def current(frame):
        return expected_day is None or latest_daily_bar_date(_sanitize_kline(frame)) == expected_day

    # ── raw(新浪全量;2026-06-28 阶段3⑤摊平后直连原子源,不再经 fetcher)──
    if adjust in ('raw', 'both'):
        df = _route("kline",
                    [("sina_raw", lambda: _kline_sina_raw(code, base, interval)),
                     ("baostock", lambda: _kline_baostock(code, base, interval, 'raw')),
                     ("east", lambda: _kline_eastmoney(code, base, interval, 'raw'))],
                    empty=pd.DataFrame(), timeout=45, accept=current)
        df = _sanitize_kline(df)   # 与 qfq 侧/kline() 对齐:脏 bar(倒挂/0价)不写共享磁盘缓存
        if isinstance(df, pd.DataFrame) and not df.empty:
            for p in periods:
                sub = df if p == base else _slice_by_days(df, _period_days(p))
                if _write_kline_cache(code, p, interval, sub, adjust='raw'):
                    out["wrote"] += 1
                    if p == base:
                        out["bars"] = len(df)

    # 前复权独立校验，原始行情不能替代前复权数据。
    if adjust in ('qfq', 'both'):
        try:
            from data.sources._common import is_listed_fund
            fund_daily = is_listed_fund(code) and interval in ('1d', 'daily', '101')
            sources = [("east_qfq", lambda: _kline_eastmoney(code, base, interval, 'qfq')),
                       ("sina_qfq", lambda: _kline_sina_qfq(code, base, interval))]
            if fund_daily:
                from data.sources import tencent
                # The adapter requires qfqday. Never substitute raw prices or live quotes.
                sources.append(("tencent", lambda: _slice_by_days(
                    tencent.kline(code, base, interval, adjust='qfq'), _period_days(base))))

            def accept_qfq(frame):
                clean = _sanitize_kline(frame)
                day = latest_daily_bar_date(clean)
                if day:
                    out["qfq_last_seen"] = max(day, out.get("qfq_last_seen", ""))
                return ((expected_day is None or day == expected_day)
                        and (not fund_daily or last_bar_traded(clean)))

            qdf = _route("kline_qfq_prefetch", sources,
                         empty=pd.DataFrame(), timeout=10, accept=accept_qfq)
            qdf = _sanitize_kline(qdf)
            if isinstance(qdf, pd.DataFrame) and not qdf.empty:
                for p in periods:
                    sub = qdf if p == base else _slice_by_days(qdf, _period_days(p))
                    if _write_kline_cache(code, p, interval, sub, adjust='qfq'):
                        out["wrote"] += 1
                        if p == base:
                            out["qfq_warmed"] = True
        except Exception:
            pass
    return out


def _kline_index_akshare(code: str, period: str) -> pd.DataFrame:
    """指数日线 akshare 源(ak.stock_zh_index_daily,新浪指数接口)。归一 datahub K线格式。"""
    from akshare_safe import call as _ak_call
    import akshare as ak
    c = _norm_code(code)
    sym = ('sz' if c.startswith('399') else 'sh') + c
    df = _ak_call(ak.stock_zh_index_daily, symbol=sym, timeout=20)
    if df is None or getattr(df, 'empty', True):
        return pd.DataFrame()
    df = df.rename(columns={'date': 'Date', 'open': 'Open', 'high': 'High',
                            'low': 'Low', 'close': 'Close', 'volume': 'Volume'})
    df['Date'] = pd.to_datetime(df['Date'], errors='coerce')
    df = df.dropna(subset=['Date']).set_index('Date')
    cols = [c2 for c2 in ('Open', 'Close', 'High', 'Low', 'Volume') if c2 in df.columns]
    return _slice_by_days(df[cols], _period_days(period))


def _kline_index_baostock(code: str, period: str) -> pd.DataFrame:
    """指数日线 baostock 源(全历史;指数代码映射与个股不同,走 sources.baostock.index_kline)。"""
    from data.sources import baostock as _bs
    df = _bs.index_kline(code, period)
    return df if isinstance(df, pd.DataFrame) else pd.DataFrame()


def _covers_index_sessions(frame, required_dates) -> bool:
    if not required_dates:
        return True
    if (not isinstance(frame, pd.DataFrame) or frame.empty
            or not isinstance(frame.index, pd.DatetimeIndex) or frame.index.hasnans
            or not {"Open", "Close"}.issubset(frame)):
        return False
    dates = frame.index.strftime("%Y-%m-%d")
    prices = frame[["Open", "Close"]].apply(pd.to_numeric, errors="coerce")
    return (not dates.has_duplicates and dates.max() == max(required_dates)
            and set(required_dates).issubset(dates)
            and bool(((prices > 0) & (prices < float("inf"))).all().all()))


def index_kline(code: str, period: str = "3y", use_cache: bool = True, *,
                cache_only: bool = False, required_dates=()) -> pd.DataFrame:
    """⭐ 指数历史日线(沪深300=000300/中证500=000905/中证A500=000510/创业板指=399006…)。

    2026-07-17 新增独立域,**指数取数别再走 kline()**:个股 kline 的 6 源链没有一个按指数
    代码规则取数(baostock 把 000300 推成 sz.000300、sina 推成 sz000300、east 对指数集主动返空…),
    全链必败还给 kline 域全部源各记一次连败 → 污染健康度/触发 baostock 熔断,两次指数请求就能
    让 kline 域全源熔断黑掉所有个股 120s(2026-06-28 摊平删掉指数专路后引入的回归)。
    本域独立 _route('index_kline')记账,与个股 kline 健康度互不影响。
    ⚠️ 指数代码与个股重码(000001=上证综指vs平安银行),调用方须明确意图:取指数用本函数,
    kline() 对重码代码仍按个股取(行为不变)。"""
    cache_f = _os.path.join(_KLINE_DIR, f"{_norm_code(code)}_{period}_idx.pkl")
    if use_cache or cache_only:
        try:
            if _os.path.isfile(cache_f) and (cache_only or _time.time() - _os.path.getmtime(cache_f) < _kline_ttl()):
                df = pd.read_pickle(cache_f)
                if isinstance(df, pd.DataFrame) and not df.empty and _covers_index_sessions(df, required_dates):
                    return df
        except Exception:
            pass
    if cache_only:
        return pd.DataFrame()
    df = _route("index_kline",
                [("baostock_idx", lambda: _kline_index_baostock(code, period)),
                 ("akshare_idx", lambda: _kline_index_akshare(code, period))],
                empty=pd.DataFrame(), timeout=30,
                accept=(lambda data: _covers_index_sessions(_sanitize_kline(data), required_dates))
                if required_dates else None)
    df = _sanitize_kline(df)
    if not _covers_index_sessions(df, required_dates):
        return pd.DataFrame()
    if isinstance(df, pd.DataFrame) and not df.empty and use_cache:
        try:
            _atomic_pickle(cache_f, df)
        except OSError:
            if required_dates:
                raise
    return df if isinstance(df, pd.DataFrame) else pd.DataFrame()


def kline_akshare_compat(code: str, period: str = "1y") -> pd.DataFrame:
    """走 kline()(磁盘缓存)取数据, 返回 akshare ak.stock_zh_a_hist 风格的
    中文列(日期/开盘/收盘/最高/最低/成交量, 0-based index)。

    用途:让 monitor / 老分析代码 无缝替换 `ak.stock_zh_a_hist(...)` 调用,
    同时自动获得 datahub 的磁盘缓存。返回空 DataFrame 表示获取失败。
    """
    df = kline(code, period)
    if df is None or df.empty:
        return pd.DataFrame()
    # datahub 内部统一 Date index + 大写英文列;转回 akshare 兼容格式
    if isinstance(df.index, pd.DatetimeIndex):
        df = df.reset_index()
    rename = {
        'Date': '日期', 'date': '日期',
        'Open': '开盘', 'open': '开盘',
        'Close': '收盘', 'close': '收盘',
        'High': '最高', 'high': '最高',
        'Low': '最低', 'low': '最低',
        'Volume': '成交量', 'volume': '成交量',
    }
    return df.rename(columns={k: v for k, v in rename.items() if k in df.columns})


def kline_with_indicators(code: str, period: str = "1y") -> pd.DataFrame:
    """K线 + MyTT 技术指标(MA/MACD/KDJ/RSI/BOLL...)。失败返回空 DF。
    ⭐ 技术指标用前复权 qfq(除权跳空会让均线/MACD 失真);qfq 取不到时内部 fallback raw。"""
    import indicators   # 指标计算已拆出 data/indicators.py(2026-06-28 阶段3⑤),不再经 StockDataFetcher
    df = kline(code, period, adjust='qfq')   # qfq:技术指标行业标准
    if isinstance(df, dict) or df is None or len(df) == 0:
        return pd.DataFrame()
    ind = indicators.calculate_technical_indicators(df)
    return pd.DataFrame() if isinstance(ind, dict) else ind


def stock_info(code: str) -> dict:
    """个股基础信息(名称/价格/PE/PB/市值/行业...)。走 StockDataFetcher(多源兜底)。
    2026-07-17 修两洞:① 经 _route 获得每源硬超时(原直调 fetcher,内层 akshare 无超时可无限卡,
    是唯一绕过硬超时约定的域);② error/占位结果(name='未知'/'N/A')返回 {} → _nonempty 判空
    不缓存(原来一次瞬时失败的占位 dict 被缓存 12h,毒化该股基础信息半天)。"""
    info = _route("stock_info", [("fetcher", lambda: _fetcher().get_stock_info(code))],
                  empty={})
    if not isinstance(info, dict) or info.get('error'):
        return {}
    if str(info.get('name') or '') in ('', '未知', 'N/A'):
        return {}
    return info


def _indices_sina() -> List[dict]:
    """大盘指数新浪源(indices 主源)。2026-06-27 阶段3:归位 data/sources/sina.py(hq.sinajs 直连)。"""
    try:
        from data.sources import sina as _s
        return _s.indices()
    except Exception:
        return []


def _indices_tencent() -> List[dict]:
    """大盘指数腾讯源(indices 兜底)。2026-06-27 阶段3:归位 data/sources/tencent.py(qt.gtimg 直连)。"""
    try:
        from data.sources import tencent as _t
        return _t.indices()
    except Exception:
        return []


def indices() -> List[dict]:
    """主要大盘指数实时。list[dict] 键:name/value/change_amt/change_pct。源链:新浪 / 腾讯(自动升降级)。"""
    return _route("indices", [("sina", _indices_sina), ("tencent", _indices_tencent)], empty=[]) or []


# ══════════════════════════════════════════════════════════
#  资金域:个股资金流 / 龙虎榜 / 融资融券
# ══════════════════════════════════════════════════════════
def _capital_flow_akshare(code: str, days: int = 120) -> List[dict]:
    """个股资金流 akshare 兜底源,产出与主源逐字段同构 {date/main_net/small_net/mid_net/large_net/super_net}(元)。
    列对不齐/空/异常 → 返回 [] 让 _route 跳过(绝不污染下游)。"""
    cmap = {'日期': 'date', '主力净流入-净额': 'main_net', '小单净流入-净额': 'small_net',
            '中单净流入-净额': 'mid_net', '大单净流入-净额': 'large_net', '超大单净流入-净额': 'super_net'}
    try:
        import akshare as ak
        from data.akshare_safe import call as ak_call
        mk = 'sh' if str(code).startswith('6') else 'sz'   # 北交所 akshare 不支持,主源已覆盖
        df = ak_call(ak.stock_individual_fund_flow, stock=str(code), market=mk, timeout=20)
    except Exception:
        return []
    if df is None or getattr(df, 'empty', True) or not all(c in df.columns for c in cmap):
        return []
    out = []
    for _, r in df.tail(days).iterrows():
        row = {'date': str(r['日期'])}
        for zh, en in cmap.items():
            if en == 'date':
                continue
            try:
                row[en] = float(r[zh])
            except (ValueError, TypeError):
                row[en] = 0.0
        out.append(row)
    return out


def capital_flow(code: str, days: int = 120) -> List[dict]:
    """个股历史资金流(日级)。list[dict] 键:date/main_net/small_net/mid_net/large_net/super_net(元)。
    源:东财 push2his(主)→ akshare(弱兜底)。⚠️ 2026-06-24 实测:akshare stock_individual_fund_flow
    底层与主源**同走东财 push2his fflow 端点**,非真跨源——东财 IP 级被封时主备同死,仅防东财子接口
    偶发抽风+akshare 换解析路径恰好成功的弱场景。个股历史资金流东财近乎垄断,暂无真跨公司替代源。"""
    sources = [
        ("a_stock", lambda: _adapter().get_fund_flow_history(code, days)),
        ("akshare", lambda: _capital_flow_akshare(code, days)),
    ]
    if _mairui_available():
        from data.sources import mairui as _mairui
        sources.append(("mairui", lambda: _mairui.capital_flow(code, days)))
    if _moma_available():
        from data.sources import moma as _moma
        sources.append(("moma", lambda: _moma.capital_flow(code, days)))
    return _route("capital_flow", sources, empty=[]) or []


def capital_flow_minute(code: str) -> List[dict]:
    """个股当日分钟级资金流。list[dict]。"""
    return _route("capital_flow_minute", [("a_stock", lambda: _adapter().get_fund_flow_minute(code))], empty=[]) or []


def capital_flow_adata(code: str) -> List[dict]:
    """个股历史日度资金流(**兼容别名**)。2026-06-27 阶段1:adata(二道贩子)已删 →
    本域改返回 canonical `capital_flow(code)`(东财 push2his,真实各档净流入 date/main_net/small_net/
    mid_net/large_net/super_net,元)。保留函数名供旧调用方(agents/ai_workflow/MCP/API)零改签名;
    数据从 adata 占位升级为东财真值。各档不同构污染口径的顾虑随 adata 删除一并消解。"""
    return capital_flow(code)


def _dragon_tiger_eastmoney(trade_date: str = None, page_size: int = 400) -> List[dict]:
    """全市场龙虎榜明细 —— 东财数据中心直连(RPT_DAILYBILLBOARD_DETAILSNEW),替代原 adata 源(已删)。
    trade_date='YYYY-MM-DD' 指定日;None → 取最近一个有龙虎榜数据的交易日(按 TRADE_DATE 降序取首日,
    自然处理"盘中今日龙虎榜未出 → 退到上一交易日")。归一含 stock_code/stock_name(供 wf_daily_strategy_scan
    池子加载 r.get('stock_code'))+ 净买/买卖额/原因。任何异常返 [](交 _route 跳过/上层无害)。"""
    from data.sources.eastmoney import datacenter as _eastmoney_datacenter
    flt = f"(TRADE_DATE>='{trade_date}')(TRADE_DATE<='{trade_date}')" if trade_date else ""
    rows = _eastmoney_datacenter('RPT_DAILYBILLBOARD_DETAILSNEW', filter_str=flt,
                                 page_size=page_size, sort_columns='TRADE_DATE', sort_types='-1')
    if not rows:
        return []
    if not trade_date:   # 只保留最近一个交易日的行(东财按 TRADE_DATE 降序返回 → 首行即最近日)
        latest = str(rows[0].get('TRADE_DATE', ''))[:10]
        rows = [r for r in rows if str(r.get('TRADE_DATE', ''))[:10] == latest]

    def _num(v):
        try:
            return float(v)
        except (ValueError, TypeError):
            return 0.0
    out = []
    for r in rows:
        out.append({
            'trade_date': str(r.get('TRADE_DATE', ''))[:10],
            'stock_code': str(r.get('SECURITY_CODE', '') or ''),
            'stock_name': r.get('SECURITY_NAME_ABBR', '') or '',
            'reason': r.get('EXPLANATION', '') or '',
            'net_buy': round(_num(r.get('BILLBOARD_NET_AMT')) / 10000, 1),     # 万元
            'buy_amt': round(_num(r.get('BILLBOARD_BUY_AMT')) / 10000, 1),     # 万元
            'sell_amt': round(_num(r.get('BILLBOARD_SELL_AMT')) / 10000, 1),   # 万元
            'change_pct': round(_num(r.get('CHANGE_RATE')), 2),
            'turnover': round(_num(r.get('TURNOVERRATE')), 2),
        })
    out.sort(key=lambda x: x['net_buy'], reverse=True)   # 净买额降序
    return out


def dragon_tiger(trade_date: str = None) -> List[dict]:
    """全市场龙虎榜明细(指定/最近交易日)。list[dict],键:trade_date/stock_code/stock_name/reason/
    net_buy/buy_amt/sell_amt(万元)/change_pct/turnover。
    源:东财数据中心直连(2026-06-27 阶段1:原 adata 源 list_a_list_daily 已删,口径迁东财 RPT)。"""
    return _route("dragon_tiger", [("em_datacenter", lambda: _dragon_tiger_eastmoney(trade_date))], empty=[]) or []


def dragon_tiger_stock(code: str, trade_date: str = None, look_back: int = 30) -> dict:
    """个股龙虎榜上榜记录。dict。"""
    return _route("dragon_tiger_stock",
                  [("a_stock", lambda: _adapter().get_dragon_tiger(code, trade_date, look_back))], empty={}) or {}


def dragon_tiger_detail(trade_date: str = None, page_size: int = 200) -> List[dict]:
    """全市场龙虎榜明细(东财数据中心 RPT_DAILYBILLBOARD_DETAILSNEW),按净买入降序。list[dict],
    键为东财 RPT 原字段(SECURITY_CODE/SECURITY_NAME_ABBR/BILLBOARD_NET_AMT/BILLBOARD_BUY_AMT/
    BILLBOARD_SELL_AMT/EXPLANATION/CHANGE_RATE…)。与 dragon_tiger(走 dsm,字段不同构)互补,
    此函数保 RPT 原字段口径供盘前龙虎榜报告/盘后综述用。"""
    if not trade_date:
        return []
    flt = f"(TRADE_DATE>='{trade_date}')(TRADE_DATE<='{trade_date}')"

    def _q():
        from data.sources.eastmoney import datacenter as _eastmoney_datacenter
        return _eastmoney_datacenter('RPT_DAILYBILLBOARD_DETAILSNEW', filter_str=flt,
                                     page_size=page_size, sort_columns='BILLBOARD_NET_AMT', sort_types='-1')
    return _route("dragon_tiger_detail", [("em_datacenter", _q)], empty=[]) or []


def margin(code: str, page_size: int = 30) -> List[dict]:
    """个股融资融券明细。list[dict]。"""
    return _route("margin", [("a_stock", lambda: _adapter().get_margin_trading(code, page_size))], empty=[]) or []


def block_trade(code: str, page_size: int = 20) -> List[dict]:
    """个股大宗交易。list[dict]。"""
    return _route("block_trade", [("a_stock", lambda: _adapter().get_block_trade(code, page_size))], empty=[]) or []


def holder_num_change(code: str, page_size: int = 10) -> List[dict]:
    """股东户数变化。list[dict]。"""
    return _route("holder_num_change", [("a_stock", lambda: _adapter().get_holder_num_change(code, page_size))], empty=[]) or []


def dividend_history(code: str, page_size: int = 20) -> List[dict]:
    """分红送转历史。list[dict]。"""
    return _route("dividend_history", [("a_stock", lambda: _adapter().get_dividend_history(code, page_size))], empty=[]) or []


def lockup_expiry(code: str, trade_date: str = None, forward_days: int = 90) -> dict:
    """限售解禁。dict。"""
    return _route("lockup_expiry", [("a_stock", lambda: _adapter().get_lockup_expiry(code, trade_date, forward_days))], empty={}) or {}


# ══════════════════════════════════════════════════════════
#  板块/题材域
# ══════════════════════════════════════════════════════════

def hot_stocks(date: str = None) -> pd.DataFrame:
    """当日强势股 + 题材归因(DataFrame)。源:同花顺热点。"""
    return _route("hot_stocks", [("ths", lambda: _adapter().get_hot_stocks(date))], empty=pd.DataFrame())


def sector_ranking(sector_type: str = "industry", top_n: int = 20) -> dict:
    """板块涨跌排名 {top,bottom,total}。sector_type: industry/concept。
    源:东财 push2(主)→ 同花顺 data.10jqka(**真跨公司**兜底,2026-06-25:东财机房 IP 被封时仍可取)。
    ⚠️ 排名是 dict,东财失败返回的空结构 {top:[],total:0} 仍 truthy、会被 _route 当"成功"而不 fallback,
    故 thunk 用 _rank_or_none 把空结构(total=0)显式转 None → _route 正确降级到同花顺。"""
    a = _adapter()
    fn = a.get_concept_ranking if sector_type == "concept" else a.get_industry_ranking
    from datetime import datetime, timezone

    def ranking(fetch, source):
        result = fetch()
        if result and result.get("total") and all(
            rows and all(row.get("name") for row in rows)
            for rows in (result.get("top"), result.get("bottom"))
        ):
            return {**result, "source": source, "observed_at": datetime.now(timezone.utc).isoformat(),
                    "quote_time": result.get("quote_time"), "status": "ok"}
        return None

    return _route(f"sector_ranking_{sector_type}",
                  [("em_push2", lambda: ranking(lambda: fn(top_n), "em_push2")),
                   ("ths", lambda: ranking(lambda: a.get_sector_ranking_ths(sector_type, top_n), "ths"))],
                  empty={"top": [], "bottom": [], "total": 0, "source": None, "quote_time": None,
                         "observed_at": None, "status": "unavailable"})



def _sector_spot_sina() -> List[dict]:
    """板块快照新浪行业源,产出 [{板块,涨跌幅,领涨}](涨幅降序)。空/异常→[]。
    2026-06-27 阶段2:换 newSinaHy.php 直连 data/sources/sina.py(免 akshare),
    与原 akshare stock_sector_spot('新浪行业') **逐字段一致**(实测 49 板块 0 不一致)。"""
    try:
        from data.sources import sina as _sina
        return _sina.sector_spot()
    except Exception:
        return []


def _sector_spot_ths() -> List[dict]:
    """板块快照同花顺行业源(真跨源:不走东财/新浪)。2026-06-28 阶段4:归位 data/sources/akshare.sector_spot。
    产出与新浪源逐字段同构 [{板块,涨跌幅,领涨}](涨幅降序)。列对不齐/空/异常 → []。"""
    try:
        from data.sources import akshare as _ak
        return _ak.sector_spot()
    except Exception:
        return []


def sector_spot(top_n: int = 8, bottom_n: int = 5) -> dict:
    """行业板块快照(涨跌排序)。返回 {top:[{板块,涨跌幅,领涨}], bottom:[...]}。
    并列双源(2026-06-24):新浪行业(主)→ 同花顺行业(真跨源兜底,不走东财/新浪)。
    注:两家行业分类体系不同(新浪~49个/同花顺~90个),兜底时板块名会变成对应家的分类,
    但用途是"看哪些行业强/弱",两套都成立;key 集一致,下游不受影响。"""
    rows = _route("sector_spot",
                  [("sina", _sector_spot_sina), ("ths", _sector_spot_ths)],
                  empty=[]) or []
    return {"top": rows[:top_n], "bottom": rows[-bottom_n:]} if rows else {"top": [], "bottom": []}


def sector_fund_flow(sector_type: str = "industry", top_n: int = 50) -> List[dict]:
    """板块资金流(行业/概念)。list[dict](金额单位=元)。
    主源东财 push2 → datacenter getbkzj(仍东财,push2 偶发抽风时换子接口)→ 同花顺 data.10jqka
    (**真跨公司**兜底,2026-06-25:前两者都是东财,IP 被封时同死,同花顺接上保住板块资金流不全空)。"""
    return _route(f"sector_fund_flow_{sector_type}",
                  [("push2", lambda: _adapter().get_sector_fund_flow(sector_type, top_n)),
                   ("bkzj", lambda: _adapter().get_sector_fund_flow_bkzj(sector_type, top_n)),
                   ("ths", lambda: _adapter().get_sector_fund_flow_ths(sector_type, top_n))],
                  empty=[]) or []


def concept_blocks(code: str) -> dict:
    """优先获取已分类归属；缺失时保留东财关联板块，但不猜测板块类别。"""
    from data.sources import baidu, eastmoney
    _empty = {"industry": [], "concept": [], "region": [], "concept_tags": []}
    classified = _route("concept_blocks", [("baidu", lambda: baidu.concept_blocks(code))])
    if classified:
        return classified
    # 分类完整性优先于供应商等级；混合板块不能提前覆盖可用的精确分类。
    return _route("concept_blocks", [("eastmoney", lambda: eastmoney.related_boards(code))],
                  empty=_empty) or _empty


# ══════════════════════════════════════════════════════════
#  基本面/估值域
# ══════════════════════════════════════════════════════════

def financials(code: str, report_type: str = "lrb") -> List[dict]:
    """财报三表。report_type: fzb 资产负债 / lrb 利润 / llb 现金流。list[dict](一期一条,新→旧)。
    2026-06-27 阶段2:换新浪直连 data/sources/sina.py。⚠️ 原 adapter._sina_financial_report 读错层级
    (取 result.data['lrb'] 恒空,而真数据在 result.data.report_list)→ 此域**此前静默返空**;
    直连版读对层级、产出真实科目(item_title→数值)。"""
    def _sina_fin():
        from data.sources import sina as _sina
        return _sina.financials(code, report_type)
    sources = []
    if _fuyao_available():
        sources.append(("fuyao_aicubes", lambda: __import__(
            "data.sources.fuyao_aicubes", fromlist=["get_financials"]
        ).get_financials(code, report_type)))
    sources.append(("sina", _sina_fin))
    return _route("financials", sources, empty=[]) or []


def valuation(code: str) -> dict:
    """估值(PE/PB/市值等)。dict。源:adapter.full_valuation。"""
    sources = []
    if _fuyao_available():
        def _fuyao_valuation():
            from data.sources import fuyao_aicubes as _source
            frame = _source.get_valuations([code])
            return frame.iloc[0].dropna().to_dict() if not frame.empty else {}
        sources.append(("fuyao_aicubes", _fuyao_valuation))
    sources.append(("a_stock", lambda: _adapter().full_valuation(code)))
    return _route("valuation", sources, empty={}) or {}


def financial_indicators(code: str, report: str) -> dict:
    if not _fuyao_available():
        return {"status": "degraded", "data": {}}
    from data.sources import fuyao_aicubes as _source
    return _source.get_financial_indicators(code, report)


def auction_snapshot(codes: List[str], stage: str = "final") -> dict:
    if not _fuyao_available():
        return {"status": "degraded", "items": []}
    from data.sources import fuyao_aicubes as _source
    return _source.get_auction_snapshot(codes, stage=stage)


def special_market_data(kind: str, **params) -> dict:
    if not _fuyao_available():
        return {"status": "degraded", "items": []}
    from data.sources import fuyao_aicubes as _source
    return _source.get_special_data(kind, **params)


def fuyao_capabilities() -> dict:
    from data.sources import fuyao_aicubes as _source
    return _source.capability_status()


def full_valuation(code: str) -> dict:
    """完整估值(前向PE/PEG/PE消化年数)。dict。"""
    return _route("full_valuation", [("a_stock", lambda: _adapter().get_full_valuation(code))], empty={}) or {}


def eps_forecast(code: str) -> pd.DataFrame:
    """机构一致预期 EPS(DataFrame)。"""
    return _route("eps_forecast", [("ths", lambda: _adapter().get_eps_forecast(code))], empty=pd.DataFrame())


def stock_reports(code: str, max_pages: int = 3) -> List[dict]:
    """个股研报列表(东财 qType=0)。list[dict]。"""
    return _route("stock_reports",
                  [("a_stock", lambda: _adapter().get_reports(code, max_pages))], empty=[]) or []


def industry_reports(industry_code: str = "*", max_pages: int = 5,
                     begin: str = "2024-01-01") -> List[dict]:
    """东财行业研报列表(qType=1)。industry_code='*' 全行业,或具体行业代码。list[dict]。"""
    return _route("industry_reports",
                  [("a_stock", lambda: _adapter().get_industry_reports(industry_code, max_pages, begin))],
                  empty=[]) or []


# ══════════════════════════════════════════════════════════
#  新闻/公告域
# ══════════════════════════════════════════════════════════

def _stock_news_akshare(code: str, page_size: int = 20) -> List[dict]:
    """个股新闻 akshare 兜底源,产出与主源逐字段同构 {title/content/time/source/url}。
    列对不齐/空/异常 → 返回 [] 让 _route 跳过。"""
    try:
        import akshare as ak
        from data.akshare_safe import call as ak_call
        df = ak_call(ak.stock_news_em, symbol=str(code), timeout=20)
    except Exception:
        return []
    if df is None or getattr(df, 'empty', True) or '新闻标题' not in df.columns:
        return []
    out = []
    for _, r in df.head(page_size).iterrows():
        out.append({'title': str(r.get('新闻标题', '')),
                    'content': str(r.get('新闻内容', ''))[:200],
                    'time': str(r.get('发布时间', '')),
                    'source': str(r.get('文章来源', '')),
                    'url': str(r.get('新闻链接', ''))})
    return out


def stock_news(code: str, page_size: int = 20) -> List[dict]:
    """个股新闻。list[dict] 键:title/content/time/source/url。
    源:东财搜索(dsm 主)→ akshare stock_news_em(弱兜底)。⚠️ 2026-06-24 实测:akshare stock_news_em
    底层与主源**同走东财 search-api-web 端点**,非真跨源。真跨源候选已实测排除:同花顺 news.10jqka
    返回的是泛财经快讯(stock=[],非个股新闻)、新浪需中文名传参——故暂以东财同源弱兜底为准。"""
    from data_source_manager import data_source_manager as dsm
    return _route("stock_news",
                  [("dsm", lambda: dsm.get_stock_news_a_stock(code, page_size)),
                   ("akshare", lambda: _stock_news_akshare(code, page_size))],
                  empty=[]) or []


def _news_em(page_size):
    """东财全球快讯(market_news 兜底源)→ [{title,content,time,url}]。
    2026-06-27 阶段2:换直连 data/sources/eastmoney.py(替 ak.stock_info_global_em,
    实测与原 akshare 路径标题/字段逐条一致)。"""
    try:
        from data.sources import eastmoney as _em
        return _em.global_news(page_size)
    except Exception:
        return []


def _news_cls(page_size):
    from data_source_manager import data_source_manager as dsm
    return [{"title": n.get("title") or (n.get("content", "")[:50]),
             "content": n.get("content") or n.get("summary", ""),
             "time": n.get("time") or n.get("ctime", ""), "url": n.get("url", "")}
            for n in (dsm.get_market_news_a_stock(page_size=page_size) or [])]


def market_news(page_size: int = 50) -> List[dict]:
    """全市场财经快讯。list[dict] 键:title/content/time/url。
    源链:财联社电报(dsm,主)→ 东财全球快讯(akshare,兜底)。2026-06-25:财联社是真跨源,提为主源,
    东财降兜底以减少东财调用(财经快讯对决策权重低,财联社口径完全够用)。"""
    return _route("market_news",
                  [("cls", lambda: _news_cls(page_size)), ("em", lambda: _news_em(page_size))], empty=[]) or []


def announcements(code: str) -> List[dict]:
    """个股公告。巨潮官方源优先，两个聚合API只在官方链失败时补洞。"""
    from data_source_manager import data_source_manager as dsm
    sources = [("cninfo", lambda: dsm.get_announcements_a_stock(code))]
    if _mairui_available():
        from data.sources import mairui as _mairui
        sources.append(("mairui", lambda: _mairui.announcements(code)))
    return _route("announcements", sources, empty=[]) or []


def interactive_qa(code: str, limit: int = 20) -> List[dict]:
    """投资者互动问答，仅用于研究参考，不直接产生评分或交易信号。"""
    sources = []
    if _mairui_available():
        from data.sources import mairui as _mairui
        sources.append(("mairui", lambda: _mairui.interactive_qa(code, limit)))
    return _route("interactive_qa", sources, empty=[]) or []


def limit_performance(code: str, days: int = 30) -> List[dict]:
    """涨跌停、炸板和封板表现，仅作为短线结构参考。"""
    sources = []
    if _mairui_available():
        from data.sources import mairui as _mairui
        sources.append(("mairui", lambda: _mairui.limit_performance(code, days)))
    return _route("limit_performance", sources, empty=[]) or []


def auction_performance(code: str, days: int = 30) -> List[dict]:
    """开收盘集合竞价表现，仅作为研究参考。"""
    sources = []
    if _mairui_available():
        from data.sources import mairui as _mairui
        sources.append(("mairui", lambda: _mairui.auction_performance(code, days)))
    return _route("auction_performance", sources, empty=[]) or []


# ══════════════════════════════════════════════════════════
#  选股域(条件筛选)
# ══════════════════════════════════════════════════════════

def screen(price_max=None, pe_max=None, profit_growth_min=None,
           mcap_max=None, mcap_min=None, top_n=10,
           sort_field="f3", sort_asc=False, include_kcb=False) -> dict:
    """条件选股(统一入口)。走 selection.data_source_config.screen_stocks(已 auto/push2/pywencai/dataapi 多源)。
    返回 {success, data:[{code,name,price,pe,growth,mcap,pb}], msg}。"""
    try:
        from selection.data_source_config import screen_stocks
        return screen_stocks(price_max=price_max, pe_max=pe_max,
                             profit_growth_min=profit_growth_min,
                             mcap_max=mcap_max, mcap_min=mcap_min, top_n=top_n,
                             sort_field=sort_field, sort_asc=sort_asc, include_kcb=include_kcb)
    except Exception as e:
        return {"success": False, "data": [], "msg": str(e)}


# ══════════════════════════════════════════════════════════
#  可转债域(双低策略)—— 2026-06-27 阶段2:东财(_cb_eastmoney)/集思录(_cb_jsl)均直连
#  data/sources/{eastmoney,jsl}.py;数值归一 _cb_num 已随之下沉到各源模块(本层不再用)。
# ══════════════════════════════════════════════════════════
def _cb_jsl() -> List[dict]:
    """集思录可转债(convertible_bonds 兜底源)。2026-06-27 阶段2:换直连 data/sources/jsl.py
    (替 ak.bond_cb_jsl,直接映射 jsl 原始字段;匿名约 30 只,与原 akshare 路径 30 只逐字段一致)。"""
    try:
        from data.sources import jsl as _jsl
        return _jsl.convertible_bonds()
    except Exception:
        return []


def _cb_eastmoney() -> List[dict]:
    """可转债比价东财源。2026-06-27 阶段2:换直连 data/sources/eastmoney.py(替 ak.bond_cov_comparison,
    按 f-code 直连映射,不依赖 akshare 脆弱的位置列名;实测与原 akshare 路径 326 只逐字段 0 不一致)。
    评级/到期收益/剩余年限/规模/换手 东财比价表本就不含 → None(由集思录 _cb_jsl 补)。"""
    try:
        from data.sources import eastmoney as _em
        return _em.convertible_bonds()
    except Exception:
        return []


def convertible_bonds() -> List[dict]:
    """全市场可转债比价(双低策略用)。list[dict] 键:code/name/price/change_pct/premium_pct(转股溢价率)/
    conv_value(转股价值)/double_low(双低=价+溢价率)/rating(评级)/stock_code/stock_name/ytm_pct/remain_years/
    remain_scale_yi(剩余规模亿)/turnover_pct。源链:东财比价表(全市场,生产可达)→ 集思录(各处可达,匿名约30只)。"""
    return _route("convertible_bonds",
                  [("eastmoney", _cb_eastmoney), ("jsl", _cb_jsl)], empty=[]) or []


# ── 基金历史净值 ──────────────────────────────────────────────────────
# 主源:东财官方 lsjz JSON(纯 HTTP, 无 JS exec, 稳定)
# 兜底:akshare fund_open_fund_info_em(部分基金 PyExecJS 抛 ReferenceError 时主源已覆盖)
# 返回标准列 [date, unit_nav, acc_nav, daily_return] 升序 DataFrame。
def _fund_nav_eastmoney(code: str, *, recent_only: bool = False) -> pd.DataFrame:
    """基金历史净值东财源。2026-06-27 阶段2:归位到 data/sources/eastmoney.py(东财 f10/lsjz JSON,
    纯 HTTP,带 Referer)。返回标准列 [date, unit_nav, acc_nav, daily_return] 升序。
    ⚠️ lsjz 现每页约 20 条上限(无视 pageSize),故只取近 ~20 条净值;拉全历史需 ~300 翻页(东财封禁风险),
    维持原行为(此前直连即如此,非本次回归)。"""
    try:
        from data.sources import eastmoney as _em
        if recent_only:
            return _em.fund_nav(code, recent_only=True)
        progress_key='fund_nav_progress:'+code
        checkpoint=_cache_get(progress_key,86400)
        df=_em.fund_nav(code,checkpoint=checkpoint)
        progress=df.attrs.pop('pagination_checkpoint',None)
        if progress: _cache_put(progress_key,progress,86400)
        return df
    except Exception:
        return pd.DataFrame()


def _fund_nav_akshare(code: str) -> pd.DataFrame:
    """akshare 兜底。被 _route 调用, 异常会被 _route 吞掉续试下一源,
    所以这里不用自己 print 长 traceback; 只在内部捕一次 acc_nav 失败(unit 已有则继续)。"""
    try:
        from rate_limiter import throttle as _throttle
    except Exception:
        def _throttle(*a, **k): return 0.0
    import akshare as ak    # 缺包时让 _route 捕异常自动跳过
    code = str(code).zfill(6)
    _throttle('akshare')
    unit = ak.fund_open_fund_info_em(symbol=code, indicator='单位净值走势')
    if unit is None or len(unit) == 0:
        return pd.DataFrame()
    unit = unit.rename(columns={'净值日期': 'date', '单位净值': 'unit_nav', '日增长率': 'daily_return'})
    df = unit[[c for c in ['date', 'unit_nav', 'daily_return'] if c in unit.columns]].copy()
    if 'date' not in df.columns or 'unit_nav' not in df.columns:
        return pd.DataFrame()
    try:
        _throttle('akshare')
        acc = ak.fund_open_fund_info_em(symbol=code, indicator='累计净值走势')
        if acc is not None and len(acc):
            acc = acc.rename(columns={'净值日期': 'date', '累计净值': 'acc_nav'})
            df = df.merge(acc[['date', 'acc_nav']], on='date', how='left')
    except Exception:
        # 累计净值 nice-to-have; unit 已在手, 静默
        pass
    if 'acc_nav' not in df.columns:
        df['acc_nav'] = None
    df['date'] = pd.to_datetime(df['date'])
    for c in ('unit_nav', 'acc_nav', 'daily_return'):
        if c in df.columns:
            df[c] = pd.to_numeric(df[c], errors='coerce')
    df = df.sort_values('date').reset_index(drop=True)
    from fund.fund_contracts import now
    df.attrs.update(source='akshare_fund_em', upstream='eastmoney', retrieved_at=now(),
                    published_at=None, quality={'status': 'ready', 'reasons': []})
    return df


def fund_money_history(code):
    """Dated money-fund income, not a fabricated daily NAV."""
    def fetch():
        import akshare as ak
        from data.akshare_safe import call
        from fund.fund_contracts import now
        frame=call(ak.fund_money_fund_info_em,timeout=15,symbol=str(code).zfill(6))
        if frame is None or not {'净值日期','每万份收益'}.issubset(frame): return pd.DataFrame()
        frame=frame.rename(columns={'净值日期':'date','每万份收益':'income_per_10000','7日年化收益率':'yield_7d'})
        frame['date']=pd.to_datetime(frame['date'],errors='coerce')
        frame['income_per_10000']=pd.to_numeric(frame['income_per_10000'],errors='coerce')
        frame['unit_nav']=1.  # Accounting denomination; confirmed fact is the dated income.
        frame['daily_return']=frame['income_per_10000']/100
        frame=frame.sort_values('date').reset_index(drop=True)
        frame.attrs.update(source='akshare_money_em',upstream='eastmoney',retrieved_at=now(),
                           published_at=None,unit_nav_kind='accounting_reference',actions_status='ready',
                           quality={'status':'ready' if frame['income_per_10000'].notna().all() else 'partial',
                                    'reasons':[] if frame['income_per_10000'].notna().all() else ['income_missing']})
        return frame
    return _route('fund_money', [('akshare',fetch)],empty=pd.DataFrame(),timeout=20)


def fund_nav_history(code: str, start: str = None, end: str = None, *, require_date: str = None) -> pd.DataFrame | None:
    """基金历史净值。源链:东财 lsjz JSON → akshare PyExecJS 兜底。
    返回 DataFrame[date, unit_nav, acc_nav, daily_return] 升序;两源都失败返回 None。
    start/end='YYYY-MM-DD' 区间过滤。

    缓存:'fund_nav' 域(见 _CACHE_TTL);start/end 也参与缓存 key, 不会互相覆盖。
    """
    from fund.fund_contracts import code6
    code = code6(code)
    partial = []
    target = pd.Timestamp(require_date) if require_date else None

    def usable(frame):
        if (frame.attrs.get('quality') or {}).get('status') == 'partial' or (
            target is not None and not frame['date'].eq(target).any()
        ):
            partial.append(frame)
            return False
        return True

    def primary():
        return (_fund_nav_eastmoney(code, recent_only=True) if target is not None
                else _fund_nav_eastmoney(code))

    df = _route("fund_nav", [("eastmoney", primary), ("akshare", lambda: _fund_nav_akshare(code))],
                empty=pd.DataFrame(), accept=usable)
    if (df is None or df.empty) and partial:
        df = max(partial, key=lambda frame: (
            target is not None and frame['date'].eq(target).any(), frame['date'].max(), len(frame),
        ))
    if df is None or (hasattr(df, 'empty') and df.empty):
        return None
    from fund.fund_contracts import audit_nav
    quality = audit_nav(df, start, end)
    attrs = dict(df.attrs)
    if start:
        df = df[df['date'] >= pd.to_datetime(start)]
    if end:
        df = df[df['date'] <= pd.to_datetime(end)]
    df = df.reset_index(drop=True)
    df.attrs.update(attrs)
    df.attrs['quality'] = quality
    return df


# ══════════════════════════════════════════════════════════
#  给非实时数据域统一套缓存(在门面定义前完成,使 hub.* 与内部互调都走缓存版)
#  · 不含 quote(委托 quotes,自动受益)、kline(自带专用磁盘缓存)。
#  · 各域 TTL 见 _CACHE_TTL;实时域(quotes/indices/capital_flow_minute)盘中秒级。
# ══════════════════════════════════════════════════════════
for _name in ("quotes", "indices", "capital_flow_minute", "kline_with_indicators",
              "stock_info", "capital_flow", "dragon_tiger", "dragon_tiger_stock",
              "margin", "block_trade", "holder_num_change", "dividend_history", "lockup_expiry",
              "hot_stocks", "sector_ranking", "sector_spot", "sector_fund_flow", "concept_blocks",
              "financials", "valuation", "full_valuation", "eps_forecast",
              "stock_reports", "industry_reports",
              "stock_news", "market_news", "announcements", "screen", "convertible_bonds",
              "interactive_qa", "limit_performance", "auction_performance",
              "fund_nav_history", "fund_money_history"):
    globals()[_name] = _dh_cache(_name if _name != "fund_nav_history" else "fund_nav")(globals()[_name])
del _name


# ══════════════════════════════════════════════════════════
#  门面对象(也可 `from datahub import hub; hub.quotes(...)`)
# ══════════════════════════════════════════════════════════

class _Hub:
    quotes = staticmethod(quotes)
    quote = staticmethod(quote)
    kline = staticmethod(kline)
    prefetch_kline = staticmethod(prefetch_kline)
    kline_with_indicators = staticmethod(kline_with_indicators)
    stock_info = staticmethod(stock_info)
    indices = staticmethod(indices)
    capital_flow = staticmethod(capital_flow)
    capital_flow_minute = staticmethod(capital_flow_minute)
    dragon_tiger = staticmethod(dragon_tiger)
    dragon_tiger_stock = staticmethod(dragon_tiger_stock)
    margin = staticmethod(margin)
    block_trade = staticmethod(block_trade)
    holder_num_change = staticmethod(holder_num_change)
    dividend_history = staticmethod(dividend_history)
    lockup_expiry = staticmethod(lockup_expiry)
    hot_stocks = staticmethod(hot_stocks)
    sector_ranking = staticmethod(sector_ranking)
    sector_spot = staticmethod(sector_spot)
    sector_fund_flow = staticmethod(sector_fund_flow)
    concept_blocks = staticmethod(concept_blocks)
    financials = staticmethod(financials)
    valuation = staticmethod(valuation)
    full_valuation = staticmethod(full_valuation)
    eps_forecast = staticmethod(eps_forecast)
    stock_reports = staticmethod(stock_reports)
    industry_reports = staticmethod(industry_reports)
    stock_news = staticmethod(stock_news)
    market_news = staticmethod(market_news)
    announcements = staticmethod(announcements)
    interactive_qa = staticmethod(interactive_qa)
    limit_performance = staticmethod(limit_performance)
    auction_performance = staticmethod(auction_performance)
    screen = staticmethod(screen)
    convertible_bonds = staticmethod(convertible_bonds)
    fund_nav_history = staticmethod(fund_nav_history)
    source_stats = staticmethod(source_stats)
    cache_stats = staticmethod(cache_stats)
    cache_clear = staticmethod(cache_clear)


hub = _Hub()


if __name__ == "__main__":
    import io
    import sys
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    print("=== datahub 统一数据层自检(含自适应路由 + 三级缓存)===")
    print(f"quote(600519): {quote('600519').get('name')} 价 {quote('600519').get('price')}")
    print(f"indices: {[x['name'] for x in indices()]}")
    print(f"market_news(5): {len(market_news(5))} 条")

    # 缓存验证:同一调用第二次应命中缓存(秒回)
    t0 = _time.time(); indices(); cold = _time.time() - t0
    t0 = _time.time(); indices(); warm = _time.time() - t0
    print(f"\nindices 冷算 {cold*1000:.0f}ms → 缓存命中 {warm*1000:.1f}ms")
    print(f"use_cache=False 强制实时:{len(indices(use_cache=False))} 个指数")

    print("\n源统计 source_stats():")
    for k, v in source_stats().items():
        print(f"  {k}: ok={v['ok']} fail={v['fail']} rate={v['rate']} avg={v['avg_ms']}ms cooling={v['cooling']}")
    cs = cache_stats()
    print(f"\n缓存 cache_stats(): 开关={cs['enabled']} Redis={cs['redis']} 内存条目={cs['mem_entries']}")
    for d, hm in cs["by_domain"].items():
        print(f"  {d}: hit={hm['hit']} miss={hm['miss']}")
    print("OK")
