"""Keep settlement, the mobile read model and evidence on the same closed sessions."""
from dataclasses import asdict
from datetime import datetime
import json
import sqlite3

import pytest

from analysis.decision_evaluation import ExecutionRules
from analysis.model_ledger import empty_ledger
from application.decision_loop import DecisionLoopService
from application.market_prices import last_closed_day
from application.model_evidence import model_strategy_evidence
from application.model_portfolios import ModelPortfolios
from application.settlement_evidence import SettlementEvidence
from data.research_store import ResearchStore
from webui.mobile_research import settlement_view


@pytest.fixture
def store(tmp_path):
    return ResearchStore(str(tmp_path / "models.db"), connect_fn=sqlite3.connect)


@pytest.mark.parametrize(("stamp", "day"), [
    ("2026-10-13T06:59:59Z", "2026-10-12"), ("2026-10-13T07:00:00Z", "2026-10-13"),
    ("2026-10-14T00:30:00+08:00", "2026-10-13"), ("2026-10-13T15:00:00", "2026-10-13"),
])
def test_close_cutoff_uses_shanghai_wall_time(stamp, day):
    assert last_closed_day(datetime.fromisoformat(stamp)).isoformat() == day


def test_model_order_waits_for_visible_session_and_retries_without_double_filling(store, monkeypatch):
    day = "2026-10-13"
    symbol = "600001"
    target = {"published_at": "2026-10-12T17:20:00+08:00", "recording_mode": "contemporaneous",
              "earliest_execution_at": day + "T09:30:00+08:00", "weights": {symbol: 1.0}}
    with store.connect() as conn:
        conn.execute("INSERT INTO research_model_portfolios VALUES (?,?,?)",
                     ("top5", json.dumps(empty_ledger()), target["published_at"]))
        conn.execute("INSERT INTO research_model_targets VALUES (?,?,?,?,?,?)",
                     ("target", "top5", "run", "pending", json.dumps(target), target["published_at"]))
    fact = dict(symbol=symbol, trade_date=day, adjustment="raw", open=10, close=10.2,
                volume=1000000, limit_up=11, limit_down=9, execution_rules=asdict(ExecutionRules()),
                corporate_actions_complete=True, observed_at=day + "T07:15:00Z")
    books = ModelPortfolios(store)
    facts = {(symbol, day): fact}
    assert books.advance(facts, now=day + "T06:59:59Z") == {}
    assert books.advance(facts, now=day + "T15:10:00+08:00")["top5"]["status"] == "waiting_data"

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return cls(2026, 10, 13, 15, 10, tzinfo=tz)

    monkeypatch.setattr("application.decision_loop.datetime", Clock)
    dashboard = settlement_view(DecisionLoopService(store).dashboard())
    book = dashboard["model_books"][0]
    assert book["blocker"]["stage"] == "execution_evidence"
    assert book["blocker"]["trade_date"] == day and not book["latest"]
    assert book["pending_targets"]["due"] == 1
    assert books.advance(facts, now=day + "T15:15:00")["top5"]["status"] == "verified"
    assert books.advance(facts, now=day + "T15:16:00") == {}
    with store.connect() as conn:
        ledger = json.loads(conn.execute("SELECT payload FROM research_model_portfolios").fetchone()[0])
    assert len(ledger["events"]) == len(ledger["marks"]) == 1
    assert "settlement_blocker" not in ledger


def test_archive_replay_records_each_acquisition_before_marking_and_rejects_future_facts(store, monkeypatch):
    days = [f"2026-10-{d}" for d in [12, 13, 14, 15, 16]]
    symbol = "600001"
    ledger = empty_ledger()
    ledger["positions"] = {symbol: {"quantity": 100}}
    ledger["marks"] = [{"trade_date": days[0], "status": "verified", "net_asset_value": "101000"}]
    with store.connect() as conn:
        conn.cursor().executemany("INSERT INTO research_trade_calendar VALUES (?,?,?)", [(day, "fixture", day) for day in days])
        conn.execute("INSERT INTO research_model_portfolios VALUES (?,?,?)", ("top5", json.dumps(ledger), days[0]))

    minute = 0

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return cls(2026, 10, 16, 16, minute, tzinfo=tz)

    def acquire(day, wanted):
        nonlocal minute
        assert wanted == {symbol}
        minute += 1
        observed = minute + (day == days[3])
        fact = dict(symbol=symbol, trade_date=day, adjustment="raw", close=11,
                    data_class="reconstructed_history", corporate_actions_complete=True,
                    observed_at=f"2026-10-16T16:{observed:02d}:00+08:00")
        return {(symbol, day): fact}

    monkeypatch.setattr("application.settlement_evidence.datetime", Clock)
    archive = SettlementEvidence(store)
    books = ModelPortfolios(store)
    result = archive.recover(books, through_day=days[-1], acquire=acquire)
    for day in days[1:3]:
        assert result[day]["top5"]["data_class"] == "reconstructed_history"
        assert result[day]["top5"]["status"] == "verified"
    assert result[days[3]]["top5"]["blocker"]["stage"] == "close_valuation"
    with store.connect() as conn:
        raw, updated = conn.execute("SELECT payload, updated_at FROM research_model_portfolios").fetchone()
    assert updated == "2026-10-16T16:03:00+08:00"
    assert [row["trade_date"] for row in json.loads(raw)["marks"]] == days[:3]
    assert archive.recover(books, through_day=days[-1], baseline="unknown", sessions={}) == {}


