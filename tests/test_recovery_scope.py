"""Historical replay must not drag other books' holdings into a session."""
import json
import sqlite3
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from analysis.model_ledger import empty_ledger, mark_ledger
from application.decision_loop import DecisionLoopService
from application.model_portfolios import ModelPortfolios
from application.settlement_evidence import SettlementEvidence
from data.research_store import ResearchStore
from webui.decision_loop_routes import register_decision_loop_routes


@pytest.fixture
def store(tmp_path):
    return ResearchStore(str(tmp_path / "scope.db"), connect_fn=sqlite3.connect)


def put_book(conn, book, symbol, through):
    ledger = empty_ledger()
    ledger["positions"][symbol] = {"quantity": 100, "last_buy_date": through}
    ledger = mark_ledger(ledger, trade_date=through, prices={symbol: 10}, corporate_actions_complete=True)
    conn.execute("INSERT INTO research_model_portfolios VALUES (?,?,?)", (book, json.dumps(ledger), through))


def test_recovery_uses_only_due_books_and_marks_do_not_request_unrelated_opens(store):
    archive = SettlementEvidence(store)
    books = ModelPortfolios(store)
    first, second, third = "2026-09-01", "2026-09-02", "2026-09-03"
    conn = store.connect()
    for day in (first, second, third):
        conn.execute("INSERT INTO research_trade_calendar VALUES (?,?,?)", (day, "fixture", day))
    put_book(conn, "top5", "600001", first)
    put_book(conn, "fusion", "600002", second)
    conn.commit()
    conn.close()
    archive.record("600001", second, {"trade_date": second, "provider": "fixture", "adjustment": "raw", "close": 11})
    acquire = Mock(return_value={})
    results = archive.recover(books, through_day=third, sessions={second: {"600003"}}, acquire=acquire)
    acquire.assert_called_once_with(second, {"600003"})
    assert set(results[second]) == {"top5"}
    assert results[second]["top5"]["trade_date"] == second
    assert archive.recover(books, through_day=third, sessions={}, acquire=acquire) == {}
    assert books.advance({}, now=third + "T17:00:00+08:00", baselines=[]) == {}
    with pytest.raises(ValueError, match="ambiguous"):
        books.advance({}, now=third + "T17:00:00+08:00", baseline="top5", baselines=["fusion"])


def test_distinct_missing_dates_stay_with_their_own_book_and_formal_has_priority(store):
    archive = SettlementEvidence(store)
    conn = store.connect()
    days = [f"2026-09-{d:02d}" for d in (1, 2, 3, 4)]
    for day in days:
        conn.execute("INSERT INTO research_trade_calendar VALUES (?,?,?)", (day, "fixture", day))
    put_book(conn, "fusion", "600001", days[0])
    put_book(conn, "top5", "600002", days[1])
    conn.commit()
    conn.close()
    requested = []
    def collect(day, symbols):
        requested.append((day, symbols))
        return {}
    result = archive.recover(ModelPortfolios(store), through_day=days[-1], acquire=collect)
    assert requested == [(days[2], {"600002"}), (days[1], {"600001"})]
    assert list(result[days[1]]) == ["fusion"] and list(result[days[2]]) == ["top5"]
    assert result[days[2]]["top5"]["blocker"]["missing"] == {"600002": ["close"]}
    requested.clear()
    archive.recover(ModelPortfolios(store), through_day=days[-1], acquire=collect, baseline="fusion")
    assert requested == [(days[1], {"600001"})]


def test_latest_revision_batch_is_partitioned_by_owner_and_kind(store):
    repo = SettlementEvidence(store).repo
    with repo.transaction() as cur:
        prev = repo.append(cur, "coverage", "x", "research", {"n": 1})
        repo.append(cur, "coverage", "x", "research", {"n": 2}, prev)
        repo.append(cur, "coverage", "x", "other", {"n": 3})
        repo.append(cur, "unrelated", "x", "research", {"n": 4})
        repo.append(cur, "coverage", "z", "research", {"n": 5})
    assert repo.get_many("coverage", []) == {}
    entries = repo.get_many("coverage", ["x", "x", "z", *map(str, range(501))])
    assert entries == {s: repo.get("coverage", s) for s in ("x", "z")}
    assert entries["x"]["n"] == entries["x"]["revision"] == 2


