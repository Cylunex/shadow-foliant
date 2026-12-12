import math
from unittest.mock import patch

import pytest

import _bootstrap  # noqa: F401
import performance
import benchmark


def test_withdrawal_is_not_a_drawdown_and_real_loss_recovers_on_return_path():
    equity = [('2026-01-01', 100), ('2026-01-02', 50), ('2026-01-03', 50)]
    assert performance.risk_metrics(equity, {'2026-01-02': -50})['max_drawdown_pct'] == 0
    equity = [('2026-01-01', 100), ('2026-01-02', 90), ('2026-01-03', 190),
              ('2026-01-04', 190 / .9)]
    risk = performance.risk_metrics(equity, {'2026-01-03': 100})
    assert risk['max_drawdown_pct'] == -10
    assert risk['dd_peak_date'] == '2026-01-01'
    assert risk['dd_trough_date'] == '2026-01-02'
    assert risk['dd_recover_date'] == '2026-01-04'


def test_missing_snapshot_day_includes_intermediate_flow_in_all_metrics():
    from datetime import date, timedelta
    days = [(date(2026, 1, 1) + timedelta(days=i)).isoformat() for i in range(23)]
    equity = [(days[0], 100)] + [(d, 130) for d in days[2:]]
    flows = {days[1]: 30}
    assert performance.twr(equity, flows)['twr_pct'] == 0
    risk = performance.risk_metrics(equity, flows)
    assert risk['volatility_pct'] == risk['max_drawdown_pct'] == 0
    assert risk['sharpe'] is None
    with patch('portfolio_snapshot.get_snapshots', return_value=[
            {'snap_date': d, 'total_mv': v} for d, v in equity]), \
            patch('performance._flows_from_trades', return_value=(flows, [])):
        assert all(v == 0 for _, v in benchmark._portfolio_cum_series())


@pytest.mark.parametrize('equity,flows', [
    ([('2026-01-01', 100), ('2026-01-02', math.nan), ('2026-01-03', 100)], {}),
    ([('2026-01-01', 100), ('2026-01-01', 110)], {}),
    ([('2026-01-02', 100), ('2026-01-01', 110)], {}),
    ([('2026-01-01', 100), ('2026-01-02', 100)], {'2026-01-02': math.inf}),
    ([('2026-01-01', 100), ('2026-01-02', 10), ('2026-01-03', 11)], {}),
])
def test_bad_interval_cannot_be_silently_dropped(equity, flows):
    assert performance.twr(equity, flows) is None
    assert performance.risk_metrics(equity, flows) is None


def test_complete_liquidation_retains_the_final_observation():
    equity = [('2026-01-01', 100), ('2026-01-02', 110), ('2026-01-03', 0)]
    assert performance.twr(equity, {'2026-01-03': -110})['twr_pct'] == 10
    assert performance.risk_metrics(equity, {'2026-01-03': -110})['max_drawdown_pct'] == 0


@pytest.mark.parametrize('flows', [
    [('2026-01-01', -100), ('2026-01-01', 100)],
    [('2026-01-01', -100), ('2027-01-01', math.nan)],
    [('2026-01-01', -100), ('2026-01-01', 100), ('2027-01-01', -50), ('2027-01-01', 50)],
])
def test_xirr_does_not_invent_a_rate_for_degenerate_inputs(flows):
    assert performance.xirr(flows) is None


def test_xirr_and_summary_use_the_same_opening_and_closing_window():
    assert performance.xirr([('2025-01-01', -100), ('2026-01-01', 110)]) == 10
    snaps = [{'snap_date':'2025-01-01', 'total_mv':100}, {'snap_date':'2026-01-01', 'total_mv':110}]
    with patch('portfolio_snapshot.get_snapshots', return_value=snaps), \
            patch.object(performance, '_flows_from_trades', return_value=(
                {'2024-01-01': 1000, '2026-02-01': 1000},
                [('2024-01-01', -1000), ('2026-02-01', -1000)])), \
            patch.object(performance, 'attribution', return_value={}):
        assert performance.summary()['xirr_pct'] == 10


