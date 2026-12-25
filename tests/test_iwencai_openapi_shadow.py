"""OpenAPI shadow contracts; no provider access or secret material in tests."""
from contextlib import nullcontext
from datetime import datetime, timezone, timedelta
import io
import json
import pytest
from unittest.mock import patch

from analysis.miaoxiang import diagnosis_verdict
from data.sources import iwencai_openapi as source
from data.sources import pywencai as legacy_source
from selection.wencai_query_contract import ORDER, QUERIES


class Response:
    def __init__(self, payload, status=200, headers=None):
        self.status_code = status
        self.headers = headers or {}
        self.raw = io.BytesIO(json.dumps(payload).encode())

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def iter_content(self, chunk_size=8192):
        while chunk := self.raw.read(chunk_size):
            yield chunk


class Session:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.responses.pop(0)


def test_exact_queries_and_fixed_order():
    assert ORDER == ('低价擒牛', '低估值', '主力资金', '小市值', '净利增长')
    assert all('沪深两市A股' in QUERIES[group] for group in ORDER[:-1])
    assert QUERIES['低估值'] == (
        '沪深两市A股，非ST，非科创板，非创业板，市盈率(ttm)<=20，'
        '市净率<=1.5，股息率>=1%，资产负债率<=30%，流通市值由小到大'
    )
    assert '上一交易日主力资金净流入额由大到小排名' in QUERIES['主力资金']
    assert '显示上一交易日主力资金净流入额' in QUERIES['主力资金']
    assert '显示最新价、归母净利润同比增长率、成交额' in QUERIES['低价擒牛']
    assert '最新报告期归母净利润同比增长率≥10%' in QUERIES['净利增长']
    assert '上一交易日成交额由小到大' in QUERIES['净利增长']


def test_missing_key_has_no_network_request(monkeypatch):
    monkeypatch.delenv('IWENCAI_API_KEY', raising=False)
    monkeypatch.delenv('IWENCAI_API_KEY_FILE', raising=False)
    session = Session([])
    result = source.run_group('低价擒牛', session=session)
    assert result['status'] == 'credential_missing'
    assert session.calls == []


def test_trial_switch_blocks_legacy_before_transport(monkeypatch):
    monkeypatch.setenv('WENCAI_REFERENCE_SOURCE', 'openapi_trial')
    assert legacy_source.breaker_open()
    with patch.object(legacy_source, 'pywencai', create=True) as transport:
        try:
            legacy_source.pywencai_get('低价擒牛', group='低价擒牛')
            assert False, 'legacy call must be rejected'
        except legacy_source.PyWencaiRequestRejected:
            pass
        transport.assert_not_called()


def test_restricted_env_file_extracts_only_iwencai_key(tmp_path, monkeypatch):
    path = tmp_path / 'keys.env'
    path.write_text('OTHER_KEY=unrelated\nIWENCAI_API_KEY="test-key"\n')
    path.chmod(0o600)
    monkeypatch.delenv('IWENCAI_API_KEY', raising=False)
    monkeypatch.setenv('IWENCAI_API_KEY_FILE', str(path))
    assert source.configured_key() == 'test-key'
    path.chmod(0o644)
    assert source.configured_key() == ''


