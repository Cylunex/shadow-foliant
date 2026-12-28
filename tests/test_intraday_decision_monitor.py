from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pandas as pd

from application.services import PortfolioAccessService
from jobs import intraday_decision_monitor as monitor
from jobs import jobs_hub

TZ = ZoneInfo("Asia/Shanghai")


def _formal(day="2026-09-10"):
    return {
        "run_id": "formal-run-1",
        "selection_date": day,
        "metadata": {
            "decision_at": f"{day}T09:45:00+08:00",
            "market_as_of": "2026-09-09",
            "manifest_id": "manifest-1",
        },
        "artifacts": {
            "formal_top15": {"payload": [
                {"code": "600001", "rank": 1},
                {"code": "600002", "rank": 2},
                {"code": "600003", "rank": 3},
            ]},
            "formal_top5": {"payload": [
                {"code": "600002", "rank": 1},
            ]},
            "display_overlay": {"payload": [
                {"code": "600001", "name": "正式甲"},
                {"code": "600002", "name": "正式乙"},
                {"code": "600003", "name": "正式丙"},
            ]},
            "wencai_strategy_runs": {"payload": {
                "reference_affects_membership": False,
                "strategies": {"低估值": {"status": "ready", "picks": [
                    {"symbol": "999999", "name": "外部独有"},
                ]}},
            }},
            "independent_selection": {"payload": {
                "status": "ready", "strategy_version": "codex-independent-v1",
                "top15": [{"symbol": "600002"}, {"symbol": "600004"}],
                "top5": [{"symbol": "600002"}],
            }},
        },
    }


def _plans():
    base = {
        "available": True,
        "candidate_action": "buy",
        "action": "add",
        "entry_low": 9.5,
        "entry_high": 10.5,
        "stop_loss": 9.0,
        "target_price": 12.0,
        "price_basis": "trade_plan；正式manifest qfq日线",
        "plan_as_of": "2026-09-09",
    }
    return {code: dict(base) for code in ("600001", "600002", "600003", "000001")}


def test_pool_covers_holdings_and_formal_candidates_without_wencai_membership():
    formal = _formal()
    pool = monitor.build_monitor_pool(formal, [
        {"code": "000001", "name": "持仓甲", "quantity": 100, "cost_price": 8},
        {"code": "600002", "name": "重合持仓", "quantity": 100, "cost_price": 9},
    ])
    by_code = {row["symbol"]: row for row in pool}
    assert set(by_code) == {"000001", "600001", "600002", "600003"}
    assert by_code["600002"]["sources"] == ["holding", "formal_top5"]
    assert by_code["600002"]["formal_rank"] == 2
    assert by_code["600003"]["priority"] == "formal_top15_watch"
    assert "999999" not in by_code
    assert by_code["000001"]["selection_run_id"] == "formal-run-1"
    assert by_code["000001"]["selection_as_of"] == "2026-09-10T09:45:00+08:00"


def test_portfolio_agent_result_exposes_complete_persisted_snapshot_without_refresh():
    snapshot = {
        "trade_date": "2026-09-10",
        "generated_at": "2026-09-10T10:05:00+08:00",
        "selection_run_id": "formal-run-1",
        "status": "degraded",
        "data_quality": {"quote_as_of": "2026-09-10T10:04:58+08:00"},
        "holdings": [{"symbol": "000001", "action": "data_insufficient"}],
        "formal_top5": [{"symbol": "600002", "action": "hold"}],
        "formal_top15_watch": [{"symbol": "600003", "action": "hold"}],
        "wencai_reference": {"reference_affects_membership": False},
    }
    result = PortfolioAccessService(
        intraday_snapshot_loader=lambda: {"status": "degraded", "data": snapshot}
    ).intraday_decision()
    assert result["status"] == "degraded"
    assert result["data"] == snapshot
    assert result["provenance"]["run_id"] == "formal-run-1"
    assert result["provenance"]["market_as_of"] == "2026-09-10T10:04:58+08:00"
    assert "失败关闭" in result["warnings"][0]

    complete = PortfolioAccessService(
        intraday_snapshot_loader=lambda: {"status": "success", "data": snapshot}
    ).intraday_decision()
    assert complete["status"] == "complete"


def test_portfolio_commands_correct_legacy_names_and_preserve_prices(monkeypatch):
    from application import personal_skill

    monkeypatch.setattr("datahub.cached_listed_names", lambda: {("sz", "164902"): "油气基金"})
    holding = {"code": "164902", "name": "油气基金", "quantity": 100, "cost_price": 1.17}
    other_exchange = {**holding, "exchange": "SSE", "name": "沪市同代码证券"}
    decision = {"symbol": "164902.SZ", "name": "油气基金", "price": 1.120,
                "stop_loss": 1.121, "action": "sell"}
    plan = {"name": "油气基金", "stop_loss": 1.121, "available": True}
    snapshot = {"trade_date": "2026-12-08", "holdings": [decision],
                "plans": {"164902": plan}}
    service = PortfolioAccessService(
        portfolio_db=SimpleNamespace(get_all_stocks=lambda: [holding, other_exchange]),
        intraday_snapshot_loader=lambda: {"status": "success", "data": snapshot},
    )
    monkeypatch.setattr(personal_skill, "services", lambda: SimpleNamespace(portfolio=service))

    summary = personal_skill.invoke("portfolio.summary", {}, {})["data"]
    saved = personal_skill.invoke("portfolio.intraday", {}, {})["data"]
    assert summary["holdings"] == [{**holding, "name": "交银添利 LOF"}, other_exchange]
    assert saved["holdings"] == [{**decision, "name": "交银添利 LOF"}]
    assert saved["plans"]["164902"] == {**plan, "name": "交银添利 LOF"}
    assert holding["name"] == decision["name"] == plan["name"] == "油气基金"


