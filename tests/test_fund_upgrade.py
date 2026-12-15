"""Fund v2 acceptance tests: independent cash arithmetic and transactional replays."""

import concurrent.futures
import os
from pathlib import Path
import sqlite3
import uuid
from unittest.mock import Mock

import numpy as np
import pandas as pd
import pytest
import _bootstrap  # noqa: F401 - initialize project imports
import fund_db
import fund_data
import fund_dca
import fund_analysis
import fund_metrics
from fund import (
    fund_contracts as contracts,
    fund_ledger as ledger,
    fund_service as service,
)
from fund.fund_calendar import executions
from fund.fund_returns import return_frame


def test_purchase_accepts_exact_hundredth_share_truncation():
    receipt = {
        "code": "000001", "txn_type": "定投", "trade_date": "2024-01-02",
        "amount": "1000.00", "nav": "6.50", "shares": "153.84", "fee": "0",
    }
    trade = ledger.normalize(receipt)
    assert contracts.decimal(trade["amount"]) == contracts.decimal("1000.00")
    assert contracts.decimal(trade["shares"], "0.0001") == contracts.decimal("153.84", "0.0001")
    with pytest.raises(ValueError, match="金额、份额、净值及费用不一致"):
        ledger.normalize({**receipt, "shares": "153.83"})


@pytest.fixture(params=["sqlite", "postgres"])
def db(request, tmp_path, monkeypatch):
    if request.param == "sqlite":
        path = tmp_path / "fund.db"
        monkeypatch.setattr(fund_db, "is_postgres", lambda: False)
        monkeypatch.setattr(fund_db, "_conn", lambda: sqlite3.connect(path, timeout=20))
        import core.db_compat as compat

        original = compat.upsert_sql
        monkeypatch.setattr(
            compat,
            "upsert_sql",
            lambda *a: (original(*a)[0].replace("%s", "?"), original(*a)[1]),
        )
    else:
        dsn = os.environ.get("FUND_TEST_PG_DSN")
        if not dsn:
            pytest.skip("Set FUND_TEST_PG_DSN to an isolated test database")
        import psycopg2
        from core.db_compat import _PGConnection

        schema = "test_fund_" + uuid.uuid4().hex
        admin = psycopg2.connect(dsn)
        admin.autocommit = True
        with admin.cursor() as cur:
            cur.execute("CREATE SCHEMA " + schema)

        def connect():
            wrapped = _PGConnection.__new__(_PGConnection)
            wrapped._conn = psycopg2.connect(dsn)
            with wrapped._conn.cursor() as cur:
                cur.execute("SET search_path TO " + schema)
            return wrapped

        monkeypatch.setattr(fund_db, "is_postgres", lambda: True)
        monkeypatch.setattr(fund_db, "_conn", connect)
    fund_db.init_db()
    monkeypatch.setattr(fund_data, "fund_name", lambda c: "测试混合")
    monkeypatch.setattr(fund_data, "fund_type", lambda c: "混合型")
    yield fund_db
    if request.param == "postgres":
        with admin.cursor() as cur:
            cur.execute("DROP SCHEMA " + schema + " CASCADE")
        admin.close()


def row(code="000001", **values):
    return {
        "code": code,
        "txn_type": "申购",
        "nav": 1.0,
        "amount": 100.0,
        "trade_date": "2026-01-05",
        **values,
    }


def nav(values, dates=None, **columns):
    f = pd.DataFrame(
        {
            "date": pd.to_datetime(
                dates or pd.date_range("2026-01-01", periods=len(values), freq="MS")
            ),
            "unit_nav": values,
            **columns,
        }
    )
    return f


def test_mobile_confirmation_serializes_concurrent_retries(db):
    from fund.occurrence_actions import resolve

    identity = "a" * 64
    item = {"occurrence_id": identity, "status": "pending", "code": "000091", "execution_date": "2024-01-02", "amount": "100"}
    ledger.save("occurrence", identity, item)
    trade = {"amount": "100", "nav": "2", "shares": "50", "fee": "0",
             "application_date": "2024-01-02", "nav_date": "2024-01-02",
             "confirmation_date": "2024-01-03", "settlement_date": "2024-01-02"}

    def submit(_):
        return resolve(identity, action="confirm", revision=contracts.fingerprint(item),
                       trade=trade, source_scope="portfolio-test", request_key="dca_fixture")

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as callers:
        results = list(callers.map(submit, range(2)))
    assert results[0] == results[1] == {"occurrence_id": identity, "status": "confirmed", "confirmed_amount": "100.00"}
    assert len(ledger.read(["000091"])["transactions"]) == 1


def test_dividend_split_returns_and_contribution_drawdown():
    f = nav([1.0, 0.9], cash_dividend=[0.0, 0.1])
    assert fund_metrics.evaluate(f)["total_return"] == pytest.approx(0.0)
    assert fund_metrics.evaluate(nav([1.0, 0.5], split_ratio=[1, 2]))[
        "total_return"
    ] == pytest.approx(0.0)
    r = fund_dca.dca_backtest(nav([1.0, 0.5]), 100, fee_rate=0)
    assert r["final_value"] == 150
    assert r["max_drawdown"] == pytest.approx(0.5)
    assert r["total_invested"] == 200
    assert r["annualized_irr"] < 0


