"""Public fund entry points on the same isolated ledger, with synthetic receipts."""

from unittest.mock import Mock

import pytest

from test_fund_upgrade import db as db, nav, row, date_from
from fund import fund_ledger as ledger, fund_service as service
from fund.fund_contracts import fingerprint
from fund.occurrence_actions import resolve
from webui import fund_routes, mobile_portfolio


def web_commit(rows):
    request = fund_routes.LedgerRequest(rows=rows)
    preview = fund_routes.ledger_preview(request)
    assert preview["ok"], preview
    request.expected_version = preview["data"]["version"]
    result = fund_routes.ledger_commit(request)
    assert result["ok"], result
    return result["data"]


def test_preview_version_binds_the_receipt_and_opening_balance(db):
    request = fund_routes.LedgerRequest(rows=[row(amount=100)])
    request.expected_version = fund_routes.ledger_preview(request)["data"]["version"]
    request.rows[0]["amount"] = 200
    assert not fund_routes.ledger_commit(request)["ok"]
    assert db.get_holdings() == []
    opening = {"code": "000001", "shares": 100, "cost_nav": 1, "as_of": "2026-01-01"}
    request = fund_routes.LedgerRequest(rows=[opening])
    request.expected_version = fund_routes.migration_preview(request)["data"]["version"]
    request.rows[0]["shares"] = 200
    assert not fund_routes.migration_commit(request)["ok"]
    with pytest.raises(ValueError, match="同一基金"):
        ledger.migration_preview([opening, {**opening, "code": "1", "account": "B"}])
    assert db.get_holdings() == []


def test_mobile_partial_confirmation_web_completion_and_reversal_touch_only_the_linked_plan(db):
    for code in ("000001", "000002"):
        db.add_plan(code, 100, anchor_date="2026-01-01", open_dates=["2026-01-05"])
    first, second = service.process_due_plans(date_from("2026-01-05"))
    key, other = first["occurrence_id"], second["occurrence_id"]
    assert db.get_holdings() == []
    trade = {"amount": "40", "nav": "1", "shares": "40", "fee": "0", "external_id": "a",
             "application_date": "2026-01-05", "nav_date": "2026-01-05",
             "confirmation_date": "2026-01-06", "settlement_date": "2026-01-05"}
    receipt = resolve(key, action="confirm", revision=fingerprint(first), trade=trade,
                      source_scope="fixture", request_key="dca_partial")
    assert receipt["status"] == "partial"
    completion = row(amount=60, occurrence_id=key, external_id="b", trade_date="2026-01-07")
    web_commit([completion])
    service.set_occurrence_status(other, "cancelled")
    assert service.pending_plans() == []
    reversal = row(txn_type="冲正", reverses=ledger.normalize(completion)["event_id"],
                   trade_date="2026-01-08", external_id="reversal")
    with pytest.raises(ValueError, match="冲正"):
        ledger.commit([{**reversal, "occurrence_id": other}])
    assert ledger.saved_item("occurrence", other)["status"] == "cancelled"
    assert service.pending_plans() == []
    web_commit([reversal])
    assert [(p["occurrence_id"], p["status"]) for p in service.pending_plans()] == [(key, "partial")]
    assert db.get_holdings()[0]["shares"] == 40


def test_occurrence_rules_also_apply_to_the_web_preview(db):
    db.add_plan("000001", 100, anchor_date="2026-01-01", open_dates=["2026-01-05"])
    key = service.process_due_plans(date_from("2026-01-05"))[0]["occurrence_id"]
    for invalid in (row(occurrence_id="missing"), row(occurrence_id=key, account="another"),
                    row(occurrence_id=key, amount=101), row(occurrence_id=key, trade_date="2026-01-04")):
        preview = fund_routes.ledger_preview(fund_routes.LedgerRequest(rows=[invalid]))
        assert not preview["ok"], invalid
    assert service.pending_plans()[0]["status"] == "pending"
    assert db.get_holdings() == []


