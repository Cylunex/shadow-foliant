import os
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

import _bootstrap  # noqa: F401
from analysis import factor_eval
from analysis import portfolio_backtest as pbt
from core.db_compat import _convert_placeholders


class PlaceholderConversionTest(unittest.TestCase):
    def test_quoted_comment_and_json_question_marks_are_preserved(self):
        sql = "SELECT '?' AS literal, payload ? 'key' FROM t WHERE id=? -- ?\nAND x=?"
        converted = _convert_placeholders(sql)
        self.assertEqual(converted.count("%s"), 2)
        self.assertIn("payload ? 'key'", converted)
        self.assertIn("'?' AS literal", converted)
        self.assertIn("-- ?", converted)


class FactorDateAlignmentTest(unittest.TestCase):
    def test_factor_eval_declares_and_uses_trade_date_alignment(self):
        dates = pd.bdate_range("2025-01-02", periods=180)
        frames = {}
        for pos in range(15):
            own_dates = dates.delete(pos % 7)
            returns = 0.0005 + pos * 0.00002 + np.sin(np.arange(len(own_dates)) / 11) * 0.0001
            close = 10 * np.cumprod(1 + returns)
            frames[f"{600000 + pos:06d}"] = pd.DataFrame({
                "date": own_dates, "open": np.r_[10.0, close[:-1]], "high": close * 1.01,
                "low": close * 0.99, "close": close, "volume": 1_000_000,
                # 保留真实日期错位，同时让横截面信号不与股票 Beta 完全共线。
                "test_factor": (
                    np.sin(np.arange(len(own_dates), dtype=float) / 9 + pos * 0.7)
                    + (pos % 4) * 0.11
                ),
            })

        fake_factors = {"test": ("test", "test", 1, None)}

        def fake_compute(frame, _keys):
            return {"test": frame["test_factor"]}

        with patch("datahub.kline", side_effect=lambda code, *_a, **_k: frames[code]), \
                patch("factor_zoo.FACTORS", fake_factors), \
                patch("factor_zoo.compute", side_effect=fake_compute):
            result = factor_eval.evaluate(
                factor_keys=["test"], universe=list(frames), horizon=1,
                rebalance=10, period="1y", with_random=False,
            )
        self.assertNotIn("error", result)
        self.assertEqual(result["alignment"], "trade_date")
        self.assertGreaterEqual(result["n_points"], 5)