def test_comparison_uses_actual_shared_dates_and_skips_invalid_history(monkeypatch):
    dates = pd.bdate_range("2024-01-01", periods=40)
    frame = nav(np.linspace(1, 2, 40), dates=list(dates), cash_dividend=0.)
    frames = {
        "000001": frame.drop([1, 39]),
        "000002": frame.drop([0, 38]),
        "000003": pd.concat([frame, frame.iloc[[0]]]),
        "000004": frame.assign(split_ratio=0.),
    }
    monkeypatch.setattr(fund_data, "get_nav_history", frames.get)
    monkeypatch.setattr(fund_data, "fund_name", lambda c: c)
    comparison = fund_analysis.compare_funds(frames)
    start, end = dates[2], dates[37]
    assert comparison["skipped"] == ["000003", "000004"]
    assert comparison["common_observations"] == 36
    assert comparison["common_start"] == str(start.date())
    assert comparison["common_end"] == str(end.date())
    assert comparison["n_days"] == (end - start).days
    assert len(comparison["funds"]) == 2
    for item in comparison["funds"]:
        assert item["curve"][0]["date"] == comparison["common_start"]
        assert item["curve"][-1]["date"] == comparison["common_end"]


def test_score_uses_one_total_return_series_per_input(monkeypatch):
    from fund import fund_returns

    dates = list(pd.bdate_range("2023-01-02", periods=320))
    frame = nav(np.linspace(1, 1.5, 320), dates=dates, cash_dividend=0.)
    benchmark = nav(np.linspace(1, 1.25, 320), dates=dates, cash_dividend=0.)
    profile = contracts.product("000001", "指数", benchmark="000002", currency="CNY")
    expected_metrics = fund_metrics.evaluate(frame)
    spy = Mock(wraps=return_frame)
    monkeypatch.setattr(fund_returns, "return_frame", spy)
    result = fund_analysis.score_fund("000001", frame, profile=profile, benchmark_df=benchmark)
    assert result["status"] == "ready"
    assert result["metrics"] == expected_metrics
    assert result["benchmark_metrics"]["total_excess"] == pytest.approx(0.25)
    assert result["rolling"]["60"] == {"observations": 260, "positive_rate": 1.}
    assert spy.call_count == 2


def test_money_fund_uses_latest_dated_income_and_preserves_missing_values():
    frame = nav([1., 1.], dates=["2024-01-02", "2024-01-01"],
                income_per_10000=[0.6, 0.5], yield_7d=[None, 1.8])
    profile = contracts.product("000001", "货币")
    result = fund_analysis.score_fund("000001", frame, profile=profile)
    assert result["income"] == {"date": "2024-01-02", "per_10000": 0.6, "yield_7d": None}
    frame.loc[0, "income_per_10000"] = None
    result = fund_analysis.score_fund("000001", frame, profile=profile)
    assert result["status"] == "partial"
    assert result["income"]["per_10000"] is None


def test_plan_calendar_holidays_cross_year_and_month_end():
    rows = executions(
        "2026-01-01",
        "2026-02-20",
        ["2026-01-05", "2026-01-28", "2026-02-02", "2026-02-20"],
        "monthly",
        28,
    )
    assert rows == [{"scheduled_date": "2026-01-28", "execution_date": "2026-01-28"}]
    rows = executions(
        "2026-10-05",
        "2026-10-19",
        ["2026-10-09", "2026-10-12", "2026-10-19"],
        "biweekly",
        1,
        "2026-10-05",
    )
    assert [r["execution_date"] for r in rows] == ["2026-10-09", "2026-10-19"]
    assert not fund_dca.is_due(
        {"period": "biweekly", "day_of": 1}, pd.Timestamp("2026-10-12"), []
    )
    with pytest.raises(ValueError):
        executions("2026-01-01", "2026-01-31", [], "biweekly", 1)


def test_signal_budget_and_frozen_hash():
    f = nav([1, 0.5, 0.75, 1.1])
    r = fund_dca.dca_backtest(
        f,
        100,
        fee_rate=0,
        strategy="price_position",
        total_budget=250,
        max_period_amount=120,
    )
    assert r["total_invested"] == 250
    assert r["highest_investment"] <= 120
    assert all(x["cash"] >= -0.01 for x in r["equity_curve"])
    assert (
        r["experiment_id"]
        == fund_dca.dca_backtest(
            f,
            100,
            fee_rate=0,
            strategy="price_position",
            total_budget=250,
            max_period_amount=120,
        )["experiment_id"]
    )
    assert (
        fund_dca.dca_backtest(f, 100, strategy="valuation")["status"] == "unsupported"
    )
    estimates = pd.DataFrame(
        {"known_at": ["2026-01-01T16:00:00+08:00"], "percentile": [10]}
    )
    assert (
        fund_dca.dca_backtest(f, 100, strategy="valuation", valuation_series=estimates)[
            "status"
        ]
        == "partial"
    )
    f.attrs["quality"] = {"status": "partial", "reasons": ["pagination_no_progress"]}
    assert fund_dca.dca_backtest(f, 100)["status"] == "partial"


def test_old_fees_validation_fifo_and_redemption(db):
    result = ledger.commit([row(amount=101.0, fee=1.0)])
    assert result["positions"][0]["shares"] == 100
    assert result["positions"][0]["cost"] == 101
    assert ledger.commit([row(amount=101.0, fee=1.0)])["skipped"] == 1
    result = ledger.commit([row(nav=2.0, amount=100.0, trade_date="2026-02-01")])
    assert result["positions"][0]["shares"] == 150
    result = ledger.commit(
        [
            row(
                txn_type="赎回",
                nav=2,
                amount=None,
                shares=110.0,
                fee=1.0,
                trade_date="2026-03-01",
            )
        ]
    )
    assert result["positions"][0]["shares"] == 40
    assert (
        result["positions"][0]["cost"] == 80
    )  # first 100 and then 10 shares removed FIFO
    with pytest.raises(ValueError):
        ledger.commit(
            [row(txn_type="赎回", shares=41, amount=None, trade_date="2026-04-01")]
        )
    with pytest.raises(ValueError):
        ledger.commit([row(txn_type="任意类型")])
    assert ledger.read()["positions"][0]["shares"] == 40


