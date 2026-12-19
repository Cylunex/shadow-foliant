from time import monotonic

import pandas as pd

from analysis.genome_bt_worker import portfolio_batch


def test_trigger_windows_match_dated_strategy_calls_and_isolate_work_columns():
    from datetime import datetime
    import numpy as np
    from analysis.backtest_engine import _trigger_dates, _normalize_df, STRATEGIES
    from analysis.strategy_composer import check_composed

    rng = np.random.default_rng(177)
    close = 11 * np.exp(np.cumsum(rng.normal(0.002, .032, 310)))
    bars = _normalize_df(pd.DataFrame({
        'Open': close * .98, 'High': close * 1.01, 'Low': close * .97,
        'Close': close, 'Volume': rng.lognormal(17, 1, len(close)),
    }, index=pd.bdate_range('2024-01-01', periods=len(close)))[::-1])
    original = bars.copy()
    dates = bars.date.iloc[260:300].tolist()
    # Legacy path: each strategy filters the entire frame by its own date argument.
    genes = [{'b': 'ma_above', 'p': {'period': 15}}]
    for sid in [*STRATEGIES, 'composed']:
        if sid == 'composed':
            func, params = check_composed, {'genes': genes}
        else:
            func = STRATEGIES[sid]['func']
            params = {'threshold': 15} if sid == 'turtle_trade' else {}
        expected = [day for day in dates
                    if func(('', ''), original, date=datetime.fromisoformat(day), **params)]
        assert _trigger_dates(bars, sid, dates[0], dates[-1], params) == expected, sid
    assert expected
    pd.testing.assert_frame_equal(bars, original)


def test_batch_reuses_only_results_with_matching_frozen_inputs(monkeypatch):
    bars = pd.DataFrame(
        {"Open": [10.0, 11.0], "High": [11.0, 12.0], "Low": [9.0, 10.0],
         "Close": [10.5, 11.5], "Volume": [1000, 1100]},
        index=pd.date_range("2026-11-17", periods=2),
    )
    variants = [{"id": 1, "base_strategy": "unknown_fixture", "params": {}}]
    tasks = [(code, "示例", bars, variants, "2026-11-17", 2)
             for code in ("600001", "600002")]
    saved = {}
    run = lambda tasks, seconds: portfolio_batch(
        tasks, saved.get, saved.__setitem__, deadline=monotonic() + seconds,
        cancelled=lambda: False,
    )
    bad = bars.set_axis([bars.index[0], bars.index[0]])
    first = run([("600002", "示例", bad, variants, "2026-11-17", 2), tasks[0]], 15)
    assert len(first) == 1 and len(saved) == 1
    assert first[0][0][1]["code"] == "600001"
    assert run(tasks, -1) == first
    with monkeypatch.context() as patch:
        patch.setattr("analysis.genome_bt_worker._CHECKPOINT_VERSION", "genome-backtest-v2")
        assert run(tasks, -1) == []
    changed = bars.assign(Close=[10.0, 11.0])
    assert run([("600001", "示例", changed, variants, "2026-11-17", 2)], -1) == []
    assert len(run(tasks, 15)) == len(saved) == 2


def test_worker_excludes_trades_crossing_split_and_pools_actual_wins(monkeypatch):
    import backtest_engine
    from analysis.genome_bt_worker import pooled_returns, run_stock

    trades = [
        {"trigger_date": "2026-09-01", "exit_date": "2026-09-03", "ret_pct": 5, "max_dd_pct": -1},
        {"trigger_date": "2026-09-03", "exit_date": "2026-09-04", "ret_pct": 100, "max_dd_pct": -20},
        {"trigger_date": "2026-09-04", "exit_date": "2026-09-06", "ret_pct": -6, "max_dd_pct": -9},
    ]
    monkeypatch.setattr(backtest_engine, "backtest_one", lambda *args, **kwargs: {"trades": trades})
    variants = [{"id": 1, "base_strategy": "unknown_fixture", "params": {}}]
    _, row = run_stock(("600001", "甲", None, variants, "2026-09-04", 2))[0]
    assert (row["trigger_count"], row["win_rate"], row["best_ret"], row["max_dd"]) == (1, 100, 5, -1)
    assert (row["ho_n"], row["ho_wins"], row["ho_return_sum"]) == (1, 0, -6)
    other = {**row, "trigger_count": 9, "wins": 0, "return_sum": -15}
    assert pooled_returns([row, other]) == (10, -1, 10)


