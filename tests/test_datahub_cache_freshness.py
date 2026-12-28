"""Provider outages and cache promotions must not change the age of market data."""
import os
from datetime import datetime, timezone
from types import SimpleNamespace

import pandas as pd
import pytest

from core import cache
from data import datahub


@pytest.fixture
def clock(monkeypatch, tmp_path):
    now = datetime(2026, 12, 8, 1, 20, tzinfo=timezone.utc).timestamp()
    clock = SimpleNamespace(time=lambda: now, monotonic=lambda: now)
    monkeypatch.setattr(datahub, "_time", clock)
    monkeypatch.setattr(datahub, "_KLINE_DIR", str(tmp_path))
    monkeypatch.setattr(datahub, "_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(datahub, "_MEM", {})
    monkeypatch.setenv("DATAHUB_KLINE_TTL_DAYS", "3")
    monkeypatch.setenv("DATAHUB_INTRADAY_KLINE_TTL_SEC", "60")
    return clock


@pytest.mark.parametrize("age_seconds,interval,actionable", [
    (3.5 * 86400, "1d", False), (8 * 60, "1m", True), (10 * 60 + 1, "1m", False),
])
def test_stale_kline_fallback_obeys_same_exact_age_as_cache_only(
    clock, monkeypatch, tmp_path, age_seconds, interval, actionable
):
    path = tmp_path / f"600001_1y_{interval}.pkl"
    written = clock.time() - age_seconds
    pd.DataFrame({"Close": [10]}).to_pickle(path)
    os.utime(path, (written, written))
    monkeypatch.setattr(datahub, "_route", lambda *a, **kw: pd.DataFrame())
    for source in ("fuyao", "zzshare", "eltdx", "tdx_python", "easy_tdx", "mairui", "moma", "tushare"):
        monkeypatch.setattr(datahub, f"_{source}_available", lambda: False)
    for cache_only in (False, True):
        frame = datahub.kline("600001", interval=interval, cache_only=cache_only)
        quality = datahub.kline_quality(frame)
        assert quality["stale"] and quality["actionable"] is actionable
        assert quality["cache_age_days"] == pytest.approx(age_seconds / 86400)
        assert frame.attrs["datahub_cache_written_at"] == written


@pytest.mark.parametrize("tier", ["redis", "disk"])
def test_cache_promotion_preserves_original_age_and_intraday_ttl(clock, monkeypatch, tier):
    redis = {}
    monkeypatch.setattr(cache, "cache_get", redis.get)
    monkeypatch.setattr(cache, "cache_set", lambda key, val, ttl: redis.__setitem__(key, val))
    key = "quotes:batch"
    quote = {"600001": {"price": 10}}
    start = clock.time()
    datahub._cache_put(key, quote, 1800)
    if tier == "redis":
        os.unlink(datahub._cache_file(key))
    else:
        redis.clear()
    datahub._MEM.clear()
    clock.time = lambda: start + 9
    assert datahub._cache_get(key, 10) == quote
    clock.time = lambda: start + 11
    assert datahub._cache_get(key, 10) is None
    datahub._MEM.clear()
    assert datahub._cache_get(key, 10) is None


def test_intraday_ttl_uses_shanghai_clock_and_promotions_respect_capacity(clock, monkeypatch):
    assert datahub._ttl_for("quotes") == 10
    morning = clock.time()
    clock.time = lambda: morning - 3600
    assert datahub._ttl_for("quotes") == 1800
    monkeypatch.setattr(datahub, "_MEM_MAX", 3)
    monkeypatch.setattr(cache, "cache_get", lambda key: [clock.time(), {"price": 10}])
    for i in range(6):
        assert datahub._cache_get(f"quotes:{i}", 10) == {"price": 10}
    assert len(datahub._MEM) <= 3


def test_cache_clear_only_removes_owned_files_in_requested_domain(clock, tmp_path, monkeypatch):
    monkeypatch.setattr(cache, "_redis", lambda: None)
    root = tmp_path / "cache"
    monkeypatch.setattr(datahub, "_CACHE_DIR", str(root))
    quotes = root / "quotes"
    (quotes / "nested").mkdir(parents=True)
    (root / "indices").mkdir()
    protected = [quotes / "note.txt", quotes / "nested" / "other.pkl", tmp_path / "outside.pkl"]
    for path in protected:
        path.touch()
    (root / "shortcut").symlink_to(tmp_path, target_is_directory=True)
    (quotes / "link.pkl").symlink_to(protected[-1])
    (quotes / "old.pkl").touch()
    (root / "indices" / "latest.pkl").touch()
    datahub._MEM.update({"quotes:old": (1, {}), "indices:latest": (1, {})})
    with pytest.raises(ValueError):
        datahub.cache_clear("bad/domain")
    assert datahub.cache_clear("quotes") == {"file_cleared": 1, "mem_cleared": 1}
    assert (root / "indices" / "latest.pkl").exists()
    assert not (quotes / "old.pkl").exists()
    assert datahub.cache_clear() == {"file_cleared": 1, "mem_cleared": 1}
    assert all(path.exists() for path in protected)
    assert (quotes / "link.pkl").is_symlink() and (root / "shortcut").is_symlink()


def test_failed_kline_update_preserves_last_complete_file(clock, tmp_path, monkeypatch):
    bars = pd.DataFrame({"Close": [10]})
    assert datahub._write_kline_cache("600001", "1y", "1d", bars)
    path = tmp_path / "600001_1y_1d.pkl"

    def abort_write(value, stream, **kw):
        stream.write(b"partial")
        raise OSError("write failed")

    monkeypatch.setattr(datahub._pickle, "dump", abort_write)
    assert not datahub._write_kline_cache("600001", "1y", "1d", bars * 2)
    assert list(tmp_path.iterdir()) == [path]
    pd.testing.assert_frame_equal(pd.read_pickle(path), bars)


def test_cache_ttl_cannot_relax_decision_age_limit(clock, monkeypatch, tmp_path):
    monkeypatch.setenv("DATAHUB_KLINE_TTL_DAYS", "10")
    path = tmp_path / "600001_1y_1d.pkl"
    pd.DataFrame({"Close": [10]}).to_pickle(path)
    os.utime(path, (clock.time() - 4 * 86400,) * 2)
    frame = datahub.kline("600001", cache_only=True)
    assert not datahub.kline_quality(frame, max_stale_days=3)["actionable"]


def test_prefetch_requires_clean_current_bar_and_preserves_stale_cache(clock, tmp_path, monkeypatch):
    past = pd.DataFrame({"Close": [10]}, index=pd.to_datetime(["2026-12-07"]))
    dirty = pd.DataFrame({"Close": [10, 0]}, index=pd.to_datetime(["2026-12-07", "2026-12-08"]))
    valid = pd.DataFrame({"Close": [11]}, index=pd.to_datetime(["2026-12-07T16:00:00Z"]))
    assert datahub._write_kline_cache("600001", "1y", "1d", past, adjust="qfq")
    path = tmp_path / "600001_1y_1d_qfq.pkl"
    os.utime(path, (clock.time() - 86400,) * 2)
    before = path.stat().st_mtime_ns

    def route(key, sources, *, accept, empty, **kwargs):
        assert not accept(past) and not accept(dirty)
        assert not accept(pd.concat([valid, valid]))
        assert accept(valid)
        return valid if key == "kline" else empty

    monkeypatch.setattr(datahub, "_route", route)
    result = datahub.prefetch_kline("600001", periods=("1y",), expected_day="2026-12-08")
    assert result["bars"] == 1 and result["wrote"] == 1
    assert not result["qfq_warmed"]
    assert path.stat().st_mtime_ns == before
    pd.testing.assert_frame_equal(pd.read_pickle(path), past)


def test_fund_prefetch_rejects_old_and_untraded_bars_then_uses_verified_qfq(clock, monkeypatch, tmp_path):
    from data.sources import tencent
    day = "2026-12-08"
    past = pd.DataFrame({"Close": [1.123], "Volume": [100]}, index=pd.to_datetime(["2026-12-02"]))
    current = pd.DataFrame({"Close": [1.128], "Volume": [0]}, index=pd.to_datetime([day]))
    path = tmp_path / "164902_1y_1d_qfq.pkl"
    past.to_pickle(path)
    before = path.stat().st_mtime_ns
    monkeypatch.setattr(datahub, "_kline_sina_qfq", lambda *args: past.copy())
    monkeypatch.setattr(datahub, "_kline_eastmoney", lambda *args: pd.DataFrame())
    monkeypatch.setattr(datahub, "_slice_by_days", lambda frame, days: frame)
    def provider(code, base, interval, adjust):
        assert adjust == "qfq"
        return current.copy()
    monkeypatch.setattr(tencent, "kline", provider)
    def route(key, sources, *, accept, empty, **kwargs):
        for name, fetch in sources:
            frame = fetch()
            if not frame.empty and accept(frame):
                return frame
        return empty
    monkeypatch.setattr(datahub, "_route", route)
    def warm():
        return datahub.prefetch_kline("164902", periods=("1y",), adjust="qfq", expected_day=day)
    result = warm()
    assert not result["qfq_warmed"] and result["qfq_last_seen"] == day
    assert path.stat().st_mtime_ns == before
    pd.testing.assert_frame_equal(pd.read_pickle(path), past)
    current["Volume"] = 100
    assert warm()["qfq_warmed"]
    pd.testing.assert_frame_equal(pd.read_pickle(path), current)