def test_historical_marks_follow_confirmed_shares_and_settlement_dates(db, monkeypatch):
    monkeypatch.setattr(service, "now", lambda: "2026-01-07T18:00:00+08:00")
    monkeypatch.setattr(fund_routes, "_nav_progress", lambda _: None)
    series = nav([1., 1.1, 1.2], dates=["2026-01-05", "2026-01-06", "2026-01-07"])
    series.attrs.update(actions_status="ready", unit_nav_kind="confirmed")
    db.save_nav("000001", series)
    web_commit([row(amount=101, fee=1, account="A"), row(amount=50, account="B")])
    web_commit([row(txn_type="赎回", account="A", trade_date="2026-01-07", nav=1.2,
                    amount=119, shares=100, fee=1, settlement_date="2026-01-09")])
    before = service.holdings_snapshot("2026-01-06")
    assert service.holdings_snapshot("2026-01-05T16:00:00Z")["as_of"] == "2026-01-06"
    assert (before["holdings"][0]["shares"], before["holdings"][0]["cost"]) == (150, 151)
    assert (before["total_mv"], before["confirmed_daily_pnl"]) == (165, 15)
    assert before["investor_performance"]["net_profit"] == 14
    assert not ledger.read(as_of="2026-01-07")["transactions"][-1]["settled"]
    assert ledger.read(as_of="2026-01-09")["transactions"][-1]["settled"]
    current = fund_routes.workspace()["data"]["overview"]
    mobile = mobile_portfolio.funds()
    assert (current["total_mv"], current["confirmed_daily_pnl"]) == (60, 14)
    assert current["investor_performance"]["net_profit"] == 28
    assert (mobile["total_mv"], mobile["confirmed_daily_pnl"]) == (60, 14)
    assert mobile_portfolio.fund_history("000001")["transactions"][0]["amount"] == 119


def test_single_trade_receipts_report_trade_shares_separately_from_position(db):
    from webui.api_server import FundTxnReq, fund_add_transaction, fund_transactions

    web_commit([row()])
    receipt = fund_add_transaction(FundTxnReq(
        code="000001", txn_type="赎回", nav=1.2, shares=40, fee=1, trade_date="2026-01-06"
    ))["data"]
    latest = fund_transactions("000001", recent=1)["data"][0]
    for item in (latest, receipt):
        assert (item["shares"], item["amount"], item["pos_shares"]) == (40, 47, 60)
    assert db.get_holdings()[0]["shares"] == 60


def test_unverified_legacy_holdings_cannot_be_counted_as_investment_profit(db):
    web_commit([row()])
    db.upsert_holding("000002", name="旧持仓", shares=100, cost_nav=1, note="待核对")
    for code in ("000001", "000002"):
        db.save_nav(code, nav([1.1], dates=[service.now()[:10]]))
    current = service.holdings_snapshot()
    assert current["total_mv"] == 220
    assert current["investor_performance"]["status"] == "partial"
    assert current["holdings"][1]["unknown_cost_history"]
    assert current["holdings"][1]["note"] == "待核对"
    with pytest.raises(ValueError, match="期初余额"):
        service.holdings_snapshot("2026-01-06")


def test_no_nav_scan_before_first_confirmation_or_after_full_redemption(db, monkeypatch):
    web_commit([row(), row(txn_type="赎回", trade_date="2026-01-06", shares=100)])
    assert service.holdings_snapshot("2026-01-06")["holdings"][0]["shares"] == 0
    monkeypatch.setattr(db, "get_nav_pairs", lambda *a, **kw: pytest.fail("unexpected NAV lookup"))
    for cutoff in ("2026-01-04", "2026-01-07"):
        assert service.holdings_snapshot(cutoff)["holdings"] == []


def test_fifo_partial_redemptions_after_split_retain_only_open_lots(db):
    opening = [{"code": "000001", "shares": 10, "cost_nav": 1, "as_of": "2026-01-01"}]
    ledger.migrate(opening, ledger.migration_preview(opening)["version"])
    result = web_commit([
        row(nav=2, amount=20), row(txn_type="拆分", ratio=2),
        row(txn_type="赎回", amount=None, shares=22, nav=1.2),
        row(txn_type="赎回", amount=None, shares=3, nav=1.3),
    ])
    position = result["positions"][0]
    assert (position["shares"], position["cost"]) == (15, 15)
    assert len(position["lots"]) == 1
    assert float(position["lots"][0]["shares"]) == 15
    assert position["lots"][0]["event_id"] == result["transactions"][0]["event_id"]


def test_only_linked_occurrences_are_read_once_per_batch(db):
    for code in ("000001", "000002"):
        db.add_plan(code, 100, anchor_date="2026-01-01", open_dates=["2026-01-05"])
    items = service.process_due_plans(date_from("2026-01-05"))
    with ledger.transaction(True) as cur:
        traced = Mock(wraps=cur)
        ledger.commit_in_transaction(traced, [
            row(code=item["code"], occurrence_id=item["occurrence_id"]) for item in items
        ])
        reads = [call.args for call in traced.execute.call_args_list if "FROM fund_workspace" in call.args[0]]
        assert len(reads) == 1 and set(reads[0][1]) == {item["occurrence_id"] for item in items}
        traced.reset_mock()
        ledger.commit_in_transaction(traced, [row(amount=25)])
        assert not any("FROM fund_workspace" in call.args[0] for call in traced.execute.call_args_list)
