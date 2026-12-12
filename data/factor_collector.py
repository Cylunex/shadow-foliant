#!/usr/bin/env python3
"""
因子采集脚本 — 每日收盘后拉取 OHLCV + 估值因子，计算技术指标并存入快照表

用法:
  python3 factor_collector.py           # 仅采集并存储
  python3 factor_collector.py --score   # 采集 + 打分 + 排名
"""

import math
import sys
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

import numpy as np
import pandas as pd
import psycopg2
from psycopg2.extras import execute_batch, execute_values

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
import _bootstrap  # noqa: E402,F401

from core.database_settings import DatabaseSettings  # noqa: E402


def _connect():
    return psycopg2.connect(**DatabaseSettings.from_env().connect_kwargs())


def _native(val):
    """numpy/pandas → Python原生类型"""
    if val is None:
        return None
    if isinstance(val, (float, np.floating)):
        return float(val) if math.isfinite(val) else None
    if isinstance(val, np.integer):
        return int(val)
    if pd.isna(val):
        return None
    return val


# ═══════════════════════════════════════════════════
#  OHLCV 采集
# ═══════════════════════════════════════════════════

def _days_to_period(days: int) -> str:
    for p, d in (('1mo', 30), ('3mo', 90), ('6mo', 180), ('1y', 365), ('2y', 730), ('3y', 1095)):
        if days <= d:
            return p
    return '3y'


def fetch_kline(symbol: str, days: int = 120) -> List[Dict]:
    """拉取单只股票日线 records [{trade_date,open,high,low,close,volume}]。
    ⭐ 因子库须用**前复权 qfq**(raw 在除权日假跳空 → 动量/52周高/均线类因子失真)。
    主源 datahub.kline(adjust='qfq')(标准 A股前复权,完整 OHLC,多源+磁盘缓存);
    兜底 Yahoo(走代理,用 adjclose 比例把 OHLC 也复权,口径近似 qfq、至少消除除权跳空)。"""
    # ── 主源:datahub 前复权(统一口径 + 复用缓存/多源)──
    try:
        import datahub
        df = datahub.kline(symbol, _days_to_period(days), adjust='qfq')
        if df is not None and not getattr(df, 'empty', True):
            recs = []
            for d, row in df.iterrows():
                c = _native(row.get('Close'))
                if c is None:
                    continue
                recs.append({
                    'trade_date': str(d)[:10],
                    'open': _native(row.get('Open')), 'high': _native(row.get('High')),
                    'low': _native(row.get('Low')), 'close': c,
                    'volume': int(_native(row.get('Volume')) or 0),
                })
            if recs:
                recs.sort(key=lambda r: r['trade_date'])
                return recs
    except Exception as e:
        print(f'  [kline] {symbol} datahub 取数失败, 转 Yahoo: {type(e).__name__}')

    # ── 兜底:Yahoo V8(走代理)。用 adjclose/close 比例把 OHLC 一并复权 → 近似前复权 ──
    import requests
    headers = {'User-Agent': 'Mozilla/5.0'}
    import config as _cfg
    proxies = _cfg.PROXIES.copy()
    if not proxies.get('http') and not proxies.get('https'):
        proxies = None
    suffix = '.SS' if symbol.startswith(('6', '9')) else '.SZ'
    yahoo_sym = f'{symbol}{suffix}'
    url = f'https://query1.finance.yahoo.com/v8/finance/chart/{yahoo_sym}?range={days}d&interval=1d'
    for attempt in range(3):
        try:
            resp = requests.get(url, headers=headers, proxies=proxies, timeout=15)
            if resp.status_code != 200:
                if attempt < 2:
                    time.sleep(2)
                    continue
                print(f'  [kline] {symbol} HTTP {resp.status_code}')
                return []
            data = resp.json()
            result = data['chart']['result'][0]
            timestamps = result['timestamp']
            quote = result['indicators']['quote'][0]
            ohlcv = result['indicators'].get('adjclose', [{}])
            adj = ohlcv[0].get('adjclose', [None] * len(timestamps)) if ohlcv else [None] * len(timestamps)
            records = []
            for i in range(len(timestamps)):
                if quote['close'][i] is not None:
                    d = datetime.fromtimestamp(timestamps[i]).strftime('%Y-%m-%d')
                    raw_c = _native(quote['close'][i])
                    # 复权因子 = adjclose/close;OHLC × 因子 → 复权 OHLC(消除除权跳空)
                    f = (float(adj[i]) / raw_c) if (adj[i] is not None and raw_c) else 1.0
                    records.append({
                        'trade_date': d,
                        'open': round(_native(quote['open'][i]) * f, 4),
                        'high': round(_native(quote['high'][i]) * f, 4),
                        'low': round(_native(quote['low'][i]) * f, 4),
                        'close': round(raw_c * f, 4),
                        'volume': int(_native(quote['volume'][i])),
                    })
            records.sort(key=lambda r: r['trade_date'])
            return records
        except Exception as e:
            if 'Too Many' in str(e) or 'Rate' in str(e):
                if attempt < 2:
                    time.sleep(3)
                    continue
            print(f'  [kline] {symbol} 失败: {e}')
            return []
    return []