def test_pagination_schema_provenance_and_bounded_output():
    first = [{'股票代码': f'{i:06d}.SZ', '股票简称': '测试',
              '最新价[20260918]': 10} for i in range(1, 21)]
    second = [{'股票代码': f'{i:06d}.SZ', '股票简称': '测试',
               '最新价[20260918]': 10} for i in range(21, 23)]
    session = Session([
        Response({'datas': first, 'code_count': 22, 'chunks_info': {}}),
        Response({'datas': second, 'code_count': 22, 'chunks_info': {}}),
    ])
    with patch('data.sources.iwencai_openapi.provider_slot', return_value=nullcontext()):
        result = source.run_group('低价擒牛', session=session, key='test-key')
    assert result['status'] == 'semantic_unverified'
    assert result['parsed_conditions_verified'] is False
    assert result['target_top_n'] == 5
    assert result['top_n_coverage'] is True
    assert result['pagination_complete'] is True
    assert 'required_metric_missing_or_ambiguous' in result['failure_reasons']
    assert 'provider_condition_parse_receipt_unavailable' in result['audit_warnings']
    assert result['reported_count'] == 22
    assert result['returned_count'] == 22
    assert result['pages_fetched'] == 2
    assert result['data_as_of'] == '20260918'
    assert result['picks'] == [f'{i:06d}' for i in range(1, 6)]
    assert result['pick_details'] == [
        {'symbol': f'{i:06d}', 'name': '测试'} for i in range(1, 6)
    ]
    assert [call[1]['json']['page'] for call in session.calls] == ['1', '2']
    assert all(call[0] == source.URL for call in session.calls)
    assert all(call[1]['headers']['X-Claw-Skill-Id'] == source.SKILL_ID
               for call in session.calls)
    assert session.trust_env is False
    assert all(call[1]['proxies'] == {'http': '', 'https': '', 'all': ''}
               for call in session.calls)


def test_exact_market_cap_field_excludes_market_cap_growth():
    rows = [{'总市值[20260921]': 1_000_000_000,
             '总市值同比增长率[20260921]': 12.0}]
    field, evidence = source._field_evidence(rows, ('总市值',))
    assert field == '总市值[20260921]'
    assert evidence['ambiguous_numeric_fields'] is False


def test_market_cap_growth_alone_cannot_prove_absolute_market_cap():
    field, _ = source._field_evidence([{'总市值同比增长率[20260921]': 12.0}], ('总市值',))
    assert field is None


@pytest.mark.parametrize('value', [float('nan'), float('inf'), -float('inf'), True, 10 ** 400])
def test_nonfinite_or_boolean_metric_is_not_numeric_evidence(value):
    field, evidence = source._field_evidence([{'成交额[20260921]': value}], ('成交额',))
    assert field is None
    assert evidence['candidates'][0]['numeric_rows'] == 0


@pytest.mark.parametrize('code', ['900001.SH', '200001.SZ', '510300.SH', '600001.SZ', '000001.SH'])
def test_exchange_suffix_alone_cannot_prove_a_share_scope(code):
    assert 'not_shenzhen_or_shanghai_a_share' in source._scope_rejections(
        '主力资金', {'股票代码': code, '股票简称': '测试'})


def test_duplicate_rows_cannot_prove_top_n_coverage():
    rows = [{'股票代码': '600001.SH', '股票简称': '测试',
             '主力资金流向[20260921]': 100.0}] * 20
    session = Session([Response({'datas': rows, 'code_count': 20})])
    with patch.object(source, 'provider_slot', return_value=nullcontext()):
        result = source.run_group('主力资金', session=session, key='test-key')
    assert result['semantic_verified'] is False
    assert result['top_n_coverage'] is False
    assert result['stock_scope_verified'] is False


def test_invalid_calendar_date_is_not_verified():
    rows = [{'股票代码': f'600{i:03d}.SH', '股票简称': '测试',
             '主力资金流向[20260931]': 100.0 - i} for i in range(20)]
    result = source._semantic_checks('主力资金', rows, QUERIES['主力资金'])
    assert result['as_of_verified'] is False
    assert result['local_conditions_verified'] is False


def test_error_body_is_not_treated_as_empty_result():
    session = Session([Response({'code': 401, 'message': 'unauthorized'})])
    with patch('data.sources.iwencai_openapi.provider_slot', return_value=nullcontext()):
        result = source.run_group('低估值', session=session, key='test-key')
    assert result['status'] == 'invalid_schema'
    assert result['schema_valid'] is False
    assert 'message' not in result