def test_light_mode_keeps_partial_scan_status_and_does_not_replay_signals(monkeypatch):
    from unittest.mock import Mock
    import automation_config
    from jobs import jobs_hub as hub

    monkeypatch.setenv('DAILY_BACKTEST_FULL_WEEKDAYS', '')
    monkeypatch.setattr(automation_config, 'is_enabled', lambda job: True)
    monkeypatch.setattr(hub, '_skip_if_not_trading', lambda job: False)
    monkeypatch.setattr(hub, '_latest_job_run_since', lambda job, since: (
        {'status': 'error', 'error': 'execution_timeout: worker'}
        if job == 'daily_backtest' else {'status': 'partial'}))
    scan, logs = Mock(return_value='partial'), Mock()
    monkeypatch.setattr(hub, '_daily_strategy_scan', scan)
    monkeypatch.setattr(hub, '_log_run', logs)
    hub.task_daily_backtest()
    hub.task_daily_backtest(retry_only=True)
    scan.assert_called_once_with()
    assert [call.args for call in logs.call_args_list] == [('daily_backtest', 'partial')] * 2


def test_scheduled_retry_reuses_the_saved_cohort_and_variants(monkeypatch):
    from datetime import datetime
    import json

    import automation_config
    import portfolio_db
    import postmarket_digest
    import stock_data
    from analysis import genome_bt_worker, strategy_genome
    from jobs import jobs_hub as hub

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 11, 23, 19, 30, tzinfo=tz)

    holdings = [{'code': '600001', 'name': '甲'}, {'code': '600002', 'name': '乙'}]
    bars = pd.DataFrame({'Close': range(100, 180)})
    availability = {'600001', '600002'}
    snapshots = {}
    outcomes = []
    selections = []

    def variants(strategy, **kwargs):
        selections.append(strategy)
        return [{'id': len(selections), 'base_strategy': strategy, 'params': {'hold_days': 10}}]

    monkeypatch.setattr(hub, 'datetime', Clock)
    monkeypatch.setattr(hub, '_skip_if_not_trading', lambda job: False)
    monkeypatch.setattr(automation_config, 'is_enabled', lambda job: True)
    monkeypatch.setattr(hub, '_latest_job_run_since', lambda job, since: {
        'status': 'partial', 'error': 'resume_pending'
    } if job == 'daily_backtest' else {'status': 'partial'})
    monkeypatch.setattr(hub, '_log_run', lambda job, status, **kw: outcomes.append((status, kw['error'])))
    from types import SimpleNamespace
    now = [0]
    scans, deadlines = [], []
    monkeypatch.setattr(hub, 'time', SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(hub, '_daily_strategy_scan', lambda: scans.append(now[0]))
    monkeypatch.setattr(hub, 'get_indicator_snapshot', lambda key, *args: snapshots.get(key))

    def save_snapshot(key, value, *, freeze_on=None):
        payload = json.loads(json.dumps(value))
        if freeze_on:
            return snapshots.setdefault(key, payload)
        snapshots[key] = payload

    monkeypatch.setattr(hub, 'save_indicator_snapshot', save_snapshot)
    monkeypatch.setattr(postmarket_digest, 'add_section', lambda *args, **kw: None)
    monkeypatch.setattr(portfolio_db.portfolio_db, 'get_all_stocks', lambda: holdings)
    monkeypatch.setattr(stock_data.StockDataFetcher, 'get_stock_data',
                        lambda _, code, *a, **kw: bars if code in availability else None)
    monkeypatch.setattr(hub.datahub, 'index_kline', lambda *a: None)
    monkeypatch.setattr(hub.datahub, 'kline_quality', lambda *a, **kw: {'actionable': True})
    for name in ('init_genome_tables', 'seed_default_variants', 'ensure_composed_population'):
        monkeypatch.setattr(strategy_genome, name, lambda **kw: None)
    monkeypatch.setattr(strategy_genome, 'evolution_fitness_pool', lambda pool, **kw: pool)
    monkeypatch.setattr(strategy_genome, 'STRATEGY_PARAM_SPACE', {'enter': {}})
    monkeypatch.setattr(strategy_genome, 'get_variants_for_eval', variants)

    attempts = []
    def batch(tasks, *args, **kwargs):
        deadlines.append(kwargs['deadline'] - now[0])
        now[0] = kwargs['deadline']
        attempts.append([(code, frame['Close'].tolist(), variants, split, size)
                         for code, _, frame, variants, split, size in tasks])
        return [[('enter:1', {'code': '600001', 'trigger_count': 0})]]

    monkeypatch.setattr(genome_bt_worker, 'portfolio_batch', batch)
    hub.task_daily_backtest()

    holdings[:] = [{'code': '600003', 'name': '丙'}]
    availability.remove('600002')
    bars['Close'] += 10
    hub.task_daily_backtest(retry_only=True)

    assert deadlines == [2640, 3000]
    assert scans == [2640]
    assert selections == ['enter', 'composed']
    assert [task[0] for task in attempts[0]] == ['600001', '600002']
    assert attempts[1] == attempts[0]
    assert outcomes[-1][0] == 'partial'
    assert 'completed=1/2' in outcomes[-1][1] and 'inputs_missing=0' in outcomes[-1][1]
    assert snapshots['_genome_backtest_pending']['remaining'] == ['600002']