def test_accounts_channels_conflicts_concurrent_idempotency(db):
    rows = [
        row(account="A", channel="x", external_id="t1"),
        row(account="A", channel="y", external_id="t1"),
        row(account="B", channel="x", external_id="t1"),
    ]
    ledger.commit(rows)
    assert (
        len(ledger.read()["positions"]) == 4
    )  # zero default opening plus three accounts
    with pytest.raises(ValueError):
        ledger.commit([dict(rows[0], amount=101)])
    item = row(code="000002", external_id="concurrent")
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: ledger.commit([item]), range(4)))
    assert sum(r["imported"] for r in results) == 1
    assert fund_db.get_holdings()[-1]["shares"] == 100


def test_atomic_batch_preview_conflict_and_backfill(db):
    preview = ledger.preview([row()])
    ledger.commit([row(code="000002")])
    assert (
        ledger.commit([row()], preview["version"])["imported"] == 1
    )  # unrelated code does not invalidate preview
    preview = ledger.preview([row(nav=2, amount=100, trade_date="2026-03-01")])
    ledger.commit([row(nav=1.5, trade_date="2026-02-01")])
    with pytest.raises(ValueError):
        ledger.commit(
            [row(nav=2, amount=100, trade_date="2026-03-01")], preview["version"]
        )
    before = ledger.read()
    with pytest.raises(ValueError):
        ledger.commit(
            [row(code="000003"), row(txn_type="赎回", shares=999, amount=None)]
        )
    assert ledger.read() == before
    ledger.commit([row(nav=0.5, trade_date="2026-01-01")])
    assert ledger.read()["positions"][0]["shares"] == pytest.approx(366.6667)


def test_reversal_replay_preserves_original_and_catches_negative_history(db):
    item = row(external_id="buy")
    ledger.commit([item])
    original = ledger.normalize(item)["event_id"]
    ledger.commit(
        [
            row(
                txn_type="冲正",
                reverses=original,
                external_id="reverse",
                trade_date="2026-01-06",
            )
        ]
    )
    assert ledger.read()["positions"][0]["shares"] == 0
    with ledger.transaction() as cur:
        cur.execute("SELECT COUNT(*) FROM fund_ledger_events")
        assert cur.fetchone()[0] == 2
    with pytest.raises(ValueError):
        ledger.commit([row(txn_type="冲正", reverses=original, external_id="reverse2")])


def test_migration_and_legacy_boundary(db):
    fund_db.upsert_holding("000001", shares=100, cost_nav=1)
    with pytest.raises(ValueError):
        ledger.commit([row()])
    opening = [{"code": "000001", "shares": 100, "cost_nav": 1, "as_of": "2026-01-01"}]
    p = ledger.migration_preview(opening)
    ledger.migrate(opening, p["version"])
    ledger.commit([row()])
    assert fund_db.get_holdings()[0]["shares"] == 200


def test_distribution_split_reinvestment_and_fee_cash(db):
    ledger.commit([row()])
    ledger.commit([row(txn_type="现金分红", nav=0, amount=10, trade_date="2026-01-06")])
    ledger.commit([row(txn_type="拆分", ratio=2, nav=0, trade_date="2026-01-07")])
    assert ledger.read()["positions"][0]["shares"] == 200
    assert ledger.read()["positions"][0]["cost"] == 100
    ledger.commit(
        [row(txn_type="红利再投", shares=10, nav=1, amount=10, trade_date="2026-01-08")]
    )
    assert ledger.read()["positions"][0]["shares"] == 210


def test_due_is_pending_and_repeat_has_no_new_holdings(db, monkeypatch):
    fund_db.add_plan(
        "000001",
        100,
        period="biweekly",
        day_of=1,
        anchor_date="2026-10-05",
        open_dates=["2026-10-05", "2026-10-12", "2026-10-19"],
        auto_record=True,
    )
    first = service.process_due_plans(date_from("2026-10-12"))
    assert len(first) == 1 and first[0]["status"] == "pending"
    assert service.process_due_plans(date_from("2026-10-12")) == []
    assert fund_db.get_holdings() == []
    key = first[0]["occurrence_id"]
    ledger.commit(
        [row(trade_date="2026-10-12", occurrence_id=key, external_id="receipt")]
    )
    assert service.pending_plans() == []
    assert fund_db.get_holdings()[0]["shares"] == 100


def date_from(value):
    from datetime import date

    return date.fromisoformat(value)


def test_daily_pnl_same_across_web_mcp_and_job(db, monkeypatch):
    from portfolio.daily_pnl import calculate_fund_pnl

    # The web/MCP entry points use the current day. Keep their clock on the
    # fixture's NAV date instead of expiring this assertion after that date.
    monkeypatch.setattr(service, "now", lambda: "2026-10-15T18:00:00+08:00")
    ledger.commit([row()])
    f = nav([1, 1.1], dates=["2026-10-14", "2026-10-15"], cash_dividend=[0, 0])
    f.attrs.update(actions_status="ready", source="fixture")
    fund_db.save_nav("000001", f)
    snap = service.holdings_snapshot("2026-10-15")
    assert snap["confirmed_daily_pnl"] == 10
    daily = calculate_fund_pnl(
        fund_db.get_holdings(), fund_db.get_nav_pairs(), "2026-10-15"
    )
    assert daily["fund_daily_pnl"] == snap["confirmed_daily_pnl"]
    import webui.api_server as web
    import mcp_server

    assert web.fund_holdings()["data"] == mcp_server.fund_holdings()["holdings"]
    assert web.fund_holdings()["data"][0]["today_pnl"] == 10
    with pytest.raises(ValueError):
        fund_db.upsert_nav("000001", None, 1.0)


