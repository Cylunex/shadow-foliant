import sqlite3
from types import SimpleNamespace

from cryptography.fernet import Fernet
import pytest

from application.message_archive import MessageArchiveService
from data.research_store import ResearchStore
from notify import notification_router as router
from notify.plain_language import compact_notification


@pytest.fixture
def delivery(tmp_path, monkeypatch):
    store = ResearchStore(str(tmp_path / "archive.db"), connect_fn=sqlite3.connect,
                          is_postgres=False, ensure_schema=True)
    service = MessageArchiveService(store=store, key=Fernet.generate_key())
    def archive(action, body):
        return (service.prepare(**body) if action == "prepare" else
                {"started": service.start(body["delivery_id"])} if action == "start" else
                {"recorded": service.finish(**body)})
    monkeypatch.setattr(router, "archive_action", archive)
    sent = []
    monkeypatch.setitem(router.CHANNELS, "qq", lambda title, body: (
        sent.append((title, body)) or (True, "HTTP 200")))
    return service, sent


@pytest.mark.parametrize("kind", ["morning", "selection", "portfolio"])
def test_real_task_reports_deliver_and_archive_once_without_critical_event(delivery, kind):
    from analysis.morning_strategy_report import format_plain_morning_notification
    from jobs.jobs_hub import _format_selection_reference_summary
    from notify.plain_language import build_portfolio_message

    if kind == "morning":
        title, body = format_plain_morning_notification(
            {}, premarket=True, as_of="2026-10-16 09:01")
    elif kind == "selection":
        rows = [{"code": f"600{i:03}", "name": f"候选{i}", "price": 10.0}
                for i in range(15)]
        title = "今日量化候选与数据状态"
        body = _format_selection_reference_summary(rows[:5], rows, {}, {})
    else:
        title, body = build_portfolio_message(
            label="早盘持仓", signal={"action": "hold"},
            sell_rows=[], buy_rows=[], market="等待核验", as_of="10:05")
    service, sent = delivery
    kwargs = {"source": "jobs.jobs_hub", "only_channels": ["qq"],
              "idempotency_key": f"task-report:{kind}:fixture"}
    first = router.send("report", title, body, **kwargs)
    second = router.send("report", title, body, **kwargs)
    assert first["qq"] == (True, "HTTP 200")
    assert first.archive_status == "recorded" and first.policy_status is None
    assert second["qq"] == (False, "archive_suppressed")
    assert sent == [(title, compact_notification("report", body))]
    detail = service.detail(first.message_id)
    assert detail["original_body"] == body
    assert detail["deliveries"][0]["status"] == "accepted"


def test_morning_fund_valuation_delivers_all_five_indexes_to_qq_only(delivery, monkeypatch):
    import sys
    import fund_valuation
    from jobs import jobs_hub as hub

    indexes = ['上证50', '沪深300', '中证500', '中证1000', '创业板50']
    monkeypatch.setattr(hub, '_fund_gate', lambda _: False)
    monkeypatch.setattr(hub, '_log_run', lambda *a, **kw: None)
    monkeypatch.setattr(fund_valuation, 'COMMON_INDEXES', indexes)
    monkeypatch.setattr(fund_valuation, 'index_pe_percentile', lambda name: {
        'index':name, 'pe':12.3, 'percentile':40, 'level':'正常偏低', 'multiplier':1.5})
    monkeypatch.setitem(sys.modules, 'notification_router', router)
    def forbidden(*a, **kw):
        raise AssertionError('fund valuation must not send email')
    monkeypatch.setitem(router.CHANNELS, 'email', forbidden)
    service, sent = delivery
    hub.task_fund_valuation_signal()
    assert len(sent) == 1
    title, body = sent[0]
    assert title == '基金估值分位'
    assert len(body) <= 1500
    assert '\n\n本期定投参考\n' in body
    assert all(f'• {name}：' in body for name in indexes)
    messages = service.list_messages()
    assert len(messages) == 1 and messages[0]['category'] == 'report'
    detail = service.detail(messages[0]['message_id'])
    assert [(d['channel'], d['status']) for d in detail['deliveries']] == [('qq', 'accepted')]
    assert detail['deliveries'][0]['final_body'] == body