def test_http_429_sets_cooldown_without_retry():
    session = Session([Response({}, status=429, headers={'Retry-After': '240'})])
    with patch('data.sources.iwencai_openapi.provider_slot', return_value=nullcontext()), \
         patch('data.sources.iwencai_openapi.set_provider_cooldown') as cooldown:
        result = source.run_group('低估值', session=session, key='test-key')
    assert result['status'] == 'http_429'
    assert len(session.calls) == 1
    cooldown.assert_called_once_with('iwencai_openapi', 240)


def test_premarket_sampling_cache_is_reused_after_formal_selection(tmp_path, monkeypatch):
    from jobs import jobs_hub as hub
    from data import research_store

    path = tmp_path / 'premarket.json'
    today = datetime.now(timezone(timedelta(hours=8))).date().isoformat()
    calls = []
    saved = []
    sample = source.run_shadow(group_runner=lambda name: {
        'name': name, 'status': 'semantic_unverified',
        'picks': ['000001'], 'schema_valid': True, 'returned_count': 1,
    })

    class Store:
        def __init__(self, **_kwargs):
            pass

        def latest_formal_selection(self):
            return {
                'run_id': 'formal-1', 'selection_date': today,
                'artifacts': {'wencai_strategy_runs': {'payload': {
                    'strategies': {name: {
                        'status': 'ready', 'picks': [{'symbol': '000001'}],
                    } for name in ORDER},
                }}},
            }

        def expected_market_as_of(self, _day, *, inclusive=False):
            assert inclusive is False
            return '2026-09-22'

        def save_selection_artifact(self, run_id, artifact_type, payload):
            saved.append((run_id, artifact_type, payload))

    monkeypatch.setattr(hub, '_skip_if_not_trading', lambda _job: False)
    monkeypatch.setattr(hub, '_wait_task_dependency', lambda *_args: True)
    monkeypatch.setattr(hub, '_log_run', lambda *_args, **_kwargs: None)
    monkeypatch.setattr(hub, '_iwencai_shadow_premarket_path', lambda: path)
    monkeypatch.setattr(
        hub, '_iwencai_shadow_isolated',
        lambda _old, **_kwargs: (calls.append(1), sample)[1],
    )
    monkeypatch.setattr(source, 'configured_key', lambda: 'present')
    monkeypatch.setattr(research_store, 'ResearchStore', Store)

    hub.task_iwencai_openapi_shadow_premarket()
    hub.task_iwencai_openapi_shadow_premarket()
    hub.task_iwencai_openapi_shadow()

    assert calls == [1]
    assert path.stat().st_mode & 0o777 == 0o600
    assert len(saved) == 1
    assert saved[0][1] == 'iwencai_openapi_shadow'
    assert saved[0][2]['reference_affects_membership'] is False
    assert saved[0][2]['groups'][0]['observed_overlap_top5_count'] == 1
    assert saved[0][2]['groups'][0]['comparison_available'] is False