def test_daily_transactions_and_late_dates():
    h = {"shares": 150}
    info = {"unit_nav": 1.1, "prev_nav": 1.0, "nav_date": "2026-10-15"}
    result = contracts.daily_result(
        h, info, "2026-10-15", [{"delta_shares": 50, "cash_paid": 55}]
    )
    assert result["today_pnl"] == 10
    assert contracts.daily_result(h, info, "2026-10-16")["today_pnl"] is None


def test_metrics_maturity_and_required_screen_fields(db, monkeypatch):
    import fund_screener

    f = nav([1, 1.1], daily_return=[0, 10])
    score = fund_analysis.score_fund("000001", nav_df=f)
    assert score["grade"] is None and score["metrics"]["annualized_return"] is None
    monkeypatch.setattr(
        fund_data,
        "get_rank",
        lambda _: pd.DataFrame(
            {"基金代码": ["000001"], "基金简称": ["示例"], "近1年": [5.0]}
        ),
    )
    with pytest.raises(ValueError):
        fund_screener.screen_funds(max_fee=1.0)
    monkeypatch.setattr(
        fund_data,
        "get_rank",
        lambda _: pd.DataFrame(
            {
                "基金代码": ["000001", "000002"],
                "近1年": [5.0, 6.0],
                "手续费": [None, 1.0],
            }
        ),
    )
    assert [r["code"] for r in fund_screener.screen_funds(max_fee=1.0)] == ["000002"]


def test_experiment_frozen_replay_and_api_preview(db, monkeypatch):
    f = nav([1, 0.5, 0.75], cash_dividend=[0, 0, 0])
    f.attrs["actions_status"] = "ready"
    monkeypatch.setattr(fund_data, "get_nav_history", lambda *a, **k: f)
    original = service.run_experiment("000001", amount=100, fee_rate=0)
    monkeypatch.setattr(
        fund_data,
        "get_nav_history",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not fetch")),
    )
    repeated = service.replay_experiment(original["experiment_id"])
    assert repeated["experiment_id"] == original["experiment_id"]
    assert repeated["final_value"] == original["final_value"]
    from webui.fund_routes import router
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as client:
        response = client.post(
            "/api/fund/ledger/preview", json={"rows": [row()]}
        ).json()
        assert response["ok"]
        response = client.post(
            "/api/fund/ledger/commit",
            json={"rows": [row()], "expected_version": response["data"]["version"]},
        ).json()
        assert response["ok"] and response["data"]["imported"] == 1
        assert (
            client.post("/api/fund/ledger/commit", json={"rows": [row()]}).json()["ok"]
            is False
        )


def test_portfolio_unknown_exposure_and_budgeted_preview(db, monkeypatch):
    import fund_portfolio

    monkeypatch.setattr(fund_data, "get_stock_holdings", lambda *a, **k: None)
    holdings = [
        {
            "code": "000001",
            "shares": 100,
            "mv": 100,
            "profile": {
                "asset": "权益",
                "top_holdings": {
                    "quarter": "2026Q2",
                    "holdings": [{"code": "600001", "name": "测试", "pct": 10}],
                },
            },
            "nav_date": "2026-10-15",
        }
    ]
    diagnosis = fund_portfolio.diagnose(holdings, with_overlap=True)
    assert diagnosis["disclosure"]["unknown_weight"] == pytest.approx(0.9)
    result = fund_portfolio.rebalance_preview(
        {"holdings": holdings, "as_of": "2026-10-15"},
        {"000002": 1},
        50,
        fee_rules={"000002": {"purchase_rate": 0.0015}},
    )
    assert result["estimated_cash_used"] <= 50
    assert any(
        "持有期" in str(r["blockers"])
        for r in result["orders"]
        if r["action"] == "redeem"
    )


def test_actual_due_renderer_long_report_delivers_once(tmp_path, monkeypatch):
    from cryptography.fernet import Fernet
    from application.message_archive import MessageArchiveService
    from data.research_store import ResearchStore
    from notify import notification_router as router

    rows = [
        {
            "code": f"{i:06}",
            "name": "测试基金" * 12,
            "amount": 100,
            "scheduled_date": "2026-10-15",
        }
        for i in range(120)
    ]
    payload = service.render_due(rows)
    assert len(payload) > 8000 and "000119" in payload
    store = ResearchStore(str(tmp_path / "archive.db"), connect_fn=sqlite3.connect,
                          is_postgres=False, ensure_schema=True)
    archive = MessageArchiveService(store=store, key=Fernet.generate_key())
    monkeypatch.setattr(router, "archive_action", lambda action, body: (
        archive.prepare(**body) if action == "prepare" else
        {"started": archive.start(body["delivery_id"])} if action == "start" else
        {"recorded": archive.finish(**body)}))
    sent = []
    monkeypatch.setitem(router.CHANNELS, "qq", lambda title, body: (
        sent.append(body) or (True, "HTTP 200")))
    first = router.send(
        "report",
        "基金定投待确认",
        payload,
        source="fund.plan_due",
        idempotency_key="fund-due:fixture",
        compact=False,
        only_channels=["qq"],
    )
    second = router.send(
        "report",
        "基金定投待确认",
        payload,
        source="fund.plan_due",
        idempotency_key="fund-due:fixture",
        compact=False,
        only_channels=["qq"],
    )
    assert first["qq"] == (True, "HTTP 200") and first.archive_status == "recorded"
    assert second["qq"] == (False, "archive_suppressed")
    assert sent == [payload]
    assert archive.detail(first.message_id)["original_body"] == payload