@pytest.mark.parametrize('channel', ['qq', 'dingtalk'])
def test_maximum_premarket_facts_survive_real_rendering_archive_and_dedup(delivery, monkeypatch, channel):
    from analysis.morning_strategy_report import build_diagnosis, format_plain_morning_notification
    import notification_service
    sources = {'us_summary': '\n'.join(['道琼斯 2026-10-19: 45000.00 (+0.35%)'] * 20),
               'news_summary': '\n'.join(['[10-20 08:10] 政策新闻' + '完整事实' * 100] * 20)}
    diagnosis, meta = build_diagnosis('API调用失败: provider_unavailable', sources)
    title, body = format_plain_morning_notification(diagnosis, premarket=True,
        sources=sources, diagnosis_meta=meta, as_of='2026-10-20 09:00',
        holdings='💰 昨日收益(2026-10-19): 股票(56只) +590元(+0.29%) | '
                 '基金(10/53只净值已更新) +257元(+0.58%) | 合计 +847元(+0.17%)')
    service, sent = delivery
    requests = []
    monkeypatch.setattr(notification_service, 'NotificationService', lambda: SimpleNamespace(config={
        'webhook_enabled':True, 'webhook_type':'dingtalk', 'webhook_url':'https://example.com/webhook'}))
    def post(_url, **kwargs):
        requests.append(kwargs['json'])
        return SimpleNamespace(status_code=200, json=lambda: {'errcode':0})
    monkeypatch.setattr(router.requests, 'post', post)
    monkeypatch.setitem(router.CHANNELS, 'dingtalk', router._send_dingtalk_via_legacy)
    kwargs = {'source':'jobs.jobs_hub', 'only_channels':[channel],
              'idempotency_key':'morning-report:2026-10-20:fixture'}
    first = router.send('report', title, body, **kwargs)
    second = router.send('report', title, body, **kwargs)
    assert first[channel][0] is True
    assert second[channel] == (False, 'archive_suppressed')
    delivered = requests[0]['markdown']['text'] if channel == 'dingtalk' else sent[0][1]
    assert len(requests if channel == 'dingtalk' else sent) == 1
    detail = service.detail(first.message_id)
    assert detail['original_body'] == body
    assert detail['deliveries'][0]['final_body'] == delivered
    assert compact_notification('report', body) == body
    assert len(body.encode('utf-8')) <= 4096
    assert '道琼斯 2026-10-19' in delivered
    assert '政策新闻' in delivered and '模型暂不可用' in delivered
    assert '10/53只净值已更新' in delivered and '10/20 09:00' in delivered


@pytest.mark.parametrize('kind', ['portfolio', 'selection'])
@pytest.mark.parametrize('channel', ['qq', 'dingtalk'])
def test_readable_reports_preserve_sections_warnings_archive_and_dedup(delivery, monkeypatch, kind, channel):
    from notify.portfolio_report import render
    from notify.stock_report import selection_report
    from application.scheduled_report_contract import REPORT_MAX_BYTES, REPORT_MAX_CHARS
    import notification_service

    holdings = [{'symbol': f'60000{i}', 'name': '持仓名称' * 10, 'action': 'hold',
                 'requested_action': 'sell', 'requested_reason': '止损风险' * 100,
                 'reason': '组合保护' * 100, 'cost_price': 1.478,
                 'price': .529, 'price_actionable': False} for i in range(5)]
    rows = [{'symbol': code, 'name': '候选名称' * 10, 'price': .529,
             'price_actionable': True, 'reason': '入选理由' * 100}
            for code in ['600000', '688001', '000001', '000001', '000002', '000003', '000004']]
    if kind == 'portfolio':
        from application.market_risk_notice import INDEX_CODES
        body = render({'generated_at': '2026-10-20T10:05:00+08:00',
                       'holdings': holdings, 'formal_top5': rows,
                       'market_risk': {'rows': [
                           {'name': name, 'price': 12345.67, 'change_pct': -3.25,
                            'as_of': '2026-10-20T10:05:00+08:00'} for name in INDEX_CODES]},
                       'position_counts': {'equity_count': 56, 'etf_count': 11,
                                           'other_fund_count': 1, 'excess': 41},
                       'data_quality': {'status': 'degraded'}}, '10:05')
        assert '风险未解除' in body and '暂缓动作判断' in body
        assert '现价暂不给价，成本 1.478' in body
    else:
        body = selection_report(rows, held_codes=['600000'], as_of='2026-10-20 09:45',
                                market_as_of='2026-10-19',
                                reference={'ready_groups': 3}, data_note='关键数据待核验' * 100)
        assert '问财0/5组已核验' in body and '关键数据待核验' in body
    section = body.split('新选股观察（非持仓、无688）', 1)[1]
    assert all(code in section for code in ('000001', '000002', '000003'))
    assert all(code not in section for code in ('600000', '688001', '000004'))
    assert section.count('000001') == 1
    assert '0.529' in body and '\n\n' in body
    assert len(body) <= REPORT_MAX_CHARS and len(body.encode('utf-8')) <= REPORT_MAX_BYTES
    assert compact_notification('report', body) == body

    service, sent = delivery
    requests = []
    monkeypatch.setattr(notification_service, 'NotificationService', lambda: SimpleNamespace(config={
        'webhook_enabled': True, 'webhook_type': 'dingtalk', 'webhook_url': 'https://example.com/webhook'}))
    def post(_url, **kwargs):
        requests.append(kwargs['json'])
        return SimpleNamespace(status_code=200, json=lambda: {'errcode': 0})
    monkeypatch.setattr(router.requests, 'post', post)
    monkeypatch.setitem(router.CHANNELS, 'dingtalk', router._send_dingtalk_via_legacy)
    kwargs = {'source': 'jobs.jobs_hub', 'only_channels': [channel],
              'idempotency_key': f'readable:{kind}:{channel}', 'original_body': '完整来源明细'}
    first = router.send('report', 'A股参考', body, **kwargs)
    second = router.send('report', 'A股参考', body, **kwargs)
    assert first[channel][0] is True and second[channel] == (False, 'archive_suppressed')
    actual = requests[0]['markdown']['text'] if channel == 'dingtalk' else sent[0][1]
    assert actual == body and not actual.startswith('#')
    assert len(requests if channel == 'dingtalk' else sent) == 1
    detail = service.detail(first.message_id)
    assert detail['original_body'] == '完整来源明细'
    assert detail['deliveries'][0]['final_body'] == body


