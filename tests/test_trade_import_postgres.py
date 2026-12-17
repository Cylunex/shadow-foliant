"""Opt-in PostgreSQL import tests; every write uses a disposable schema."""
import os
from pathlib import Path
import uuid

import pytest

pytestmark = pytest.mark.skipif(os.getenv('RUN_POSTGRES_INTEGRATION') != '1',
                                reason='PostgreSQL integration is opt-in')


@pytest.fixture(params=['UTC', 'Asia/Shanghai'])
def database(request, monkeypatch):
    import psycopg2
    from psycopg2 import sql
    from portfolio import portfolio_db_pg as module

    schema = 'test_trade_time_' + uuid.uuid4().hex
    admin = psycopg2.connect(**module.DB_CONFIG)
    connections = []
    admin.autocommit = True
    with admin.cursor() as cur:
        cur.execute(sql.SQL('CREATE SCHEMA {}').format(sql.Identifier(schema)))

    def connect():
        conn = psycopg2.connect(**module.DB_CONFIG)
        connections.append(conn)
        with conn.cursor() as cur:
            cur.execute(sql.SQL('SET search_path TO {}').format(sql.Identifier(schema)))
            cur.execute('SET TIME ZONE %s', (request.param,))
        return conn

    try:
        with connect() as conn:
            with conn.cursor() as cur:
                cur.execute((Path(__file__).resolve().parents[1] / 'scripts/init_postgres.sql').read_text())
        monkeypatch.setattr(module, 'get_conn', connect)
        yield module.PortfolioDBPG(), connect
    finally:
        for conn in connections:
            conn.close()
        with admin.cursor() as cur:
            cur.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(sql.Identifier(schema)))
        admin.close()


def test_shanghai_import_round_trip_and_idempotency_do_not_depend_on_db_timezone(database, monkeypatch):
    from portfolio.trade_import_service import import_trade_records
    db, connect = database
    row = {'code': '600001', 'name': '测试', 'quantity': 100, 'price': 10,
           'trade_type': '买入', 'trade_time': '2026-09-18 10:30:00'}
    result = import_trade_records([row], portfolio_db=db)
    assert result['imported'] == result['positions_updated'] == 1
    assert db.get_trades()[0]['trade_time'].isoformat() == '2026-09-18T10:30:00+08:00'
    from core import database_pg
    from webui.api_server import portfolio_trade_records
    monkeypatch.setattr(database_pg, 'get_conn', connect)
    response = portfolio_trade_records(days=0)
    assert response['data'][0]['trade_time'] == '2026-09-18 10:30:00'
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT to_char(trade_time AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS'), "
                        "extra->>'trade_time_basis' FROM trade_records WHERE trade_type='买入'")
            assert cur.fetchone() == ('2026-09-18 02:30:00', 'asia_shanghai_v1')
    repeated = import_trade_records([dict(row, trade_time='2026-09-18T02:30:00Z')], portfolio_db=db)
    assert repeated['status'] == 'noop'
    assert repeated['skipped_existing'] == 1
    assert db.get_all_stocks()[0]['quantity'] == 100


def test_direct_import_without_fingerprint_has_canonical_legacy_lookup(database):
    from portfolio.trade_import_service import import_trade_records
    db, _ = database
    row = {'code': '600001', 'name': '测试', 'quantity': 100, 'price': 10,
           'trade_type': '买入', 'trade_time': '2026-09-18T10:30:00+08:00'}
    assert db.import_trades([row], update_position=False)['imported'] == 1
    repeated = import_trade_records([dict(row, trade_time='2026-09-18T02:30:00Z')],
                                    portfolio_db=db, update_position=False)
    assert repeated['status'] == 'noop'


def test_mixed_timezone_batch_is_applied_in_execution_order(database):
    from portfolio.trade_import_service import import_trade_records
    db, _ = database
    base = {'code': '600001', 'name': '测试', 'quantity': 100, 'price': 10}
    result = import_trade_records([
        dict(base, trade_type='卖出', trade_time='2026-09-18T02:31:00Z'),
        dict(base, trade_type='买入', trade_time='2026-09-18 10:30:00'),
    ], portfolio_db=db)
    assert result['imported'] == 2
    assert all(stock['quantity'] == 0 for stock in db.get_all_stocks())


def test_mobile_capture_matches_manual_fill_before_applying_positions(database, tmp_path):
    import sqlite3
    from application.run_repository import RunRepository
    from application.services import TradeEntryService
    from portfolio.trade_import_service import import_trade_records

    db, _ = database
    base = {'code': '002026', 'name': '测试证券', 'quantity': 700, 'price': '16.08'}
    seed = dict(base, trade_type='买入', trade_time='2020-01-01T10:30:00+08:00')
    sold = dict(base, trade_type='卖出', trade_time='2020-01-02T10:08:02+08:00')
    assert import_trade_records([seed, dict(sold, source='skill:manual')], portfolio_db=db)['imported'] == 2
    next_buy = dict(seed, quantity=200, trade_time='2020-01-02T11:00:00+08:00')
    def connect(_name):
        connection = sqlite3.connect(tmp_path / 'runs.sqlite')
        connection.row_factory = sqlite3.Row
        return connection

    entry = TradeEntryService(RunRepository(connect_fn=connect, is_postgres=False), portfolio_db=db)
    args = dict(rows=[sold, next_buy], actor_id='mobile:test', idempotency_key='capture-first-key')
    receipt = entry.import_capture(**args)
    assert (receipt['imported'], receipt['skipped_existing']) == (1, 1)
    assert entry.import_capture(**args) == receipt
    rescan = entry.import_capture(**dict(args, rows=[next_buy, sold], idempotency_key='capture-rescan-key'))
    assert (rescan['imported'], rescan['skipped_existing']) == (0, 2)
    records = db.get_trades()
    assert len(records) == 3
    assert next(row for row in records if row['trade_type'] == '卖出')['source'] == 'skill:manual'
    assert db.get_all_stocks()[0]['quantity'] == 200


