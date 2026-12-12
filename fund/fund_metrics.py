"""净值指标 —— 纯函数,离线可算,无外部依赖(numpy/pandas)。

输入统一为「净值序列」:pandas.Series(index=日期, values=净值) 或可转 Series 的 DataFrame。
输出 dict,字段含义见各函数。用于基金长期业绩与风险评价。
"""

from __future__ import annotations

from typing import Optional

import numpy as np
import pandas as pd

TRADING_DAYS = 252  # 年化基准交易日


def _to_series(nav) -> pd.Series:
    """把入参规整成净值 Series(按日期升序,去空)。"""
    if isinstance(nav, pd.Series):
        s = nav.copy()
    elif isinstance(nav, pd.DataFrame):
        from fund.fund_returns import return_frame
        nav = return_frame(nav)
        col = 'total_return_nav'
        idx = 'date' if 'date' in nav.columns else None
        s = nav.set_index(idx)[col] if idx else nav[col]
    else:
        s = pd.Series(nav)
    s = pd.to_numeric(s, errors='coerce').dropna()
    try:
        s = s.sort_index()
    except Exception:
        pass
    return s


def annualized_return(nav) -> Optional[float]:
    """区间年化收益率(几何),按自然日折算。无法计算返回 None。"""
    s = _to_series(nav)
    if len(s) < 2 or s.iloc[0] <= 0:
        return None
    total = s.iloc[-1] / s.iloc[0]
    try:
        days = (s.index[-1] - s.index[0]).days
    except Exception:
        days = len(s)
    if days <= 0:
        return None
    return float(total ** (365.0 / days) - 1)


def max_drawdown(nav) -> Optional[float]:
    """最大回撤(正数表示回撤幅度,如 0.23 = -23%)。"""
    s = _to_series(nav)
    if len(s) < 2:
        return None
    roll_max = s.cummax()
    dd = (s - roll_max) / roll_max
    return float(-dd.min())


def annualized_volatility(nav) -> Optional[float]:
    """年化波动率(日收益标准差 × sqrt(252))。"""
    s = _to_series(nav)
    if len(s) < 3:
        return None
    ret = s.pct_change().dropna()
    if ret.empty:
        return None
    return float(ret.std() * np.sqrt(TRADING_DAYS))


def sharpe_ratio(nav, rf: float = 0.02) -> Optional[float]:
    """年化夏普(rf 默认 2% 无风险年利率)。"""
    s = _to_series(nav)
    if len(s) < 3:
        return None
    ret = s.pct_change().dropna()
    if ret.empty or ret.std() == 0:
        return None
    excess = ret.mean() * TRADING_DAYS - rf
    return float(excess / (ret.std() * np.sqrt(TRADING_DAYS)))


def calmar_ratio(nav) -> Optional[float]:
    """卡玛比率 = 年化收益 / 最大回撤(回撤越小、收益越高越好)。"""
    s = _to_series(nav)
    return _calmar(annualized_return(s), max_drawdown(s))


def _calmar(ar, mdd):
    if ar is None or not mdd:
        return None
    return float(ar / mdd)


def downside_deviation(nav, mar: float = 0.0) -> Optional[float]:
    """下行波动率(只统计低于最低可接受收益 mar 的部分,年化)。"""
    s = _to_series(nav)
    if len(s) < 3:
        return None
    ret = s.pct_change().dropna()
    shortfall = (ret - mar).clip(upper=0)
    return float(np.sqrt((shortfall ** 2).mean()) * np.sqrt(TRADING_DAYS))


def total_return(nav) -> Optional[float]:
    """区间累计收益率。"""
    s = _to_series(nav)
    if len(s) < 2 or s.iloc[0] <= 0:
        return None
    return float(s.iloc[-1] / s.iloc[0] - 1)


def evaluate(nav, rf: float = 0.02) -> dict:
    """一次性算齐全部指标 + 区间信息。给 UI / MCP / 评价卡用。"""
    if isinstance(nav, pd.DataFrame):
        return evaluate_frame(nav, rf)[1]
    return _evaluate_series(_to_series(nav), rf)


def evaluate_frame(nav: pd.DataFrame, rf: float = 0.02) -> tuple[pd.DataFrame, dict]:
    """同时返回按日期索引的总回报序列和指标，供评分、基准对比与滚动窗口复用。"""
    from fund.fund_returns import return_frame

    returns = return_frame(nav)
    indexed = returns.set_index('date')
    return indexed, _evaluate_series(indexed['total_return_nav'], rf, returns.attrs['return_basis'])


def _evaluate_series(s, rf, basis=None):
    span = (s.index[-1] - s.index[0]).days if len(s) > 1 else 0
    mature = len(s) >= 200 and span >= 365
    out = {
        'n_points': int(len(s)),
        'start': s.index[0].strftime('%Y-%m-%d') if len(s) else None,
        'end': s.index[-1].strftime('%Y-%m-%d') if len(s) else None,
        'total_return': total_return(s),
        'annualized_return': None,
        'max_drawdown': None,
        'annualized_volatility': None,
        'sharpe': None,
        'calmar': None,
        'downside_deviation': None,
        'long_history_ready': mature,
    }
    if basis is not None:
        out['return_basis'] = basis
    if basis == 'unadjusted_unit_nav':
        out['unit_nav_change'] = out['total_return']
        out['total_return'] = None
        out['status'] = 'partial'
        out['reason'] = '权益事件及披露总回报不足，仅保留未复权净值变化'
        return out
    out['max_drawdown'] = dd = max_drawdown(s)
    if mature:
        out['annualized_return'] = ar = annualized_return(s)
        out['annualized_volatility'] = annualized_volatility(s)
        out['sharpe'] = sharpe_ratio(s, rf)
        out['calmar'] = _calmar(ar, dd)
        out['downside_deviation'] = downside_deviation(s)
    return out


if __name__ == '__main__':
    # 自测:构造一条带波动的净值
    idx = pd.date_range('2021-01-01', periods=500, freq='D')
    rng = np.random.default_rng(42)
    nav = pd.Series((1 + rng.normal(0.0004, 0.012, 500)).cumprod(), index=idx)
    from pprint import pprint
    pprint(evaluate(nav))