@pytest.fixture
def wencai_sample(tmp_path):
    import json
    from selection.wencai_query_contract import ORDER

    payload = {
        'sampling_slot': 'premarket', 'executed_at': '2026-10-20T09:05:30+08:00',
        'expected_market_as_of': '2026-10-19',
        'groups': [{
            'name': name, 'status': 'complete', 'semantic_verified': True,
            'schema_valid': True, 'data_as_of': '20261019',
            'picks': [f'600{i * 10 + j:03}' for j in range(5)],
            'pick_details': [{'symbol': f'600{i * 10 + j:03}', 'name': '样例名称' * 10}
                             for j in range(5)],
        } for i, name in enumerate(ORDER)],
    }
    payload['groups'][3].update(status='semantic_unverified', semantic_verified=False)
    path = tmp_path / '2026-10-20-premarket.json'
    path.write_text(json.dumps(payload), encoding='utf-8')
    return path, payload


@pytest.mark.parametrize('channel', ['qq', 'dingtalk'])
@pytest.mark.parametrize('reference_mode', ['partial', 'maximum', 'legacy'])
def test_openapi_picks_survive_selection_delivery_archive_and_dedup(
        delivery, monkeypatch, channel, wencai_sample, reference_mode):
    from notify.stock_report import selection_report
    from selection.wencai_notification import load_premarket_reference
    from selection.wencai_query_contract import ORDER
    from application.scheduled_report_contract import REPORT_MAX_BYTES, REPORT_MAX_CHARS
    import notification_service

    path, _ = wencai_sample
    reference = load_premarket_reference(path, selection_date='2026-10-20',
                                        expected_market_as_of='2026-10-19')
    if reference_mode != 'partial':
        for group in reference['strategies'].values():
            group['status'] = 'ready' if reference_mode == 'legacy' else 'trial_verified'
            for pick in group['picks']:
                pick['name'] = '𠮷' * 100
    rows = [{'code': f'601{i:03}', 'name': '𠮷' * 100, 'price': 12.34,
             'reason': '候选理由' * 100}
            for i in range(15)]
    rows[10].update(debate_verdict='否决', debate_reason='成交额不足')
    rows[11].update(debate_verdict='谨慎')
    body = selection_report(rows[10:15], top15_rows=rows,
        as_of='2026-10-20 09:45', market_as_of='2026-10-19',
        data_note='数据状态说明' * 40, reference=reference)
    original = body + '\n\n完整来源明细'
    service, sent = delivery
    requests = []
    monkeypatch.setattr(notification_service, 'NotificationService', lambda: SimpleNamespace(config={
        'webhook_enabled': True, 'webhook_type': 'dingtalk',
        'webhook_url': 'https://example.com/webhook'}))
    def post(_url, **kwargs):
        requests.append(kwargs['json'])
        return SimpleNamespace(status_code=200, json=lambda: {'errcode': 0})
    monkeypatch.setattr(router.requests, 'post', post)
    monkeypatch.setitem(router.CHANNELS, 'dingtalk', router._send_dingtalk_via_legacy)
    kwargs = {'source': 'jobs.jobs_hub', 'only_channels': [channel],
              'idempotency_key': 'selection-openapi:2026-10-20', 'original_body': original}
    first = router.send('report', '今日量化候选与数据状态', body, **kwargs)
    second = router.send('report', '今日量化候选与数据状态', body, **kwargs)
    assert first[channel][0] is True
    assert second[channel] == (False, 'archive_suppressed')
    delivered = requests[0]['markdown']['text'] if channel == 'dingtalk' else sent[0][1]
    assert len(requests if channel == 'dingtalk' else sent) == 1
    assert len(body) <= REPORT_MAX_CHARS and len(body.encode('utf-8')) <= REPORT_MAX_BYTES
    assert compact_notification('report', body) == body
    assert ('4/5组已核验' if reference_mode == 'partial' else '5/5组已核验') in delivered
    assert '截至 2026-10-19' in delivered
    assert '正式 TOP15（完整候选）' in delivered and '正式 TOP5（最终优选）' in delivered
    assert '问财 TOP5（项目汇总，非官方排名）' in delivered
    assert all(row['code'] in delivered for row in rows)
    formal5 = delivered.split('正式 TOP5（最终优选）', 1)[1].split('\n\n', 1)[0]
    assert all(row['code'] in formal5 for row in rows[10:15])
    assert rows[0]['code'] not in formal5
    assert '601010）〔否决，成交额不足〕' in formal5 and '601011）〔谨慎〕' in formal5
    assert '601010' not in delivered.split('新选股观察（非持仓、无688）', 1)[1]
    wencai5 = delivered.split('问财 TOP5（项目汇总，非官方排名）', 1)[1].split('\n')[1]
    expected_top5 = (['600000', '600010', '600020', '600040', '600001']
                     if reference_mode == 'partial' else
                     ['600000', '600010', '600020', '600030', '600040'])
    assert all(code in wencai5 for code in expected_top5)
    assert [wencai5.index(code) for code in expected_top5] == sorted(
        wencai5.index(code) for code in expected_top5)
    for i, name in enumerate(ORDER):
        assert f'{name}：' in delivered
        if i != 3 or reference_mode != 'partial':
            assert all(f'600{i * 10 + j:03}' in delivered for j in range(5))
    if reference_mode == 'partial':
        assert '小市值：筛选条件还没核实' in delivered
        assert '600030' not in delivered
    assert '0/5可用' not in delivered
    detail = service.detail(first.message_id)
    assert detail['original_body'] == original
    assert detail['deliveries'][0]['final_body'] == delivered
    assert rows[0]['code'] == '601000' and reference['reference_affects_membership'] is False