def test_real_stop_renderer_shows_correct_fund_name_and_original_threshold(monkeypatch):
    from notify.plain_language import compact_notification

    monkeypatch.setattr("datahub.cached_listed_names", lambda: {})
    now = datetime(2026, 12, 8, 10, 5, tzinfo=TZ)
    formal = {"selection_date": now.date().isoformat(), "run_id": "formal-run-1",
              "metadata": {"market_as_of": "2026-12-07"}}
    plan = {"name": "油气基金", "available": True, "stop_loss": 1.121,
            "plan_as_of": "2026-12-07", "adjustment_basis": "qfq",
            "valid_until": (now + timedelta(hours=2)).isoformat(),
            "price_basis": "trade_plan；formal_manifest_qfq"}
    previous = {"trade_date": now.date().isoformat(), "selection_run_id": formal["run_id"],
                "holdings": [{"symbol": "164902", "name": "油气基金", "price": 1.140, **plan}],
                "plans": {"164902": plan}, "critical_notification_policy": {"states": {
                    "164902": {"armed": True, "active": False, "epoch": "c" * 12,
                               "plan_as_of": plan["plan_as_of"], "stop_loss": plan["stop_loss"]},
                }}}
    calls, deliveries, persisted = [], [], {}

    def quote_loader(codes):
        calls.append(codes)
        return {"164902": {"name": "油气基金", "exchange": "sz", "price": 1.120,
                           "source": "fixture", "quote_time": now.isoformat(),
                           "adjustment_basis": "qfq", "tradeable": True}}

    snapshot = monitor.run_cycle(
        now=now, formal_loader=lambda: formal,
        holdings_loader=lambda: [{"code": "164902", "name": "油气基金", "quantity": 100,
                                  "cost_price": 1.17, "sellable_quantity": 100,
                                  "sellability_source": "broker", "sellability_as_of": now.date().isoformat()}],
        quote_loader=quote_loader, market_loader=lambda *_: {},
        snapshot_loader=lambda key: previous if key == monitor.SNAPSHOT_KEY else {},
        snapshot_saver=persisted.__setitem__,
        notify_fn=lambda title, body: deliveries.append((title, compact_notification("alert", body))),
    )

    assert calls == [["164902"]]
    assert persisted[monitor.SNAPSHOT_KEY] == snapshot
    holding = snapshot["holdings"][0]
    assert holding["name"] == snapshot["plans"]["164902"]["name"] == "交银添利 LOF"
    assert (holding["price"], holding["stop_loss"]) == (1.120, 1.121)
    assert len(deliveries) == 1
    title, body = deliveries[0]
    assert title == "盘中最高级止损风险"
    assert "交银添利 LOF（164902）" in body
    assert "同批现价：¥1.12｜权威止损：¥1.121" in body


def test_cycle_uses_one_batch_quote_and_silences_ordinary_entry_rearms():
    now = datetime(2026, 9, 10, 10, 5, tzinfo=TZ)
    persisted = {
        monitor.SNAPSHOT_KEY: {
            "trade_date": now.date().isoformat(),
            "selection_run_id": "formal-run-1",
            "plans": _plans(),
        },
    }
    quote_calls = []
    alerts = []
    quote_now = [now]

    def load(key):
        return persisted.get(key, {})

    def save(key, value):
        persisted[key] = value

    def quote_loader(codes):
        quote_calls.append(list(codes))
        return {code: {"price": 10.0, "change_pct": 0.2,
                       "quote_time": quote_now[0].strftime("%Y%m%d%H%M%S")} for code in codes}

    kwargs = {
        "formal_loader": lambda: _formal(),
        "holdings_loader": lambda: [
            {"code": "000001", "name": "持仓甲", "quantity": 100, "cost_price": 8}
        ],
        "quote_loader": quote_loader,
        "snapshot_loader": load,
        "snapshot_saver": save,
        "notify_fn": lambda title, body: alerts.append((title, body)),
    }
    first = monitor.run_cycle(now=now, **kwargs)
    assert first["status"] == "success"
    assert len(quote_calls) == 1
    assert set(quote_calls[0]) == {"000001", "600001", "600002", "600003"}
    assert alerts == []
    assert first["independent_selection"]["status"] == "ready"
    assert first["selection_comparison"]["availability"]["wencai"] is False

    quote_now[0] = now + timedelta(minutes=20)
    monitor.run_cycle(now=quote_now[0], **kwargs)
    assert alerts == []

    def outside_quotes(codes):
        return {code: {"price": 11.0, "change_pct": 0.2,
                       "quote_time": (now + timedelta(minutes=40)).strftime("%Y%m%d%H%M%S")}
                for code in codes}

    monitor.run_cycle(now=now + timedelta(minutes=40), quote_loader=outside_quotes,
                      **{k: v for k, v in kwargs.items() if k != "quote_loader"})
    quote_now[0] = now + timedelta(minutes=80)
    monitor.run_cycle(now=quote_now[0], **kwargs)
    assert alerts == []


def test_lunch_weekend_and_missing_fixed_plan_skip_without_quotes():
    calls = []
    common = {
        "formal_loader": lambda: _formal(), "holdings_loader": list,
        "quote_loader": lambda codes: calls.append(codes) or {},
        "snapshot_loader": lambda key: {}, "snapshot_saver": lambda key, value: None,
    }
    assert monitor.run_cycle(now=datetime(2026, 9, 10, 12, 0, tzinfo=TZ), **common)["status"] == "skipped"
    assert monitor.run_cycle(now=datetime(2026, 9, 12, 10, 0, tzinfo=TZ), **common)["status"] == "skipped"
    result = monitor.run_cycle(now=datetime(2026, 9, 10, 10, 0, tzinfo=TZ), **common)
    assert result["reason"] == "awaiting_fixed_node_trade_plans"
    assert calls == []


def test_stop_target_and_unverified_holding_action_remain_snapshot_only():
    now = datetime(2026, 9, 10, 10, 5, tzinfo=TZ)
    persisted = {monitor.SNAPSHOT_KEY: {
        "selection_run_id": "formal-run-1", "plans": _plans(),
    }}
    alerts = []
    prices = {"000001": 10.0, "600001": 10.0, "600002": 10.0, "600003": 10.0}
    quote_now = [now]

    def load(key):
        return persisted.get(key, {})

    def save(key, value):
        persisted[key] = value

    def quotes(codes):
        return {code: {"price": prices[code], "change_pct": 0,
                       "quote_time": quote_now[0].strftime("%Y%m%d%H%M%S")}
                for code in codes}

    kwargs = {
        "formal_loader": lambda: _formal(),
        "holdings_loader": lambda: [{"code": "000001", "quantity": 100, "cost_price": 8}],
        "quote_loader": quotes, "snapshot_loader": load, "snapshot_saver": save,
        "notify_fn": lambda title, body: alerts.append(title),
    }
    monitor.run_cycle(now=now, **kwargs)
    baseline = len(alerts)
    prices["000001"] = 12.5
    prices["600002"] = 8.5
    quote_now[0] = now + timedelta(minutes=20)
    monitor.run_cycle(now=quote_now[0], **kwargs)
    assert alerts == []
    assert persisted[monitor.SNAPSHOT_KEY]["events"]
    crossed = len(alerts)
    quote_now[0] = now + timedelta(minutes=40)
    monitor.run_cycle(now=quote_now[0], **kwargs)
    assert len(alerts) == crossed
    assert crossed == baseline == 0


