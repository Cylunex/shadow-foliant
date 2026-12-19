import unittest
from unittest import mock

from portfolio import daily_pnl


class DailyPnlFallbackTests(unittest.TestCase):
    def test_schema_initialization_runs_once_per_process(self):
        previous = daily_pnl._INITIALIZED
        try:
            daily_pnl._INITIALIZED = False
            with mock.patch.object(daily_pnl, '_init_db_once') as initialize:
                daily_pnl.init_db()
                daily_pnl.init_db()
            initialize.assert_called_once_with()
        finally:
            daily_pnl._INITIALIZED = previous

    def test_current_schema_initialization_does_not_run_ddl(self):
        conn = mock.Mock()
        cursor = mock.Mock()
        cursor.fetchall.return_value = [
            ('fund_total_count',),
            ('fund_fresh_count',),
            ('fund_updated_at',),
            ('fund_prior_fresh_count',),
            ('fund_revision_delta',),
        ]
        conn.cursor.return_value = cursor

        with mock.patch.object(daily_pnl, '_conn', return_value=conn), \
                mock.patch.object(daily_pnl, 'is_postgres', return_value=True):
            daily_pnl._init_db_once()

        statements = [str(call.args[0]).strip().upper()
                      for call in cursor.execute.call_args_list]
        self.assertFalse(any(sql.startswith(('CREATE ', 'ALTER ')) for sql in statements))
        conn.commit.assert_called_once()
        conn.close.assert_called_once()

    def test_missing_snapshot_releases_read_transaction_before_fallback(self):
        first_conn = mock.Mock()
        first_cursor = mock.Mock()
        first_cursor.fetchone.return_value = None
        first_conn.cursor.return_value = first_cursor

        second_conn = mock.Mock()
        second_cursor = mock.Mock()
        second_cursor.fetchone.side_effect = [
            ('2026-08-17', 1000, 1, 20, 900, 1, 0, 0),
            (0, 0, 0, 0, 0, 0),
            (0, 0, 0, 0, 0, 0, 20, 2.0408),
        ]
        second_conn.cursor.return_value = second_cursor

        def save_snapshot(_snap_date):
            self.assertTrue(
                first_conn.close.called,
                'fallback must release the initial PostgreSQL read transaction first',
            )
            return {'ok': True}

        with mock.patch.object(daily_pnl, '_conn', side_effect=[first_conn, second_conn]), \
                mock.patch.object(daily_pnl, 'init_db'), \
                mock.patch('portfolio.portfolio_snapshot.init_db'), \
                mock.patch('portfolio.portfolio_snapshot.save_snapshot',
                           side_effect=save_snapshot):
            result = daily_pnl.merge_save('2026-08-17')

        self.assertEqual(result['stock_count'], 1)
        self.assertEqual(result['stock_daily_pnl'], 20)
        second_conn.commit.assert_called_once()
        second_conn.close.assert_called_once()

    def test_failed_stock_fallback_does_not_overwrite_pnl_with_zero(self):
        conn = mock.Mock()
        conn.cursor.return_value.fetchone.return_value = None
        with mock.patch.object(daily_pnl, '_conn', return_value=conn), \
                mock.patch.object(daily_pnl, 'init_db'), \
                mock.patch('portfolio.portfolio_snapshot.init_db'), \
                mock.patch('portfolio.portfolio_snapshot.save_snapshot',
                           side_effect=ValueError('无效成交金额')):
            with self.assertRaisesRegex(ValueError, '无效成交金额'):
                daily_pnl.merge_save('2026-08-17')
        conn.commit.assert_not_called()
        self.assertTrue(conn.close.called)

    def test_fund_pnl_uses_nav_difference_and_reports_coverage(self):
        result = daily_pnl.calculate_fund_pnl(
            [
                {'code': '000001', 'shares': 100},
                {'code': '000002', 'shares': 50},
                {'code': '000003', 'shares': 10},
            ],
            {
                # 旧公式 current_mv * 10% 会得到 11；净值差精算应为 10。
                '000001': {'unit_nav': 1.1, 'prev_nav': 1.0,
                           'nav_date': '2026-08-20'},
                # 滞后净值只进入市值，不进入当日收益。
                '000002': {'unit_nav': 2.0, 'prev_nav': 1.9,
                           'nav_date': '2026-08-19'},
            },
            '2026-08-20',
        )

        self.assertEqual(result['fund_daily_pnl'], 10.0)
        self.assertEqual(result['fund_daily_pct'], 10.0)
        self.assertEqual(result['fund_count'], 2)
        self.assertEqual(result['fund_fresh_count'], 1)
        self.assertEqual(result['fund_total_count'], 3)
        self.assertEqual(result['fund_mv'], 210.0)