def test_daily_cashflows_include_all_trades_and_validate_only_the_window(database):
    from datetime import date

    db, connect = database
    with connect() as conn, conn.cursor() as cur:
        cur.execute("""INSERT INTO trade_records(stock_code,trade_type,amount,trade_time)
            VALUES ('600001','买入',10,'2025-03-04 00:01:00+08'),('600001','调整',NULL,'2025-03-04 11:00+08'),
                   ('600001','买入',NULL,'2025-03-03 23:59+08'),('600001','卖出',NULL,'2025-03-06 00:00+08')""")
        cur.execute("""INSERT INTO trade_records(stock_code,trade_type,amount,trade_time)
            SELECT '600001',CASE WHEN i%2=0 THEN '买入' ELSE '卖出' END,1,'2025-03-05 10:00+08'::timestamptz
            FROM generate_series(1,10000) AS i""")
    assert db.daily_trade_cashflows('2025-03-03', '2025-03-05') == [
        (date(2025, 3, 4), 10), (date(2025, 3, 5), 0)]
    assert db.daily_trade_cashflows('2025-03-05', '2025-03-06') == [(date(2025, 3, 6), None)]


def test_realized_summary_filters_sells_before_limit_and_uses_shanghai_days(database, monkeypatch):
    from datetime import datetime
    from unittest.mock import patch
    from zoneinfo import ZoneInfo
    from portfolio import realized_pnl
    from core import database_pg

    _, connect = database
    monkeypatch.setattr(database_pg, 'get_conn', connect)
    midnight = datetime(2025, 3, 4, tzinfo=ZoneInfo('Asia/Shanghai'))
    with connect() as conn, conn.cursor() as cur:
        cur.execute("""INSERT INTO trade_records(stock_code,stock_name,trade_type,quantity,price,
                        pos_cost_price,commission,tax,extra,trade_time)
            VALUES ('600001','旧名','卖出',100,11,10,1,2,'{"commission":11,"tax":12}',%s - interval '1 second'),
                   ('600001','新名','卖出',100,9,10,0,NULL,'{"commission":11,"tax":2}',%s),
                   ('600002',NULL,'卖出',100,10,10,NULL,NULL,'{"commission":"3","tax":2}',%s + interval '1 hour'),
                   ('600003',NULL,'卖出',100,10,NULL,NULL,NULL,NULL,%s + interval '2 hours')""",
                    (midnight,) * 4)
        cur.execute("""INSERT INTO trade_records(stock_code,trade_type,quantity,price,trade_time)
            SELECT '600001','买入',1,10,%s + interval '3 hours' FROM generate_series(1,5001)""", (midnight,))
    result = realized_pnl.summary()
    assert (result['count'], result['total'], result['wins'], result['losses']) == (3, -10, 1, 2)
    assert result['by_stock'][0] == {'code': '600002', 'name': '600002', 'pl': -5, 'n': 1}
    assert result['by_stock'][1] == {'code': '600001', 'name': '新名', 'pl': -5, 'n': 2}
    assert realized_pnl.summary(limit=1)['total'] == -5
    assert realized_pnl.summary(limit=0)['count'] == 0
    assert realized_pnl.backfill() == {'updated': 3, 'skipped': 1}
    assert realized_pnl.backfill() == {'updated': 0, 'skipped': 1}
    with connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT profit_loss FROM trade_records WHERE trade_type='卖出' ORDER BY id")
        assert cur.fetchall() == [(97,), (-102,), (-5,), (None,)]
        cur.execute("""INSERT INTO trade_records(stock_code,trade_type,quantity,price,pos_cost_price,trade_time)
            VALUES ('600002','卖出',1,15,10,%s + interval '1 day')""", (midnight,))
    with patch.object(realized_pnl, 'datetime') as clock:
        clock.now.return_value = midnight
        assert realized_pnl.summary(days=1)['total'] == -107
        clock.now.assert_called_once_with(ZoneInfo('Asia/Shanghai'))


def test_realized_backfill_batches_and_rolls_back_on_error(database, monkeypatch):
    import psycopg2
    from portfolio import realized_pnl
    from core import database_pg

    _, connect = database
    with connect() as conn, conn.cursor() as cur:
        cur.execute("""INSERT INTO trade_records(stock_code,trade_type,quantity,price,pos_cost_price,commission,tax)
            SELECT '600001','卖出',1,10+i,10,0,0 FROM generate_series(1,5001) AS i""")
        cur.execute("ALTER TABLE trade_records ADD CONSTRAINT fail_last CHECK (profit_loss < 5001)")
    failing = connect()
    monkeypatch.setattr(database_pg, 'get_conn', lambda: failing)
    with pytest.raises(psycopg2.errors.CheckViolation):
        realized_pnl.backfill()
    assert failing.closed
    with connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT COUNT(profit_loss) FROM trade_records")
        assert cur.fetchone() == (0,)
        cur.execute("ALTER TABLE trade_records DROP CONSTRAINT fail_last")
    monkeypatch.setattr(database_pg, 'get_conn', connect)
    assert realized_pnl.backfill() == {'updated': 5001, 'skipped': 0}
    assert realized_pnl.summary()['count'] == 5001