def test_open_retry_only_resamples_unverified_group(monkeypatch):
    from jobs import jobs_hub as hub
    from data import research_store

    today = datetime.now(timezone(timedelta(hours=8))).date().isoformat()
    original = {name: {'name': name, 'status': 'complete',
                       'semantic_verified': True, 'schema_valid': True,
                       'returned_count': 20, 'picks': ['000001'],
                       'data_as_of': '20260921'} for name in ORDER}
    original['小市值'] = {**original['小市值'], 'status': 'semantic_unverified',
                        'semantic_verified': False}
    artifacts = {'iwencai_openapi_shadow': {'payload': {
        'sampled_at': today + 'T09:05:00+08:00',
        'groups': list(original.values()),
    }}}
    saved = []
    sampled = []

    class Store:
        def __init__(self, **_kwargs):
            pass

        def latest_formal_selection(self):
            return {'run_id': 'formal-1', 'selection_date': today,
                    'metadata': {'market_as_of': '2026-09-22'},
                    'artifacts': artifacts}

        def save_selection_artifact(self, run_id, artifact_type, payload):
            saved.append((run_id, artifact_type, payload))
            artifacts[artifact_type] = {'payload': payload}

    def fake_isolated(_old, *, cached_verified, expected_market_as_of=None, current_market_as_of=None):
        assert expected_market_as_of == '2026-09-22'
        assert current_market_as_of == today
        assert source.market_date_for_group('小市值', expected_market_as_of, current_market_as_of) == today
        assert source.market_date_for_group('主力资金', expected_market_as_of, current_market_as_of) == '2026-09-22'
        sampled.extend(name for name in ORDER if name not in cached_verified)
        return source.run_shadow(group_runner=lambda name: (
            dict(cached_verified[name]) if name in cached_verified else
            {**original[name], 'status': 'complete', 'semantic_verified': True,
             'data_as_of': today.replace('-', '')}
        ))

    monkeypatch.setattr(hub, '_skip_if_not_trading', lambda _job: False)
    monkeypatch.setattr(hub, '_log_run', lambda *_args, **_kwargs: None)
    monkeypatch.setattr(hub, '_iwencai_shadow_isolated', fake_isolated)
    monkeypatch.setattr(source, 'configured_key', lambda: 'present')
    monkeypatch.setattr(research_store, 'ResearchStore', Store)

    hub.task_iwencai_openapi_shadow()
    hub.task_iwencai_openapi_shadow()

    assert sampled == ['小市值']
    assert len(saved) == 1
    assert saved[0][1] == 'iwencai_openapi_shadow_open_retry'
    assert saved[0][2]['retry_group_names'] == ['小市值']
    assert saved[0][2]['semantic_verified_groups'] == 5
    assert saved[0][2]['groups'][0]['data_as_of'] == '20260921'
    assert saved[0][2]['groups'][3]['data_as_of'] == today.replace('-', '')


def test_cache_only_attach_never_calls_provider_when_premarket_file_missing(
    tmp_path, monkeypatch,
):
    from jobs import jobs_hub as hub
    from data import research_store

    today = datetime.now(timezone(timedelta(hours=8))).date().isoformat()
    logs = []

    class Store:
        def __init__(self, **_kwargs):
            pass

        def latest_formal_selection(self):
            return {'run_id': 'formal-1', 'selection_date': today, 'artifacts': {}}

        def save_selection_artifact(self, *_args):
            raise AssertionError('cache-only attach must not save without cache')

    monkeypatch.setattr(hub, '_skip_if_not_trading', lambda _job: False)
    monkeypatch.setattr(hub, '_wait_task_dependency', lambda *_args: True)
    monkeypatch.setattr(hub, '_log_run', lambda _job, status, **kwargs:
                        logs.append((status, kwargs.get('error'))))
    monkeypatch.setattr(hub, '_iwencai_shadow_premarket_path',
                        lambda: tmp_path / 'missing.json')
    monkeypatch.setattr(hub, '_iwencai_shadow_isolated',
                        lambda _old: (_ for _ in ()).throw(
                            AssertionError('provider must not be called')))
    monkeypatch.setattr(research_store, 'ResearchStore', Store)

    hub._iwencai_shadow_attach('premarket', cache_only=True)

    assert logs == [('skipped', 'premarket_cache_not_available')]


def test_shadow_comparison_never_promotes_to_formal(monkeypatch):
    monkeypatch.delenv('WENCAI_REFERENCE_SOURCE', raising=False)
    old = {'strategies': {name: {'status': 'ready', 'picks': [{'symbol': '000001'}]}
                          for name in ORDER}}
    shadow = source.run_shadow(old, group_runner=lambda name: {
        'name': name, 'status': 'complete', 'picks': ['000001', '000002']})
    assert shadow['ready_groups'] == 5
    assert all(row['overlap_top5_count'] == 1 for row in shadow['groups'])
    assert shadow['reference_affects_membership'] is False
    assert shadow['replacement_ready'] is False
    assert shadow['replacement_status'] == 'entitlement_or_semantic_blocked'
    assert shadow['trial_authorized'] is False
    assert 'two_full_trading_days' in shadow['replacement_gates']
    assert shadow['valid_semantic_sample_day'] is False


