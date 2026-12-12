"""Stock snapshot tests in disposable PostgreSQL schemas, without live quotes."""
import os

import pytest

import _bootstrap  # noqa: F401
from db_compat import _PGConnection
from portfolio import portfolio_snapshot as snapshots
from test_trade_import_postgres import database  # noqa: F401  shared PostgreSQL fixture


pytestmark = pytest.mark.skipif(os.getenv("RUN_POSTGRES_INTEGRATION") != "1", reason="isolated PostgreSQL required")


@pytest.fixture
def book(database, monkeypatch):
    db, connect = database

    def snapshot_conn():
        wrapped = _PGConnection.__new__(_PGConnection)
        wrapped._conn = connect()
        return wrapped

    monkeypatch.setattr(snapshots, "_conn", snapshot_conn)
    monkeypatch.setattr(snapshots, "_INITIALIZED", False)
    monkeypatch.setattr("portfolio_db.portfolio_db", db)
    monkeypatch.setattr("datahub.quotes", lambda codes: {"600001": {"price": 10}})
    with connect() as conn, conn.cursor() as cur:
        cur.execute("""INSERT INTO portfolio_stocks(code,name,cost_price,quantity)
                       VALUES ('600001','测试',10,100)""")
    return connect


def test_late_trade_outside_latest_ten_thousand_is_counted_once(book):
    with book() as conn, conn.cursor() as cur:
        cur.execute("""INSERT INTO trade_records(stock_code,trade_type,amount,trade_time)
            SELECT '600001','买入',1,'2025-03-03 10:00+08'::timestamptz FROM generate_series(1,10000)""")
    first = snapshots.save_snapshot('2025-03-03')
    with book() as conn, conn.cursor() as cur:
        cur.execute("UPDATE portfolio_stocks SET quantity=120")
        cur.execute("""INSERT INTO trade_records(stock_code,trade_type,amount,trade_time)
            VALUES ('600001','买入',200,'2025-02-28 10:00+08')""")
    for day in ('2025-03-04', '2025-03-04', '2025-03-05'):
        updated = snapshots.save_snapshot(day)
        assert updated["trade_watermark"] == first["trade_watermark"] + 1
        assert updated["daily_mv_change"] == 0


def test_trade_during_quote_fetch_belongs_to_the_next_snapshot(book, monkeypatch):
    first = snapshots.save_snapshot('2025-03-03')

    def quote_after_sale(codes):
        with book() as conn, conn.cursor() as cur:
            cur.execute("UPDATE portfolio_stocks SET quantity=90")
            cur.execute("""INSERT INTO trade_records(stock_code,trade_type,amount,trade_time)
                VALUES ('600001','卖出',100,'2025-03-04 10:00+08')""")
        return {"600001": {"price": 10}}

    with monkeypatch.context() as mp:
        mp.setattr("datahub.quotes", quote_after_sale)
        current = snapshots.save_snapshot('2025-03-04')
    assert current["total_mv"] == 1000
    assert current["trade_watermark"] == first["trade_watermark"]
    assert current["daily_mv_change"] == 0
    following = snapshots.save_snapshot('2025-03-05')
    assert following["total_mv"] == 900
    assert following["trade_watermark"] == first["trade_watermark"] + 1
    assert following["daily_mv_change"] == 0


def test_legacy_watermark_and_date_fallback_use_the_original_cutoffs(book):
    snapshots.save_snapshot('2025-03-03')
    with book() as conn, conn.cursor() as cur:
        cur.execute("""UPDATE stock_portfolio_snapshots
            SET created_at='2025-03-03 16:00+08', trade_watermark=NULL""")
        cur.execute("UPDATE portfolio_stocks SET quantity=110")
        cur.execute("""INSERT INTO trade_records(stock_code,trade_type,amount,trade_time,created_at)
            VALUES ('600001','买入',1000,'2025-03-03 10:00+08','2025-03-03 14:00+08'),
                   ('600001','买入',100,'2025-03-04 00:01+08','2025-03-04 01:00+08')""")
    assert snapshots.save_snapshot('2025-03-04')['daily_mv_change'] == 0
    with book() as conn, conn.cursor() as cur:
        cur.execute("UPDATE stock_portfolio_snapshots SET created_at=NULL WHERE snap_date='2025-03-03'")
    assert snapshots.save_snapshot('2025-03-04')['daily_mv_change'] == 0


def test_slow_snapshot_cannot_replace_a_newer_trade_watermark(book, monkeypatch):
    snapshots.save_snapshot('2025-03-03')

    def refresh_during_quote(codes):
        with book() as conn, conn.cursor() as cur:
            cur.execute("UPDATE portfolio_stocks SET quantity=110")
            cur.execute("INSERT INTO trade_records(stock_code,trade_type,amount) VALUES ('600001','买入',100)")
        monkeypatch.setattr("datahub.quotes", lambda codes: {"600001": {"price": 10}})
        assert snapshots.save_snapshot('2025-03-04')['total_mv'] == 1100
        return {"600001": {"price": 10}}

    monkeypatch.setattr("datahub.quotes", refresh_during_quote)
    assert snapshots.save_snapshot('2025-03-04') is None
    assert snapshots.get_snapshots(limit=1)[0]['total_mv'] == 1100
