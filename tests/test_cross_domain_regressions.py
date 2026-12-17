from fund.fund_contracts import daily_result, plan_currency
from fund.occurrence_actions import actions_for
from application.account_reconciliation import AccountReconciliation


def test_reinvested_income_only_counts_unbooked_distribution_by_account():
    day = "2026-12-15"
    info = dict(nav_date=day, prev_nav=1.1, unit_nav=1, cash_dividend=.1)
    row = dict(txn_type="红利再投", account="a", delta_shares=10, amount=10)
    assert daily_result(dict(shares=110), info, day, [row])["today_pnl"] == 0
    accounts = [dict(account="a", shares=110), dict(account="b", shares=50)]
    assert daily_result(dict(shares=160), info, day, [row], positions=accounts)["today_pnl"] == 0
    assert daily_result(dict(shares=110), info, day, [dict(row, nav_date="2026-12-14")])["today_pnl"] is None
    info.update(unit_nav_kind="accounting_reference", prev_nav=1, income_per_10000=1)
    carry = dict(txn_type="收益结转", delta_shares=.01, amount=.01)
    assert daily_result(dict(shares=100.01), info, day, [carry])["today_pnl"] == .01


def test_invalid_occurrence_currency_cannot_confirm():
    item = dict(status="pending", currency="??", execution_date="2026-12-15")
    assert actions_for(item, "2026-12-15") == ["skip"]
    assert plan_currency("usd") == "USD"
    assert plan_currency(None) == "CNY"


def test_cash_uses_business_date_even_after_large_backfill():
    class Facts:
        def list(self, kind, *, owner, limit):
            rows = [dict(kind="fee", amount="1", currency="CNY", date="2026-12-01")] * 2000
            rows.append(dict(kind="cash_balance", amount="50.00", currency="CNY", date="2026-12-15"))
            return rows[:limit]
    service = AccountReconciliation.__new__(AccountReconciliation)
    service.repo = Facts()
    assert service.mobile_cash(owner="test", through="2026-12-15")["as_of"] == "2026-12-15"