def test_partial_confirmation_reversal_and_projection_migration(db):
    fund_db.add_plan(
        "000001",
        100,
        period="monthly",
        day_of=1,
        anchor_date="2026-01-01",
        open_dates=["2026-01-05"],
    )
    item = service.process_due_plans(date_from("2026-01-05"))[0]
    a = row(amount=40, occurrence_id=item["occurrence_id"], external_id="partial-1")
    b = row(amount=60, occurrence_id=item["occurrence_id"], external_id="partial-2")
    ledger.commit([a])
    assert service.pending_plans()[0]["status"] == "partial"
    ledger.commit([b])
    assert service.pending_plans() == []
    ledger.commit(
        [
            row(
                txn_type="冲正",
                trade_date="2026-01-06",
                reverses=ledger.normalize(a)["event_id"],
                external_id="reverse-partial",
            )
        ]
    )
    assert service.pending_plans()[0]["confirmed_amount"] == "60.0"
    assert fund_db.get_holdings()[0]["shares"] == 60
    opening = [{"code": "000001", "shares": 10, "cost_nav": 1, "as_of": "2026-01-01"}]
    preview = ledger.migration_preview(opening)
    ledger.migrate(opening, preview["version"])
    assert fund_db.get_holdings()[0]["shares"] == 70


def test_fee_schedule_and_share_class_scenario():
    from fund.fund_fees import redemption_charge, share_class_comparison

    schedule = [
        {"min_days": 0, "rate": 0.015},
        {"min_days": 7, "rate": 0.005},
        {"min_days": 30, "rate": 0},
    ]
    result = redemption_charge(
        [{"date": "2026-01-01", "shares": 100}, {"date": "2026-01-28", "shares": 100}],
        1,
        "2026-02-01",
        schedule,
    )
    assert result["fee"] == 1.5
    with pytest.raises(ValueError):
        redemption_charge([{"date": None, "shares": 100}], 1, "2026-02-01", schedule)
    classes = [
        {
            "code": "000001",
            "family_id": "family",
            "purchase_rate": 0.0015,
            "annual_service_rate": 0,
            "redemption_schedule": schedule,
        },
        {
            "code": "000002",
            "family_id": "family",
            "purchase_rate": 0,
            "annual_service_rate": 0.004,
            "redemption_schedule": schedule,
        },
    ]
    result = share_class_comparison(classes, 10000, 365)
    assert (
        result["classes"][0]["estimated_cost"] < result["classes"][1]["estimated_cost"]
    )
    r = fund_dca.dca_backtest(
        nav([1.0, 1.0]), 100, fee_rate=0, redemption_fee_schedule=schedule
    )
    assert r["total_fee"] == 1.5


def test_cash_dividend_receivable_and_money_income():
    f = nav(
        [1, 0.9, 0.9],
        dates=["2026-01-01", "2026-01-02", "2026-02-01"],
        cash_dividend=[0, 0.1, 0],
    )
    f.attrs.update(
        actions_status="ready",
        actions={
            "events": [
                {
                    "date": "2026-01-02",
                    "kind": "dividend",
                    "value": 0.1,
                    "payment_date": "2026-01-05",
                }
            ]
        },
    )
    result = fund_dca.dca_backtest(f, 100, fee_rate=0)
    assert result["equity_curve"][1]["receivable"] == 10
    assert result["equity_curve"][-1]["receivable"] == 0
    assert result["profit"] == 0
    money = nav([1.0, 1.0], income_per_10000=[0.5, 0.6])
    assert return_frame(money).attrs["return_basis"] == "money_income"
    h = {"shares": 10000}
    info = {
        "unit_nav": 1,
        "prev_nav": 1,
        "income_per_10000": 0.6,
        "unit_nav_kind": "accounting_reference",
        "nav_date": "2026-10-15",
    }
    assert contracts.daily_result(h, info, "2026-10-15")["today_pnl"] == 0.6


def test_missing_actions_remain_partial_and_short_irr_unknown():
    f = nav([1.0, 1.1], daily_return=[0, 10])
    f.attrs["actions_status"] = "partial"
    assert fund_dca.dca_backtest(f, 100)["status"] == "partial"
    assert (
        fund_dca.xirr(
            [(pd.Timestamp("2026-01-01"), -100), (pd.Timestamp("2026-01-02"), 101)]
        )
        is None
    )
    with pytest.raises(ValueError):
        contracts.code6("")


def test_class_specific_scores_and_research_changes(db, monkeypatch):
    dates = pd.bdate_range("2024-01-01", periods=400)
    values = (1 + np.random.default_rng(8).normal(0.0003, 0.004, 400)).cumprod()
    frame = pd.DataFrame(
        {"date": dates, "unit_nav": values, "cash_dividend": 0.0, "split_ratio": 1.0}
    )
    frame.attrs["actions_status"] = "ready"
    equity = fund_analysis.score_fund(
        "000001", frame, profile=contracts.product("000001", "主动混合", "混合型")
    )
    bond = fund_analysis.score_fund(
        "000002", frame, profile=contracts.product("000002", "债券", "债券型")
    )
    assert (
        equity["weights"] != bond["weights"]
        and equity["status"] == bond["status"] == "ready"
    )
    monkeypatch.setattr(fund_data, "get_nav_history", lambda *a, **k: frame)
    state = {"manager": "经理甲"}
    monkeypatch.setattr(
        fund_data, "get_fund_basic", lambda c: {"基金经理": state["manager"]}
    )
    monkeypatch.setattr(
        fund_data, "top_holdings", lambda c: {"quarter": "2026Q2", "holdings": []}
    )
    service.research_context("000001")
    state["manager"] = "经理乙"
    second = service.research_context("000001", refresh=True)
    assert second["profile"]["changes"][0]["before"] == "经理甲"
    assert second["profile"]["changes"][0]["after"] == "经理乙"
    assert second["artifact"]["formal"] is False
    assert second["artifact"]["invalidation_conditions"]


