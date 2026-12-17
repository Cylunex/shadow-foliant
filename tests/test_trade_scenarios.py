"""Exercise the browser, application and PostgreSQL transaction as one ledger."""
from datetime import date
import os
import sqlite3

import pytest

from application.run_repository import RunRepository
from application.services import ApplicationError, PortfolioAccessService, TradeEntryService
from test_trade_import_postgres import database  # noqa: F401  isolated schema in UTC and Shanghai


pytestmark = pytest.mark.skipif(os.getenv("RUN_POSTGRES_INTEGRATION") != "1", reason="isolated PostgreSQL required")
ACTOR = "ledger-fixture"
BUY = dict(code="600001", name="样例", trade_time="2026-10-12 10:00:00",
           trade_type="买入", price=10, quantity=100)


@pytest.fixture
def entry(database, tmp_path):
    def connect(_):
        conn = sqlite3.connect(tmp_path / "claims.sqlite")
        conn.row_factory = sqlite3.Row
        return conn

    return TradeEntryService(RunRepository(connect_fn=connect, is_postgres=False), portfolio_db=database[0])


def confirm_args(entry, rows, key):
    preview = entry.preview(actor_id=ACTOR, rows=rows)
    assert preview["status"] == "ready", preview["errors"]
    return dict(actor_id=ACTOR, idempotency_key=key, rows=rows,
                confirmed=True, preview_hash=preview["preview_hash"])


def test_retry_after_position_change_replays_exact_receipt_and_retains_provenance(entry, database):
    db, connect = database
    args = confirm_args(entry, [BUY], "fixture-buy")
    receipt = entry.confirm(**args)
    assert receipt["imported"] == 1
    assert entry.confirm(**args) == receipt
    with pytest.raises(ApplicationError) as exc:
        entry.confirm(**dict(args, rows=[dict(BUY, price=12)]))
    assert exc.value.status_code == 409
    assert db.get_stock_by_code(BUY["code"])["quantity"] == 100
    with connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT id, import_batch_id, created_by_shadow_user_id FROM trade_records")
        record_id, batch_id, actor = cur.fetchone()
    assert (batch_id, actor) == (receipt["batch_id"], ACTOR)
    batch = db.get_trade_import_batch(batch_id, ACTOR)
    assert batch["status"] == "confirmed"
    assert batch["rows"][0]["trade_record_id"] == record_id


def test_legacy_receipt_needs_valid_rows_but_no_new_position_snapshot(entry, database, monkeypatch):
    db, _ = database
    preview = entry.preview(actor_id=ACTOR, rows=[BUY])
    legacy = {k: preview[k] for k in ("batch_id", "preview_hash", "rows", "position_watermark", "update_position")}
    receipt = dict(status="success", imported=1, batch_id=preview["batch_id"])
    key = "fixture-before-upgrade"
    entry.repository.save_write_result(ACTOR, entry.action, key, legacy, receipt)
    args = dict(actor_id=ACTOR, idempotency_key=key, confirmed=True, preview_hash=preview["preview_hash"])
    with pytest.raises(ApplicationError) as exc:
        entry.confirm(**args, rows=[BUY, dict(BUY, quantity=-1)])
    assert exc.value.status_code == 409
    monkeypatch.setattr(db, "get_all_stocks", lambda: pytest.fail("receipt depends on live positions"))
    assert entry.confirm(**args, rows=[BUY]) == receipt
    assert db.get_trades() == []


def test_direct_import_rejects_invalid_numbers(database):
    db, _ = database
    for field, value in (("price", "NaN"), ("price", "-inf"), ("quantity", 1.5), ("amount", "inf"),
                         ("quantity", True), ("quantity", 2**31), ("commission", -1), ("tax", "NaN")):
        assert db._normalize_trade({**BUY, field: value}) is None


def test_full_sale_then_reopen_and_duplicate_preview(entry, database):
    db, _ = database
    assert entry.confirm(**confirm_args(entry, [BUY], "fixture-first"))["imported"] == 1
    sale = dict(BUY, trade_type="卖出", trade_time="2026-10-13 11:00:00")
    args = confirm_args(entry, [sale], "fixture-sale")
    receipt = entry.confirm(**args)
    assert receipt["imported"] == 1
    assert entry.confirm(**args) == receipt
    assert db.get_all_stocks() == []
    reopen = dict(BUY, trade_time="2026-10-14 14:00:00", price=12)
    preview = entry.preview(rows=[sale, reopen, reopen], actor_id=ACTOR)
    assert preview["prepared"] == 1 and preview["skipped_existing"] == 2
    assert [e["position_after"] for e in preview["effects"]] == [100]
    result = entry.confirm(**confirm_args(entry, [sale, reopen, reopen], "fixture-reopen"))
    assert (result["imported"], result["skipped_existing"]) == (1, 2)
    position = db.get_stock_by_code(BUY["code"])
    assert (position["quantity"], position["cost_price"]) == (100, 12)


def test_history_date_predicates_precede_limits(database):
    db, connect = database
    with connect() as conn, conn.cursor() as cur:
        cur.execute("""INSERT INTO trade_records(stock_code, trade_type, trade_time, created_at)
                       SELECT '600002','买入','2026-05-01 10:00+08','2026-05-01 10:00+08'
                       FROM generate_series(1,10001)""")
        cur.execute("""INSERT INTO trade_records(stock_code, trade_type, trade_time, created_at)
                       VALUES ('600001','买入','2025-12-31 16:01Z','2026-10-11 16:03Z')""")
    service = PortfolioAccessService(portfolio_db=db)
    for filters in ({"trade_date": "2026-01-01"}, {"import_date": "2026-10-12"},
                    {"trade_date": "2025-12-31", "timezone_name": "UTC"}):
        assert [r["code"] for r in service.trades(limit=1, **filters)["data"]["records"]] == ["600001"]
    assert service.trades(import_date="2026-10-11")["data"]["count"] == 0
    first = service.trade_page(start_on=date(2026, 5, 1), limit=3)["data"]
    second = service.trade_page(cursor=first["next_cursor"], limit=3)["data"]
    assert len({r["id"] for r in first["records"] + second["records"]}) == 6


