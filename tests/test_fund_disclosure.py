"""Only share-specific, dated NAV evidence can unlock a previously unknown return."""
import sqlite3
from unittest.mock import Mock

import pytest
import _bootstrap
import fund_db
from core import db_compat
from data.sources import eastmoney
from fund import fund_ledger
from fund.fund_contracts import daily_result
from fund.nav_disclosure import absence, progress
from jobs.task_health import task_issues, summarize_task_health

CODE = "968103"
DAY = "2026-01-09"
PRIOR = "2026-01-08"


def hk_frame(monkeypatch, *, update=None, code=CODE, name="汇丰亚洲债券BC类-人民币"):
    share = dict(FCODE=code, HKFCODE="1002200697", CURRENCY="人民币", SHORTNAME=name)
    row = dict(share, PDATE=DAY, NAV=9.25, ACCNAV="", NAVCHG=-0.0321, NAVCHGRT=-0.3458, BONUS="")
    rows = [{**row, **(update or {})}, dict(row, PDATE=PRIOR, NAV=9.2821)]
    monkeypatch.setattr(eastmoney.C, "http_get_json", Mock(side_effect=[{"Data": [share]}, {"Data": rows}]))
    return eastmoney.recent_hk_nav(code)


def test_accumulation_proof_is_dated_persistent_and_bound_to_the_actual_pair(tmp_path, monkeypatch):
    path = tmp_path / "nav.db"
    monkeypatch.setattr(fund_db, "is_postgres", lambda: False)
    monkeypatch.setattr(fund_db, "_conn", lambda: sqlite3.connect(path))
    sql = db_compat.upsert_sql
    monkeypatch.setattr(db_compat, "upsert_sql", lambda *args: (sql(*args)[0].replace("%s", "?"), args[-1]))
    with sqlite3.connect(path) as conn:
        fund_ledger.create_schema(conn.cursor())
        conn.execute("CREATE TABLE fund_nav (code,nav_date,unit_nav,acc_nav,daily_return,PRIMARY KEY(code,nav_date))")
    frame = hk_frame(monkeypatch)
    assert set(frame.attrs["dated_actions"]) == {DAY}
    assert fund_db.save_nav(CODE, frame, refresh_through=DAY) == 2
    assert fund_db.save_nav(CODE, frame, refresh_through=DAY) == 0
    pairs = fund_db.nav_pairs_by_date({DAY: [CODE], PRIOR: [CODE]})
    assert pairs[PRIOR][CODE]["actions_status"] == "unknown"
    holding = {"shares": 100}
    assert daily_result(holding, pairs[DAY][CODE], DAY)["today_pnl"] == -3.21
    assert daily_result(holding, pairs[DAY][CODE], "2026-01-12")["today_pnl"] is None
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE fund_nav SET unit_nav=9 WHERE nav_date=?", (PRIOR,))
    assert fund_db.get_nav_pairs([CODE])[CODE]["actions_status"] == "unknown"
    fund_db.save_nav(CODE, hk_frame(monkeypatch, update={"BONUS": "1"}), refresh_through=DAY)
    assert fund_db.get_nav_pairs([CODE])[CODE]["actions_status"] == "unknown"


@pytest.mark.parametrize("changes", [{"BONUS": "0.25"}, {"BONUS": None}, {"NAVCHG": None},
    {"NAVCHGRT": -0.3000}, {"NAVCHG": 0.0321}, {"NAVCHGRT": "NaN"},
    {"NAV": 4.64105, "NAVCHG": -4.64105, "NAVCHGRT": -50}])
def test_ambiguous_actions_remain_unknown(monkeypatch, changes):
    assert not hk_frame(monkeypatch, update=changes).attrs["dated_actions"]


def test_distributing_class_and_wrong_currency_never_inherit_bc_rules(monkeypatch):
    assert not hk_frame(monkeypatch, code="968104").attrs["dated_actions"]
    assert not hk_frame(monkeypatch, name="其他类别").attrs["dated_actions"]
    assert hk_frame(monkeypatch, update={"CURRENCY": "美元"}).empty


def test_disclosure_windows_count_open_sessions_not_weekends():
    profile = {"ftype": "指数型-海外股票"}
    prior = [DAY, PRIOR, "2026-01-07", "2026-01-06"]
    monday, tuesday, wednesday = "2026-01-12", "2026-01-13", "2026-01-14"
    assert absence(CODE, {}, PRIOR, DAY, "2026-01-11", prior) == "overseas_pending"
    assert absence(CODE, {}, PRIOR, DAY, tuesday, [tuesday, monday, *prior[:2]]) == "nav_overdue"
    assert absence("000001", profile, PRIOR, DAY, tuesday, [tuesday, monday, *prior[:2]]) == "overseas_pending"
    assert absence("000001", profile, PRIOR, wednesday, wednesday, [wednesday, tuesday, monday, DAY]) == "nav_overdue"
    assert absence("000001", profile, monday, DAY, monday, [monday, *prior]) == "nav_anomaly"
    assert absence("000001", profile, PRIOR, DAY, DAY, []) == "calendar_unknown"
    assert absence("000001", {}, PRIOR, DAY, "2026-01-11", prior) != "overseas_pending"