def test_short_summary_keeps_month_to_date_separate_from_requested_period(tmp_path, monkeypatch):
    import sqlite3

    path = tmp_path / 'daily.db'
    monkeypatch.setattr(daily_pnl, "_conn", lambda: sqlite3.connect(path))
    monkeypatch.setattr(daily_pnl, "_INITIALIZED", False)
    monkeypatch.setattr(daily_pnl, "is_postgres", lambda: False)
    daily_pnl.init_db()
    with sqlite3.connect(path) as conn:
        conn.executemany("INSERT INTO daily_pnl_snapshots(snap_date,total_daily_pnl) VALUES (?,?)",
                         [('2025-02-28', -100), ('2025-03-03', 80), ('2025-03-04', -5), ('2025-03-05', 20)])
    summary = daily_pnl.get_summary(2)
    assert summary['mtd_pnl'] == 95
    assert summary['period_days'] == 2
    assert summary['period_pnl'] == 15
    assert summary['win_rate'] == 50
    assert summary['best_day'] == 20 and summary['worst_day'] == -5


if __name__ == '__main__':
    unittest.main()


def test_reconciles_late_nav_without_replacing_stock_pnl_or_using_future_nav(tmp_path, monkeypatch):
    from datetime import date
    import sqlite3
    from fund import fund_ledger
    import fund_db

    path = tmp_path / "pnl.db"
    monkeypatch.setattr(daily_pnl, "_conn", lambda: sqlite3.connect(path))
    monkeypatch.setattr(daily_pnl, "_INITIALIZED", False)
    monkeypatch.setattr(daily_pnl, "is_postgres", lambda: False)
    day = date(2026, 11, 18).isoformat()
    daily_pnl.upsert_fund_pnl(day, 2, 200, 0, 0, fund_fresh_count=0)
    with sqlite3.connect(path) as conn:
        fund_ledger.create_schema(conn.cursor())
        conn.execute("UPDATE daily_pnl_snapshots SET stock_daily_pnl=5,stock_mv=100 WHERE snap_date=?", (day,))

    def ledger(*, as_of):
        assert as_of == day
        return {
            "positions": [{"code": "000001", "shares": 100}, {"code": "000002", "shares": 100}],
            "transactions": [{"code": "000001", "confirmation_date": day,
                              "delta_shares": 25, "cash_paid": 27.5}],
        }

    def nav(codes, *, upto_date):
        assert set(codes) == {"000001", "000002"} and upto_date == day
        return {
            "000001": {"unit_nav": 1.1, "prev_nav": 1.0, "nav_date": day},
            "000002": {"unit_nav": 1.0, "prev_nav": 1.0, "nav_date": "2026-11-17"},
        }

    monkeypatch.setattr(fund_ledger, "read", ledger)
    monkeypatch.setattr(fund_db, "nav_pairs_by_date", lambda dates: {
        date: nav(codes, upto_date=date) for date, codes in dates.items()})
    assert daily_pnl.reconcile_fund_pnl("2026-11-20")[day]["fund_fresh_count"] == 1
    row = daily_pnl.get_pnl(day)
    assert row["fund_daily_pnl"] == 7.5 and row["total_daily_pnl"] == 12.5
    assert row["stock_daily_pnl"] == 5.0
    assert row["fund_prior_fresh_count"] == 0 and row["fund_revision_delta"] == 7.5
    assert row["fund_updated_at"]
    from application.account_preview import account_books
    latest = account_books()["summary"]["latest"]
    assert latest["fund_fresh_count"] == 1 and latest["fund_pending_count"] == 1
    assert latest["fund_revision_delta"] == 7.5 and latest["stock_daily_pnl"] == 5.0
    assert daily_pnl.reconcile_fund_pnl("2026-11-20") == {}

    # A legacy holding has no dated opening. New nightly snapshots carry the
    # exact basis needed to calculate its return after NAV becomes available.
    book = ledger(as_of=day)
    basis = [{**h, "day_transactions": [e for e in book["transactions"] if e["code"] == h["code"]]}
             for h in book["positions"]]
    daily_pnl.upsert_fund_pnl(day, 2, 200, 0, 0, fund_fresh_count=0, basis=basis)
    monkeypatch.setattr(fund_ledger, "read", lambda **_: None)
    assert daily_pnl.reconcile_fund_pnl("2026-11-20")[day]["fund_daily_pnl"] == 7.5

    # A stale fund is repairable after the routine 35-day source refresh window.
    report = daily_pnl._fund_review("2027-02-20", 365, write=False)
    assert report["days"][0]["gaps"][0]["reason"] == "nav_date_mismatch"
    assert report["days"][0]["basis"] == "snapshot"
    assert account_books()["summary"]["period_status"] == "partial"
    monkeypatch.setattr(fund_db, "nav_pairs_by_date", lambda dates: {
        day: {code: {"unit_nav": 1.1, "prev_nav": 1.0, "nav_date": day} for code in dates[day]}})
    assert daily_pnl.reconcile_fund_pnl("2027-02-20")[day]["fund_fresh_count"] == 2
    summary = account_books()["summary"]
    assert summary["partial_metrics"] == [] and summary["mtd_pnl"] == 22.5