def test_confirmation_requires_the_actors_staged_batch(entry, database):
    db, _ = database
    args = confirm_args(entry, [BUY], "fixture-owner")
    with pytest.raises(ApplicationError) as exc:
        entry.confirm(**dict(args, actor_id="different-actor"))
    assert exc.value.code == "trade_review_state_invalid"
    assert db.get_trades() == [] and db.get_all_stocks() == []
    assert entry.confirm(**args)["imported"] == 1


def test_review_list_and_rejected_batch_cannot_be_written(entry, database, monkeypatch):
    from portfolio import portfolio_db_pg

    db, connect = database
    for price in range(11, 16):
        entry.preview(actor_id=ACTOR, rows=[dict(BUY, price=price)])
    entry.preview(actor_id="other", rows=[BUY])
    args = confirm_args(entry, [BUY], "fixture-abandoned")
    opened = []

    def counted():
        opened.append(1)
        return connect()

    monkeypatch.setattr(portfolio_db_pg, "get_conn", counted)
    reviews = entry.list_reviews(actor_id=ACTOR)["items"]
    assert len(reviews) == 6 and len(opened) == 1
    assert all(len(item["fields"]["trades"]) == 1 for item in reviews)
    batch = next(row["review_id"] for row in reviews if row["fields"]["previewHash"] == args["preview_hash"])
    entry.reject_review(batch, actor_id=ACTOR)
    with pytest.raises(ApplicationError):
        entry.confirm(**args)
    assert not db.get_trades() and not db.get_all_stocks()
    retry = confirm_args(entry, [BUY], "fixture-retry")
    assert retry["preview_hash"] != args["preview_hash"]
    assert entry.confirm(**retry)["imported"] == 1
    assert db.get_trade_import_batch(batch, ACTOR)["status"] == "abandoned"


def test_browser_preserves_break_even_and_zero_fees(database, monkeypatch):
    from core import database_pg
    from webui.api_server import portfolio_trade_records

    db, connect = database
    monkeypatch.setattr(database_pg, "get_conn", connect)
    row = dict(BUY, commission=0, tax=0)
    assert db.import_trades([row, dict(row, trade_type="卖出")])["imported"] == 2
    records = portfolio_trade_records(days=0)["data"]
    assert records[0]["trade_type"] == "卖出"
    assert records[0]["profit_loss"] == records[0]["commission"] == records[0]["tax"] == 0


def test_read_only_profit_projection_and_chronological_fifo(database, monkeypatch):
    from analysis.shadow_account import _round_trips, diagnose
    from core import database_pg
    from webui.api_server import portfolio_trade_records, trades_realized

    db, connect = database
    monkeypatch.setattr(database_pg, "get_conn", connect)
    with connect() as conn, conn.cursor() as cur:
        cur.execute("""INSERT INTO trade_records
            (stock_code, trade_type, price, quantity, pos_cost_price, trade_time, extra)
            SELECT '600001', side, price, 100, 10, '2026-10-12 10:00+08', '{"commission": 1}'::jsonb
            FROM generate_series(1,3) i CROSS JOIN (VALUES ('买入',10,1),('卖出',11,2)) t(side,price,n)
            ORDER BY i,n""")
    assert portfolio_trade_records(days=0)["data"][0]["profit_loss"] is None
    assert trades_realized()["data"]["unverified_count"] == 3
    with connect() as conn, conn.cursor() as cur:
        cur.execute("UPDATE trade_records SET tax=0 WHERE trade_type='卖出'")
    assert portfolio_trade_records(days=0)["data"][0]["profit_loss"] == 99
    assert trades_realized()["data"]["total"] == 297
    with connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT COUNT(profit_loss) FROM trade_records")
        assert cur.fetchone() == (0,)
    assert diagnose(db.iter_trade_history(), ordered=True)["n_trips"] == 3
    assert len(_round_trips(db.get_trades())) == 3


def test_record_only_import_does_not_change_snapshot_returns(database):
    from portfolio.portfolio_snapshot import _snapshot_trade_flow
    from core.db_compat import _PGCursor

    db, connect = database
    assert db.import_trades([BUY], update_position=False)["imported"] == 1
    with connect() as conn, conn.cursor() as cur:
        watermark, flow = _snapshot_trade_flow(_PGCursor(cur), ("2026-10-11", None, 1000, 0, None), "2026-10-12")
    assert watermark > 0 and flow == 0
    assert db.daily_trade_cashflows(position_only=True) == []
    assert db.daily_trade_cashflows() == [(date(2026, 10, 12), 1000)]


def test_broker_identity_conflict_and_original_preview_line_numbers(entry, database):
    db, _ = database
    first = dict(BUY, broker_execution_id="fixture-number")
    changed = dict(first, quantity=200)
    assert entry.preview(rows=[first, changed])["errors"]
    result = entry.preview(rows=[BUY, BUY, dict(BUY, quantity=200, trade_type="卖出")])
    assert "第 3 行" in result["errors"][0] and result["effects"][-1]["row"] == 3
    assert entry.confirm(**confirm_args(entry, [first], "fixture-unique"))["imported"] == 1
    assert entry.preview(rows=[changed])["errors"]
    assert entry.preview(actor_id=ACTOR, rows=[first])["prepared"] == 0
    assert entry.list_reviews(actor_id=ACTOR)["items"] == []
    assert len(db.get_trades()) == 1