def test_stale_quotes_fail_closed_and_report_quality():
    now = datetime(2026, 9, 10, 11, 20, tzinfo=TZ)
    prior = {"selection_run_id": "formal-run-1", "plans": _plans()}
    saved = {}
    result = monitor.run_cycle(
        now=now,
        formal_loader=lambda: _formal(),
        holdings_loader=lambda: [{"code": "000001", "quantity": 100, "cost_price": 8}],
        quote_loader=lambda codes: {
            code: {"price": 10, "quote_time": "20260910100000"} for code in codes
        },
        snapshot_loader=lambda key: prior if key == monitor.SNAPSHOT_KEY else {},
        snapshot_saver=lambda key, value: saved.update(value),
        notify_fn=lambda title, body: None,
    )
    assert result["status"] == "error"
    assert result["data_quality"]["stale_symbols"]
    assert all(row["action"] == "data_insufficient" for row in result["holdings"])
    assert all(row["price_actionable"] is False for row in result["formal_top5"])
    text = monitor.format_fixed_summary(result, "11:20")
    assert '【A股参考｜午间｜9/10 11:20】' in text
    assert "暂不给价" in text
    assert '暂缓动作判断' in text


def test_batch_retrieved_at_keeps_existing_price_fresh_when_provider_omits_row_time():
    now = datetime(2026, 9, 10, 11, 20, tzinfo=TZ)
    quality = monitor.assess_quotes(
        [{"symbol": "510300"}],
        {"510300": {"price": 4.25, "retrieved_at": now.isoformat(),
                    "quote_time_source": "batch_retrieved_at", "source": "sina"}},
        now,
    )
    assert quality["status"] == "success"
    assert quality["items"]["510300"]["price_actionable"] is True
    assert quality["items"]["510300"]["price_context"] == "intraday_threshold_observation"
    assert quality["items"]["510300"]["price_actionability_scope"] == "research_threshold_only"
    assert quality["items"]["510300"]["quote_time_source"] == "batch_retrieved_at"


def test_post_close_accepts_same_day_close_without_marking_it_intraday_actionable():
    now = datetime(2026, 9, 10, 20, 46, tzinfo=TZ)
    quality = monitor.assess_quotes(
        [{"symbol": "510300"}],
        {"510300": {"price": 4.25, "quote_time": "20260910161500",
                    "source": "sina"}},
        now,
        mode="post_close",
    )
    item = quality["items"]["510300"]
    assert quality["status"] == "success"
    assert quality["mode"] == "post_close"
    assert item["freshness"] == "closing_current"
    assert item["price_usable"] is True
    assert item["price_actionable"] is False
    assert item["price_context"] == "post_close_mark"


def test_post_close_rejects_previous_day_or_preclose_marks():
    now = datetime(2026, 9, 10, 20, 46, tzinfo=TZ)
    quality = monitor.assess_quotes(
        [{"symbol": "000001"}, {"symbol": "600001"}],
        {
            "000001": {"price": 10, "quote_time": "20260909161500"},
            "600001": {"price": 10, "quote_time": "20260910145959"},
        },
        now,
        mode="post_close",
    )
    assert quality["status"] == "error"
    assert set(quality["stale_symbols"]) == {"000001", "600001"}
    assert all(item["price_usable"] is False for item in quality["items"].values())


def test_missing_plan_fails_closed_for_holding_action_and_prices():
    now = datetime(2026, 9, 10, 10, 5, tzinfo=TZ)
    plans = _plans()
    plans["000001"] = {"available": False}
    result = monitor.run_cycle(
        now=now,
        formal_loader=lambda: _formal(),
        holdings_loader=lambda: [{"code": "000001", "quantity": 100, "cost_price": 8}],
        quote_loader=lambda codes: {
            code: {
                "price": 7.0,
                "change_pct": -8,
                "quote_time": now.strftime("%Y%m%d%H%M%S"),
            }
            for code in codes
        },
        snapshot_loader=lambda key: {
            "selection_run_id": "formal-run-1", "plans": plans,
            "ma20": 10, "ma60": 10,
        },
        snapshot_saver=lambda key, value: None,
        notify_changes=False,
    )
    holding = result["holdings"][0]
    assert holding["action"] == "data_insufficient"
    assert monitor._row_price(holding, "price") == "暂不给价"


def test_hard_stop_beats_portfolio_guard_override():
    now = datetime(2026, 9, 10, 10, 5, tzinfo=TZ)
    result = monitor.run_cycle(
        now=now,
        formal_loader=lambda: _formal(),
        holdings_loader=lambda: [{"code": "000001", "quantity": 100, "cost_price": 10}],
        quote_loader=lambda codes: {
            code: {"price": 8.5 if code == "000001" else 10,
                   "change_pct": 0, "quote_time": now.strftime("%Y%m%d%H%M%S")}
            for code in codes
        },
        snapshot_loader=lambda key: {
            "selection_run_id": "formal-run-1", "plans": _plans(),
        },
        snapshot_saver=lambda key, value: None,
        notify_changes=False,
        holding_overrides={"000001": {
            "action": "hold", "reason": "组合级保护",
            "decision_source": "portfolio_action_guard",
            "action_guard": {"changed": True},
        }},
    )
    holding = result["holdings"][0]
    assert holding["action"] == "sell"
    assert holding["decision_source"] == "hard_risk"


def test_portfolio_guard_override_beats_ordinary_holding_advice():
    now = datetime(2026, 9, 10, 10, 5, tzinfo=TZ)
    result = monitor.run_cycle(
        now=now,
        formal_loader=lambda: _formal(),
        holdings_loader=lambda: [{"code": "000001", "quantity": 100, "cost_price": 10}],
        quote_loader=lambda codes: {
            code: {"price": 10, "change_pct": 0,
                   "quote_time": now.strftime("%Y%m%d%H%M%S")}
            for code in codes
        },
        snapshot_loader=lambda key: {
            "selection_run_id": "formal-run-1", "plans": _plans(),
        },
        snapshot_saver=lambda key, value: None,
        notify_changes=False,
        holding_overrides={"000001": {
            "action": "reduce", "reason": "组合级保护后保留一个减仓动作",
            "decision_source": "portfolio_action_guard",
            "action_guard": {"changed": True},
        }},
    )
    holding = result["holdings"][0]
    assert holding["action"] == "reduce"
    assert holding["decision_source"] == "portfolio_action_guard"
    assert holding["action_guard"]["changed"] is True


