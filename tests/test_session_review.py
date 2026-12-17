from datetime import datetime
from unittest.mock import patch

from application.market_prices import market_session


def test_shanghai_sessions_use_instants_and_independent_calendar():
    day = "2026-12-17"
    for clock, expected in [("01:14","pre_open"), ("01:15","trading"), ("01:25","break"),
                            ("01:30","trading"), ("03:30","break"), ("05:00","trading"),
                            ("06:53","trading"), ("06:57","trading"), ("07:00","closed")]:
        now = datetime.fromisoformat(day + "T" + clock + ":00+00:00")
        assert market_session(now, day)[0] == expected
    assert market_session(now, None)[0] == "unknown"
    assert market_session(now, "2026-12-16")[0] == "closed"


def test_overview_replays_1453_in_utc_host():
    import application.services as service
    with patch.object(service, "datetime", wraps=datetime) as clock, patch(
        "data.research_store.ResearchStore.expected_market_as_of", return_value="2026-12-17"
    ), patch("datahub.indices", return_value=[]):
        clock.now.side_effect = lambda tz=None: datetime.fromisoformat("2026-12-17T06:53:00+00:00").astimezone(tz)
        result = service.MarketOverviewService().read()["data"]
        assert result["market_session"] == "trading"
        assert result["session_as_of"] == "2026-12-17T14:53:00+08:00"


def test_missing_fund_source_does_not_count_possible_duplicate():
    from webui.mobile_assets import combined_overview
    with patch("webui.mobile_assets._cash", return_value={}):
        result = combined_overview(lambda: {"holdings": [dict(code="510001",mv=10),dict(code="000001",mv=2)]},
                                   lambda: {} )
    assert result["components"][0]["status"] == "partial"
    assert result["known_total"] == "2.00"


def test_missing_fee_never_assumed_zero_on_sell():
    from portfolio.realized_pnl import realized_profit
    row = dict(trade_type="卖出", price=2, quantity=10, commission=0, pos_cost_price=1)
    assert realized_profit(row) is None
    assert realized_profit(dict(row, tax=0)) == 10


def test_history_applies_cutoff_before_page_limit():
    from datetime import date
    from webui.mobile_portfolio import fund_history
    rows = [dict(trade_date="2026-01-05")] + [dict(trade_date="2026-02-05")]*101
    with patch("fund_db.get_transactions", return_value=rows), patch("fund_db.recorded_nav_history", return_value=[]), \
            patch("fund.fund_ledger.saved_item", return_value={}):
        result = fund_history("000001", date(2026, 1, 5))
        assert result["transaction_count"] == 1
        assert result["transactions"][0]["trade_date"] == "2026-01-05"


def test_retry_keeps_later_dates_for_same_fund_and_preserves_next():
    import portfolio.daily_pnl as daily
    days = [dict(date="2026-12-0"+n, status="awaiting_evidence",
                 gaps=[dict(code="000001", reason="missing_nav")]) for n in "123"]
    old = [dict(code="000001",date=row["date"]) for row in days[:2]]
    with patch.object(daily, "_fund_review", return_value=dict(days=days,updated={})), patch.object(daily, "_conn"), \
            patch.object(daily, "_retry_state", return_value=dict(offset=1,pending=old)), patch("fund.fund_ledger._save") as save:
        daily.reconcile_fund_pnl("2026-12-04")
        assert [e["date"][-1] for e in save.call_args.args[-1]["pending"]] == ["2","1","3"]


def test_undisclosed_exit_is_not_an_active_position():
    from webui.mobile_portfolio import funds
    row = dict(code="510001", shares=0, nav_date=None, today_pnl=None)
    with patch("webui.mobile_portfolio.existing_fund_storage"), patch(
        "fund.fund_service.holdings_snapshot", return_value=dict(holdings=[row], fresh_count=0)
    ):
        result = funds()
    assert result["holdings"] == [] and result["total_count"] == 0
    assert result["exited"][0]["exited"] is True
    assert (result["daily_pnl_count"], result["daily_pnl_position_count"]) == (0, 1)
    from webui.mobile_assets import combined_overview
    with patch("webui.mobile_assets._cash", return_value={}):
        result = combined_overview(lambda: {"holdings": []}, lambda: {"holdings": [row]})
    assert result["components"][1]["daily_pnl_position_count"] == 1


def test_prior_close_cash_events_do_not_change_balance_cutoff():
    from webui.mobile_assets import _cash
    for instant, inclusive in [("2026-12-21T09:14", False), ("2026-12-19T12:00", True)]:
        today = instant[:10]
        with patch("webui.mobile_assets.datetime", wraps=datetime) as clock, patch(
            "data.research_store.ResearchStore.expected_market_as_of", return_value="2026-12-18"
        ) as calendar, patch("application.account_reconciliation.AccountReconciliation.mobile_cash", return_value={}) as cash:
            clock.now.return_value = datetime.fromisoformat(instant + ":00+08:00")
            _cash(today)
            calendar.assert_called_once_with(today, inclusive=inclusive)
            assert cash.call_args.kwargs["through"] == today
            assert cash.call_args.kwargs["event_date"] == "2026-12-18"


def test_buy_tax_exception_requires_a_share_and_explicit_commission():
    from portfolio.realized_pnl import trade_fees
    row = dict(code="600000", trade_type="买入", commission="1.5")
    assert trade_fees(row) == 1.5
    assert trade_fees(dict(row, commission=None)) is None
    assert trade_fees(dict(row, code="510001")) is None
    assert trade_fees(dict(row, trade_type="卖出")) is None


def test_account_views_do_not_limit_confirmations_or_previews():
    from unittest.mock import MagicMock
    from application.account_reconciliation import AccountReconciliation
    store = MagicMock()
    cur = store.connect.return_value.cursor.return_value
    cur.fetchall.return_value = []
    result = AccountReconciliation(store).view(owner="example")
    assert result["pending_previews"] == []
    assert len(cur.execute.call_args_list) == 3
    for call in cur.execute.call_args_list:
        assert "LIMIT" not in call.args[0]
        assert call.args[1][1] == "example"