def test_browser_projection_preserves_unknown_returns_and_full_route(monkeypatch):
    dashboard = {
        "model_orders": [{"baseline": "test", "state": "pending", "count": 1}],
        "model_books": [{"baseline": "test", "latest": {"status": "indicative", "positions": {"sample": 1}},
            "blocker": {"stage": "close_valuation", "missing": {"sample": ["close"]}},
            "period_performance": {"net_return_pct": 0, "max_drawdown_pct": None}}],
        "research_cases": {"cases": [{"symbol": "x", "questions": ["why"], "unused": "other"}]},
        "experiments": [{"trial_id": "trial", "diagnostics": {"x": "unused"}, "evidence": None}],
        "capsule": {"capsule_id": "abc", "raw": "omitted"},
    }
    monkeypatch.setattr(DecisionLoopService, "dashboard", lambda self: dashboard)
    app = FastAPI()
    register_decision_loop_routes(app, agent_result=None, agent_error=None, browser_ok=lambda data: data)
    client = TestClient(app)
    small = client.get("/api/research/decision-loop?compact=true").json()
    assert small["model_orders"] == dashboard["model_orders"]
    assert small["model_books"][0]["latest"] == {"status": "indicative"}
    assert small["model_books"][0]["period_performance"] == {"net_return_pct": 0, "max_drawdown_pct": None}
    assert small["model_books"][0]["blocker"]["missing"] == {"sample": ["close"]}
    assert small["research_cases"]["cases"] == [{"symbol": "x", "questions": ["why"]}]
    assert small["experiments"] == [{"trial_id": "trial", "evidence": {}}]
    assert small["capsule"] == {"capsule_id": "abc"}
    assert client.get("/api/research/decision-loop").json() == dashboard


def test_late_proof_rechecks_closed_formal_book_without_replaying_money(store):
    first, second = "2026-09-01", "2026-09-02"
    ledger = mark_ledger(empty_ledger(), trade_date=first, prices={},
                         corporate_actions_complete=False, missing_action_symbols=["600001"])
    ledger = mark_ledger(ledger, trade_date=second, prices={}, corporate_actions_complete=True)
    with store.connect() as conn:
        conn.execute("INSERT INTO research_model_portfolios VALUES (?,?,?)", ("top5", json.dumps(ledger), second))
    archive = SettlementEvidence(store)
    archive.repo.once("corporate_coverage", first + ":600001", {
        "symbol": "600001", "start": first, "end": first, "status": "EMPTY",
        "pagination_complete": True, "source_evidence": "fixture", "events": [],
        "scope": ["dividends", "splits", "rights", "reorganizations", "delistings"],
        "observed_at": second + "T10:00:00+08:00"})
    result = ModelPortfolios(store).advance({}, now=second+"T16:00:00+08:00", report_existing_formal=True)
    assert result["top5"]["status"] == "verified"
    with store.connect() as conn:
        saved = json.loads(conn.execute("SELECT payload FROM research_model_portfolios").fetchone()[0])
    assert saved["cash"] == ledger["cash"] and saved["fees"] == ledger["fees"]
    assert saved["marks"][0]["late_empty_action_evidence"]["600001"]["revision"] == 1
    assert saved["marks"][1]["data_class"] == "reconstructed_history"


def test_recovery_merges_research_books_before_loading_their_shared_session(store):
    days = [f"2026-09-{d:02d}" for d in (1, 2, 3, 4, 7)]
    with store.connect() as conn:
        for day in days:
            conn.execute("INSERT INTO research_trade_calendar VALUES (?,?,?)", (day, "fixture", day))
        put_book(conn, "fusion", "600001", days[0])
        put_book(conn, "other", "600002", days[2])
    requested = []

    def acquire(day, symbols):
        requested.append((day, symbols))
        return {(s, day): dict(symbol=s, trade_date=day, adjustment="raw", close=11,
                               data_class="reconstructed_history") for s in symbols}

    archive = SettlementEvidence(store)
    result = archive.recover(ModelPortfolios(store), through_day=days[-1], sessions={}, acquire=acquire)
    assert requested == [(days[1], {"600001"}), (days[2], {"600001"}), (days[3], {"600001", "600002"})]
    assert set(result[days[3]]) == {"fusion", "other"}
    assert archive.recover(ModelPortfolios(store), through_day=days[-1], sessions={}) == {}


def test_historical_acquisition_stops_at_session_or_time_budget(store, monkeypatch):
    from application.settlement_evidence import MAX_RECOVERY_SESSIONS
    from data.sources import zzshare
    from jobs import decision_loop_jobs

    clock = Mock(return_value=0)
    provider = Mock(return_value=({}, {"reason": "no_usable_provider_response"}))
    monkeypatch.setattr(decision_loop_jobs, "monotonic", clock)
    monkeypatch.setattr(zzshare, "available", lambda: True)
    monkeypatch.setattr(zzshare, "historical_execution_session", provider)
    archive = SettlementEvidence(store)
    acquire = decision_loop_jobs._historical_acquirer(archive)
    for i in range(MAX_RECOVERY_SESSIONS + 1):
        acquire(f"2026-09-{i + 1:02d}", {"600001"})
    assert provider.call_count == MAX_RECOVERY_SESSIONS == 10
    acquire = decision_loop_jobs._historical_acquirer(archive)
    clock.return_value = 90
    assert acquire("2026-09-21", {"600002"}) == {}
    assert provider.call_count == MAX_RECOVERY_SESSIONS
    assert archive.repo.work_status("historical_execution") == {"pending": MAX_RECOVERY_SESSIONS}