def test_authorized_trial_removes_old_approval_and_two_day_gate(monkeypatch):
    monkeypatch.setenv('WENCAI_REFERENCE_SOURCE', 'openapi_trial')
    shadow = source.run_shadow(group_runner=lambda name: {
        'name': name, 'status': 'semantic_unverified', 'picks': ['000001'],
        'schema_valid': True, 'returned_count': 1,
    })
    assert shadow['reference_mode'] == 'openapi_trial'
    assert shadow['trial_authorized'] is True
    assert shadow['replacement_status'] == 'trial_active_semantic_unverified'
    assert shadow['required_user_options'] == []
    assert 'two_full_trading_days' not in shadow['replacement_gates']
    assert shadow['replacement_ready'] is False


def test_authorized_trial_reports_five_locally_verified_groups(monkeypatch):
    monkeypatch.setenv('WENCAI_REFERENCE_SOURCE', 'openapi_trial')
    shadow = source.run_shadow(group_runner=lambda name: {
        'name': name, 'status': 'complete', 'semantic_verified': True,
        'picks': ['000001'], 'schema_valid': True, 'returned_count': 20,
    })
    assert shadow['status'] == 'complete'
    assert shadow['ready_groups'] == 5
    assert shadow['semantic_verified_groups'] == 5
    assert shadow['valid_semantic_sample_day'] is True
    assert shadow['replacement_ready'] is True
    assert shadow['replacement_status'] == 'trial_active_semantic_verified'
    assert shadow['replacement_gates'] == []


def test_rank_ordinal_cannot_substitute_for_raw_amount():
    rows = [{'股票代码': f'{i:06d}.SZ', '股票简称': '测试',
             '最新价[20260918]': 10, '归母净利润同比增长率[20260630]': 120,
             '成交额[20260918]': None, '成交额排名名次[20260918]': i}
            for i in range(1, 21)]
    session = Session([Response({'datas': rows, 'code_count': 321})])
    with patch.object(source, 'MAX_PAGES', 1), \
         patch('data.sources.iwencai_openapi.provider_slot', return_value=nullcontext()):
        result = source.run_group('低价擒牛', session=session, key='test-key')
    assert result['required_numeric_fields'] is False
    assert result['sort_verified'] is False
    amount = result['field_evidence'][2]
    assert [item['field'] for item in amount['candidates']] == ['成交额[20260918]']
    assert result['top_n_coverage'] is True
    assert result['pagination_complete'] is False
    assert result['status'] == 'semantic_unverified'


def test_main_force_top_five_excludes_kcb_without_claiming_net_inflow_equivalence():
    rows = [{'股票代码': ('688001.SH' if i == 0 else f'{i:06d}.SZ'),
             '股票简称': '测试', '主力资金流向': 100 - i}
            for i in range(20)]
    session = Session([Response({'datas': rows, 'code_count': 5575})])
    with patch.object(source, 'MAX_PAGES', 1), \
         patch('data.sources.iwencai_openapi.provider_slot', return_value=nullcontext()):
        result = source.run_group('主力资金', session=session, key='test-key')
    assert result['picks'] == [f'{i:06d}' for i in range(1, 6)]
    assert result['stock_scope_verified'] is False
    assert result['scope_rejected_sample_count'] == 1
    assert result['capital_flow_metric_verified'] is False
    assert result['sort_field_as_of'] is None
    assert 'capital_flow_net_inflow_unverified' in result['failure_reasons']
    assert result['status'] == 'semantic_unverified'