class PortfolioExecutionGuardTest(unittest.TestCase):
    @staticmethod
    def _bars(*, one_price_entry=False):
        dates = pd.bdate_range("2026-01-05", periods=5)
        open_values = [10.0, 11.0 if one_price_entry else 10.0, 8.0, 8.2, 8.3]
        high_values = [10.2, 11.0 if one_price_entry else 10.3, 8.5, 8.4, 8.5]
        low_values = [9.8, 11.0 if one_price_entry else 9.8, 7.0, 8.0, 8.1]
        close_values = [10.0, 11.0 if one_price_entry else 10.0, 8.1, 8.3, 8.4]
        return pd.DataFrame({
            "date": dates, "open": open_values, "high": high_values,
            "low": low_values, "close": close_values, "volume": 1_000_000,
        })

    def test_gap_down_stop_uses_open_not_unreachable_stop_price(self):
        with patch.object(pbt, "_trigger_dates", return_value=["2026-01-05"]):
            result = pbt.portfolio_backtest(
                [("600001", "样本")], "2026-01-05", "2026-01-09",
                hold_days=4, stop_pct=8, target_pct=None, benchmark=None,
                df_fetcher=lambda *_a: self._bars(), max_workers=1,
            )
        self.assertEqual(result["summary"]["trade_count"], 1)
        trade = result["trades"][0]
        self.assertEqual(trade["exit_reason"], "stop")
        self.assertLess(trade["exit_price"], 8.01)

    def test_one_price_limit_up_entry_is_not_filled(self):
        with patch.object(pbt, "_trigger_dates", return_value=["2026-01-05"]):
            result = pbt.portfolio_backtest(
                [("600001", "样本")], "2026-01-05", "2026-01-09",
                benchmark=None, df_fetcher=lambda *_a: self._bars(one_price_entry=True),
                max_workers=1,
            )
        self.assertEqual(result["summary"]["trade_count"], 0)

    def test_entry_is_capped_by_reliable_daily_amount(self):
        bars = self._bars()
        bars["amount"] = 500_000.0
        with patch.object(pbt, "_trigger_dates", return_value=["2026-01-05"]):
            result = pbt.portfolio_backtest(
                [("600001", "样本")], "2026-01-05", "2026-01-09",
                hold_days=4, stop_pct=None, target_pct=None, benchmark=None,
                df_fetcher=lambda *_a: bars, max_workers=1,
            )
        self.assertEqual(result["summary"]["trade_count"], 1)
        self.assertLessEqual(result["trades"][0]["shares"], 5_000)
        self.assertEqual(result["config"]["max_participation_rate"], 0.10)

    def test_stamp_tax_uses_trade_date_unless_overridden(self):
        self.assertEqual(pbt._stamp_tax_rate("2023-08-25"), 0.001)
        self.assertEqual(pbt._stamp_tax_rate("2023-08-28"), 0.0005)
        self.assertEqual(pbt._stamp_tax_rate("2023-08-25", 0.0002), 0.0002)

    def test_board_and_dated_st_price_limits(self):
        from analysis.local_stock_selector import _price_limit_ratio

        self.assertEqual(_price_limit_ratio("688001", "ST样本", "2026-08-01"), 0.20)
        self.assertEqual(_price_limit_ratio("300001", "ST样本", "2026-08-01"), 0.20)
        self.assertEqual(_price_limit_ratio("600001", "ST样本", "2026-07-05"), 0.05)
        self.assertEqual(_price_limit_ratio("600001", "ST样本", "2026-07-06"), 0.10)


@unittest.skipUnless(os.getenv("RUN_POSTGRES_INTEGRATION") == "1",
                     "PostgreSQL integration is enabled in CI")
class PostgresResearchIntegrationTest(unittest.TestCase):
    def test_v4_schema_and_qmark_transactions_are_native_postgres_safe(self):
        from data.research_store import ResearchStore

        store = ResearchStore()
        conn = store.connect()
        try:
            cur = conn.cursor()
            cur.execute(
                "SELECT version FROM research_schema_migrations WHERE version=?",
                ("4-manifest-dependency-lock",),
            )
            self.assertEqual(cur.fetchone()[0], "4-manifest-dependency-lock")
            cur.execute(
                "SELECT COUNT(*) FROM information_schema.tables "
                "WHERE table_schema=current_schema() AND table_name IN (?,?,?)",
                ("selection_artifacts", "selection_input_manifests",
                 "research_market_observations"),
            )
            self.assertEqual(int(cur.fetchone()[0]), 3)
        finally:
            conn.close()


def test_portfolio_open_cannot_spend_later_sales_or_liquidate_a_new_final_position():
    dates = ["2025-03-03", "2025-03-04", "2025-03-05", "2025-03-06"]
    bars = pd.DataFrame(dict(date=dates, open=10., high=10.5, low=9.6, close=[10, 10, 10.4, 10], volume=10000))
    signals = {"600001": [(dates[1], dates[0], 1.)], "600002": [(dates[2], dates[1], 1.)],
               "600003": [(dates[3], dates[2], 1.)]}
    with patch.object(pbt, "_collect_triggers", side_effect=lambda sym, *args: signals[sym]):
        result = pbt.portfolio_backtest([(sym, sym) for sym in signals], dates[0], dates[2],
            hold_days=1, max_positions=1, initial_cash=10000, stop_pct=None, target_pct=None,
            slippage_pct=0, benchmark=None, df_fetcher=lambda *_: bars)
    assert [(t["symbol"], t["exit_date"]) for t in result["trades"]] == [("600001", dates[2])]
    assert result["summary"]["open_position_count"] == 1
    assert result["summary"]["open_position_value"] > 0


