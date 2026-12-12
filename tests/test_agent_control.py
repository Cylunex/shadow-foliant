import os
import json
import sqlite3
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

import pandas as pd

from selection.main_force_selector import MainForceStockSelector
from jobs import task_control
from jobs import ai_recommendation_monitor
from jobs import jobs_hub
from jobs.automation_config import REGISTRY
from data.factor_collector import _snapshot_date
from data.research_sync import ResearchSourceUnavailable
from monitor import monitor_db as monitor_db_module
from monitor.monitor_db import StockMonitorDatabase


def _sqlite_test_connect(path, **_kwargs):
    return sqlite3.connect(path)


class MainForceQualityTests(unittest.TestCase):
    def test_generic_candidates_are_not_main_force_results(self):
        selector = MainForceStockSelector()
        generic = pd.DataFrame([
            {'股票代码': '000001', '股票简称': '平安银行', '总市值': 1000},
            {'股票代码': '000002', '股票简称': '万科A', '总市值': 800},
        ])

        result = selector.get_top_stocks(generic, top_n=1)

        self.assertTrue(result.empty)

    def test_real_main_force_column_is_sorted(self):
        selector = MainForceStockSelector()
        rows = pd.DataFrame([
            {'股票代码': '000001', '主力资金流向': 10},
            {'股票代码': '000002', '主力资金流向': 30},
        ])

        result = selector.get_top_stocks(rows, top_n=1)

        self.assertEqual(result.iloc[0]['股票代码'], '000002')


class WencaiNotificationTests(unittest.TestCase):
    def test_reference_notification_shows_picks_and_unavailable_strategies(self):
        results = {
            '主力资金': (True, pd.DataFrame([
                {'股票代码': '600001.SH', '股票简称': '样例一'},
            ]), 'ok'),
            '低价擒牛': (False, None, '当日缓存缺失'),
        }

        text = jobs_hub._format_wencai_reference_notification(results)

        self.assertIn('仅供对照，不参与正式排名', text)
        self.assertIn('主力资金: 600001 样例一', text)
        self.assertIn('低价擒牛: ⚠️ 暂不可用（盘前缓存缺失）', text)
        self.assertIn('低估值: ⚠️ 暂不可用', text)