def test_all_five_groups_can_be_locally_semantic_and_ranking_verified():
    source_note = '最新净利润来源于2026-08-20公告的2026年中报的定期报告。'
    revenue_note = '最新营业收入来源于2026-08-20公告的2026年中报的定期报告。'
    fixtures = {
        '低价擒牛': [
            {'股票代码': f'60{i:04d}.SH', '股票简称': '测试',
             '收盘价[20260921]': 10.0, '归母净利润同比增长率': 120.0,
             '成交额[20260921]': float(i + 1), '净利润来源说明': source_note}
            for i in range(20)
        ],
        '低估值': [
            {'股票代码': f'60{i:04d}.SH', '股票简称': '测试',
             '最新市盈率ttm': 10.0, '最新市净率': 1.0,
             '年度股息率[20251231]': 2.0, '资产负债率[20260630]': 20.0,
             '流通市值[20260921]': float(i + 1)}
            for i in range(20)
        ],
        '主力资金': [
            {'股票代码': f'60{i:04d}.SH', '股票简称': '测试',
             '主力资金流向[20260918]': float(100 - i)}
            for i in range(20)
        ],
        '小市值': [
            {'股票代码': f'60{i:04d}.SH', '股票简称': '测试',
             '总市值[20260921]': float(1_000_000_000 + i),
             '营业收入同比增长率': 20.0, '归母净利润同比增长率': 120.0,
             '营业收入来源说明': revenue_note, '净利润来源说明': source_note}
            for i in range(20)
        ],
        '净利增长': [
            {'股票代码': f'00{i:04d}.SZ', '股票简称': '测试',
             '归母净利润同比增长率': 20.0,
             '成交额[20260921]': float(i + 1), '净利润来源说明': source_note}
            for i in range(20)
        ],
    }
    results = []
    for name in ORDER:
        session = Session([Response({'datas': fixtures[name], 'code_count': 20,
                                     'chunks_info': {}})])
        with patch('data.sources.iwencai_openapi.provider_slot', return_value=nullcontext()):
            results.append(source.run_group(
                name, session=session, key='test-key',
                expected_market_as_of=('2026-09-18' if name == '主力资金'
                                       else '2026-09-21'),
            ))

    assert [row['status'] for row in results] == ['complete'] * 5
    assert all(row['local_conditions_verified'] for row in results)
    assert all(row['ranking_verified'] for row in results)
    assert all(row['semantic_verified'] for row in results)
    assert all(row['failure_reasons'] == [] for row in results)
    assert [row['data_as_of'] for row in results] == [
        '20260921', '20260921', '20260918', '20260921', '20260921',
    ]


def test_profit_growth_provider_alias_strings_period_yoy_and_market_date_are_verified():
    rows = [{
        '股票代码': f'00{i:04d}.SZ', '股票简称': '测试',
        '净利润同比增长率[20260630]': f'{20 + i}%',
        '上一交易日成交额[20260922]': f'{i + 1}万元',
    } for i in range(20)]
    session = Session([Response({'datas': rows, 'code_count': 20, 'chunks_info': {}})])
    with patch.object(source, 'provider_slot', return_value=nullcontext()):
        result = source.run_group(
            '净利增长', session=session, key='test-key',
            expected_market_as_of='2026-09-22',
        )
    assert result['status'] == 'complete'
    assert result['required_numeric_fields'] is True
    assert result['threshold_conditions_verified'] is True
    assert result['financial_periods_verified'] is True
    assert result['yoy_baseline_verified'] is True
    assert result['yoy_baseline_evidence'][0]['baseline_period'] == '20250630'
    assert result['sort_verified'] is True
    assert result['market_as_of_verified'] is True
    assert result['data_as_of'] == '20260922'
    assert result['failure_reasons'] == []