def test_backtest_keeps_daily_statistics_before_render_sampling_and_stops_idle_tail():
    import json
    from analysis.backtest_attribution import attribute

    dates = pd.bdate_range("2024-01-01", periods=400).strftime("%Y-%m-%d").tolist()
    prices = [10 + (i % 7) * .02 for i in range(len(dates))]
    bars = pd.DataFrame(dict(date=dates, open=10., high=10.5, low=9.6, close=prices, volume=10000))
    index = {day: 100 + (i % 5) * .01 for i, day in enumerate(dates)}
    with patch.object(pbt, "_trigger_dates", return_value=dates[:300:12]), \
            patch.object(pbt, "_benchmark_series", return_value=index):
        result = pbt.portfolio_backtest([("600001", "样本")], dates[0], dates[310],
            df_fetcher=lambda *_: bars, attribution=True, curve_points=60)
    assert len(result["equity_curve"]) <= 60
    assert result["equity_curve"][-1]["date"] == dates[310]
    assert result["config"]["daily_points"] == 311
    assert all(dates[p["bar_index"]] == p["date"] for p in result["equity_curve"])
    assert result["attribution"]["beta_regression"]["n_days"] == 310
    assert result["attribution"]["monte_carlo"]["n_days"] == 310
    assert result["attribution"]["monte_carlo"]["maxdd_actual_pct"] == result["summary"]["max_dd_pct"]
    assert attribute(result)["ok"] is False
    json.dumps(result, allow_nan=False)


def test_benchmark_alignment_and_unavailable_attribution():
    import numpy as np
    from analysis.backtest_attribution import attribute, _max_drawdown_from_returns, _regime_attribution

    dates = pd.bdate_range("2025-01-01", periods=40).strftime("%Y-%m-%d").tolist()
    for missing in (dates[0], dates[-1]):
        with patch.object(pbt, "_benchmark_series", return_value={d: 100 for d in dates if d != missing}):
            assert pbt._benchmark_compare("000300", dates, 1000) is None
    with patch.object(pbt, "_benchmark_series", return_value={dates[0]: 100, dates[-1]: 101}):
        bench = pbt._benchmark_compare("000300", dates, 1000)
    assert bench["max_dd_pct"] is None and bench["curve"][1] is None
    assert bench["total_return_pct"] == 1
    assert round(_max_drawdown_from_returns(np.array([-.1, .2])), 2) == -10
    assert '✅' not in attribute({"equity_curve": [], "trades": []})["verdict"]
    curve = [{"nav": .994 ** i * (1 + .001 * (i % 2)), "bench_nav": 1 + .001 * (i % 3),
              "date": d} for i, d in enumerate(dates)]
    attr = attribute({"equity_curve": curve, "trades": []}, mc_shuffles=4)
    assert "显著为负" in attr["monte_carlo"]["sharpe_note"]
    assert "显著为负" in attr["verdict"]
    curve[-1]["bench_nav"] = 1.2
    trades = [{"entry_date": day, "pnl": 1} for day in (dates[1], dates[-1])]
    regimes = _regime_attribution(curve, trades)
    assert regimes["unclassified_count"] == 1
    assert regimes["by_regime"][0]["regime"] == "震荡"


def test_flat_or_missing_history_does_not_create_a_sharpe_statistic():
    from analysis.backtest_attribution import attribute
    result = attribute({"equity_curve": [{"nav": 1.0}] * 40}, mc_shuffles=3)
    assert result["monte_carlo"] is None
    assert "波动过小" in result["verdict"]
    assert attribute([])["ok"] is False