def save_kline(cur, code: str, records: List[Dict]):
    # 同一 INSERT 内相同主键不能冲突两次。与逐行更新一致，保留最后一条。
    by_date = {r['trade_date']: r for r in records}
    fields = ('trade_date', 'open', 'high', 'low', 'close', 'volume')
    execute_values(cur, """
        INSERT INTO kline_daily (stock_code, trade_date, open, high, low, close, volume)
        VALUES %s
        ON CONFLICT (stock_code, trade_date) DO UPDATE SET
            open=EXCLUDED.open, high=EXCLUDED.high, low=EXCLUDED.low,
            close=EXCLUDED.close, volume=EXCLUDED.volume
    """, [(code, *(_native(r[key]) for key in fields)) for r in by_date.values()], page_size=500)


def _write_snapshots(cur, snapshots, *, do_score):
    fields = list(snapshots[0])
    keep = {'stock_code', 'snapshot_date'}
    if not do_score:
        # 只采集时保留当日已完成的评分。
        keep.update(('total_score', 'rank_pos', 'signal'))
    updates = ', '.join(f'{f}=EXCLUDED.{f}' for f in fields if f not in keep)
    execute_values(cur, f"""
        INSERT INTO factor_snapshots ({', '.join(fields)}) VALUES %s
        ON CONFLICT (stock_code, snapshot_date) DO UPDATE SET {updates}
    """, [tuple(_native(s[k]) for k in fields) for s in snapshots])


# ═══════════════════════════════════════════════════
#  技术指标计算
# ═══════════════════════════════════════════════════

def _price_window(closes: np.ndarray, size: int) -> Optional[np.ndarray]:
    """只使用完整的有效收盘价窗口，避免将缺口当成零收益。"""
    if size <= 0 or len(closes) < size:
        return None
    try:
        prices = np.asarray(closes[-size:], dtype=float)
    except (TypeError, ValueError):
        return None
    if not np.isfinite(prices).all() or (prices <= 0).any():
        return None
    return prices


def calc_ma(closes: np.ndarray, n: int) -> Optional[float]:
    prices = _price_window(closes, n)
    return float(prices.mean()) if prices is not None else None


def calc_rsi(closes: np.ndarray, n: int = 14) -> Optional[float]:
    prices = _price_window(closes, n + 1)
    if prices is None:
        return None
    deltas = np.diff(prices)
    gains = np.sum(deltas[deltas > 0])
    losses = -np.sum(deltas[deltas < 0])
    if losses == 0:
        return 100.0 if gains else None
    rs = gains / losses
    return 100.0 - 100.0 / (1.0 + rs)