def test_plan_dedup_does_not_merge_different_accounts_and_dates(db, monkeypatch):
    first = {
        "code": "000001",
        "amount": 100,
        "anchor_date": "2026-01-01",
        "account": "A",
    }
    second = {**first, "account": "B"}
    result = fund_db.import_plans([first, second])
    assert result["imported"] == 2
    assert fund_db.import_plans([first, second])["skipped"] == 2
    assert len(fund_db.get_plans()) == 2


def test_no_cost_price_replacement_and_no_destructive_ledger_shortcut(db):
    ledger.commit([row()])
    snapshot = service.holdings_snapshot("2026-10-15")
    assert snapshot["holdings"][0]["mv"] is None
    assert snapshot["confirmed_daily_pnl"] is None
    with pytest.raises(ValueError):
        fund_db.delete_holding("000001")
    with pytest.raises(ValueError):
        fund_db.upsert_holding("000001", shares=500)
    f = nav([1.0, -2.0], dates=["2026-10-14", "2026-10-15"])
    fund_db.save_nav("000001", f)
    assert fund_db.get_latest_navs()["000001"]["nav_date"] == "2026-10-14"


def test_recent_nav_refresh_preserves_other_dates_and_action_status(db):
    original = nav([1.0, 1.2], dates=["2026-10-14", "2026-10-15"])
    original.attrs["actions_status"] = "ready"
    db.save_nav("000001", original)
    recent = nav([1.1, 1.3], dates=["2026-10-15", "2026-10-16"])
    recent.attrs.update(recent_only=True, actions_status="partial")
    db.save_nav("000001", recent)
    old = db.get_nav_pairs(["000001"], upto_date="2026-10-14")["000001"]
    latest = db.get_nav_pairs(["000001"], upto_date="2026-10-16")["000001"]
    assert old["actions_status"] == "ready" and old["unit_nav"] == 1.0
    assert latest["actions_status"] == "partial" and latest["prev_nav"] == 1.1


def test_account_market_valuation_dedup_and_cost_fallback_exclusion():
    from fund.fund_portfolio import merge_market_values

    funds = [
        {
            "code": "510300",
            "mv": 100,
            "nav_date": "2026-10-15",
            "profile": {"asset": "权益"},
        }
    ]
    stocks = [
        {"code": "510300", "mv": 100, "price_source": "quote"},
        {"code": "600001", "mv": 50, "price_source": "cost_missing"},
        {"code": "600002", "mv": 30, "price_source": "quote"},
    ]
    result = merge_market_values(funds, stocks, "2026-10-15", "2026-10-15")
    assert result["total"] == 130
    assert result["excluded_duplicates"][0]["code"] == "510300"
    assert result["unvalued"] == ["600001"]


def test_weekly_review_retries_partial_and_deduplicates_completed(db, monkeypatch):
    ledger.commit([row()])
    monkeypatch.setattr(fund_data, "get_fund_basic", lambda c: None)
    monkeypatch.setattr(fund_data, "top_holdings", lambda c: {"holdings": []})
    first = service.review_week("2026-10-15")
    assert first[0]["status"] == "partial"
    assert not ledger.list_saved("weekly_review")
    monkeypatch.setattr(fund_data, "get_fund_basic", lambda c: {"基金经理": "匿名经理"})
    assert service.review_week("2026-10-15")[0]["status"] == "ready"
    assert service.review_week("2026-10-15") == []


def test_new_plan_settings_are_atomic_and_frozen_after_occurrence(db):
    pid = fund_db.add_plan(
        "000001",
        100,
        period="monthly",
        day_of=1,
        anchor_date="2026-01-01",
        open_dates=["2026-01-05"],
        currency="USD",
    )
    assert (
        service.configure_plan(pid, {"anchor_date": "2026-01-01"})["anchor_date"]
        == "2026-01-01"
    )
    created = service.process_due_plans(date_from("2026-01-05"))
    assert created[0]["currency"] == "USD"
    assert service.pending_plans()[0]["currency"] == "USD"
    with pytest.raises(ValueError):
        service.configure_plan(pid, {"anchor_date": "2026-02-01"})


def test_content_fingerprint_ignores_source_notes_and_dates_use_shanghai(db):
    first = row(name="匿名", note="首次录入", source="manual")
    ledger.commit([first])
    assert (
        ledger.commit([dict(first, name="更新名称", note="账单导入", source="import")])[
            "skipped"
        ]
        == 1
    )
    dated = ledger.normalize(row(trade_date="2026-01-01T18:00:00Z"))
    assert dated["confirmation_date"] == "2026-01-02"


def test_explicit_execution_calendar_requires_matching_nav():
    f = nav([1.0, 1.1], dates=["2026-01-01", "2026-02-01"])
    result = fund_dca.dca_backtest(f, 100, day=5, open_dates=["2026-01-05"])
    assert result["status"] == "partial" and "对应净值" in result["error"]


def test_standard_postgres_migration_records_version_idempotently(db):
    if not fund_db.is_postgres():
        return  # Production migrations target PostgreSQL; SQLite is only an injected calculator test.
    script = (
        Path(__file__).resolve().parents[1]
        / "scripts/migrations/22-fund-research-upgrade.sql"
    ).read_text()
    with ledger.transaction(True) as cur:
        cur.execute(
            "CREATE TABLE research_schema_migrations(version TEXT PRIMARY KEY,applied_at TEXT)"
        )
        cur.execute(script)
        cur.execute(script)
        cur.execute(
            "SELECT COUNT(*) FROM research_schema_migrations WHERE version='22-fund-research-upgrade'"
        )
        assert cur.fetchone()[0] == 1