def test_historical_refresh_is_bounded_and_rotates_without_writing_incomplete_nav(monkeypatch):
    import pandas as pd
    import fund_data
    import fund_db
    from fund import fund_ledger
    day = "2026-01-05"
    queue = [{"pending": [{"code": code, "date": day} for code in ("000001", "000002")]}]
    def fetch(code, require_date):
        assert require_date == day
        df = pd.DataFrame({"date": [day], "unit_nav": [1.2]})
        df.attrs["actions_status"] = "ready" if code == "000002" else "unknown"
        return df
    save = mock.Mock()
    monkeypatch.setattr(fund_data, "get_nav_history", fetch)
    monkeypatch.setattr(fund_db, "save_nav", save)
    monkeypatch.setattr(fund_ledger, "save", lambda kind, key, value: queue.__setitem__(0, value))
    daily_pnl.retry_historical_nav(queue, float("inf"), limit=1)
    assert queue[0]["offset"] == 1 and not save.called
    daily_pnl.retry_historical_nav(queue, float("inf"), limit=1)
    assert save.call_args.args[0] == "000002" and save.call_args.kwargs["refresh_through"] == day
    assert queue[0]["offset"] == 0


def test_hk_history_reuses_only_this_runs_page_and_validates_each_date(monkeypatch):
    import pandas as pd
    import fund_data
    import fund_db
    from fund import fund_ledger

    days = ["2026-01-05", "2026-01-06", "2026-01-07"]
    queue = [{"pending": [{"code": "968999", "date": day} for day in days]}]
    frame = pd.DataFrame({"date": days[:2], "unit_nav": [1.2, 1.3]})
    frame.attrs.update(source="eastmoney_hk_nav", actions_status="unknown")
    fetch, save = mock.Mock(return_value=frame), mock.Mock()
    monkeypatch.setattr(fund_data, "get_nav_history", fetch)
    monkeypatch.setattr(fund_db, "save_nav", save)
    monkeypatch.setattr(fund_ledger, "save", lambda kind, key, value: queue.__setitem__(0, value))
    daily_pnl.retry_historical_nav(queue, float("inf"), recent_hk={"968999": frame})
    fetch.assert_not_called()
    assert [a["status"] for a in queue[0]["attempts"]] == [
        "awaiting_evidence", "awaiting_evidence", "date_missing"]
    daily_pnl.retry_historical_nav(queue, float("inf"))
    fetch.assert_called_once_with("968999", require_date=days[0])
    save.assert_not_called()