def test_guarded_previous_sell_does_not_become_a_fake_multilevel_upgrade():
    now = datetime(2026, 9, 10, 14, 35, tzinfo=TZ)
    previous = {
        "trade_date": now.date().isoformat(),
        "selection_run_id": "formal-run-1",
        "plans": _plans(),
        "holdings": [{
            "symbol": "000001", "action": "hold",
            "action_guard": {
                "changed": True,
                "original_action": "sell",
                "current_limit_reasons": ["portfolio_action_count_limit"],
            },
        }],
    }
    result = monitor.run_cycle(
        now=now,
        formal_loader=lambda: _formal(),
        holdings_loader=lambda: [
            {"code": "000001", "quantity": 100, "cost_price": 10},
        ],
        quote_loader=lambda codes: {
            code: {"price": 10, "change_pct": 0,
                   "quote_time": now.strftime("%Y%m%d%H%M%S")}
            for code in codes
        },
        snapshot_loader=lambda key: previous if key == monitor.SNAPSHOT_KEY else {},
        snapshot_saver=lambda key, value: None,
        notify_changes=False,
        holding_overrides={"000001": {
            "action": "sell", "reason": "持续风险仍满足卖出条件",
            "decision_source": "formal_signal",
        }},
    )

    holding = result["holdings"][0]
    assert monitor._previous_requested_action(previous["holdings"][0]) == "sell"
    assert holding["action"] == "sell"
    assert holding["reason"] == "持续风险仍满足卖出条件"
    assert "transition_reasons" not in holding.get("action_guard", {})


def test_transition_guard_reports_original_trigger_and_final_action():
    now = datetime(2026, 9, 10, 14, 30, tzinfo=TZ)
    previous = {
        'trade_date': now.date().isoformat(), 'selection_run_id': 'formal-run-1',
        'plans': _plans(), 'holdings': [{'symbol': '000001', 'action': 'hold'}],
    }
    result = monitor.run_cycle(
        now=now, formal_loader=lambda: _formal(),
        holdings_loader=lambda: [{'code': '000001', 'name': '徐工机械',
                                  'quantity': 100, 'cost_price': 10}],
        quote_loader=lambda codes: {
            code: {'price': 10, 'change_pct': 0,
                   'quote_time': now.strftime('%Y%m%d%H%M%S')} for code in codes
        },
        snapshot_loader=lambda key: previous if key == monitor.SNAPSHOT_KEY else {},
        snapshot_saver=lambda key, value: None, notify_changes=False,
        holding_overrides={'000001': {'action': 'sell', 'reason': '技术破位待退出',
                                      'decision_source': 'formal_signal'}},
    )
    holding = result['holdings'][0]
    assert holding['requested_action'] == 'sell'
    assert holding['requested_reason'] == '技术破位待退出'
    assert holding['action'] == 'reduce'
    assert holding['action_guard']['original_reason'] == '技术破位待退出'
    summary = monitor.format_fixed_summary(result, '14:30')
    assert '原信号：技术破位待退出；处理限制：跨级升级需复核' in summary
    assert '风险未解除' in summary and '未发生交易' in summary


def test_target_guard_keeps_take_profit_trigger_when_final_action_is_hold(monkeypatch):
    now = datetime(2026, 9, 10, 14, 30, tzinfo=TZ)
    plans = _plans()
    plans['000002'] = dict(plans['000001'])
    previous = {'trade_date': now.date().isoformat(),
                'selection_run_id': 'formal-run-1', 'plans': plans}
    monkeypatch.setenv('INTRADAY_MAX_SAME_REASON_ACTIONS', '1')
    result = monitor.run_cycle(
        now=now, formal_loader=lambda: _formal(),
        holdings_loader=lambda: [
            {'code': '000001', 'name': '止盈甲', 'quantity': 100, 'cost_price': 10},
            {'code': '000002', 'name': '永杰新材', 'quantity': 100, 'cost_price': 10},
        ],
        quote_loader=lambda codes: {
            code: {'price': 13, 'change_pct': 0,
                   'quote_time': now.strftime('%Y%m%d%H%M%S')} for code in codes
        },
        snapshot_loader=lambda key: previous if key == monitor.SNAPSHOT_KEY else {},
        snapshot_saver=lambda key, value: None, notify_changes=False,
    )
    holding = result['holdings'][1]
    assert monitor._reason_family(holding['requested_reason']) == 'take_profit'
    assert holding['requested_action'] == 'reduce'
    assert holding['action'] == 'hold'
    assert holding['action_guard']['reason_family'] == 'take_profit'
    summary = monitor.format_fixed_summary(result, '14:30')
    assert '永杰新材' in summary
    assert '原信号：股价已到计划第一目标价 12 元；处理限制：本轮同类风险处理名额已满' in summary
    assert '风险未解除' in summary and '未发生交易' in summary


def test_ranked_holding_is_reported_as_reduce_not_buy_candidate():
    qilu = {'symbol': '601665', 'name': '齐鲁银行',
            'sources': ['holding', 'formal_top15_watch'],
            'formal_rank': 8, 'action': 'reduce', 'action_cn': '减仓',
            'requested_action': 'reduce', 'requested_reason': '跌破20日均线(6.98)',
            'reason': '跌破20日均线(6.98)', 'price': 6.82,
            'price_actionable': True, 'stop_loss': 6.74, 'target_price': 7.08}
    text = monitor.format_fixed_summary({
        'data_quality': {'status': 'success', 'valid': 1, 'requested': 1,
                         'coverage': 1, 'plan_available': 1, 'plan_requested': 1},
        'holdings': [qilu], 'formal_top5': [], 'formal_top15_watch': [qilu],
    }, '14:30')
    assert '部分减仓复核：齐鲁银行' in text and '跌破20日均线(6.98)' in text
    assert '候选 齐鲁银行' not in text
    assert '候选排名不代表买入时机' in text
    _, alert = monitor.format_alert({'trigger_type': 'action_escalation', 'item': qilu}, {})
    assert '本轮判断减仓' in alert
    assert '买入区' not in alert


def test_same_reason_action_upgrades_are_bounded_and_versioned():
    now = datetime(2026, 9, 10, 14, 30, tzinfo=TZ)
    holding_codes = [f"00000{i}" for i in range(1, 6)]
    plans = _plans()
    plans.update({code: dict(next(iter(plans.values()))) for code in holding_codes})
    previous = {
        "trade_date": now.date().isoformat(),
        "selection_run_id": "formal-run-1",
        "plans": plans,
        "holdings": [{"symbol": code, "action": "hold"} for code in holding_codes],
    }

    result = monitor.run_cycle(
        now=now,
        formal_loader=lambda: _formal(),
        holdings_loader=lambda: [
            {"code": code, "quantity": 100, "cost_price": 10}
            for code in holding_codes
        ],
        quote_loader=lambda codes: {
            code: {"price": 10, "change_pct": 0,
                   "quote_time": now.strftime("%Y%m%d%H%M%S")}
            for code in codes
        },
        snapshot_loader=lambda key: previous if key == monitor.SNAPSHOT_KEY else {},
        snapshot_saver=lambda key, value: None,
        notify_changes=False,
        holding_overrides={code: {
            "action": "sell", "reason": "组合级保护集中触发",
            "decision_source": "formal_signal",
        } for code in holding_codes},
    )

    actions = [row["action"] for row in result["holdings"]]
    assert actions.count("sell") == 0
    assert actions.count("reduce") == 3
    assert actions.count("hold") == 2
    assert all(row["reason_version"] == "portfolio-action-reason-v3"
               for row in result["holdings"])
    changed = [row for row in result["holdings"] if row["action_guard"].get("changed")]
    assert len(changed) == 5
    assert all(row["decision_source"] == "portfolio_action_guard" for row in changed)