def test_replay_does_not_silently_apply_new_calculation_rules(db, monkeypatch):
    frame = nav([1.0, 1.1], cash_dividend=[0.0, 0.0])
    frame.attrs["actions_status"] = "ready"
    monkeypatch.setattr(fund_data, "get_nav_history", lambda *a, **k: frame)
    original = service.run_experiment("000001", amount=100)
    monkeypatch.setattr(contracts, "engine_hash", lambda: "different-rules")
    replayed = service.replay_experiment(original["experiment_id"])
    assert replayed["status"] == "unsupported"
    assert (
        ledger.list_saved("experiment")[0]["result"]["engine_hash"]
        == original["engine_hash"]
    )


def test_initial_capital_comparison_uses_same_redemption_fee_schedule():
    frame = nav([1.0, 1.0], dates=["2026-01-01", "2026-01-03"])
    result = fund_dca.dca_backtest(
        frame,
        100,
        fee_rate=0,
        redemption_fee_schedule=[
            {"min_days": 0, "rate": 0.015},
            {"min_days": 7, "rate": 0},
        ],
    )
    assert result["final_value"] == 98.5
    assert result["lump_sum"]["final_value"] == 98.5


def test_unsettled_subscription_is_a_liability_not_free_profit():
    snapshot = {
        "as_of": "2026-10-15",
        "valuation_count": 1,
        "total_count": 1,
        "total_mv": 110,
    }
    books = {
        "history": [{"history_status": "complete_from_zero"}],
        "transactions": [
            {
                "confirmation_date": "2026-10-15",
                "settlement_date": "2026-10-16",
                "cash_paid": 100,
                "cash_received": 0,
            }
        ],
    }
    result = service.investor_performance(snapshot, books)
    assert result["net_profit"] == 10
    assert result["annualized_irr"] is None


def test_value_averaging_order_precedes_execution_nav():
    dates = ["2025-03-03", "2025-03-04"]
    observations = []
    for closing in (1., 1.5):
        result = fund_dca.dca_backtest(nav([1., closing], dates), 100, period="daily", fee_rate=0, strategy="value_avg")
        observations.append(result["trades"][-1])
    assert [t["order_amount"] for t in observations] == [100, 100]
    assert [t["shares"] for t in observations] == [100, 66.6667]
    delayed = nav([1., 1.5], dates, published_at=["2025-03-04T17:00:00+08:00", None])
    assert fund_dca.dca_backtest(delayed, 100, period="daily", strategy="value_avg")["status"] == "partial"


def test_mixed_currency_valuations_require_a_matching_dated_rate(db):
    from fund.fund_portfolio import diagnose, merge_market_values

    date = "2025-03-03"
    domestic = dict(code="000001", mv=100, nav_date=date, profile={"currency":"CNY"})
    foreign = dict(code="000002", mv=100, nav_date=date, profile={"currency":"USD"})
    holdings = [domestic, foreign]
    assert diagnose(holdings)["currency_subtotals"] == {"CNY":100, "USD":100}
    assert diagnose(holdings)["concentration"]["top1"] is None
    assert merge_market_values(holdings, [], date, date)["total"] is None
    quote = {"currency":"USD","source":"测试回执","rates":{"2025-03-04":7}}
    foreign["profile"] = service.configure_profile("000002", {"currency":"USD", "cny_fx":quote})
    assert diagnose(holdings)["total_mv"] is None
    quote["rates"][date] = 7
    foreign["profile"] = service.configure_profile("000002", {"currency":"USD", "cny_fx":quote})
    assert diagnose(holdings)["concentration"]["top1"] == 0.875
    assert merge_market_values(holdings, [], date, date)["total"] == 800
    with pytest.raises(ValueError):
        service.configure_profile("000002", {"cny_fx":{**quote, "rates":{date:float('nan')}}})


def test_legacy_experiment_pages_and_single_key_replay(db, monkeypatch):
    for i in range(3):
        key = str(i) * 64
        ledger.save("experiment", key, {"code":"000001", "created_at":"2025-03-01",
            "config":{"strategy":"normal","valuation_series":[1]*100}, "input":[],
            "result":{"experiment_id":key,"engine_hash":contracts.engine_hash(),"status":"partial"}})
    with ledger.transaction(True) as cur:
        cur.execute("DELETE FROM fund_workspace WHERE kind='experiment_summary' AND item_key=?", ("1"*64,))
    monkeypatch.setattr(ledger, "list_saved", lambda *_: pytest.fail("unexpected full history read"))
    first = ledger.experiment_page(limit=2)
    second = ledger.experiment_page(first["next_cursor"], limit=2)
    assert [r["experiment_id"] for r in first["items"] + second["items"]] == [str(i)*64 for i in range(3)]
    assert second["next_cursor"] is None and "valuation_series" not in first["items"][0]["config"]
    assert service.replay_experiment("0"*64)["replay_status"] == "no_input_recorded"


