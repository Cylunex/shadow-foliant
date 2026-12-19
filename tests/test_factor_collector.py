"""Offline checks of technical factor windows and snapshot parameters."""
from contextlib import closing
import os
from unittest.mock import MagicMock, Mock

import numpy as np
import pandas as pd
import pytest

from data import factor_collector as factors


def test_kline_fallback_accepts_absent_proxy_and_redacts_errors(monkeypatch, capsys):
    import sys
    from types import SimpleNamespace
    import requests

    monkeypatch.setitem(sys.modules, 'config', SimpleNamespace(PROXIES=None))
    monkeypatch.setattr('datahub.kline', lambda *args, **kwargs: None)
    request = Mock(side_effect=requests.ReadTimeout('https://example.com/?key=REPLACE_KEY'))
    monkeypatch.setattr(requests, 'get', request)
    assert factors.fetch_kline('600001') == []
    assert request.call_args.kwargs['proxies'] is None
    out = capsys.readouterr().out
    assert 'ReadTimeout' in out and 'REPLACE_KEY' not in out


def reference_macd(prices):
    close = pd.Series(prices, dtype=float)
    dif = close.ewm(span=12, adjust=False).mean() - close.ewm(span=26, adjust=False).mean()
    dea = dif.ewm(span=9, adjust=False).mean()
    return dif.iloc[-1], dea.iloc[-1], 2 * (dif.iloc[-1] - dea.iloc[-1])


@pytest.mark.parametrize("n", [35, 120])
def test_macd_matches_pandas_and_preserves_fractional_integer_ema(n):
    close = np.random.default_rng(12).integers(10, 50, size=n)
    np.testing.assert_allclose(factors._ema(close, 12), pd.Series(close).ewm(span=12, adjust=False).mean())
    assert factors.calc_macd(close) == pytest.approx(reference_macd(close))
    result = factors.compute_technical(close)
    assert [result[k] for k in ("macd_dif", "macd_dea", "macd_hist")] == pytest.approx(reference_macd(close))
    assert all(type(v) is float or v is None for v in result.values())


def test_technical_factors_require_their_own_history_and_usable_prices():
    close = np.arange(10., 80.)
    required = {"ma_20": 20, "ma_60": 60, "ma_deviation_20": 20, "rsi_14": 15,
                "macd_dif": 35, "macd_dea": 35, "macd_hist": 35, "ret_5d": 6, "ret_20d": 21,
                "ret_60d": 61, "volatility_20": 21, "max_dd_60": 60}
    for n in {0, 1, *required.values(), *(v - 1 for v in required.values())}:
        result = factors.compute_technical(close[:n])
        assert result.keys() == required.keys()
        for key, size in required.items():
            assert (result[key] is None) == (n < size), (key, n)
    for bad in (0, np.nan, np.inf):
        assert all(value is None for value in factors.compute_technical(np.append(close, bad)).values())
    close[5] = np.nan
    result = factors.compute_technical(close)
    assert result["macd_dea"] is None and result["ma_20"] == close[-20:].mean()


def test_valid_return_volatility_and_drawdown_windows_keep_their_original_units():
    close = pd.Series(np.random.default_rng(5).uniform(10, 12, size=75))
    result = factors.compute_technical(close.to_numpy())
    assert result["ma_60"] == pytest.approx(close.tail(60).mean())
    for days in (5, 20, 60):
        assert result[f"ret_{days}d"] == pytest.approx(100 * close.pct_change(days).iloc[-1])
    assert result["volatility_20"] == pytest.approx(100 * close.pct_change().tail(20).std(ddof=0) * np.sqrt(252))
    assert result["max_dd_60"] == pytest.approx(100 * (close.tail(60) / close.tail(60).cummax() - 1).min())
    assert factors.calc_rsi(np.ones(15)) is None
    assert factors._native(np.float64(np.nan)) is None


def test_collect_binds_macd_to_existing_snapshot_columns(monkeypatch):
    conn = MagicMock()
    monkeypatch.setattr(factors, "_connect", lambda: conn)
    insert = Mock()
    monkeypatch.setattr(factors, "execute_values", insert)
    monkeypatch.setattr("portfolio_db_pg.portfolio_db.get_all_stocks", lambda: [{"code": "600001"}])
    monkeypatch.setattr("datahub.quotes", lambda _: {"600001": {"price": 20}})
    monkeypatch.setattr("datahub.full_valuation", lambda _: {})
    monkeypatch.setattr(factors.time, "sleep", lambda _: None)
    close = np.linspace(10., 20., 61)
    monkeypatch.setattr(factors, "fetch_kline", lambda _: [{"close": c} for c in close])
    monkeypatch.setattr(factors, "save_kline", Mock())
    factors.collect()
    conn.close.assert_called_once()
    _, sql, (values,) = insert.call_args.args
    assert "INSERT INTO factor_snapshots" in sql
    fields = sql.split("(", 1)[1].split(")", 1)[0].split(", ")
    bound = dict(zip(fields, values, strict=True))
    assert [bound[k] for k in ("macd_dif", "macd_dea", "macd_hist")] == pytest.approx(reference_macd(close))
    assert bound["ma_20"] == pytest.approx(close[-20:].mean())
    assert bound["ma_deviation_20"] == pytest.approx((close[-1] / close[-20:].mean() - 1) * 100)


@pytest.mark.skipif(os.getenv("RUN_POSTGRES_INTEGRATION") != "1", reason="isolated PostgreSQL required")
def test_batch_upsert_preserves_completed_scores_when_only_refreshing_prices():
    with closing(factors._connect()) as conn, conn.cursor() as cur:
        cur.execute("""CREATE TEMP TABLE kline_daily (
            stock_code text, trade_date date, open numeric, high numeric, low numeric, close numeric,
            volume bigint, PRIMARY KEY (stock_code, trade_date))""")
        cur.execute("""CREATE TEMP TABLE factor_snapshots (
            stock_code text, snapshot_date date, close numeric, macd_dif numeric, total_score numeric,
            rank_pos int, signal text, PRIMARY KEY (stock_code, snapshot_date))""")
        bar = dict(trade_date="2026-10-12", open=10, high=12, low=9, close=11, volume=300)
        factors.save_kline(cur, "600001", [bar, dict(bar, close=12)])
        cur.execute("SELECT close FROM kline_daily")
        assert cur.fetchall() == [(12,)]
        scored = dict(stock_code="600001", snapshot_date=bar["trade_date"], close=11,
                      macd_dif=1, total_score=70, rank_pos=1, signal="HOLD")
        factors._write_snapshots(cur, [scored], do_score=True)
        updated = dict(scored, close=12, macd_dif=2, total_score=None, rank_pos=None, signal=None)
        factors._write_snapshots(cur, [updated, dict(updated, stock_code="600002")], do_score=False)
        cur.execute("SELECT close, macd_dif, total_score, rank_pos, signal FROM factor_snapshots ORDER BY stock_code")
        assert cur.fetchall() == [(12, 2, 70, 1, "HOLD"), (12, 2, None, None, None)]