def test_current_action_guard_caps_already_concentrated_snapshot(monkeypatch):
    now = datetime(2026, 9, 10, 10, 15, tzinfo=TZ)
    holding_codes = [f"000{i:03d}" for i in range(1, 13)]
    plans = _plans()
    plans.update({code: dict(next(iter(plans.values()))) for code in holding_codes})
    previous = {
        "trade_date": now.date().isoformat(),
        "selection_run_id": "formal-run-1",
        "plans": plans,
        "holdings": [{"symbol": code, "action": "sell"} for code in holding_codes],
    }
    monkeypatch.setenv("INTRADAY_MAX_ACTIVE_HOLDING_ACTIONS", "8")
    monkeypatch.setenv("INTRADAY_MAX_ACTIVE_SELL_ACTIONS", "3")
    monkeypatch.setenv("INTRADAY_MAX_SAME_REASON_ACTIONS", "20")

    result = monitor.run_cycle(
        now=now,
        formal_loader=lambda: _formal(),
        holdings_loader=lambda: [
            {"code": code, "quantity": 100, "cost_price": 10}
            for code in holding_codes
        ],
        quote_loader=lambda codes: {
            code: {"price": 10, "change_pct": 0,
                   "quote_time": now.strftime("%Y%m%d%H%M%S")}
            for code in codes
        },
        snapshot_loader=lambda key: previous if key == monitor.SNAPSHOT_KEY else {},
        snapshot_saver=lambda key, value: None,
        notify_changes=False,
        holding_overrides={code: {
            "action": "sell", "reason": f"ordinary-case-{index}",
            "decision_source": "formal_signal",
        } for index, code in enumerate(holding_codes)},
    )

    actions = [row["action"] for row in result["holdings"]]
    assert actions.count("sell") == 3
    assert actions.count("reduce") == 5
    assert actions.count("hold") == 4
    assert result["portfolio_action_guard"] == {
        "status": "applied",
        "reason_version": "portfolio-action-reason-v3",
        "max_ordinary_action_count": 8,
        "max_ordinary_sell_count": 3,
        "max_same_reason_count": 20,
        "ordinary_action_count": 8,
        "ordinary_sell_count": 3,
        "hard_risk_count": 0,
        "guarded_count": 9,
        "hard_risk_exempt": True,
    }


def test_current_action_guard_never_demotes_actual_stop_losses(monkeypatch):
    now = datetime(2026, 9, 10, 10, 15, tzinfo=TZ)
    holding_codes = [f"00000{i}" for i in range(1, 6)]
    plans = _plans()
    plans.update({code: {**dict(next(iter(plans.values()))), "stop_loss": 11}
                  for code in holding_codes})
    previous = {
        "trade_date": now.date().isoformat(),
        "selection_run_id": "formal-run-1",
        "plans": plans,
    }
    monkeypatch.setenv("INTRADAY_MAX_ACTIVE_HOLDING_ACTIONS", "1")
    monkeypatch.setenv("INTRADAY_MAX_ACTIVE_SELL_ACTIONS", "1")
    monkeypatch.setenv("INTRADAY_MAX_SAME_REASON_ACTIONS", "1")

    result = monitor.run_cycle(
        now=now,
        formal_loader=lambda: _formal(),
        holdings_loader=lambda: [
            {"code": code, "quantity": 100, "cost_price": 10}
            for code in holding_codes
        ],
        quote_loader=lambda codes: {
            code: {"price": 10, "change_pct": 0,
                   "quote_time": now.strftime("%Y%m%d%H%M%S")}
            for code in codes
        },
        snapshot_loader=lambda key: previous if key == monitor.SNAPSHOT_KEY else {},
        snapshot_saver=lambda key, value: None,
        notify_changes=False,
    )

    assert [row["action"] for row in result["holdings"]] == ["sell"] * 5
    assert all(row["decision_source"] == "hard_risk" for row in result["holdings"])
    assert result["portfolio_action_guard"]["hard_risk_count"] == 5
    assert result["portfolio_action_guard"]["ordinary_action_count"] == 0


def test_nine_forty_five_summary_keeps_five_reference_states_and_overlap_bounded():
    results = {
        "主力资金": (True, pd.DataFrame([{"股票代码": "600001", "股票简称": "甲"}]), "ok"),
        "低价擒牛": (False, None, "当日缓存缺失"),
        "低估值": (False, None, "timeout"),
        "小市值": (False, None, "timeout"),
        "净利增长": (False, None, "timeout"),
    }
    text = jobs_hub._format_selection_reference_summary(
        [{"code": "600001", "name": "甲", "price": 10}],
        [{"code": str(i)} for i in range(15)],
        results, {"overlap": ["600001"]}, {"600001": "甲"}, "行情 2026-09-09",
    )
    assert len(text.splitlines()) <= 8
    assert "正式TOP5" in text and "正式TOP15：15只" in text
    assert "正式TOP15↔问财五组：问财不可用，无法比较" in text
    assert "问财五组：1/5可用" in text
    assert "问财参考·主力资金" in text
    assert "仅供参考" in text
    full = jobs_hub._format_selection_reference_summary(
        [{"code": "600001", "name": "甲", "price": 10}],
        [{"code": str(i)} for i in range(15)], results, {},
        {"600001": "甲"}, compact_failures=False,
    )
    for name in ("主力资金", "低价擒牛", "低估值", "小市值", "净利增长"):
        assert f"问财参考·{name}" in full


def test_alert_prices_are_references_and_waiting_is_not_buy_instruction():
    holding = {"symbol": "000425", "name": "徐工机械", "sources": ["holding"],
               "price": 7.33, "action": "sell", "requested_action": "sell",
               "reason": "跌破60日均线", "stop_loss": 7.06,
               "target_price": 7.50, "quote_as_of": "2026-09-24T10:05:18+08:00"}
    _, body = monitor.format_alert({"trigger_type": "action_escalation", "item": holding}, {})
    assert "当前¥7.33" in body
    assert "计划止损参考：¥7.06" in body
    assert "卖出/止损" not in body and "最终卖出" not in body
    assert "非委托/成交价" in body
    candidate = {"symbol": "000001", "name": "平安银行", "sources": ["formal_top5"],
                 "price": 11.39, "action": "hold", "action_cn": "回避",
                 "entry_low": 11.54, "entry_high": 11.60}
    _, body = monitor.format_alert({"trigger_type": "stop", "item": candidate}, {})
    assert "计划观察区(非买入指令)" in body
    assert "买入区" not in body


