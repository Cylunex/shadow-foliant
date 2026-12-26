import pandas as pd
import pytest

from data.sources import sina


@pytest.mark.parametrize("symbol, expected", [
    ("164902", [1.123, 1.128, 1.121, 1.123]),
    ("sz164902", [1.123, 1.128, 1.121, 1.123]),
    ("sh510300", [1.123, 1.128, 1.121, 1.123]),
    ("600000", [1.12, 1.13, 1.12, 1.12]),
])
def test_qfq_rounds_after_adjustment_without_creating_bars(monkeypatch, symbol, expected):
    dates = pd.DatetimeIndex(["2026-12-11", "2026-12-17"], name="Date")
    raw = pd.DataFrame([[2.246, 2.256, 2.242, 2.246, 600], [1.123, 1.128, 1.121, 1.123, 800]],
                       index=dates, columns=["Open", "High", "Low", "Close", "Volume"])
    factors = pd.DataFrame({"Date": pd.to_datetime(["2026-12-10", "2026-12-16", "2026-12-25"]),
                            "qfq_factor": [2, 1, 1]})
    monkeypatch.setattr(sina, "_raw_daily", lambda *args: raw.copy())
    monkeypatch.setattr(sina, "_qfq_factor", lambda code: factors)
    result = sina.kline(symbol, adjust="qfq")
    pd.testing.assert_frame_equal(result, pd.DataFrame([[*expected, 600], [*expected, 800]],
                                                       index=dates, columns=raw.columns))
    pd.testing.assert_frame_equal(sina.kline(symbol, adjust="raw"), raw)