def calc_macd(closes: np.ndarray):
    """首价初始化 EMA，沿用 35 个观察值门槛与双倍柱口径。"""
    if len(closes) < 35:
        return None, None, None
    prices = _price_window(closes, len(closes))
    if prices is None:
        return None, None, None
    difs = _ema(prices, 12) - _ema(prices, 26)
    dif, dea = float(difs[-1]), float(_ema(difs, 9)[-1])
    return dif, dea, 2 * (dif - dea)


def _ema(data: np.ndarray, n: int) -> np.ndarray:
    alpha = 2.0 / (n + 1)
    result = np.empty_like(data, dtype=float)
    if not len(data):
        return result
    result[0] = data[0]
    for i in range(1, len(data)):
        result[i] = alpha * data[i] + (1 - alpha) * result[i - 1]
    return result


def calc_max_dd(closes: np.ndarray, window: int = 60):
    prices = _price_window(closes, window)
    if prices is None:
        return None
    cumulative_max = np.maximum.accumulate(prices)
    drawdowns = (prices - cumulative_max) / cumulative_max * 100
    return float(drawdowns.min())  # most negative value


def calc_interval_return(closes: np.ndarray, days: int) -> Optional[float]:
    prices = _price_window(closes, days + 1)
    if prices is None:
        return None
    return float((prices[-1] - prices[0]) / prices[0] * 100)


def calc_volatility(closes: np.ndarray, n: int = 20) -> Optional[float]:
    prices = _price_window(closes, n + 1)
    if prices is None:
        return None
    daily_rets = np.diff(prices) / prices[:-1]
    return float(np.std(daily_rets) * np.sqrt(252) * 100)


def compute_technical(closes: np.ndarray) -> Dict:
    ma20 = calc_ma(closes, 20)
    dif, dea, hist = calc_macd(closes)
    result = {
        'ma_20': ma20,
        'ma_60': calc_ma(closes, 60),
        'ma_deviation_20': (float(closes[-1]) - ma20) / ma20 * 100 if ma20 is not None else None,
        'rsi_14': calc_rsi(closes),
        'macd_dif': dif,
        'macd_dea': dea,
        'macd_hist': hist,
        'ret_5d': calc_interval_return(closes, 5),
        'ret_20d': calc_interval_return(closes, 20),
        'ret_60d': calc_interval_return(closes, 60),
        'volatility_20': calc_volatility(closes),
        'max_dd_60': calc_max_dd(closes, 60),
    }
    # numpy → Python 原生类型（PG不接受np.float64）
    return {k: _native(v) for k, v in result.items()}


# ═══════════════════════════════════════════════════
#  主流程
# ═══════════════════════════════════════════════════

def _snapshot_date(now: datetime = None) -> str:
    """进程已统一使用 Asia/Shanghai；不要再手工 +8h，否则 16:00 后会写到次日。"""
    return (now or datetime.now()).strftime('%Y-%m-%d')