def test_daily_cashflows_drive_both_metrics_and_read_failures_are_unknown():
    from datetime import date

    with patch('portfolio_db.portfolio_db.daily_trade_cashflows', return_value=[
        (date(2026, 1, 1), 20), (date(2026, 1, 2), -10),
    ]):
        assert performance._flows_from_trades() == (
            {'2026-01-01':20, '2026-01-02':-10}, [('2026-01-01',-20), ('2026-01-02',10)])
    with patch('portfolio_db.portfolio_db.daily_trade_cashflows', side_effect=RuntimeError('offline')), \
            patch('portfolio_snapshot.get_snapshots', return_value=[
                {'snap_date':'2026-01-01', 'total_mv':100}, {'snap_date':'2026-01-02', 'total_mv':110}]), \
            patch.object(performance, 'attribution', return_value={}):
        report = performance.summary()
        assert report['twr'] is report['risk'] is report['xirr_pct'] is None
        assert report['warnings']


def test_benchmark_and_summary_read_the_same_cashflow_window():
    from datetime import date
    rows = [(date(2026, 1, 2), 10)]
    snaps = [{'snap_date':'2026-01-01', 'total_mv':100}, {'snap_date':'2026-01-03', 'total_mv':110}]
    with patch('portfolio_db.portfolio_db.daily_trade_cashflows', return_value=rows) as read, \
            patch('portfolio_snapshot.get_snapshots', return_value=snaps), \
            patch.object(performance, 'attribution', return_value={}):
        assert performance.summary()['twr']['twr_pct'] == 0
        assert benchmark._portfolio_cum_series() == [('2026-01-01', 0), ('2026-01-03', 0)]
        assert all(call.args == ('2026-01-01', '2026-01-03') for call in read.call_args_list)


def test_stale_or_missing_benchmark_endpoint_cannot_report_excess():
    with patch.object(benchmark, '_portfolio_cum_series', return_value=[
            ('2026-01-01', 0), ('2026-01-03', 10)]):
        for quotes in ({'2026-01-01':100, '2026-01-02':110},
                       {'2026-01-02':100, '2026-01-03':110},
                       {'2026-01-01':100, '2026-01-03':math.nan}):
            with patch.object(benchmark, '_index_close_map', return_value=quotes):
                result = benchmark.compare()
                assert result['excess_pct'] is None
                assert result['comparison_status'] == 'unmatched_endpoint_dates'
        with patch.object(benchmark, '_index_close_map', return_value={'2026-01-01':100, '2026-01-03':105}):
            assert benchmark.compare()['excess_pct'] == 5


def test_irr_guards_short_ambiguous_and_small_flows_and_keeps_reinvestments():
    import fund_dca

    assert performance.xirr([('2026-01-01', -100), ('2026-01-02', 101)]) is None
    # Annual flows have three roots: 10%, 20%, 30%.
    flows = list(zip(['2021-01-01', '2022-01-01', '2023-01-01', '2024-01-01'],
                     [-1000, 3600, -4310, 1716]))
    assert performance.xirr(flows) is None
    assert fund_dca.xirr(flows) is None
    reinvest = [(d, a) for (d, _), a in zip(flows, [-100, 10, -10, 100])]
    assert performance.xirr(reinvest) == 0
    assert fund_dca.xirr(reinvest) is None
    for multiplier in (1, 1e-10, 1e12):
        flows = [('2025-01-01', -100 * multiplier), ('2026-01-01', 110 * multiplier)]
        assert performance.xirr(flows) == 10
        assert fund_dca.xirr(flows) == pytest.approx(.1)
    assert performance.xirr([('2025-01-01', -100), ('2025-12-31T16:00:00Z', 110)]) == 10


def test_drawdown_after_a_recovery_tracks_both_episodes():
    equity = list(zip(['2026-01-01', '2026-01-02', '2026-01-03', '2026-01-04'], [100, 80, 100, 95]))
    risk = performance.risk_metrics(equity, {})
    assert risk['max_drawdown_pct'] == -20
    assert risk['dd_recover_date'] == '2026-01-03'
    assert risk['current_drawdown_pct'] == -5
    assert risk['current_peak_date'] == '2026-01-03'
    assert performance.risk_metrics(equity[:2])['max_drawdown_pct'] == -20


def test_sparse_benchmark_never_forward_fills_interior_points_or_endpoints():
    days = ['2026-01-01', '2026-01-02', '2026-01-03']
    with patch.object(benchmark, '_portfolio_cum_series', return_value=list(zip(days, [0, 1, 2]))), \
            patch.object(benchmark, '_index_close_map', return_value={days[0]: 100, days[2]: 101}):
        result = benchmark.compare()
    assert result['benchmark'] == [0, None, 1]
    assert result['excess_pct'] == 1
    assert result['missing_benchmark_points'] == 1
    assert result['comparison_status'] == 'partial'
