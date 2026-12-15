import sqlite3
import unittest
from unittest import mock

from portfolio import portfolio_snapshot
from portfolio.portfolio_snapshot import (
    _infer_trade_watermark,
    _snapshot_trade_flow,
)


class PortfolioSnapshotCashflowTests(unittest.TestCase):
    def test_older_snapshots_apply_inclusive_cutoff_before_limit(self):
        from datetime import date
        conn = sqlite3.connect(":memory:")
        conn.execute("create table stock_portfolio_snapshots(snap_date text, total_mv, total_cost, pnl_pct, n_stocks)")
        conn.executemany("insert into stock_portfolio_snapshots(snap_date) values (?)",
                         [(day,) for day in ("2024-02-27", "2024-02-28", "2024-02-29", "2024-03-01")])
        with mock.patch.object(portfolio_snapshot, "_conn", return_value=conn), \
             mock.patch.object(portfolio_snapshot, "is_postgres", return_value=False):
            rows = portfolio_snapshot.get_snapshots(2, prepare=False, through=date(2024, 2, 29))
        self.assertEqual([row["snap_date"] for row in rows], ["2024-02-28", "2024-02-29"])

    def test_schema_initialization_runs_once_per_process(self):
        previous = portfolio_snapshot._INITIALIZED
        try:
            portfolio_snapshot._INITIALIZED = False
            with mock.patch.object(portfolio_snapshot, '_init_db_once') as initialize:
                portfolio_snapshot.init_db()
                portfolio_snapshot.init_db()
            initialize.assert_called_once_with()
        finally:
            portfolio_snapshot._INITIALIZED = previous

    def test_current_schema_initialization_does_not_run_ddl(self):
        conn = mock.Mock()
        cursor = mock.Mock()
        cursor.fetchall.return_value = [
            ('daily_mv_change',),
            ('quote_count',),
            ('fallback_count',),
            ('anomaly_count',),
            ('trade_watermark',),
        ]
        conn.cursor.return_value = cursor

        with mock.patch.object(portfolio_snapshot, '_conn', return_value=conn), \
                mock.patch.object(portfolio_snapshot, 'is_postgres', return_value=True):
            portfolio_snapshot._init_db_once()

        statements = [str(call.args[0]).strip().upper()
                      for call in cursor.execute.call_args_list]
        self.assertFalse(any(sql.startswith(('CREATE ', 'ALTER ')) for sql in statements))
        conn.commit.assert_called_once()
        conn.close.assert_called_once()

    def trade_cursor(self):
        conn = sqlite3.connect(':memory:')
        self.addCleanup(conn.close)
        cur = conn.cursor()
        cur.execute("""CREATE TABLE trade_records(
            id INTEGER, trade_type TEXT, amount REAL, trade_time TEXT, created_at TEXT)""")
        return cur

    @mock.patch.object(portfolio_snapshot, 'is_postgres', lambda: False)
    def test_late_backfilled_trade_enters_next_snapshot_as_cashflow(self):
        cur = self.trade_cursor()
        cur.execute("""INSERT INTO trade_records VALUES
            (10, '买入', 1000, '2026-08-01 10:00:00+00:00', '2026-08-20 08:50:00'),
            (11, '买入', 500, '2026-08-10 10:00:00+00:00', '2026-08-20 09:10:00')""")
        previous = ('2026-08-20', None, 1000, None, '2026-08-20T09:00:00+00:00')
        self.assertEqual(_infer_trade_watermark(cur, previous[4]), 10)
        self.assertEqual(_snapshot_trade_flow(cur, previous, '2026-08-21'), (11, 500.0))

    @mock.patch.object(portfolio_snapshot, 'is_postgres', lambda: False)
    def test_sell_is_negative_cashflow(self):
        cur = self.trade_cursor()
        cur.execute("""INSERT INTO trade_records(id, trade_type, amount) VALUES
            (20, '卖出', 300), (21, '调整', 999)""")
        self.assertEqual(_snapshot_trade_flow(cur, ('2026-08-20', None, 1000, 19, None),
                                             '2026-08-21'), (20, -300.0))

    @mock.patch.object(portfolio_snapshot, 'is_postgres', lambda: False)
    def test_missing_trade_amount_is_not_treated_as_zero(self):
        cur = self.trade_cursor()
        cur.execute("INSERT INTO trade_records(id, trade_type) VALUES(20, '卖出')")
        with self.assertRaisesRegex(ValueError, '无效成交金额'):
            _snapshot_trade_flow(cur, ('2026-08-20', None, 1000, 19, None), '2026-08-21')


if __name__ == '__main__':
    unittest.main()