def test_persistent_risk_respects_cooldown():
    now = datetime(2026, 9, 24, 10, 5, tzinfo=TZ)
    events, states = [], {}
    for minutes in (0, 20, 179, 180):
        monitor._transition(events, states, "000425:sustained_risk", True,
                            now + timedelta(minutes=minutes),
                            {"trigger_type": "sustained_risk"}, 180)
    assert len(events) == 2
    monitor._transition(events, states, "000425:sustained_risk", False,
                        now + timedelta(minutes=190), {}, 180)
    assert states["000425:sustained_risk"]["active"] is False


def test_same_quote_stop_and_action_upgrade_do_not_bypass_sellability_gate():
    now = datetime(2026, 9, 24, 10, 5, tzinfo=TZ)
    plans = _plans()
    previous = {"trade_date": now.date().isoformat(), "selection_run_id": "formal-run-1",
                "plans": plans}
    alerts = []
    result = monitor.run_cycle(
        now=now, formal_loader=lambda: _formal(now.date().isoformat()),
        holdings_loader=lambda: [{"code": "000001", "name": "持仓甲",
                                  "quantity": 100, "cost_price": 10}],
        quote_loader=lambda codes: {code: {
            "price": 8 if code == "000001" else 11, "change_pct": -2,
            "quote_time": now.strftime("%Y%m%d%H%M%S")} for code in codes},
        snapshot_loader=lambda key: previous if key == monitor.SNAPSHOT_KEY else {},
        snapshot_saver=lambda key, value: None,
        notify_fn=lambda title, body: alerts.append((title, body)),
    )
    holding_events = [event for event in result["events"] if event["symbol"] == "000001"]
    assert len(holding_events) == 1
    assert holding_events[0]["trigger_type"] == "stop"
    assert alerts == []
    assert result["critical_notification_policy"]["eligible_new_event_count"] == 0


def test_alert_burst_prioritizes_stops_and_groups_remaining_risks():
    events = [{"symbol": f"6000{i:02d}", "trigger_type": "action_escalation"}
              for i in range(8)]
    events += [{"symbol": "000001", "trigger_type": "stop"},
               {"symbol": "000002", "trigger_type": "stop"}]
    individual, overflow = monitor._notification_batches(events, limit=3)
    assert [event["symbol"] for event in individual[:2]] == ["000001", "000002"]
    assert len(individual) == 3 and len(overflow) == 7
    title, body = monitor._overflow_alert(overflow, {"generated_at": "2026-09-24T14:30:00+08:00"})
    assert "其余风险汇总" in title
    assert "名称待核验（600001）" in body
    assert "另有1项见完整盘中快照" in body
    assert "完整盘中快照" in body


def test_five_event_summary_keeps_trusted_names_codes_actions_and_time():
    from notify.plain_language import compact_notification

    rows = [
        ("002204", "大连重工", "action_escalation", "卖出"),
        ("159892", "HK创新药", "action_escalation", "减仓"),
        ("160723", "嘉实原油", "action_escalation", "减仓"),
        ("600699", "均胜电子", "action_escalation", "减仓"),
        ("164902", "油气基金", "target", "减仓"),
    ]
    events = [{"symbol": code, "trigger_type": kind,
               "item": {"symbol": code, "name": name, "action_cn": action}}
              for code, name, kind, action in rows]
    snapshot = {"generated_at": "2026-09-24T14:57:17+08:00",
                "holdings": [event["item"] for event in events]}
    _, body = monitor._overflow_alert(events, snapshot)
    delivered = compact_notification("alert", body)
    for code, name, kind, action in rows:
        label = "目标触发" if kind == "target" else "动作升级"
        shown_name = "交银添利 LOF" if code == "164902" else name
        assert f"{shown_name}（{code}）｜{label}｜{action}" in delivered
    assert "14:57:17" in delivered
    assert "…" not in delivered
    assert len(delivered.splitlines()) <= 10


def test_missing_conflicting_and_reused_names_do_not_become_guessed_names():
    missing = {"symbol": "159892", "item": {"symbol": "159892", "name": ""}}
    assert monitor._event_label(missing, {}) == "名称待核验（159892）"
    conflict = {"symbol": "600699", "item": {"symbol": "600699", "name": "均胜电子"}}
    snapshot = {"holdings": [{"symbol": "600699", "name": "另一名称"}]}
    assert monitor._event_label(conflict, snapshot) == "名称待核验（600699）"
    reused = {"holdings": [{"symbol": "002204", "name": "同名基金"},
                            {"symbol": "159892", "name": "同名基金"}]}
    assert monitor._event_label({"symbol": "002204"}, reused) == "同名基金（002204）"
    assert monitor._event_label({"symbol": "159892"}, reused) == "同名基金（159892）"
    colliding = {"holdings": [{"symbol": "164902.SZ", "name": "油气基金"},
                              {"symbol": "164902.SH", "name": "沪市同代码证券"}]}
    assert monitor._event_label({"symbol": "164902"}, colliding) == "名称待核验（164902）"
    assert monitor._event_label({"symbol": "164902.SH"}, colliding) == "沪市同代码证券（164902）"
    assert monitor._event_label({"symbol": "164902.SZ"}, colliding) == "交银添利 LOF（164902）"
    title, body = monitor.format_alert(
        {"symbol": "159892", "trigger_type": "stop",
         "item": {"symbol": "159892", "name": "", "sources": ["holding"],
                  "action": "sell", "reason": "触及计划止损"}}, {})
    assert "名称待核验（159892）" in body and "触及止损" in title


def test_fixed_and_quality_summaries_use_the_same_verified_labels():
    snapshot = {
        "data_quality": {"status": "degraded", "missing_symbols": ["159892"],
                         "stale_symbols": ["160723"], "plan_missing_symbols": ["164902"]},
        "holdings": [{"symbol": "159892", "name": "HK创新药", "action": "hold",
                      "requested_action": "hold"},
                     {"symbol": "160723", "name": "嘉实原油", "action": "hold",
                      "requested_action": "hold"}],
        "formal_top5": [{"symbol": "164902", "name": "油气基金", "action": "hold"}],
    }
    summary = monitor.format_fixed_summary(snapshot, "14:30")
    assert "HK创新药（159892）" in summary
    assert "嘉实原油（160723）" in summary
    assert "交银添利 LOF（164902）" in summary
    _, degraded = monitor.format_alert({"trigger_type": "quote_degraded"}, snapshot)
    assert "缺失:HK创新药（159892）" in degraded
    assert "陈旧:嘉实原油（160723）" in degraded
    assert "计划不足:交银添利 LOF（164902）" in degraded