def test_display_keeps_unavailable_and_overdue_separate(monkeypatch):
    monkeypatch.setattr("fund.nav_disclosure.recent_sessions", lambda *a: [DAY, PRIOR, "2026-01-07", "2026-01-06"])
    monkeypatch.setattr("data.research_store.ResearchStore", lambda **kw: None)
    monkeypatch.setattr(fund_ledger, "saved_item", lambda *args: {"source_gaps": {"000001": "source_unavailable"}})
    rows = [dict(code=c, nav_date=d, state="pending_disclosure", profile={"ftype": "QDII"}) for c, d in
            [(CODE, PRIOR), ("000001", PRIOR), ("000002", "2025-12-31"), ("000003", DAY)]]
    result = progress({"as_of": "2026-01-10", "holdings": rows})
    assert result["covered"] == 1 and result["pending"] == 3
    assert [r.get("nav_status") for r in rows] == ["overseas_pending", "source_unavailable", "nav_overdue", None]
    assert [r["state"] for r in rows[:3]] == ["pending_disclosure", "error", "stale"]


def test_waiting_only_is_informational_but_mixed_failure_is_visible():
    run = {"status": "partial", "started_at": DAY, "error": f"target={DAY} fresh=2/3 overseas_pending=1"}
    tasks = [{"name": "fund_nav_backfill", "enabled": True, "last_run": run}]
    assert summarize_task_health(tasks)["failed_count"] == 0
    assert "正常待披露" in task_issues(tasks)[0]["title"] and run["status"] == "partial"
    for extra in (" source_unavailable=1", " nav_anomaly=1", " notification_failed", " fund_weekly_review=partial"):
        tasks[0]["last_run"] = {**run, "error": run["error"] + extra}
        assert summarize_task_health(tasks)["failed_count"] == 1


def test_gap_report_preserves_missing_reason_and_exposes_provider_status(monkeypatch):
    from portfolio import daily_pnl
    from fund import nav_disclosure
    rows = [{"code": code, "reason": "nav_date_mismatch", "nav_date": PRIOR} for code in (CODE, "000001")]
    monkeypatch.setattr(daily_pnl, "_fund_review", lambda *a, **kw: {"days": [{"date": DAY, "gaps": rows}]})
    monkeypatch.setattr(daily_pnl, "_conn", Mock())
    monkeypatch.setattr(daily_pnl, "_retry_state", lambda cur: {})
    monkeypatch.setattr("data.research_store.ResearchStore", lambda **kw: None)
    monkeypatch.setattr(nav_disclosure, "recent_sessions", lambda *a: [DAY, PRIOR])
    monkeypatch.setattr(fund_ledger, "list_saved", lambda kind: [] if kind == "profile" else [
        {"target": DAY, "source_gaps": {"000001": "source_unavailable"}}])
    gaps = daily_pnl.fund_gap_report()["days"][0]["gaps"]
    assert all(g["reason"] == "nav_date_mismatch" for g in gaps)
    assert [g["nav_status"] for g in gaps] == ["overseas_pending", "source_unavailable"]


def test_hsbc_holiday_changes_only_disclosure_age_and_keeps_mainland_target():
    from fund.nav_disclosure import recent_sessions

    days = [f"2026-12-{day}" for day in (25, 24, 23, 22, 21)]
    store = Mock()
    store.calendar_consensus.side_effect = lambda day, inclusive: {
        "ready": day >= days[-1], "latest_confirmed_open_date": min(day, days[0])}
    sessions = recent_sessions(store, "2026-12-26")
    assert sessions == days
    for target in days[:2]:
        assert absence(CODE, {}, days[2], target, "2026-12-26", sessions) == "overseas_pending"
        # 24 日为半日市。22 日后仍无披露的旧缺口不能因此延长。
        assert absence(CODE, {}, days[3], target, "2026-12-26", sessions) == "nav_overdue"
    assert absence("000043", {"ftype": "QDII"}, days[3], days[0], "2026-12-26", sessions) == "nav_overdue"
    assert absence(CODE, {}, days[2], days[1], "2026-12-28", ["2026-12-28", *days[:4]]) == "overseas_pending"
    assert absence(CODE, {}, days[2], days[1], "2026-12-29", ["2026-12-29", "2026-12-28", *days[:3]]) == "nav_overdue"


def test_hsbc_holiday_does_not_override_missing_calendar_or_real_nav():
    sessions = ["2027-12-27", "2027-12-24", "2027-12-23", "2027-12-22"]
    assert absence(CODE, {}, sessions[1], sessions[0], sessions[0], sessions) == "overseas_pending"
    assert absence(CODE, {}, sessions[2], sessions[0], sessions[0], sessions[:2]) == "calendar_unknown"
    assert absence(CODE, {}, sessions[0], sessions[1], sessions[0], sessions) == "nav_anomaly"


def test_interrupted_calendar_cannot_prove_overdue_across_easter_closures():
    sessions = ["2026-04-08", "2026-04-07", "2026-04-03", "2026-04-02"]
    assert absence(CODE, {}, "2026-03-31", "2026-04-01", sessions[0], sessions) == "calendar_unknown"
