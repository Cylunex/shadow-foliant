"""Session boundaries, provider lag, shared jobs and portfolio read consistency."""
from datetime import datetime
import sqlite3
from unittest.mock import Mock

import pandas as pd
import pytest

import _bootstrap  # noqa: F401
from core import research_health as health
from data import datahub, research_sync
from data.research_store import ResearchStore
from jobs import jobs_hub as hub
from jobs.task_health import scheduled_for_catalog
from webui import fund_routes


class Saturday(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 9, 5, 16, 15, tzinfo=tz)


@pytest.fixture
def store(tmp_path):
    return ResearchStore(str(tmp_path / "sessions.db"), connect_fn=sqlite3.connect)


def seed_calendar(store, monkeypatch):
    def fetch(start, end):
        days = [(d.date().isoformat(), d.weekday() < 5) for d in pd.date_range(start, end)]
        evidence = {"baostock": days, "opens_only": [row for row in days if row[1]]}
        if end <= "2026-09-05":
            evidence["history_only"] = days
        return evidence, {}

    fetcher = Mock(side_effect=fetch)
    monkeypatch.setattr(research_sync, "_fetch_calendar_sources", fetcher)
    report = research_sync.ResearchSynchronizer(store).refresh_calendar_for_day("2026-09-05")
    assert [call.args for call in fetcher.call_args_list] == [
        ("2026-08-22", "2026-09-05"), ("2026-09-06", "2026-09-19")]
    assert report["coverage_through_date"] == "2026-09-18"
    return store


def test_confirmed_closure_and_forward_open_are_independent(store, monkeypatch):
    seed_calendar(store, monkeypatch)
    assert store.closed_session_reference("2026-09-05") == "2026-09-04"
    assert store.next_confirmed_open_date("2026-09-05") == "2026-09-07"
    assert not store.calendar_consensus("2026-09-19", inclusive=True)["ready"]
    assert not store.closed_session_reference("2026-09-06")
    store.upsert_calendar_evidence([("2026-09-05", True)], provider="history_only")
    assert not store.closed_session_reference("2026-09-05")


def test_closed_session_keeps_generation_checks_and_correct_contexts(store, monkeypatch):
    seed_calendar(store, monkeypatch)
    monkeypatch.setattr(health, "datetime", Saturday)

    def snapshot(**kw):
        return {"checks": {"formal_selection": kw["mode"] == "preopen", "market_fresh": True},
                "actual_market_date": "2026-09-04" if kw["mode"] == "postclose" else "2026-09-03"}

    monkeypatch.setattr(health, "snapshot", snapshot)
    assert not health.research_snapshot(store=store)["ready"]
    health.refresh_closed_session(store, "2026-09-04")
    result = health.research_snapshot(store=store)
    assert result["ready"] and result["closed_session"]["historical_only"]
    assert result["actual_market_date"] == "2026-09-03"
    assert result["data_market_date"] == "2026-09-04"
    assert "postclose_acquisition" not in health.data_snapshot(store=store)
    assert not health.selection_snapshot(store=store, selection_date="2026-09-05")["ready"]
    monkeypatch.setattr(store, "generation_vector", lambda: {"trade_calendar": 100})
    assert not health.research_snapshot(store=store)["ready"]


def test_bad_evening_inputs_cannot_be_masked_by_ready_morning(monkeypatch):
    monkeypatch.setattr(health, "selection_snapshot", lambda: {"ready": True})
    monkeypatch.setattr(health, "data_snapshot", lambda: {"ready": False, "reason": "stale"})
    assert not health.research_snapshot()["ready"]


def test_shared_slot_uses_newer_actual_instant_and_preserves_direct_timeout():
    retry = "daily_equity_exit_retry"
    runs = {retry: {"finished_at": "2026-09-04T09:00", "status": "timeout"},
            "daily_equity_exit": {"finished_at": "2026-09-04T01:10Z", "status": "skipped"}}
    assert scheduled_for_catalog(retry, runs, set())["status"] == "skipped"
    runs[retry]["finished_at"] = "2026-09-04T09:11"
    assert scheduled_for_catalog(retry, runs, set())["status"] == "timeout"


@pytest.mark.parametrize("child,expected", [
    ("partial", "partial"), ("success", "success"), ("error", "error"), ("degraded", "degraded")])
def test_premarket_needs_all_enabled_children_in_same_window(child, expected):
    parent, first, second = "fund_premarket", "fund_dca_reminder", "fund_valuation_signal"
    runs = {parent: {"finished_at": "2026-06-30T09:00", "status": "timeout"},
            first: {"finished_at": "2026-09-04T08:56", "status": child}}
    enabled = {parent, first, second}
    assert scheduled_for_catalog(parent, runs, enabled)["status"] == "timeout"
    runs[second] = {"finished_at": "2026-09-04T01:00Z", "status": "success"}
    assert scheduled_for_catalog(parent, runs, enabled)["status"] == expected
    runs[second]["finished_at"] = "2026-09-03T09:00"
    assert scheduled_for_catalog(parent, runs, enabled)["status"] == "timeout"