def test_profit_growth_dated_field_does_not_verify_wrong_completed_market_date():
    rows = [{
        '股票代码': f'00{i:04d}.SZ', '股票简称': '测试',
        '净利润同比增长率[20260630]': 20.0,
        '上一交易日成交额[20260919]': float(i + 1),
    } for i in range(20)]
    result = source._semantic_checks(
        '净利增长', rows, QUERIES['净利增长'], '2026-09-22',
    )
    assert result['as_of_verified'] is False
    assert result['market_as_of_verified'] is False
    assert result['local_conditions_verified'] is False


def test_miaoxiang_error_dict_is_not_neutral():
    assert diagnosis_verdict({'error': 'HTTP 403', 'skill': 'stock_diagnosis'}) == ('诊断失败', '')
    assert diagnosis_verdict({'content': '建议观望'})[0] == '⚠️ 观望'
    assert diagnosis_verdict({'content': '建议规避'})[0] == '❌ 规避'
    assert diagnosis_verdict({'content': '暂不建议买入'})[0] == '⚠️ 观望'


def _quarter_rows(name='小市值'):
    return [{'股票代码': f'600{i:03}.SH' if name == '小市值' else f'000{i:03}.SZ',
             '股票简称': '样例', '总市值[20261020]': 2e9 + i,
             '营业收入同比增长率': 20.0, '归母净利润同比增长率': 120.0,
             '成交额[20261020]': float(i + 1),
             '营业收入来源说明': '最新营业收入来源于2026年' + ('中报' if i % 2 else '三季报'),
             '净利润来源说明': '最新净利润来源于2026年' + ('中报' if i % 2 else '三季报')}
            for i in range(20)]


@pytest.mark.parametrize('name', ['小市值', '净利增长'])
def test_latest_report_period_is_verified_per_stock_during_reporting_season(name):
    checks = source._semantic_checks(name, _quarter_rows(name), QUERIES[name], '2026-10-20')
    assert checks['financial_periods_verified'] and checks['yoy_baseline_verified']
    assert checks['local_conditions_verified']
    assert checks['yoy_baseline_evidence'][0]['report_periods'] == ['20260630', '20260930']
    assert checks['yoy_baseline_evidence'][0]['baseline_periods'] == ['20250630', '20250930']


@pytest.mark.parametrize('fault', ['missing', 'cross_stock_swap', 'dated_conflict'])
def test_mixed_report_acceptance_keeps_each_stock_period_and_metric_consistent(fault):
    rows = _quarter_rows()
    if fault == 'missing':
        rows[0]['营业收入来源说明'] = ''
    elif fault == 'cross_stock_swap':
        rows[0]['营业收入来源说明'], rows[1]['营业收入来源说明'] = (
            rows[1]['营业收入来源说明'], rows[0]['营业收入来源说明'])
    else:
        for row in rows:
            row['营业收入同比增长率[20260630]'] = row.pop('营业收入同比增长率')
    checks = source._semantic_checks('小市值', rows, QUERIES['小市值'], '2026-10-20')
    assert not checks['financial_periods_verified']
    assert not checks['local_conditions_verified']


@pytest.mark.parametrize('conflict', [False, True])
def test_identical_latest_and_close_aliases_are_not_false_ambiguity(conflict):
    rows = [{'股票代码': f'600{i:03}.SH', '股票简称': '样例',
             '最新价': 10., '收盘价': 10. + (1 if conflict and i == 1 else 0),
             '归母净利润同比增长率': 120., '成交额[20261020]': float(i + 1),
             '净利润来源说明': '最新净利润来源于2026年三季报'} for i in range(20)]
    checks = source._semantic_checks('低价擒牛', rows, QUERIES['低价擒牛'], '2026-10-20')
    assert checks['local_conditions_verified'] is (not conflict)
    assert checks['field_evidence'][0]['ambiguous_numeric_fields'] is conflict