def test_mobile_settlement_preserves_partial_coverage_without_exposing_positions(store, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from webui.mobile_portfolio import PREFIX, router

    days = ["2026-09-30", "2026-10-09", "2026-10-12"]
    ledger = empty_ledger()
    ledger["marks"] = [
        {"trade_date": day, "net_asset_value": nav, "status": "verified", "positions": {"private": {}}}
        for day, nav in [(days[0], "100"), (days[-1], "103")]
    ]
    with store.connect() as conn:
        conn.cursor().executemany("INSERT INTO research_trade_calendar VALUES (?,?,?)", [(day, "fixture", day) for day in days])
        conn.execute("INSERT INTO research_model_portfolios VALUES (?,?,?)", ("top5", json.dumps(ledger), days[-1]))

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return cls(2026, 10, 12, 15, tzinfo=tz)

    monkeypatch.setattr("application.decision_loop.datetime", Clock)
    monkeypatch.setattr("application.decision_loop.DecisionLoopService", lambda: DecisionLoopService(store))
    app = FastAPI()
    app.include_router(router)
    response = TestClient(app).get(PREFIX + "/decision-loop")
    assert response.status_code == 200 and "private" not in response.text
    performance = response.json()["model_books"][0]["period_performance"]
    assert performance["status"] == "partial" and performance["first_unverified_date"] == days[1]
    assert performance["verified_sessions"] == 1 and performance["expected_sessions"] == 2
    assert performance["net_return_pct"] == pytest.approx(3)
    assert performance["max_drawdown_pct"] is None


def test_model_evidence_stops_at_close_and_requires_every_session_in_both_arms(store, monkeypatch):
    days = [f"2026-10-{d}" for d in [12, 13, 14, 15, 16, 19, 20, 21]]
    with store.connect() as conn:
        conn.cursor().executemany("INSERT INTO research_trade_calendar VALUES (?,?,?)", [(day, "fixture", day) for day in days])
        for name in ["strategy:test", "pit_only"]:
            marks = [dict(trade_date=day, status="verified", policy_hash="p", net_asset_value="100")
                     for day in days]
            if name == "pit_only":
                marks[2]["data_class"] = "exploratory"
            conn.execute("INSERT INTO research_model_portfolios VALUES (?,?,?)",
                         (name, json.dumps({"marks": marks}), days[0]))

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return cls.fromisoformat(instant).astimezone(tz)

    monkeypatch.setattr("application.model_evidence.datetime", Clock)

    def entries():
        return model_strategy_evidence(store, "p", horizon_days=2)["strategies"][0]["entry_dates"]

    instant = "2026-10-20T06:59:59Z"
    assert entries() == 1  # Oct 15 through Oct 19
    instant = "2026-10-20T07:00:00Z"
    assert entries() == 2
    with store.connect() as conn:
        conn.execute("UPDATE research_model_portfolios SET updated_at='2026-10-20T15:00:01' WHERE baseline='pit_only'")
    assert entries() == 0


def test_snapshot_is_stable_across_physical_order_and_keeps_all_trials(store):
    documents = [("strategy:z", '{"marks":[]}'), ("other", '{}'), ("strategy:a", '{"marks":[]}')]
    snapshots = []
    for books in (documents, reversed(documents)):
        with store.connect() as conn:
            conn.execute("DELETE FROM research_model_portfolios")
            conn.cursor().executemany("INSERT INTO research_model_portfolios VALUES (?,?,'2026-10-12')", books)
        report = model_strategy_evidence(store, "p")
        assert [row["strategy_id"] for row in report["strategies"]] == ["a", "z"]
        assert {row["trials_attempted"] for row in report["strategies"]} == {3}
        snapshots.append(report["evidence_snapshot_id"])
    assert snapshots[0] == snapshots[1]