def test_long_overflow_preserves_named_items_and_time_without_code_only_fallback():
    from notify.plain_language import compact_notification

    events = [{"symbol": f"600{i:03d}", "trigger_type": "stop",
               "item": {"symbol": f"600{i:03d}", "name": f"示例股票{i}",
                        "action_cn": "卖出"}} for i in range(20)]
    _, body = monitor._overflow_alert(events, {"generated_at": "2026-09-24T14:57:17+08:00"})
    delivered = compact_notification("alert", body)
    assert len(delivered.splitlines()) <= 10
    assert "示例股票0（600000）｜止损｜卖出" in delivered
    assert "示例股票5（600005）｜止损｜卖出" in delivered
    assert "另有14项见完整盘中快照" in delivered
    assert "14:57:17" in delivered
    assert "涉及股票：600" not in delivered and "…" not in delivered


def test_guarded_prior_sell_does_not_reescalate_in_light_monitor():
    now = datetime(2026, 9, 24, 14, 57, tzinfo=TZ)
    previous = {
        "trade_date": now.date().isoformat(), "selection_run_id": "formal-run-1",
        "generated_at": "2026-09-24T14:30:00+08:00", "plans": _plans(),
        "holdings": [{"symbol": "000001", "action": "hold",
                      "requested_action": "sell", "requested_reason": "止损风险"}],
        "trigger_state": {
            "000001:stop": {"active": True, "last_alerted_at": "2026-09-24T14:30:00+08:00"},
            "000001:action": {"rank": 0, "active": False},
        },
    }
    result = monitor.run_cycle(
        now=now, formal_loader=lambda: _formal(now.date().isoformat()),
        holdings_loader=lambda: [{"code": "000001", "name": "持仓甲",
                                  "quantity": 100, "cost_price": 10}],
        quote_loader=lambda codes: {code: {
            "price": 8 if code == "000001" else 11, "change_pct": -2,
            "quote_time": now.strftime("%Y%m%d%H%M%S")} for code in codes},
        snapshot_loader=lambda key: previous if key == monitor.SNAPSHOT_KEY else {},
        snapshot_saver=lambda key, value: None, notify_changes=False,
    )
    assert not [event for event in result["events"] if event["symbol"] == "000001"]
    assert result["holdings"][0]["action"] == "sell"


def test_scheduler_polls_inside_quote_lifetime(monkeypatch):
    from jobs import automation_config, schedule_policy
    monkeypatch.setattr(jobs_hub, "_REGISTERED", False)
    monkeypatch.setattr(jobs_hub, "schedule", jobs_hub.schedule.Scheduler())
    monkeypatch.setattr(jobs_hub.hub, "_registered", [])
    jobs_hub.register_default_jobs()
    rows = [row for row in jobs_hub.hub._registered if row["name"] == "intraday_decision_monitor"]
    assert len(rows) == 1 and rows[0]["when"] == "every:5:minutes"
    assert rows[0]["job"].interval < schedule_policy.intraday_quote_ttl_minutes()
    assert "每5分钟" in automation_config.REGISTRY[rows[0]["name"]]["schedule"]
    monkeypatch.setattr(monitor, "trading_session", lambda: False)
    def unexpected_dispatch(name):
        raise AssertionError("off-session tick reached dependency checks")
    monkeypatch.setattr(jobs_hub, "_dependency_decision", unexpected_dispatch)
    rows[0]["job"].job_func()