def test_backfill_on_closure_uses_only_disclosed_values(store, monkeypatch):
    import automation_config
    import fund_data
    import fund_db
    from fund import fund_ledger
    from portfolio import daily_pnl

    seed_calendar(store, monkeypatch)
    monkeypatch.setattr(hub, "datetime", Saturday)
    monkeypatch.setattr("data.research_store.ResearchStore", lambda **kwargs: store)
    monkeypatch.setattr(automation_config, "is_enabled", lambda key: True)
    monkeypatch.setattr(hub, "_log_run", Mock())
    monkeypatch.setattr(fund_db, "init_db", Mock())
    monkeypatch.setattr(fund_db, "get_holdings", lambda: [{"code": "000001"}, {"code": "000002"}])
    monkeypatch.setattr(fund_db, "get_plans", lambda **kw: [])
    monkeypatch.setattr(fund_db, "get_nav_pairs", lambda *a, **kw: {
        "000002": {"nav_date": "2026-09-04", "prev_nav": 1, "actions_status": "ready"}})
    persist = Mock(return_value=1)
    monkeypatch.setattr(fund_db, "save_nav", persist)
    monkeypatch.setattr(fund_db, "save_portfolio_snapshot", Mock(side_effect=AssertionError))
    monkeypatch.setattr(fund_ledger, "list_saved", lambda _: [])
    save = Mock()
    monkeypatch.setattr(fund_ledger, "save", save)
    monkeypatch.setattr(daily_pnl, "reconcile_fund_pnl", lambda day: {})
    monkeypatch.setattr(daily_pnl, "get_pnl", lambda day: {"fund_total_count": 2, "fund_fresh_count": 1})
    fetch = Mock(return_value=pd.DataFrame({"date": ["2026-09-03"], "unit_nav": [1.2]}))
    monkeypatch.setattr(fund_data, "get_nav_history", fetch)
    result = hub.task_fund_nav_backfill()
    assert result["status"] == "partial"
    fetch.assert_called_once_with("000001", require_date="2026-09-04")
    persist.assert_called_once_with("000001", fetch.return_value, refresh_through="2026-09-04")
    assert "awaiting_disclosure=1 source_unavailable=0 actions_pending=0" in result["error"]
    assert save.call_args.args[2]["source_gaps"] == {"000001": "target_date_absent_at_source"}
    progress = fund_routes._nav_progress({"as_of": "2026-09-05",
        "holdings": [{"nav_date": "2026-09-04"}, {"nav_date": "2026-09-03"}]})
    assert progress == {"target": "2026-09-04", "closed": True, "covered": 1, "pending": 1}
    monkeypatch.setattr(store, "calendar_consensus", lambda *a, **kw: {"ready": False})
    assert "calendar_unavailable" in hub.task_fund_nav_backfill()["error"]
    assert fetch.call_count == 1


def test_benchmark_rejects_stale_and_incomplete_frames_and_reads_back(store, monkeypatch, tmp_path):
    seed_calendar(store, monkeypatch)
    monkeypatch.setattr(hub, "datetime", Saturday)
    monkeypatch.setattr("data.research_store.ResearchStore", lambda **kwargs: store)
    monkeypatch.setattr(hub, "_log_run", Mock())
    monkeypatch.setattr(datahub, "_KLINE_DIR", str(tmp_path))
    frame = pd.DataFrame({"Open": 100., "Close": 110.}, index=pd.bdate_range("2026-08-24", "2026-09-04"))
    cache = tmp_path / "000300_2y_idx.pkl"
    frame.iloc[:-1].to_pickle(cache)
    before = cache.read_bytes()
    route = Mock(return_value=frame.drop(frame.index[1]))
    monkeypatch.setattr(datahub, "_route", route)
    assert hub.task_selection_benchmark_refresh()["status"] == "partial"
    assert cache.read_bytes() == before
    assert not route.call_args.kwargs["accept"](pd.concat([frame, frame.iloc[-1:]]))
    assert not route.call_args.kwargs["accept"](frame.assign(Open=float("inf")))
    route.return_value = frame
    assert hub.task_selection_benchmark_refresh()["status"] == "success"
    assert pd.read_pickle(cache).equals(frame)
    assert hub.task_selection_benchmark_refresh()["status"] == "success"
    assert route.call_count == 2


def test_snapshot_replacement_bypasses_both_cache_tiers(tmp_path, monkeypatch):
    import portfolio_snapshot as snapshots
    import cache
    from webui import api_server, read_cache

    path = tmp_path / "snapshots.db"
    monkeypatch.setattr(snapshots, "_conn", lambda: sqlite3.connect(path))
    monkeypatch.setattr(snapshots, "is_postgres", lambda: False)
    monkeypatch.setattr(snapshots, "_INITIALIZED", False)
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE portfolio_stocks(code TEXT, quantity INTEGER, cost_price REAL, created_at TEXT)")
        conn.execute("INSERT INTO portfolio_stocks VALUES('000001',10,10,CURRENT_TIMESTAMP)")
        conn.execute("CREATE TABLE trade_records(id INTEGER, trade_type TEXT, amount REAL)")
    price = [10]
    monkeypatch.setattr("datahub.quotes", lambda codes: {"000001": {"price": price[0]}})
    redis = {}
    monkeypatch.setattr(cache, "cache_get", redis.get)
    monkeypatch.setattr(cache, "cache_set", lambda k, v, ttl: redis.update({k: v}))
    monkeypatch.setattr(read_cache, "_MEM_CACHE", {})
    calls = Mock()
    def compute(*a, **kw):
        calls()
        return {"mv": snapshots.get_snapshots()[-1]["total_mv"], "comparison_status": "complete"}
    monkeypatch.setattr("performance.summary", compute)
    monkeypatch.setattr("benchmark.compare", compute)
    monkeypatch.setattr("monte_carlo.simulate", compute)
    def read():
        return [fn()["data"]["mv"] for fn in (api_server.portfolio_performance,
                api_server.portfolio_benchmark, api_server.portfolio_montecarlo)]
    assert api_server.portfolio_snapshot_now()["data"]["saved"]
    assert read() == read() == [100] * 3
    read_cache._MEM_CACHE.clear()
    assert read() == [100] * 3 and calls.call_count == 3
    price[0] = 11
    assert api_server.portfolio_snapshot_now()["data"]["saved"]
    assert read() == [110] * 3 and calls.call_count == 6