class MonitorDatabaseTests(unittest.TestCase):
    def test_single_monitor_mapping_and_name_update(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(monitor_db_module, 'USE_POSTGRES', False), \
                    mock.patch.object(monitor_db_module, 'db_connect', _sqlite_test_connect):
                db = StockMonitorDatabase(os.path.join(tmp, 'monitor.db'))
                monitor_id = db.add_monitored_stock(
                    '600519', '贵州茅台', '持有', {'min': 1400, 'max': 1500},
                    1700, 1350, trading_hours_only=False,
                )
                first = db.get_monitor_by_code('600519')
                self.assertFalse(first['trading_hours_only'])
                self.assertFalse(first['quant_enabled'])
                self.assertIsNone(first['quant_config'])

                db.update_monitored_stock(
                    monitor_id, '买入', {'min': 1450, 'max': 1520},
                    1750, 1380, 30, True, True, name='茅台')
                updated = db.get_monitor_by_code('600519')
                self.assertEqual(updated['name'], '茅台')
                self.assertTrue(updated['trading_hours_only'])


class RecommendationLifecycleTests(unittest.TestCase):
    def test_sqlite_table_initializes_and_recommendation_closes_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            original_path = ai_recommendation_monitor._DB_PATH
            original_ready = ai_recommendation_monitor._perf_cols_ready
            ai_recommendation_monitor._DB_PATH = os.path.join(tmp, 'recommendations.db')
            ai_recommendation_monitor._perf_cols_ready = False
            try:
                with mock.patch.object(ai_recommendation_monitor, 'USE_POSTGRES', False), \
                        mock.patch.object(ai_recommendation_monitor, 'db_connect',
                                          _sqlite_test_connect):
                    rec_id = ai_recommendation_monitor.save_recommendation(
                        '600519', '贵州茅台', source='test', rating='买入',
                        ref_price=100, take_profit=120, stop_loss=90)
                    rows = ai_recommendation_monitor.list_active(symbol='600519')
                    self.assertEqual(rows[0]['id'], rec_id)

                    closed = ai_recommendation_monitor.close_recommendation(
                        rec_id, reason='test', close_price=110)
                    self.assertTrue(closed['closed'])
                    self.assertEqual(closed['realized_pnl_pct'], 10.0)
                    self.assertEqual(
                        ai_recommendation_monitor.close_recommendation(
                            rec_id, reason='again', close_price=105)['error'],
                        'already_closed',
                    )
                    self.assertEqual(
                        ai_recommendation_monitor.list_active(symbol='600519'), [])
            finally:
                ai_recommendation_monitor._DB_PATH = original_path
                ai_recommendation_monitor._perf_cols_ready = original_ready


class RagDisabledTests(unittest.TestCase):
    def test_disabled_rag_does_not_call_embedding_service(self):
        from rag import service
        with mock.patch.dict(os.environ, {'RAG_ENABLED': 'false'}):
            with mock.patch.object(
                    service.embed_client, 'embed_one',
                    side_effect=AssertionError('disabled RAG must not embed')):
                self.assertEqual(service.semantic_search('任意查询'), [])
            result = service.ingest_all()
            self.assertTrue(result['disabled'])
            self.assertEqual(result['analysis'], 0)


class ScheduledDependencyTests(unittest.TestCase):
    def setUp(self):
        self.hub = jobs_hub._JobsHub()

    def tearDown(self):
        self.hub._executor.shutdown(wait=False)
        self.hub._manual_executor.shutdown(wait=False)

    def test_registry_exposes_hard_dependencies(self):
        for name in (
                'factor_collection', 'portfolio_indicator_snapshot',
                'eod_outcomes', 'daily_backtest'):
            self.assertEqual(REGISTRY[name]['depends_on'], ['kline_prefetch'])
        self.assertEqual(
            REGISTRY['mx_selection_review']['depends_on'], ['unified_selection'])

    def test_market_jobs_skip_when_calendar_missing_or_closed(self):
        today = datetime.now().date().isoformat()
        for consensus, expected_reason in (
            ({'ready': False}, 'calendar_consensus_incomplete'),
            ({'ready': True, 'latest_confirmed_open_date': '2026-09-24'},
             'non-trading day'),
        ):
            with mock.patch('data.research_store.ResearchStore') as store_class, \
                    mock.patch.object(jobs_hub, '_log_run') as log_run:
                store_class.return_value.calendar_consensus.return_value = consensus
                self.assertTrue(jobs_hub._skip_if_not_trading('test_job'))
            store_class.return_value.calendar_consensus.assert_called_once_with(
                today, inclusive=True)
            self.assertEqual(log_run.call_args.kwargs['error'], expected_reason)

    def test_direct_trading_day_guard_fails_closed_without_calendar(self):
        with mock.patch('data.research_store.ResearchStore') as store_class:
            store_class.return_value.calendar_consensus.return_value = {'ready': False}
            self.assertFalse(jobs_hub._is_trading_day(datetime(2026, 9, 25)))
            store_class.return_value.calendar_consensus.return_value = {
                'ready': True, 'latest_confirmed_open_date': '2026-09-28',
            }
            self.assertTrue(jobs_hub._is_trading_day(datetime(2026, 9, 28)))

    def test_calendar_refresh_runs_without_market_day_guard(self):
        today = datetime.now().date().isoformat()
        with mock.patch('data.research_sync.ResearchSynchronizer') as sync_class, \
                mock.patch.object(jobs_hub, '_skip_if_not_trading',
                                  side_effect=AssertionError('calendar must run on holidays')), \
                mock.patch.object(jobs_hub, '_log_run') as log_run:
            sync_class.return_value.store.calendar_consensus.return_value = {
                'ready': True, 'covered_provider_count': 2, 'latest_confirmed_open_date': today,
            }
            jobs_hub.task_research_calendar_refresh()
        sync_class.return_value.refresh_calendar_for_day.assert_called_once_with(today)
        self.assertEqual(log_run.call_args.args[:2], ('research_calendar_refresh', 'success'))

    def test_formal_selection_failure_does_not_run_external_candidate_fallback(self):
        with mock.patch.object(jobs_hub, '_skip_if_not_trading', return_value=False), \
                mock.patch(
                    'data.research_sync.ResearchSynchronizer.refresh_calendar_for_day',
                    side_effect=ValueError('bad calendar'),
                ) as refresh, mock.patch.object(jobs_hub, '_daily_candidate_pool') as fallback, \
                mock.patch.object(jobs_hub, '_log_run') as log_run:
            with self.assertRaisesRegex(ValueError, 'bad calendar'):
                jobs_hub.task_unified_selection()
        expected_selection_day = datetime.now().date().isoformat()
        refresh.assert_called_once_with(expected_selection_day)
        fallback.assert_not_called()
        log_run.assert_not_called()

    def test_monday_preopen_refreshes_calendar_through_selection_day(self):
        selector = mock.MagicMock()
        selector.policy.version = 'test-policy'
        selector.policy.policy_hash = 'test-hash'
        syncer = mock.MagicMock()
        syncer.store.expected_market_as_of.return_value = '2026-08-28'
        context = mock.MagicMock()
        context.market_cutoff = '2026-08-30'
        context.calendar_boundary.return_value = ('2026-08-31', False)

        with mock.patch('analysis.local_stock_selector.LocalStockSelector',
                           return_value=selector), \
                mock.patch('core.decision_context.DecisionContext.build',
                           return_value=context):
            returned_selector, returned_context, trade_date = (
                jobs_hub._preopen_research_context(syncer, '2026-08-31')
            )

        self.assertIs(returned_selector, selector)
        self.assertIs(returned_context, context)
        self.assertEqual(trade_date, '2026-08-28')
        syncer.refresh_calendar_for_day.assert_called_once_with('2026-08-31')
        syncer.store.expected_market_as_of.assert_called_once_with(
            '2026-08-31', inclusive=False
        )

    def test_research_sync_failure_propagates_to_scheduler(self):
        syncer = mock.MagicMock()
        syncer.sync_master.return_value = {'rows': 5569}
        syncer.sync_day.side_effect = RuntimeError(
            'trade calendar refresh failed and same-day consensus cache is unavailable'
        )
        with mock.patch.object(jobs_hub, '_skip_if_not_trading', return_value=False), \
                mock.patch('data.research_sync.ResearchSynchronizer',
                           return_value=syncer), \
                mock.patch.object(jobs_hub, '_log_run') as log_run:
            with self.assertRaisesRegex(RuntimeError, 'stage=daily_market failed'):
                jobs_hub.task_research_data_sync()
        log_run.assert_not_called()

    def test_empty_daily_market_names_source_and_retry_in_single_notice(self):
        syncer = mock.MagicMock()
        syncer.sync_master.return_value = {'quality_status': 'ok', 'industry_coverage': 1}
        syncer.sync_day.side_effect = ResearchSourceUnavailable('empty', source='zzshare/daily_market')
        with mock.patch.object(jobs_hub, '_skip_if_not_trading', return_value=False), \
                mock.patch('data.research_sync.ResearchSynchronizer', return_value=syncer), \
                mock.patch('jobs.decision_loop_jobs.refresh_quality') as refresh, \
                mock.patch.object(jobs_hub, '_log_run') as log_run, \
                mock.patch.object(jobs_hub, '_notify_data_unavailable') as notify:
            jobs_hub.task_research_data_sync()
        self.assertEqual(log_run.call_args.args, ('research_data_sync', 'degraded'))
        self.assertFalse(log_run.call_args.kwargs['notify'])
        refresh.assert_called_once_with(syncer.store)
        notify.assert_called_once()
        self.assertIn('前复权行情未返回记录', notify.call_args.args[1])
        self.assertIn('next_retry=20:05', notify.call_args.args[1])
        self.assertEqual(notify.call_args.kwargs['source'], 'zzshare/daily_market')
        syncer.store.update_selection_candidate_outcomes.assert_not_called()

    def test_research_sync_treats_late_valuation_as_expected_degradation(self):
        syncer = mock.MagicMock()
        syncer.sync_master.return_value = {
            'rows': 5570, 'quality_status': 'ok', 'industry_coverage': 1.0,
        }
        syncer.sync_day.return_value = {
            'quality_status': 'incomplete',
            'providers': {'zzshare': 5553},
            'coverage': 0.997,
            'market_quality_status': 'ok',
            'valuation_rows': 0,
            'valuation_coverage': 0.0,
            'valuation_quality_status': 'unavailable',
            'fund_flow_rows': 0,
            'calendar_quality_status': 'ok',
        }
        with mock.patch.object(jobs_hub, '_skip_if_not_trading', return_value=False), \
                mock.patch('data.research_sync.ResearchSynchronizer',
                           return_value=syncer), \
                mock.patch.object(jobs_hub, '_log_run') as log_run:
            jobs_hub.task_research_data_sync()

        self.assertEqual(log_run.call_args.args[:2], ('research_data_sync', 'success'))
        detail = log_run.call_args.kwargs['error']
        self.assertIn('degraded: valuation_source_not_ready', detail)
        self.assertIn('valuation_coverage=0.0%', detail)
        self.assertIn('fund_flow=0(optional)', detail)
        syncer.store.update_selection_candidate_outcomes.assert_not_called()

    def test_research_sync_retry_skips_when_today_is_complete(self):
        syncer = mock.MagicMock()
        syncer.repair_master_if_missing.return_value = {'repaired': False}
        syncer.store.completed_sync.return_value = True
        with mock.patch.object(jobs_hub, '_skip_if_not_trading', return_value=False), \
                mock.patch('data.research_sync.ResearchSynchronizer',
                           return_value=syncer), \
                mock.patch.object(jobs_hub, 'task_research_data_sync') as run_sync, \
                mock.patch.object(jobs_hub, '_log_run') as log_run:
            jobs_hub.task_research_data_sync_retry()
        run_sync.assert_not_called()
        self.assertEqual(log_run.call_args.args[:2],
                         ('research_data_sync_retry', 'skipped'))

    def test_research_sync_retry_uses_bounded_repair(self):
        syncer = mock.MagicMock()
        syncer.store.completed_sync.return_value = False
        syncer.repair_daily_market_if_missing.return_value = {
            'repair_mode': 'bulk_market_with_multi_source_valuation',
            'coverage': 0.997,
            'valuation_rows': 5212,
            'valuation_coverage': 0.936,
        }
        with mock.patch.object(jobs_hub, '_skip_if_not_trading', return_value=False), \
                mock.patch('data.research_sync.ResearchSynchronizer',
                           return_value=syncer), \
                mock.patch.object(jobs_hub, 'task_research_data_sync') as full_sync, \
                mock.patch.object(jobs_hub, '_log_run') as log_run:
            jobs_hub.task_research_data_sync_retry()

        full_sync.assert_not_called()
        syncer.repair_daily_market_if_missing.assert_called_once()
        self.assertEqual(log_run.call_args.args[:2],
                         ('research_data_sync_retry', 'success'))
        self.assertIn('valuation=5212', log_run.call_args.kwargs['error'])

    def test_research_sync_retry_classifies_unpublished_valuation_as_source_skip(self):
        syncer = mock.MagicMock()
        syncer.store.completed_sync.return_value = False
        pending = {
            'trade_date': datetime.now().strftime('%Y-%m-%d'),
            'coverage': 0.997,
            'market_quality_status': 'ok',
            'valuation_rows': 0,
            'valuation_quality_status': 'unavailable',
        }
        syncer.repair_daily_market_if_missing.side_effect = ResearchSourceUnavailable(
            'valuation pending', result=pending,
        )
        with mock.patch.object(jobs_hub, '_skip_if_not_trading', return_value=False), \
                mock.patch('data.research_sync.ResearchSynchronizer', return_value=syncer), \
                mock.patch.object(jobs_hub, '_log_run') as log_run, \
                mock.patch.object(jobs_hub, '_notify_data_unavailable') as notify:
            jobs_hub.task_research_data_sync_retry()

        self.assertEqual(log_run.call_args.args[:2],
                         ('research_data_sync_retry', 'skipped'))
        self.assertFalse(log_run.call_args.kwargs['notify'])
        self.assertIn('next_trading_day_08:35', log_run.call_args.kwargs['error'])
        notify.assert_called_once()

    def test_premarket_research_retry_uses_confirmed_previous_open_day(self):
        syncer = mock.MagicMock()
        syncer.store.completed_sync.return_value = False
        syncer.repair_daily_market_if_missing.return_value = {
            'repair_mode': 'bulk_market_with_multi_source_valuation',
            'coverage': 0.997,
            'valuation_rows': 5212,
            'valuation_coverage': 0.936,
        }
        with mock.patch.object(jobs_hub, '_skip_if_not_trading', return_value=False), \
                mock.patch('data.research_sync.ResearchSynchronizer', return_value=syncer), \
                mock.patch.object(
                    jobs_hub, '_preopen_research_context',
                    return_value=(mock.MagicMock(), mock.MagicMock(), '2026-09-01'),
                ), mock.patch.object(jobs_hub, '_log_run') as log_run:
            jobs_hub.task_research_data_sync_premarket_retry()

        syncer.store.completed_sync.assert_called_once_with('daily_market', '2026-09-01')
        syncer.repair_daily_market_if_missing.assert_called_once_with('2026-09-01')
        syncer.store.update_selection_candidate_outcomes.assert_called_once_with(repaired_day='2026-09-01')
        self.assertEqual(log_run.call_args.args[:2],
                         ('research_data_sync_premarket_retry', 'success'))

    def test_premarket_unpublished_valuation_keeps_formal_selection_fail_closed(self):
        syncer = mock.MagicMock()
        syncer.store.completed_sync.return_value = False
        pending = {
            'trade_date': '2026-09-01', 'coverage': 0.997,
            'market_quality_status': 'ok',
            'valuation_rows': 0, 'valuation_quality_status': 'unavailable',
        }
        syncer.repair_daily_market_if_missing.side_effect = ResearchSourceUnavailable(
            'valuation pending', result=pending,
        )
        with mock.patch.object(jobs_hub, '_skip_if_not_trading', return_value=False), \
                mock.patch('data.research_sync.ResearchSynchronizer', return_value=syncer), \
                mock.patch.object(
                    jobs_hub, '_preopen_research_context',
                    return_value=(mock.MagicMock(), mock.MagicMock(), '2026-09-01'),
                ), mock.patch.object(jobs_hub, '_log_run') as log_run, \
                mock.patch.object(jobs_hub, '_notify_data_unavailable') as notify:
            jobs_hub.task_research_data_sync_premarket_retry()

        self.assertEqual(log_run.call_args.args[:2],
                         ('research_data_sync_premarket_retry', 'skipped'))
        self.assertIn('formal_selection=fail_closed', log_run.call_args.kwargs['error'])
        notify.assert_called_once()

    def test_premarket_lagged_snapshot_reports_success_with_explicit_dates(self):
        syncer = mock.MagicMock()
        syncer.store.completed_sync.return_value = False
        syncer.repair_daily_market_if_missing.return_value = {
            'data_degraded': True, 'coverage': 0.997, 'valuation_rows': 0,
            'selection_valuation': {
                'valuation_as_of': '2026-08-31', 'valuation_stale_trading_days': 1,
                'valuation_coverage': .936,
            },
        }
        with mock.patch.object(jobs_hub, '_skip_if_not_trading', return_value=False), \
                mock.patch('data.research_sync.ResearchSynchronizer', return_value=syncer), \
                mock.patch.object(jobs_hub, '_preopen_research_context',
                                  return_value=(None, None, '2026-09-01')), \
                mock.patch.object(jobs_hub, '_log_run') as log_run, \
                mock.patch.object(jobs_hub, '_notify_data_unavailable') as notify:
            jobs_hub.task_research_data_sync_premarket_retry()
        self.assertEqual(log_run.call_args.args[:2],
                         ('research_data_sync_premarket_retry', 'success'))
        self.assertIn('selection_ready=true data_complete=false', log_run.call_args.kwargs['error'])
        self.assertIn('valuation_as_of=2026-08-31', log_run.call_args.kwargs['error'])
        notify.assert_not_called()

    def test_unified_selection_without_usable_valuation_skips_without_traceback(self):
        syncer = mock.MagicMock()
        selector = mock.MagicMock()
        syncer.repair_daily_market_if_missing.side_effect = ResearchSourceUnavailable(
            'pending', result={'coverage': .997, 'valuation_rows': 0},
        )
        with mock.patch.object(jobs_hub, '_skip_if_not_trading', return_value=False), \
                mock.patch('data.research_sync.ResearchSynchronizer', return_value=syncer), \
                mock.patch.object(jobs_hub, '_preopen_research_context',
                                  return_value=(selector, None, '2026-09-01')), \
                mock.patch.object(jobs_hub, '_log_run') as log_run, \
                mock.patch.object(jobs_hub, '_notify_data_unavailable') as notify:
            jobs_hub.task_unified_selection()
        self.assertEqual(log_run.call_args.args[:2], ('unified_selection', 'skipped'))
        self.assertEqual(notify.call_args.kwargs['source'], 'valuation/multi-source')
        selector.run.assert_not_called()

    def test_research_outer_timeouts_allow_valuation_to_finish(self):
        self.assertEqual(jobs_hub._TASK_HARD_TIMEOUTS['research_data_sync'], 1200)
        self.assertEqual(jobs_hub._TASK_HARD_TIMEOUTS['research_data_sync_retry'], 900)
        self.assertEqual(jobs_hub._TASK_HARD_TIMEOUTS['research_data_sync_premarket_retry'], 600)

    def test_unavailable_notice_uses_known_source_and_keeps_retry_visible(self):
        from notify.plain_language import compact_notification
        detail = jobs_hub._valuation_unavailable_detail(
            '2026-09-01', {'coverage': .997, 'valuation_rows': 0},
            next_retry='unified_selection_09:45',
        )
        with mock.patch.dict(jobs_hub._ERR_NOTIFY_LAST, {}, clear=True), \
                mock.patch('notification_router.send') as send, \
                mock.patch.object(jobs_hub, '_current_unhealthy_sources',
                                  return_value=['unrelated']):
            jobs_hub._notify_data_unavailable(
                'research_data_sync_premarket_retry', detail, source='valuation/multi-source'
            )
        body = compact_notification('report', send.call_args.args[2])
        self.assertIn('日K 2026-09-01：覆盖 99.7%，已达标', body)
        self.assertIn('next_retry=unified_selection_09:45', body)
        self.assertNotIn('妙想', body)
        self.assertNotIn('unrelated', body)

    def test_selection_warning_does_not_truncate_any_of_five_final_candidates(self):
        from analysis.selection_finalizer import format_final_selection
        from notify.plain_language import compact_notification
        note = jobs_hub._selection_data_note({
            'data_degraded': True, 'market_as_of': '2026-09-01',
            'valuation_as_of': '2026-08-31', 'valuation_stale_trading_days': 1,
        })
        rows = [{'code': str(i), 'name': f'候选{i}'} for i in range(5)]
        body = compact_notification('report', note + format_final_selection(rows))
        self.assertIn('行情 2026-09-01', body)
        self.assertIn('2026-08-31 估值', body)
        for i in range(5):
            self.assertIn(f'候选{i}', body)

    def test_scheduled_consumers_read_today_formal_artifacts_only(self):
        formal = {
            'selection_date': datetime.now().strftime('%Y-%m-%d'),
            'artifacts': {
                'formal_top15': {'payload': [
                    {'code': '600001', 'rank': 1, 'assigned_lane': 'core'},
                    {'code': '600002', 'rank': 2, 'assigned_lane': 'satellite'},
                ]},
                'formal_top5': {'payload': [
                    {'code': '600002', 'rank': 1, 'assigned_lane': 'satellite'},
                ]},
                'display_overlay': {'payload': [
                    {'code': '600001', 'name': '甲'}, {'code': '600002', 'name': '乙'},
                ]},
            },
        }
        with mock.patch('data.research_store.ResearchStore') as store_type:
            store_type.return_value.latest_formal_selection.return_value = formal
            self.assertEqual(jobs_hub._last_selection_picks(), ['600001', '600002'])
            self.assertEqual(jobs_hub._last_selection_picks('top5'), ['600002'])
            self.assertEqual(jobs_hub._formal_selection_rows('top5')[0]['name'], '乙')

    def test_naive_job_timestamp_is_stored_as_shanghai_time(self):
        normalized = jobs_hub._normalize_run_timestamp('2026-08-17T16:30:00')
        parsed = datetime.fromisoformat(normalized)

        self.assertEqual(parsed.utcoffset(), timedelta(hours=8))
        self.assertEqual(parsed.hour, 16)

    def test_pending_dependency_defers_without_consuming_worker(self):
        pending = {
            'state': 'pending',
            'dependencies': ('parent_job',),
            'details': [{
                'state': 'pending', 'dependency': 'parent_job', 'reason': 'running',
            }],
        }
        ready = {
            'state': 'ready',
            'dependencies': ('parent_job',),
            'details': [{
                'state': 'ready', 'dependency': 'parent_job', 'reason': 'success',
            }],
        }
        runner = self.hub._wrap('test_child_job', lambda: None)
        with mock.patch.object(self.hub._executor, 'submit') as submit:
            with mock.patch.object(jobs_hub, '_dependency_decision',
                                   return_value=pending):
                runner()
            submit.assert_not_called()
            self.assertIn('test_child_job', self.hub._deferred)

            with mock.patch.object(jobs_hub, '_dependency_decision',
                                   return_value=ready):
                self.hub._poll_deferred_tasks()
            submit.assert_called_once()
            self.assertNotIn('test_child_job', self.hub._deferred)

    def test_failed_dependency_is_skipped_not_executed(self):
        blocked = {
            'state': 'blocked',
            'dependencies': ('parent_job',),
            'details': [{
                'state': 'blocked', 'dependency': 'parent_job', 'reason': 'error',
            }],
        }
        runner = self.hub._wrap('test_child_job', lambda: None)
        with mock.patch.object(self.hub._executor, 'submit') as submit, \
                mock.patch.object(jobs_hub, '_log_run') as log_run, \
                mock.patch.object(jobs_hub, '_dependency_decision',
                                  return_value=blocked):
            runner()

        submit.assert_not_called()
        self.assertEqual(log_run.call_args.args[1], 'skipped')
        self.assertIn('dependency_failed', log_run.call_args.kwargs['error'])

    def test_restart_recovers_only_due_dependency_chain(self):
        when = (datetime.now().astimezone() - timedelta(minutes=1)).strftime('%H:%M')
        self.hub._registered = [{
            'name': 'test_child_job', 'when': when, 'job': mock.Mock(),
            'func': lambda: None, 'args': (), 'kwargs': {},
        }]
        pending = {
            'state': 'pending',
            'dependencies': ('parent_job',),
            'details': [{
                'state': 'pending', 'dependency': 'parent_job', 'reason': 'running',
            }],
        }
        with mock.patch.object(jobs_hub, '_job_dependencies',
                               return_value=('parent_job',)), \
                mock.patch.object(jobs_hub, '_latest_job_run_today',
                                  return_value=None), \
                mock.patch.object(jobs_hub, '_dependency_decision',
                                  return_value=pending), \
                mock.patch.object(self.hub._executor, 'submit') as submit:
            self.hub._recover_due_dependencies()

        submit.assert_not_called()
        self.assertIn('test_child_job', self.hub._deferred)

    def test_execution_timeout_is_error_not_generic_data_source_report(self):
        name = 'test_execution_timeout'
        with mock.patch.dict(jobs_hub._TASK_HARD_TIMEOUTS, {name: 0.02}), \
                mock.patch('jobs.isolated_runtime.run_isolated_task', return_value={
                    'status': 'timeout', 'terminated': True, 'isolation': 'spawn',
                }), \
                mock.patch.object(jobs_hub, '_log_run') as log_run, \
                mock.patch.object(jobs_hub, '_notify_execution_timeout') as notify, \
                mock.patch.object(jobs_hub, '_notify_data_unavailable') as data_notice:
            jobs_hub._run_with_log(name, lambda: time.sleep(0.06))

        self.assertEqual(log_run.call_args.args[1], 'error')
        self.assertIn('execution_timeout', log_run.call_args.kwargs['error'])
        notify.assert_called_once()
        data_notice.assert_not_called()

    def test_dependency_timeout_is_skipped_and_cancels_barrier(self):
        name = 'test_dependency_timeout'
        with mock.patch.dict(jobs_hub._TASK_HARD_TIMEOUTS, {name: 0.02}), \
                mock.patch('jobs.isolated_runtime.run_isolated_task', return_value={
                    'status': 'deadline_exceeded', 'terminated': True,
                    'waiting_on': 'parent_job', 'isolation': 'spawn',
                }), \
                mock.patch.object(jobs_hub, '_log_run') as log_run, \
                mock.patch.object(jobs_hub, '_notify_dependency_wait') as notify, \
                mock.patch.object(jobs_hub, '_notify_execution_timeout') as execution_notice:
            jobs_hub._run_with_log(name, lambda: None)

        statuses = [call.args[1] for call in log_run.call_args_list]
        self.assertIn('skipped', statuses)
        notify.assert_called_once()
        execution_notice.assert_not_called()


class FactorCollectorDateTests(unittest.TestCase):
    def test_score_helper_resolves_to_project_scripts_package(self):
        from scripts.daily_signal_scan import _calc_stock_scores

        self.assertTrue(callable(_calc_stock_scores))
        expected = Path(__file__).resolve().parents[1] / 'scripts' / 'daily_signal_scan.py'
        self.assertEqual(Path(_calc_stock_scores.__code__.co_filename).resolve(), expected)

    def test_snapshot_date_does_not_double_apply_cst_offset(self):
        local_time = datetime(2026, 7, 29, 17, 13)
        self.assertEqual(_snapshot_date(local_time), '2026-07-29')


class AsyncTaskControlTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.original_db_path = task_control._DB_PATH
        self.original_initialized = task_control._INITIALIZED
        self.original_resolve = task_control._resolve_task
        self.original_stale_check = task_control._LAST_STALE_CHECK
        self.original_connect = task_control.db_connect
        self.original_pg = task_control.USE_POSTGRES
        task_control._DB_PATH = os.path.join(self.tmp.name, 'task_runs.db')
        task_control._INITIALIZED = False
        task_control._LAST_STALE_CHECK = 0.0
        task_control.db_connect = _sqlite_test_connect
        task_control.USE_POSTGRES = False

    def tearDown(self):
        task_control._DB_PATH = self.original_db_path
        task_control._INITIALIZED = self.original_initialized
        task_control._resolve_task = self.original_resolve
        task_control._LAST_STALE_CHECK = self.original_stale_check
        task_control.db_connect = self.original_connect
        task_control.USE_POSTGRES = self.original_pg
        self.tmp.cleanup()

    def test_submit_is_async_queryable_and_idempotent(self):
        calls = []

        def fake_task():
            calls.append('called')
            return {'value': 42}

        task_control._resolve_task = lambda _name: fake_task
        first = task_control.submit_task(
            'fake_job', requested_by='test', idempotency_key='same-intent')
        second = task_control.submit_task(
            'fake_job', requested_by='test', idempotency_key='same-intent')

        self.assertTrue(first['accepted'])
        self.assertEqual(second['run_id'], first['run_id'])
        self.assertTrue(second['duplicate'])

        claimed = task_control.claim_next_task('test-worker')
        self.assertEqual(claimed['run_id'], first['run_id'])
        task_control.execute_claimed_task(claimed)
        row = task_control.get_task_run(first['run_id'])

        self.assertIsNotNone(row)
        self.assertEqual(row['status'], 'success')
        self.assertEqual(row['result']['return_value']['value'], 42)
        self.assertEqual(calls, ['called'])

    def test_legacy_selection_snapshot_is_not_authoritative(self):
        task_control._init_db()
        conn = task_control.db_connect(task_control._DB_PATH)
        conn.execute('''
            INSERT INTO indicator_snapshots(symbol, snapshot_date, indicators)
            VALUES (?, ?, ?)
        ''', ('_last_selection', '2020-01-01', json.dumps({'picks': ['600519']})))
        conn.commit()
        conn.close()

        with mock.patch("data.research_store.ResearchStore") as store_type:
            store_type.return_value.latest_formal_selection.return_value = None
            artifact = task_control.latest_selection_artifact()

        self.assertEqual(artifact['status'], 'missing')
        self.assertEqual(artifact['data']['picks'], [])
        self.assertTrue(artifact['meta']['warnings'])

    def test_stale_worker_is_requeued_then_interrupted_after_retry_limit(self):
        task_control._resolve_task = lambda _name: lambda: None
        submitted = task_control.submit_task(
            'fake_job', requested_by='test', idempotency_key='recover', max_attempts=2)
        first = task_control.claim_next_task('worker-1')
        self.assertEqual(first['attempts'], 1)

        stale = (datetime.now().astimezone() - timedelta(minutes=10)).isoformat(
            timespec='seconds')
        conn = task_control.db_connect(task_control._DB_PATH)
        conn.execute(
            'UPDATE manual_task_runs SET heartbeat_at=? WHERE run_id=?',
            (stale, submitted['run_id']),
        )
        conn.commit()
        conn.close()
        task_control._LAST_STALE_CHECK = 0.0

        recovered = task_control.recover_stale_runs(stale_after_seconds=60)
        self.assertEqual(recovered['requeued'], 1)
        self.assertEqual(task_control.get_task_run(submitted['run_id'])['status'], 'queued')

        second = task_control.claim_next_task('worker-2')
        self.assertEqual(second['attempts'], 2)
        conn = task_control.db_connect(task_control._DB_PATH)
        conn.execute(
            'UPDATE manual_task_runs SET heartbeat_at=? WHERE run_id=?',
            (stale, submitted['run_id']),
        )
        conn.commit()
        conn.close()
        task_control._LAST_STALE_CHECK = 0.0

        exhausted = task_control.recover_stale_runs(stale_after_seconds=60)
        row = task_control.get_task_run(submitted['run_id'])
        self.assertEqual(exhausted['interrupted'], 1)
        self.assertEqual(row['status'], 'interrupted')
        self.assertIsNone(task_control.claim_next_task('worker-3'))


if __name__ == '__main__':
    unittest.main()