def test_overlapping_poll_does_not_overwrite_fixed_node(tmp_path, monkeypatch):
    import fcntl
    monkeypatch.setattr(jobs_hub._bootstrap, "DB_DIR", str(tmp_path))
    monkeypatch.setattr(monitor, "run_cycle", lambda **kw: {"status": "success"})
    with (tmp_path / ".intraday_decision.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert jobs_hub._run_scheduled_intraday(fixed=False)["status"] == "skipped"
    assert jobs_hub._run_scheduled_intraday(fixed=False)["status"] == "success"


def test_fixed_node_confirms_bar_day_instead_of_copying_manifest_date(monkeypatch):
    import datahub
    from data import research_store
    from analysis import trade_plan

    panel = pd.DataFrame({"symbol": ["600001"], "trade_date": ["2026-09-08"], "close": [10]})
    monkeypatch.setattr(research_store, 'ResearchStore', lambda **kw: SimpleNamespace(
        load_daily_panel_from_manifest=lambda *a, **k: panel))
    built = []

    def load(symbol, *args, **kwargs):
        assert kwargs == {"adjust": "qfq", "cache_only": True}
        day = {"510001": "2026-09-02", "510002": "2026-09-09", "510003": "2026-09-10"}[symbol]
        return pd.DataFrame({"Close": [10], "Volume": [100]}, index=pd.to_datetime([day]))

    def build(symbol, frame, **kwargs):
        built.append(symbol)
        return {"available": True}

    monkeypatch.setattr(datahub, "kline", load)
    monkeypatch.setattr(trade_plan, "build_trade_plan", build)
    pool = [{"symbol": code, "sources": ["holding"]} for code in ("510001", "510002", "510003", "600001")]
    plans = {}
    monitor._build_missing_plans(_formal(), pool, plans, lambda key: {})
    assert built == ["510002"]
    assert plans["510002"]["input_bar_date"] == plans["510002"]["plan_as_of"] == "2026-09-09"
    assert plans["510001"]["input_bar_date"] == "2026-09-02"
    for symbol in ("510001", "510003", "600001"):
        assert plans[symbol]["plan_as_of"] is None and not plans[symbol]["available"]
    plans["510001"] = {"available": True, "plan_as_of": "2026-09-09",
                       "price_basis": "trade_plan；fixed_node_warmed_qfq_cache:fresh_cache"}
    reused = monitor._plans_from_previous({"selection_run_id": "example", "plans": plans}, "example")
    assert reused["510002"]["available"] and not reused["510001"]["available"]
    assert plans["510001"]["available"]


def test_read_rechecks_each_quote_at_eight_minutes_without_mutating_trigger_history(monkeypatch):
    from copy import deepcopy
    from datetime import timezone
    monkeypatch.setenv("INTRADAY_QUOTE_STALE_MINUTES", "8")
    stamp = datetime(2026, 12, 28, 10, 37, tzinfo=TZ)
    saved = monitor.run_cycle(
        now=stamp, formal_loader=lambda: _formal("2026-12-28"),
        holdings_loader=lambda: [{"code": code, "quantity": 100, "cost_price": 10}
                                 for code in ("000001", "600002")],
        quote_loader=lambda codes: {code: {
            "price": 8, "quote_time": (stamp - timedelta(seconds=1) if code == "600002"
                                        else stamp).isoformat()} for code in codes},
        snapshot_loader=lambda key: {"selection_run_id": "formal-run-1", "plans": _plans()},
        snapshot_saver=lambda *args: None, notify_changes=False,
    )
    original = deepcopy(saved)
    def read(minutes):
        return monitor.latest_snapshot(lambda key: saved,
                                       now=(stamp + timedelta(minutes=minutes)).astimezone(timezone.utc))
    assert read(6)["status"] == "success"
    edge = read(8)["data"]
    assert edge["data_quality"]["stale_symbols"] == ["600002"]
    assert edge["data_quality"]["valid"] == 3 and edge["data_quality"]["coverage"] == 0.75
    held = {row["symbol"]: row for row in edge["holdings"]}
    assert held["000001"]["action"] == "sell"
    for row in (held["600002"], edge["formal_top5"][0]):
        assert row["action"] == "data_insufficient" and not row["price_actionable"]
    result = PortfolioAccessService(intraday_snapshot_loader=lambda: read(9)).intraday_decision()
    quality = result["data"]["data_quality"]
    assert result["status"] == quality["status"] == "degraded"
    assert quality["valid"] == 0 and quality["snapshot_valid"] == 4
    assert quality["snapshot_age_minutes"] == 9 and quality["quote_age_minutes"] > 9
    assert "0/4" in result["warnings"][0] and quality["checked_at"].endswith("10:46:00+08:00")
    assert result["data"]["generated_at"] == saved["generated_at"]
    assert result["data"]["formal_top15_watch"][0]["quote_age_minutes"] == 9
    for group in ("holdings", "formal_top5", "formal_top15_watch"):
        for row in result["data"][group]:
            assert not row["price_usable"] and not row["price_actionable"]
            assert row["action"] == row["requested_action"] == "data_insufficient"
    assert saved == original
    assert monitor.latest_snapshot(lambda _: saved, now=stamp + timedelta(days=1))["status"] == "missing"


def test_invalid_and_future_quote_times_do_not_become_current():
    now = datetime(2026, 12, 28, 14, 24, tzinfo=TZ)
    for stamp in ("bad", None, (now + timedelta(minutes=10)).isoformat()):
        quality = monitor.assess_quotes([{"symbol": "600001"}],
                                        {"600001": {"price": 10, "quote_time": stamp}}, now)
        assert quality["valid"] == 0
        assert not quality["items"]["600001"]["price_actionable"]


def test_fund_plan_reports_cache_age_and_last_bar_then_rechecks_local_cache(monkeypatch):
    import datahub
    from data import research_store
    from analysis import trade_plan

    formal = _formal("2026-12-28")
    formal["metadata"]["market_as_of"] = "2026-12-25"
    pool = [{"symbol": "164902", "sources": ["holding"]}]
    plans, loads = {}, []
    def load_manifest(*args, **kwargs):
        loads.append(kwargs["symbols"])
        return pd.DataFrame()
    monkeypatch.setattr(research_store, 'ResearchStore', lambda **kw: SimpleNamespace(
        load_daily_panel_from_manifest=load_manifest))
    monkeypatch.setattr(trade_plan, "build_trade_plan", lambda *args, **kw: {"available": True})
    stamp = datetime(2026, 12, 24, 18, 35, tzinfo=TZ)
    frame = pd.DataFrame({"Close": [1.123], "Volume": [100]}, index=pd.to_datetime(["2026-12-17"]))
    frame.attrs.update(datahub_cache_written_at=stamp.timestamp(), datahub_cache_age_days=3.8)
    def local(symbol, period, interval, **kwargs):
        assert (symbol, period, interval) == ("164902", "1y", "1d")
        assert kwargs == {"adjust": "qfq", "cache_only": True}
        return frame
    monkeypatch.setattr(datahub, "kline", local)
    def check():
        monitor._build_missing_plans(formal, pool, plans, lambda _: {})
        return plans["164902"]
    blocked = check()
    assert blocked["cache_reason"] == "stale_cache_3.8d"
    assert blocked["input_bar_date"] == "2026-12-17" and blocked["expected_bar_date"] == "2026-12-25"
    assert blocked["input_cached_at"] == stamp.isoformat() and blocked["plan_as_of"] is None
    decision = monitor._holding_decision(pool[0], {"price": 1.123, "price_actionable": True},
                                         blocked, lambda _: {}, False)
    assert decision["action"] == "data_insufficient"
    assert "行情缺失" not in decision["reason"] and "2026-12-17" in decision["reason"]
    frame.attrs["datahub_cache_age_days"] = 0.5
    assert not check()["available"]  # Freshly written file with the same old bar.
    frame.index = pd.to_datetime(["2026-12-25"])
    frame["Volume"] = 0
    assert not check()["available"]
    frame["Volume"] = 100
    assert check()["available"] and plans["164902"]["plan_as_of"] == "2026-12-25"
    assert loads == [["164902"]]


def test_intraday_http_preserves_large_quote_and_plan_payload_for_gzip_clients(monkeypatch):
    import gzip
    import json
    from starlette.requests import Request
    from application import runtime
    from webui.api_server import agent_portfolio_intraday_decision

    snapshot = {"trade_date": "2026-12-28", "status": "degraded",
                "data_quality": {"requested": 69, "valid": 69, "plan_missing_symbols": ["164902"]},
                "plans": {"164902": {"available": False, "input_bar_date": "2026-12-17"}},
                "holdings": [{"symbol": f"600{i:03d}", "reason": "历史记录" * 500} for i in range(54)]}
    service = PortfolioAccessService(intraday_snapshot_loader=lambda: {"status": "degraded", "data": snapshot})
    monkeypatch.setattr(runtime, "get_application_services", lambda: SimpleNamespace(portfolio=service))
    def get(encoding):
        request = Request({"type": "http", "headers": [(b"accept-encoding", encoding)]})
        return agent_portfolio_intraday_decision(request)
    response = get(b"gzip")
    assert response.headers["content-encoding"] == "gzip" and len(response.body) <= 262144
    data = json.loads(gzip.decompress(response.body))["data"]
    assert data["data_quality"] == snapshot["data_quality"]
    assert data["plans"]["164902"]["input_bar_date"] == "2026-12-17"
    assert json.loads(get(b"identity").body)["data"] is None
    assert json.loads(get(b"gzip;q=0, identity").body)["data"] is None
