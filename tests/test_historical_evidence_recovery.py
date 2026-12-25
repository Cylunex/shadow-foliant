import sqlite3
from unittest.mock import Mock

import pandas as pd
import pytest

from application.reliability_jobs import archive_distributions, refresh_corporate_evidence
from data.corporate_actions import coverage_complete, distribution_snapshot
from data.reliability_store import ReliabilityStore
from data.research_store import ResearchStore
from data.sources import eastmoney, zzshare

DAY = "2026-09-15"
NOW = DAY + "T18:50:00+08:00"


def test_market_page_expands_once_and_only_identical_rows_are_collapsed(monkeypatch):
    row = dict(ts_code="600001.SH", trade_date="20260915", close=12., open=11.,
               high_limit=13., low_limit=10., prev_close=11.5, volume=8000, is_paused=0)
    conflict = dict(row, ts_code="600002.SH")
    missing = dict(row, ts_code="600003.SH")
    first = pd.DataFrame([row, conflict] * 3000)
    second = pd.DataFrame([row, dict(conflict, open=11.5), missing, missing])
    fetch = Mock(side_effect=[first, second])
    monkeypatch.setattr(zzshare, "get_market_daily", fetch)
    facts, detail = zzshare.historical_execution_session(DAY, {"600001", "600002", "600003"})
    assert fetch.call_count == 2
    fetch.assert_called_with(DAY, adjust="raw", full_limit=True)
    assert set(facts) == {"600001", "600003"}
    assert detail["reason"] == "duplicate_provider_rows"
    assert detail["identical_rows_removed"] == 6000
    assert facts["600003"]["data_class"] == "reconstructed_history"


def page(rows, count=1, pages=1):
    return Mock(json=Mock(return_value={"success": True, "code": 0,
                                        "result": {"pages": pages, "count": count, "data": rows}}))


def distribution(code):
    return dict(SECURITY_CODE=code, EX_DIVIDEND_DATE=DAY, EQUITY_RECORD_DATE="2026-09-14",
                ASSIGN_PROGRESS="实施分配", PRETAX_BONUS_RMB=1.5, IT_RATIO=3)


@pytest.mark.parametrize("fault", ["short", "duplicate", "changed_count", "wrong_date", "ok"])
def test_action_window_requires_consistent_pages(monkeypatch, fault):
    from contextlib import nullcontext
    monkeypatch.setattr("data.provider_governor.provider_slot", lambda *args: nullcontext())
    rows = [distribution(str(600000+i)) for i in range(500)]
    last = distribution("600500")
    if fault == "wrong_date":
        last["EX_DIVIDEND_DATE"] = "2026-09-14"
    if fault == "duplicate":
        last = rows[0]
    fetch = Mock(side_effect=[page(rows, 501, 2), page([] if fault == "short" else [last],
                                                        502 if fault == "changed_count" else 501, 2)])
    monkeypatch.setattr(eastmoney._SESSION, "get", fetch)
    if fault == "ok":
        assert len(eastmoney.equity_action_rows("RPT_SHAREBONUS_DET", DAY, DAY)) == 501
    else:
        with pytest.raises(ValueError):
            eastmoney.equity_action_rows("RPT_SHAREBONUS_DET", DAY, DAY)


def test_discovery_is_idempotent_partial_and_does_not_overwrite_settlement_evidence(tmp_path, monkeypatch):
    store = ResearchStore(str(tmp_path / "test.db"), connect_fn=sqlite3.connect)
    repo = ReliabilityStore(store)
    key = DAY + ":600001"
    proof = repo.once("corporate_coverage", key, {"status": "fixture"})
    monkeypatch.delenv("TUSHARE_TOKEN", raising=False)
    monkeypatch.setattr(eastmoney, "equity_action_rows", Mock(side_effect=[
        [distribution("600001")], ValueError("unavailable"), [distribution("600001")], []]))
    result = refresh_corporate_evidence(store, ["600001", "600002"], day=DAY, now=NOW)
    assert result["scope"] == ["distributions"] and result["status"] == "partial"
    assert result["events"] == 1 and result["written"] == 2
    snapshot = distribution_snapshot(DAY, DAY)
    for expected in (1, 0):
        report = archive_distributions(store, {DAY: ["600001"]}, snapshot, observed_at=NOW)
        assert report["written"] == expected
    item = repo.get("corporate_discovery", key)
    assert item["revision"] == 2
    event, = item["events"]
    assert event["gross_cash_per_ten"] == 1.5 and event["transfer_shares_per_ten"] == 3
    assert "net_cash_per_share" not in event and "entitled_quantity" not in event
    assert not coverage_complete(item, symbol="600001", day=DAY, events=[])
    assert repo.get("corporate_coverage", key) == proof
    assert not repo.get("corporate_discovery", DAY + ":600002")["corporate_actions_complete"]