def test_wencai_top5_counts_distinct_verified_groups_and_preserves_inputs():
    from copy import deepcopy
    from selection.wencai_notification import reference_top5
    from selection.wencai_query_contract import ORDER

    def pick(code):
        return {'symbol': code, 'name': code}
    reference = {'strategies': {
        ORDER[0]: {'status': 'trial_verified', 'picks': [
            pick('600003'), pick('600003'), pick('600002'), pick('bad'), pick('600001')]},
        ORDER[1]: {'status': 'ready', 'picks': [pick('600002'), pick('600001'), pick('600004')]},
        ORDER[2]: {'status': 'trial_unverified', 'picks': [pick('600099'), pick('600003')]},
        ORDER[3]: {'status': 'degraded', 'picks': [pick('600099')]},
        ORDER[4]: {'status': 'failed', 'picks': [pick('600099')]},
    }}
    before = deepcopy(reference)
    rows = reference_top5(reference)
    assert [row['symbol'] for row in rows] == ['600002', '600001', '600003', '600004']
    assert [row['group_count'] for row in rows] == [2, 2, 1, 1]
    assert reference == before
    assert reference_top5({}) == []


def test_selection_keeps_formal_members_and_empty_reference_sections():
    from notify.stock_report import selection_report

    rows = [{'code': '600000', 'name': '持仓'}, {'code': '688001', 'name': '科创'}]
    body = selection_report(rows, top15_rows=rows, held_codes=['600000'])
    formal = body.split('问财选股结果', 1)[0]
    assert formal.count('600000') == 2 and formal.count('688001') == 2
    assert '问财 TOP5（项目汇总，非官方排名）\n暂无已核验候选。' in body
    assert body.count('暂不可用') == 5
    assert '本轮暂无符合条件的新候选。' in body