def test_dated_currency_marks_reconcile_snapshot_diagnostics_and_daily_pnl(db):
    from fund.fund_portfolio import diagnose
    from portfolio.daily_pnl import calculate_fund_pnl
    from webui.mobile_assets import combined_overview
    from unittest.mock import patch

    code, on = "000002", "2025-03-04"
    profile = service.configure_profile(code, {
        "currency":"USD", "cny_fx":{"currency":"USD","source":"fixture",
                                    "rates":{"2025-03-03":7, on:7.1}}})
    holdings = [{"code":code, "shares":100, "cost_nav":1, "profile":profile}]
    navs = {code:{"unit_nav":1, "prev_nav":1, "nav_date":on, "prev_nav_date":"2025-03-03"}}
    snap = service.holdings_snapshot(on, holdings=holdings, navs=navs, transactions=[])
    assert (snap["total_mv"], snap["confirmed_daily_pnl"], snap["fresh_count"]) == (710,10,1)
    assert diagnose(snap["holdings"])["total_mv"] == 710
    assert calculate_fund_pnl(holdings, navs, on)["fund_daily_pnl"] == 10
    with patch('webui.mobile_assets._cash', return_value={"status":"missing"}):
        combined = combined_overview(lambda: {"holdings":[]}, lambda: snap)
    assert combined["total"] == "710.00"
    assert combined["components"][1]["daily_pnl"] == "10.00"
    flows = {"history":[], "transactions":[{"code":code, "settlement_date":"2025-03-03",
                "confirmation_date":on, "cash_paid":100, "cash_received":0}]}
    assert service.investor_performance(snap, flows, {code:profile})["net_profit"] == 10
    flows["transactions"][0]["settlement_date"] = "2025-03-05"
    assert service.investor_performance(snap, flows, {code:profile})["net_profit"] == 0


def test_recent_transactions_are_newest_first_across_both_books(db):
    with ledger.transaction(True) as cur:
        for day in ("2024-03-02", "2024-03-03", "2024-03-05"):
            cur.execute("INSERT INTO fund_transactions(code,trade_date,amount) VALUES (?,?,?)", ("000001", day, 10))
    ledger.commit([{"code":"000001", "trade_date":"2024-03-04", "txn_type":"申购",
                    "amount":20, "shares":20, "nav":1}])
    assert [str(row["trade_date"]) for row in db.get_transactions()] == [
        "2024-03-02", "2024-03-03", "2024-03-04", "2024-03-05"]
    assert [str(row["trade_date"]) for row in db.get_transactions("000001", recent=2)] == [
        "2024-03-05", "2024-03-04"]


def test_ledger_batches_mixed_openings_without_per_holding_queries(db):
    codes = [str(i).zfill(6) for i in range(1, 62)]
    ledger.commit([{"code":codes[0], "trade_date":"2024-03-04", "txn_type":"申购",
                    "amount":20, "shares":20, "nav":1}])
    db.upsert_holding(codes[-1], name="传统持仓", shares=20, cost_nav=1)
    with ledger.transaction() as cur:
        traced = Mock(wraps=cur)
        openings, events = ledger._load(traced, reversed(codes))
        assert traced.execute.call_count == 3
    assert list(openings) == codes
    assert openings[codes[-1]]["history_status"] == "opening_only"
    assert len(events) == 1 and events[0]["code"] == codes[0]


def test_incremental_nav_repairs_only_recent_changes_and_previous_anchor(db):
    code = "000001"
    target = "2026-10-15"
    dates = ["2025-01-01", "2026-08-01", "2026-09-11", "2026-10-14", target, "2026-10-16"]
    series = nav([1., 1.1, 1.2, 1.3, 1.4, 1.5], dates=dates)
    series.attrs.update(actions_status="ready", unit_nav_kind="confirmed", source="test")
    assert db.save_nav(code, series, refresh_through=target) == 4
    assert [r["nav_date"] for r in db.recorded_nav_history(code)] == dates[1:5][::-1]
    from datetime import date
    earlier = db.recorded_nav_history(code, through=date(2026, 9, 11), limit=1097)
    assert [r["nav_date"] for r in earlier] == dates[1:3][::-1]
    assert db.save_nav(code, series, refresh_through=target) == 0
    # Late corrections include changes to evidence even if unit NAV is unchanged.
    series.loc[3, "unit_nav"] = 1.35
    series["cash_dividend"] = None
    series.loc[4, "cash_dividend"] = .1
    assert db.save_nav(code, series, refresh_through=target) == 2
    assert db.save_nav(code, series, refresh_through=target) == 0
    degraded = series.drop(columns="cash_dividend")
    degraded.attrs["actions_status"] = "partial"
    assert db.save_nav(code, degraded, refresh_through=target) == 0
    pair = db.get_nav_pairs([code])[code]
    assert pair["prev_nav"] == 1.35 and pair["cash_dividend"] == .1
    assert pair["actions_status"] == "ready"
    # An explicit full import still includes the entire history.
    assert db.save_nav(code, series) == len(series)


def test_multi_date_nav_reads_archive_once_and_keeps_dated_evidence(db, monkeypatch):
    dates = ["2026-10-12", "2026-10-13", "2026-10-15"]
    series = nav([1., 1.1, 1.2], dates=dates, cash_dividend=[0., .1, 0.])
    series.attrs.update(actions_status="ready", unit_nav_kind="confirmed")
    db.save_nav("000001", series)
    requests = {"2026-10-14": ["000001"], "2026-10-15": ["000001", "000002"]}
    expected = {day: db.get_nav_pairs(codes, day) for day, codes in requests.items()}
    spy = Mock(wraps=db._dated_nav_snapshots)
    monkeypatch.setattr(db, "_dated_nav_snapshots", spy)
    assert db.nav_pairs_by_date({**requests, "2026-10-10": []}) == {**expected, "2026-10-10": {}}
    assert spy.call_count == 1
    assert spy.call_args.kwargs["required_dates"] == {"000001": set(dates[1:])}
    assert expected["2026-10-14"]["000001"]["cash_dividend"] == .1