def collect(do_score: bool = False):
    import datahub  # 统一数据层:行情/估值走 datahub(熔断+超时+多源兜底+缓存),不再裸调 adapter
    from portfolio_db_pg import portfolio_db

    today = _snapshot_date()

    stocks = portfolio_db.get_all_stocks()
    codes = list(dict.fromkeys(s['code'] for s in stocks if s.get('code')))
    print(f'📊 采集 {len(codes)} 只股票因子数据 ({today})')

    # 批量行情
    quotes = datahub.quotes(codes)
    print(f'  行情获取: {len(quotes)}只')

    # 逐只处理
    snapshots = []
    history = {}

    for i, code in enumerate(codes):
        q = quotes.get(code, {})
        if not q or not q.get('price'):
            continue

        # —— OHLCV采集 ——
        time.sleep(0.3)  # 限流保护
        klines = fetch_kline(code) or []
        if klines:
            history[code] = klines

        # —— 技术指标 ——
        tech = compute_technical(np.asarray([r['close'] for r in klines]))

        # —— 估值因子 ——
        val = {}
        try:
            val = datahub.full_valuation(code) or {}   # 走 _route:同花顺连续失败秒级熔断,不再 83 只逐只干等超时
        except Exception:
            pass

        snap = {
            'stock_code': code,
            'snapshot_date': today,
            'close': q.get('price'),
            'change_pct': q.get('change_pct'),
            'pe_ttm': q.get('pe_ttm'),
            'pb': q.get('pb'),
            'pe_fwd': val.get('pe_fwd'),
            'peg': val.get('peg'),
            'cagr_pct': val.get('cagr_pct'),
            'eps_cur': val.get('eps_cur'),
            'eps_next': val.get('eps_next'),
            'turnover_pct': q.get('turnover_pct'),
            'vol_ratio': q.get('vol_ratio'),
            'amplitude_pct': q.get('amplitude_pct'),
            'mcap_yi': q.get('mcap_yi'),
            **tech,
            'total_score': None,
            'rank_pos': None,
            'signal': None,
        }
        snapshots.append(snap)

        if (i + 1) % 10 == 0:
            print(f'  进度: {i+1}/{len(codes)}')

    # 完成外部取数后再打开事务，避免在限流、网络超时和估值查询期间占用连接。
    if snapshots:
        with closing(_connect()) as conn, conn.cursor() as cur:
            for code, records in history.items():
                save_kline(cur, code, records)
            _write_snapshots(cur, snapshots, do_score=do_score)
            conn.commit()
    kline_count = sum(map(len, history.values()))
    print(f'  ✅ 快照: {len(snapshots)}只  |  K线: {kline_count}条')

    # —— 打分 ——
    if do_score and snapshots:
        print('\n📊 综合打分（截面排名）...')
        from scripts.daily_signal_scan import _calc_stock_scores

        # 构建 portfolio_data
        portfolio_data = {}
        for s in stocks:
            code = s.get('code', '')
            portfolio_data[code] = {
                'name': s.get('name', code),
                'qty': s.get('quantity') or 0,
                'cost': s.get('cost_price') or 0,
                'return_pct': 0,
                'pos_value': (s.get('cost_price') or 0) * (s.get('quantity') or 0),
            }

        # 给 portfolio_data 补充当日收益率
        for code, pd_i in portfolio_data.items():
            q = quotes.get(code, {})
            price = q.get('price', 0) or 0
            cost = float(pd_i.get('cost', 0) or 0)
            qty_i = int(pd_i.get('qty', 0) or 0)
            if cost > 0:
                pd_i['return_pct'] = (price - cost) / cost * 100
                pd_i['pos_value'] = price * qty_i

        scores = _calc_stock_scores(quotes, portfolio_data)
        rank_map = {r['code']: r for r in scores}

        updates = []
        for s in snapshots:
            r = rank_map.get(s['stock_code'])
            if r:
                updates.append((float(r['total_score']), int(r['rank']), str(r['signal']),
                                s['stock_code'], s['snapshot_date']))
        if updates:
            with closing(_connect()) as conn, conn.cursor() as cur:
                execute_batch(cur, """
                    UPDATE factor_snapshots SET total_score=%s, rank_pos=%s, signal=%s
                    WHERE stock_code=%s AND snapshot_date=%s
                """, updates)
                conn.commit()
        buy = len([r for r in scores if r['signal'] == 'BUY'])
        sell = len([r for r in scores if r['signal'] == 'SELL'])
        hold = len([r for r in scores if r['signal'] == 'HOLD'])
        print(f'  ✅ BUY:{buy} HOLD:{hold} SELL:{sell}')

    print('\n✅ 采集完成')


if __name__ == '__main__':
    collect(do_score='--score' in sys.argv)