@pytest.mark.parametrize('day, conflict, verified', [
    ('2026-10-20', False, True), ('2026-10-20', True, False),
    ('2026-10-19', False, False), (None, False, False),
])
def test_latest_price_only_echoes_an_identical_expected_session_close(day, conflict, verified):
    rows = [{'股票代码': f'600{i:03}.SH', '股票简称': '样例',
             '最新价': '10.00', '收盘价[20261020]': 11 if conflict and i == 19 else 10,
             '归母净利润同比增长率': 120., '成交额[20261020]': float(i + 1),
             '净利润来源说明': '最新净利润来源于2026年三季报'} for i in range(20)]
    checks = source._semantic_checks('低价擒牛', rows, QUERIES['低价擒牛'], day)
    assert checks['local_conditions_verified'] is verified
    assert checks['field_evidence'][0]['selected_field'] == ('收盘价[20261020]' if verified else None)
    assert checks['field_evidence'][0]['ambiguous_numeric_fields'] is not verified


@pytest.mark.parametrize('cap', ['流通市值', '流通a股市值', 'a股流通市值', 'a股市值(不含限售股)'])
def test_dated_ttm_and_float_cap_provider_aliases_are_verified(cap):
    rows = [{'股票代码': f'600{i:03}.SH', '股票简称': '样例',
             '市盈率(pe,ttm)[20261020]': 12., '市净率(pb)[20261020]': 1.,
             '股息率[20251231]': 2., '资产负债率[20260630]': 20.,
             cap + '[20261020]': float(1e9 + i)} for i in range(20)]
    checks = source._semantic_checks('低估值', rows, QUERIES['低估值'], '2026-10-20')
    assert checks['local_conditions_verified'] and checks['sort_verified']
    rows[0]['市盈率(pe)[20261020]'] = rows[0].pop('市盈率(pe,ttm)[20261020]')
    checks = source._semantic_checks('低估值', rows, QUERIES['低估值'], '2026-10-20')
    assert not checks['required_numeric_fields']


def test_small_complete_universe_is_not_misclassified_as_wrong_stock_scope():
    rows = _quarter_rows('净利增长')[:3]
    session = Session([Response({'datas': rows, 'code_count': 3})])
    with patch.object(source, 'provider_slot', return_value=nullcontext()):
        result = source.run_group('净利增长', session=session, key='test', expected_market_as_of='2026-10-20')
    assert result['status'] == 'complete' and result['top_n_coverage']
    assert len(result['picks']) == 3
    session = Session([Response({'datas': rows, 'code_count': 30}),
                       Response({'datas': rows, 'code_count': 30})])
    with patch.object(source, 'provider_slot', return_value=nullcontext()):
        result = source.run_group('净利增长', session=session, key='test', expected_market_as_of='2026-10-20')
    assert not result['top_n_coverage'] and not result['semantic_verified']


@pytest.mark.parametrize('state,verified,expected', [
    ('complete', 5, 'success'), ('degraded', 1, 'degraded'),
    ('degraded', 0, 'degraded'), ('credential_missing', 0, 'skipped')])
def test_shadow_job_status_keeps_semantic_degradation_visible(state, verified, expected):
    from jobs.jobs_hub import _iwencai_shadow_job_status
    assert _iwencai_shadow_job_status({'status': state, 'semantic_verified_groups': verified,
                                      'data_groups': 5}) == expected


def test_later_shadow_uses_sort_field_session_by_group(monkeypatch):
    from data.sources import iwencai_openapi as client

    observed = {}

    def sample(name, **kwargs):
        observed[name] = kwargs["expected_market_as_of"]
        return {"name": name, "status": "credential_missing"}

    monkeypatch.setattr(client, "run_group", sample)
    client.run_shadow(expected_market_as_of="2026-11-25", current_market_as_of="2026-11-26")
    assert observed == {"低价擒牛": "2026-11-26", "低估值": "2026-11-26", "小市值": "2026-11-26",
                        "主力资金": "2026-11-25", "净利增长": "2026-11-25"}