@pytest.mark.parametrize('invalid', ['yesterday', 'market_date', 'duplicate_group', 'naive', 'broken'])
def test_selection_notification_rejects_invalid_premarket_sample(wencai_sample, invalid):
    import json
    from selection.wencai_notification import load_premarket_reference, format_reference_lines

    path, payload = wencai_sample
    if invalid == 'yesterday':
        payload['executed_at'] = '2026-10-19T09:05:30+08:00'
    elif invalid == 'market_date':
        payload['expected_market_as_of'] = '2026-10-16'
    elif invalid == 'duplicate_group':
        payload['groups'][4]['name'] = payload['groups'][0]['name']
    elif invalid == 'naive':
        payload['executed_at'] = '2026-10-20T09:05:30'
    path.write_text('broken' if invalid == 'broken' else json.dumps(payload), encoding='utf-8')
    reference = load_premarket_reference(path, selection_date='2026-10-20',
                                        expected_market_as_of='2026-10-19')
    assert reference['ready_groups'] == 0
    assert reference['availability_reason'] == 'premarket_cache_invalid'
    assert all('盘前缓存无效' in line for line in format_reference_lines(reference))


def test_selection_notification_missing_cache_never_calls_provider(tmp_path, monkeypatch):
    from selection.wencai_notification import load_premarket_reference, format_reference_lines
    def forbidden(*args, **kwargs):
        pytest.fail('selection notification must only read the premarket cache')
    monkeypatch.setattr('data.sources.iwencai_openapi.run_group', forbidden)
    reference = load_premarket_reference(tmp_path / 'missing.json', selection_date='2026-10-20',
                                        expected_market_as_of='2026-10-19')
    assert reference['ready_groups'] == 0
    assert all('盘前缓存缺失' in line for line in format_reference_lines(reference))


@pytest.mark.parametrize("source", [
    "monitor.monitor_service", "monitor_scheduler", "smart_monitor_deepseek",
    "jobs.ai_recommendation_monitor", "jobs.intraday_decision_monitor",
])
@pytest.mark.parametrize("category", ["report", "archive", "alert", "daily_summary"])
def test_monitors_cannot_relabel_frequent_messages_as_reports(delivery, source, category):
    _, sent = delivery
    result = router.send(category, "监控变化", "普通行情变化",
                         source=source, only_channels=["qq"])
    assert not result and result.policy_status == "silent_critical_only"
    assert sent == []


@pytest.mark.parametrize("source", ["jobs_hub", "core.briefing", "jobs.mx_advisor"])
def test_routine_report_import_aliases_do_not_require_monitor_certification(delivery, source):
    _, sent = delivery
    result = router.send("report", "正常分析", "报告正文",
                         source=source, only_channels=["qq"])
    assert result["qq"][0] and len(sent) == 1


def test_morning_fallback_explains_paused_additions_in_delivered_body(delivery):
    from notify.plain_language import build_portfolio_message

    archive, sent = delivery
    title, body = build_portfolio_message(
        label="早盘持仓",
        signal={"action": "unknown", "reason": "市场总闸数据未完整确认（a500_constituents_asof_mismatch），暂停买入与加仓"},
        sell_rows=[{"code": "600001", "name": "甲", "sell_reasons": ["当前价触及 trade_plan 止损 6.64"]}],
        buy_rows=[{"code": "600002", "name": "乙", "buy_reason": "走势转强"}],
        as_of="11:45",
    )
    outcome = router.send("report", title, body, source="jobs.jobs_hub", only_channels=["qq"])
    delivered = sent[0][1]
    assert "操作：不动" in delivered
    assert "中证A500的成分股名单日期对不上，暂停买入与加仓" in delivered
    assert "股价已到计划止损价 6.64 元" in delivered
    assert "观察：乙" in delivered and "加仓：乙" not in delivered
    assert archive.detail(outcome.message_id)["deliveries"][0]["final_body"] == delivered