def test_queue_only_repairs_original_sessions_and_rechecks_failed_receipts(tmp_path):
    from application.settlement_evidence import SettlementEvidence
    from analysis.decision_evaluation import ExecutionRules
    from dataclasses import asdict

    store = ResearchStore(str(tmp_path / "test.db"), connect_fn=sqlite3.connect)
    archive = SettlementEvidence(store)
    with store.connect() as c:
        for d in (DAY, "2026-09-16", "2026-09-17"):
            c.execute("INSERT INTO research_trade_calendar VALUES (?,?,?)", (d, "fixture", d))
    archive.request(["600001", "600002"], DAY)
    archive.request(["600003"], "2026-09-16")
    archive.request(["600004"], "2026-09-17")
    archive.request(["600005"], "2026-09-13")
    fact = dict(trade_date=DAY, provider="fixture", adjustment="raw", close=10, open=10,
                volume=1000, limit_up=11, limit_down=9, execution_rules=asdict(ExecutionRules()))
    archive.record("600001", DAY, fact)
    archive.record_many({("600002", DAY): dict(fact, close=None)}, historical=True)
    archive.repo.enqueue("historical_execution", DAY + ":failed", {
        "trade_date": DAY, "last_outcome": {"missing": {"600002": ["close"]}}})
    fetch = Mock(return_value={})
    archive.recover_execution_queue("2026-09-16", acquire=fetch)
    fetch.assert_called_once_with(DAY, {"600002"})
    assert archive.facts(["600001"], DAY)[("600001", DAY)]["revision"] == 1
    assert archive.repo.work_status("execution") == {"complete": 1, "pending": 4}
    assert archive.repo.work_status("historical_execution") == {"pending": 1}
    archive.record_many({("600002", DAY): fact}, historical=True)
    result = archive.recover_execution_queue("2026-09-16", acquire=fetch)
    assert result == {"reconciled_batches": 1, "requested": 0}
    assert archive.repo.work_status("historical_execution") == {"complete": 1}
    assert archive.repo.work_status("execution") == {"complete": 2, "pending": 3}
    assert fetch.call_count == 1
    with store.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM research_model_portfolios").fetchone()[0] == 0


def test_record_date_quantity_is_simulated_evidence_only(tmp_path, monkeypatch):
    import json
    store = ResearchStore(str(tmp_path / "evidence.db"), connect_fn=sqlite3.connect)
    marks = [{"trade_date": day, "positions": {"600001": {"quantity": qty}},
              "data_class": "reconstructed_history"} for day, qty in [("2026-09-14", 200), (DAY, 400)]]
    ledger = json.dumps({"marks": marks})
    with store.connect() as c:
        c.execute("INSERT INTO research_model_portfolios VALUES (?,?,?)", ("simulation", ledger, NOW))
    monkeypatch.setattr(eastmoney, "equity_action_rows", Mock(side_effect=[[distribution("600001")], []]))
    snapshot = distribution_snapshot(DAY, DAY)
    archive_distributions(store, {DAY: {"600001"}}, snapshot, observed_at=NOW)
    receipt = ReliabilityStore(store).get("corporate_discovery", DAY + ":600001")
    event, = receipt["events"]
    proof, = receipt["record_date_positions"][event["event_id"]]
    assert proof["quantity"] == 200 and proof["data_class"] == "reconstructed_history"
    assert not receipt["corporate_actions_complete"]
    with store.connect() as c:
        assert c.execute("SELECT payload FROM research_model_portfolios").fetchone()[0] == ledger


def test_missing_old_batch_without_a_live_execution_ticket_can_be_recovered(tmp_path):
    from application.settlement_evidence import SettlementEvidence

    store = ResearchStore(str(tmp_path / "old-batch.db"), connect_fn=sqlite3.connect)
    archive = SettlementEvidence(store)
    with store.connect() as c:
        c.execute("INSERT INTO research_trade_calendar VALUES (?,?,?)", (DAY, "fixture", DAY))
    archive.repo.enqueue("historical_execution", DAY + ":failed", {
        "trade_date": DAY, "last_outcome": {"missing": {"600001": ["execution_fact"]}}})
    archive.request(["600002"], DAY)
    fetch = Mock(return_value={})
    archive.recover_execution_queue("2026-09-16", acquire=fetch)
    fetch.assert_called_once_with(DAY, {"600001", "600002"})
    assert archive.repo.work_status("historical_execution") == {"pending": 1}
