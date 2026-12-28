"""持仓与正式候选共用的轻量盘中决策快照。

固定节点可从正式 selection manifest 的本地 qfq 日线构建一次 ``trade_plan``；间隔轮询只
调用一次批量报价，复用已保存计划并运行确定性阈值状态机。外部参考永不进入监控池。
"""

from __future__ import annotations

import logging
import math
import os
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo
from application.holding_review import ACTION_RANK
from application.market_prices import shanghai_instant
from data.listed_security_names import (
    DISCLOSED_NAMES, display_names, row_key, security_key, valid_name, with_display_name,
    with_snapshot_names,
)
from data.sources._common import is_listed_fund
from jobs.schedule_policy import intraday_quote_ttl_minutes
from notify.stock_report import price as display_price

SHANGHAI = ZoneInfo("Asia/Shanghai")
SNAPSHOT_KEY = "intraday_decision"
VERSION = "intraday-decision-v1"
CRITICAL_POLICY_VERSION = "critical-only-action-required-v1"
ACTION_REASON_VERSION = "portfolio-action-reason-v3"
LOGGER = logging.getLogger(__name__)


def _finite(value: Any) -> float | None:
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError):
        return None


def _code(value: Any) -> str:
    digits = "".join(ch for ch in str(value or "") if ch.isdigit())
    return digits[-6:] if len(digits) >= 6 else ""


def _reason_family(reason: Any) -> str:
    text = str(reason or "")
    for marker, family in (
        ("止损", "stop_loss"), ("止盈", "take_profit"),
        ("第一目标", "take_profit"),
        ("组合级保护", "portfolio_guard"), ("风险", "technical_risk"),
        ("均线", "technical_risk"), ("数据", "data_quality"),
    ):
        if marker in text:
            return family
    return "other"


def _previous_requested_action(row: dict[str, Any]) -> str:
    """Recover the strongest upstream risk request before portfolio guards.

    A portfolio cap may turn ``sell`` into ``reduce`` or ``hold`` for the
    displayed snapshot.  Feeding that guarded action back into the transition
    limiter makes an unchanged sell request look like a fresh multi-level jump
    on the next poll.  Keep the cap as the final action, but compare temporal
    transitions against the original/proposed request recorded by the guard.
    """
    guard = row.get("action_guard") if isinstance(row, dict) else {}
    guard = guard if isinstance(guard, dict) else {}
    candidates = [
        str((row or {}).get("action") or "hold"),
        str((row or {}).get("requested_action") or ""),
        str(guard.get("original_action") or ""),
        str(guard.get("proposed_action") or ""),
    ]
    valid = [action for action in candidates if action in ACTION_RANK]
    return max(valid or ["hold"], key=lambda action: ACTION_RANK[action])


def _bounded_env_int(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        return min(maximum, max(minimum, int(os.getenv(name, str(default)))))
    except (TypeError, ValueError):
        return default


def _apply_current_action_limit(
    decision: dict[str, Any], state: dict[str, Any],
) -> dict[str, Any]:
    """Cap correlated ordinary holding actions in every snapshot, not only upgrades.

    A real trade-plan stop is kept as a hard-risk action. All other sell/reduce
    advice shares portfolio, sell-count and reason-family budgets so a previously
    concentrated snapshot cannot bypass the guard merely by persisting unchanged.
    """
    action = str(decision.get("action") or "hold")
    source = str(decision.get("source") or decision.get("decision_source") or "")
    if action not in {"sell", "reduce"}:
        return decision
    if source == "hard_risk":
        state["hard_risk_count"] += 1
        return decision

    prior_guard = dict(decision.get("action_guard") or {})
    family = _reason_family(prior_guard.get("original_reason") or decision.get("reason"))
    reasons: list[str] = []
    guarded_action = action
    if state["reason_counts"].get(family, 0) >= state["max_same_reason"]:
        guarded_action = "hold"
        reasons.append("same_reason_action_limit")
    elif action == "sell" and state["sell_count"] >= state["max_sells"]:
        guarded_action = "reduce"
        reasons.append("portfolio_sell_count_limit")
    if guarded_action in {"sell", "reduce"} and state["action_count"] >= state["max_actions"]:
        guarded_action = "hold"
        reasons.append("portfolio_action_count_limit")

    if guarded_action in {"sell", "reduce"}:
        state["action_count"] += 1
        state["sell_count"] += int(guarded_action == "sell")
        state["reason_counts"][family] = state["reason_counts"].get(family, 0) + 1
    if guarded_action == action:
        return decision

    state["guarded_count"] += 1
    original_reason = str(prior_guard.get("original_reason") or decision.get("reason") or "")
    decision["action"] = guarded_action
    decision["action_cn"] = {
        "hold": "不动", "reduce": "减仓", "sell": "卖出",
    }[guarded_action]
    decision["reason"] = "组合级保护：本轮同类或总动作过于集中，保留更高优先级风险项"
    decision["source"] = "portfolio_action_guard"
    decision["decision_source"] = "portfolio_action_guard"
    decision["action_guard"] = {
        **prior_guard,
        "changed": True,
        "current_limit_reasons": reasons,
        "original_action": action,
        "original_reason": original_reason[:300],
        "reason_family": family,
    }
    return decision


def trading_session(now: datetime | None = None) -> bool:
    """只判断交易时段；交易日历/节假日由 jobs_hub 的既有门禁负责。"""
    current = now or datetime.now(SHANGHAI)
    if current.tzinfo is None:
        current = current.replace(tzinfo=SHANGHAI)
    current = current.astimezone(SHANGHAI)
    if current.weekday() >= 5:
        return False
    minute = current.hour * 60 + current.minute
    return 9 * 60 + 30 <= minute <= 11 * 60 + 30 or 13 * 60 <= minute <= 15 * 60


def _formal_parts(formal: dict[str, Any]) -> tuple[list, list, dict, dict]:
    artifacts = formal.get("artifacts") or {}
    top15 = (artifacts.get("formal_top15") or {}).get("payload") or []
    top5 = (artifacts.get("formal_top5") or {}).get("payload") or []
    overlay = (artifacts.get("display_overlay") or {}).get("payload") or []
    overlays = {
        row_key(row): row for row in overlay if isinstance(row, dict) and row_key(row)
    }
    from selection.strategy_cache import artifact_payload as wencai_artifact_payload
    wencai = wencai_artifact_payload(artifacts)
    return list(top15), list(top5), overlays, wencai


def build_monitor_pool(formal: dict[str, Any], holdings: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """去重合并持仓、TOP5、TOP15；返回顺序不受问财内容影响。"""
    top15, top5, overlays, _ = _formal_parts(formal or {})
    run_id = str((formal or {}).get("run_id") or "")
    metadata = (formal or {}).get("metadata") or {}
    selection_as_of = metadata.get("decision_at") or (formal or {}).get("selection_date")
    by_code: dict[str, dict[str, Any]] = {}

    for raw in holdings or ():
        if not isinstance(raw, dict):
            continue
        symbol = _code(raw.get("code") or raw.get("symbol"))
        if not symbol:
            continue
        quantity = _finite(raw.get("quantity", raw.get("shares")))
        if quantity is not None and quantity <= 0:
            continue
        by_code[symbol] = {
            "symbol": symbol,
            "exchange": (row_key(raw) or ("unknown",))[0],
            "name": str(raw.get("name") or ""),
            "sources": ["holding"],
            "priority": "holding",
            "cost_price": _finite(raw.get("cost_price", raw.get("cost"))),
            "quantity": quantity,
            "sellable_quantity": _finite(raw.get("sellable_quantity")),
            "sellability_source": str(raw.get("sellability_source") or ""),
            "sellability_as_of": str(raw.get("sellability_as_of") or ""),
            "selection_run_id": run_id,
            "selection_as_of": selection_as_of,
            "formal_rank": None,
        }

    top15_rank = {
        _code(row.get("code") or row.get("symbol")): int(row.get("rank") or index)
        for index, row in enumerate(top15, 1) if isinstance(row, dict)
        and _code(row.get("code") or row.get("symbol"))
    }
    top5_codes = [_code(row.get("code") or row.get("symbol")) for row in top5 if isinstance(row, dict)]
    for raw in top15:
        if not isinstance(raw, dict):
            continue
        symbol = _code(raw.get("code") or raw.get("symbol"))
        if not symbol:
            continue
        identity = row_key(raw)
        overlay = overlays.get(identity) or {}
        source = "formal_top5" if symbol in top5_codes else "formal_top15_watch"
        row = by_code.setdefault(symbol, {
            "symbol": symbol,
            "exchange": (identity or ("unknown",))[0],
            "name": "",
            "sources": [],
            "priority": source,
            "cost_price": None,
            "quantity": None,
        })
        if source not in row["sources"]:
            row["sources"].append(source)
        if row_key(row) == identity:
            row["name"] = row.get("name") or str(overlay.get("name") or raw.get("name") or "")
        row["selection_run_id"] = run_id
        row["selection_as_of"] = selection_as_of
        row["formal_rank"] = top15_rank.get(symbol)
        row["formal_top5_rank"] = (top5_codes.index(symbol) + 1) if symbol in top5_codes else None
        row["technical_state"] = raw.get("technical_state") or overlay.get("technical_state")
        if source == "formal_top5" and row.get("priority") != "holding":
            row["priority"] = source

    priority = {"holding": 0, "formal_top5": 1, "formal_top15_watch": 2}
    names = display_names() if by_code else {}
    return sorted((with_display_name(row, names) for row in by_code.values()), key=lambda row: (
        priority.get(str(row.get("priority")), 9), int(row.get("formal_rank") or 9999), row["symbol"]
    ))


def _parse_quote_time(value: Any, now: datetime) -> tuple[datetime, str]:
    text = str(value or "").strip()
    if not text:
        return now, "retrieved_at"
    try:
        if text.isdigit() and len(text) >= 14:
            parsed = datetime.strptime(text[:14], "%Y%m%d%H%M%S").replace(tzinfo=SHANGHAI)
        else:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=SHANGHAI)
            parsed = parsed.astimezone(SHANGHAI)
        return parsed, "provider"
    except (TypeError, ValueError):
        return now, "retrieved_at_invalid_provider_time"


def _quote_current(stamp: datetime | None, now: datetime, stale_minutes: int) -> bool:
    return (stamp is not None and stamp.date() == now.date()
            and -timedelta(minutes=1) <= now - stamp <= timedelta(minutes=stale_minutes))


def _quote_age(stamp: datetime | None, now: datetime) -> float | None:
    return round(max(0, (now - stamp).total_seconds()) / 60, 2) if stamp else None


def _coverage_blocked(quality: dict[str, Any]) -> bool:
    minimum = float(os.getenv("INTRADAY_CRITICAL_QUOTE_COVERAGE", "0.70"))
    return quality["status"] == "error" or quality["coverage"] < minimum


def assess_quotes(pool: Iterable[dict[str, Any]], quotes: dict[str, dict[str, Any]],
                  now: datetime, stale_minutes: int | None = None,
                  mode: str = "intraday") -> dict[str, Any]:
    """Assess quote freshness for an explicit decision context.

    Intraday decisions require a quote inside ``stale_minutes``.  A scheduled
    post-close report may instead use a timestamped quote from the same trading
    day at or after 15:00 as a closing mark.  Such a mark is usable for review
    and next-session planning but is never labelled intraday-executable.
    """
    mode = "post_close" if mode == "post_close" else "intraday"
    if stale_minutes is None:
        stale_minutes = intraday_quote_ttl_minutes()
    pool = list(pool)
    rows: dict[str, dict[str, Any]] = {}
    stale, missing, valid = [], [], []
    as_of_values: list[datetime] = []
    for item in pool:
        symbol = item["symbol"]
        quote = quotes.get(symbol) or quotes.get(str(symbol).zfill(6)) or {}
        price = _finite(quote.get("price")) if isinstance(quote, dict) else None
        provider_stamp = (quote.get("quote_time") or quote.get("as_of")) if isinstance(quote, dict) else None
        raw_stamp = (provider_stamp or quote.get("retrieved_at")) if isinstance(quote, dict) else None
        stamp, parsed_source = _parse_quote_time(raw_stamp, now)
        declared_source = str(quote.get("quote_time_source") or "").strip()
        if parsed_source == "retrieved_at_invalid_provider_time":
            stamp_source = parsed_source
        elif provider_stamp:
            stamp_source = declared_source or parsed_source
        else:
            stamp_source = (
                declared_source if declared_source and declared_source != "provider"
                else "retrieved_at" if raw_stamp else "missing"
            )
        timestamp_valid = bool(raw_stamp) and stamp_source not in {
            "missing", "retrieved_at_invalid_provider_time",
        }
        intraday_actionable = bool(
            mode == "intraday" and timestamp_valid and price and price > 0
            and _quote_current(stamp, now, stale_minutes)
        )
        closing_current = bool(
            mode == "post_close"
            and timestamp_valid and stamp <= now + timedelta(minutes=1)
            and price and price > 0
            and stamp.date() == now.date()
            and (stamp.hour, stamp.minute) >= (15, 0)
            and (now.hour, now.minute) >= (15, 0)
        )
        usable = intraday_actionable or closing_current
        if not price or price <= 0:
            missing.append(symbol)
        elif not usable:
            stale.append(symbol)
        else:
            valid.append(symbol)
            as_of_values.append(stamp)
        freshness = (
            "actionable" if intraday_actionable else
            "closing_current" if closing_current else
            "stale_or_missing"
        )
        rows[symbol] = {
            "price": round(price, 3) if price and price > 0 else None,
            "change_pct": _finite(quote.get("change_pct")) if isinstance(quote, dict) else None,
            "quote_as_of": stamp.isoformat(timespec="seconds") if timestamp_valid else None,
            "quote_time_source": stamp_source,
            "quote_provider": quote.get("source") if isinstance(quote, dict) else None,
            "tradeable": quote.get("tradeable") is True if isinstance(quote, dict) else False,
            "trading_blocked": quote.get("tradeable") is False or quote.get("suspended") is True,
            "quote_adjustment": str(quote.get("adjustment_basis") or "") if isinstance(quote, dict) else "",
            "quote_age_minutes": _quote_age(stamp, now) if timestamp_valid else None,
            "freshness": freshness,
            "price_actionable": intraday_actionable,
            "price_actionability_scope": "research_threshold_only",
            "price_usable": usable,
            "price_context": (
                "intraday_threshold_observation" if intraday_actionable else
                "post_close_mark" if closing_current else
                "unusable"
            ),
        }
    requested = len(pool)
    coverage = len(valid) / requested if requested else 1.0
    if requested == 0:
        status = "skipped"
    elif not valid:
        status = "error"
    elif coverage < 0.9 or stale:
        status = "degraded"
    else:
        status = "success"
    missing_asset_types: dict[str, list[str]] = {}
    for symbol in missing:
        asset_type = (
            "fund_or_etf" if is_listed_fund(symbol)
            else "a_share" if symbol[:1] in {"0", "2", "3", "4", "6", "8", "9"}
            else "unsupported_or_unknown"
        )
        missing_asset_types.setdefault(asset_type, []).append(symbol)
    return {
        "status": status,
        "mode": mode,
        "stale_minutes": stale_minutes,
        "requested": requested,
        "valid": len(valid),
        "coverage": round(coverage, 4),
        "missing_symbols": missing,
        "missing_by_asset_type": missing_asset_types,
        "unsupported_asset_symbols": missing_asset_types.get("unsupported_or_unknown", []),
        "stale_symbols": stale,
        "quote_as_of": min(as_of_values).isoformat(timespec="seconds") if as_of_values else None,
        "items": rows,
    }


def _plans_from_previous(previous: dict[str, Any], run_id: str) -> dict[str, dict[str, Any]]:
    if str(previous.get("selection_run_id") or "") != str(run_id or ""):
        return {}
    plans = previous.get("plans") or {}
    # Older snapshots copied the manifest date onto unverified holding bars.
    result = {str(k): dict(v) for k, v in plans.items() if isinstance(v, dict)}
    for symbol, plan in result.items():
        if ("fixed_node_warmed_qfq_cache" in str(plan.get("price_basis")) and plan.get("available")
                and (not plan.get("input_bar_date") or plan["input_bar_date"] != plan.get("plan_as_of"))):
            result[symbol] = {"available": False, "action": "hold", "action_cn": "不动",
                              "blockers": ["历史计划缺少可核对的日线日期"]}
    return result


def _build_missing_plans(formal: dict[str, Any], pool: list[dict[str, Any]],
                         plans: dict[str, dict[str, Any]], snapshot_loader: Callable) -> None:
    manifest_id = str((formal.get("metadata") or {}).get("manifest_id") or "")
    missing = [row["symbol"] for row in pool if not plans.get(row["symbol"], {}).get("available")]
    if not missing or not manifest_id:
        return
    try:
        import pandas as pd
        import datahub

        from analysis.trade_plan import build_trade_plan
        from data.research_store import ResearchStore

        # The formal run is frozen. A known off-universe holding needs only
        # a local cache recheck until its daily series recovers.
        lookup = [s for s in missing if not str(plans.get(s, {}).get("price_basis", "")).startswith(
            "fixed_node_warmed_qfq_cache"
        )]
        panel = (ResearchStore(ensure_schema=False).load_daily_panel_from_manifest(
            manifest_id, symbols=lookup
        ) if lookup else pd.DataFrame())
    except Exception:
        LOGGER.exception("intraday plan source unavailable")
        return
    market_signal = snapshot_loader("_market_add_signal") or {}
    try:
        from portfolio_policy import is_usable_market_add_signal
        if not is_usable_market_add_signal(market_signal):
            market_signal = {
                "action": "unknown",
                "action_cn": "数据不足·默认持有",
                "reason": "组合动作信号过期或数据源失败，尾盘不以该信号加仓。",
                "source_failure_code": market_signal.get("source_failure_code"),
            }
    except Exception:
        market_signal = market_signal if market_signal else {
            "action": "unknown",
            "action_cn": "数据不足·默认持有",
            "reason": "市场动作信号不可用，不进行尾盘加仓。",
        }
    expected_day = str((formal.get("metadata") or {}).get("market_as_of") or "")[:10]
    for item in pool:
        symbol = item["symbol"]
        if symbol not in missing:
            continue
        basis = "formal_manifest_qfq"
        bar_day = None
        blockers = []
        diagnostics = {}
        try:
            frame = panel[panel["symbol"].astype(str).str[-6:] == symbol].copy() if not panel.empty else pd.DataFrame()
            if frame.empty and "holding" in (item.get("sources") or []):
                # Funds/ETFs and holdings outside the A-share selection universe
                # are absent from the formal manifest. Only use the warmed cache.
                # A live request can fall back to raw prices or include today's unfinished bar.
                frame = datahub.kline(symbol, "1y", "1d", cache_only=True, adjust="qfq")
                quality = datahub.kline_quality(frame)
                written_at = frame.attrs.get("datahub_cache_written_at")
                diagnostics = {
                    "cache_age_days": quality.get("cache_age_days"),
                    "cache_reason": quality.get("reason"),
                    "input_cached_at": datetime.fromtimestamp(written_at, SHANGHAI).isoformat(
                        timespec="seconds") if written_at is not None else None,
                }
                if not quality.get("actionable"):
                    blockers.append(f"持仓 qfq 日 K 不可用：{quality.get('reason') or 'unknown'}")
                basis = f"fixed_node_warmed_qfq_cache:{quality.get('source') or 'unknown'}"
            if not frame.empty and "trade_date" in frame.columns:
                frame = frame.sort_values("trade_date")
                frame.index = pd.to_datetime(frame["trade_date"], errors="coerce")
            bar_day = datahub.latest_daily_bar_date(frame)
            if not bar_day or bar_day != expected_day:
                blockers.append(f"日线日期不符，需 {expected_day or '待核'}，实际 {bar_day or '缺失'}")
            elif is_listed_fund(symbol) and not datahub.last_bar_traded(frame):
                blockers.append("场内基金末根日线缺少有效成交量")
            if blockers:
                plans[symbol] = {
                    "available": False, "action": "hold", "action_cn": "不动",
                    "blockers": blockers, "price_basis": basis, "expected_bar_date": expected_day,
                    "input_bar_date": bar_day, "plan_as_of": None, **diagnostics,
                }
                continue
            frame = frame.rename(columns={
                "open": "Open", "high": "High", "low": "Low",
                "close": "Close", "volume": "Volume",
            })
            plan = build_trade_plan(
                symbol, frame, name=item.get("name") or "", market_signal=market_signal,
                technical_state=item.get("technical_state") if isinstance(item.get("technical_state"), dict) else None,
            )
        except Exception as exc:  # noqa: BLE001 - isolate a malformed symbol plan
            plan = {
                "available": False, "action": "hold", "action_cn": "不动",
                "blockers": [f"本地交易计划生成失败：{type(exc).__name__}"],
            }
        plan["price_basis"] = (
            f"trade_plan；{basis}；manifest {manifest_id[:12]}；"
            f"qfq 日线截至 {bar_day or '未知'}"
        )
        plan["input_bar_date"] = bar_day
        plan["plan_as_of"] = bar_day
        if plan.get("available") and not frame.empty:
            # Only the frozen qfq panel or a verified warmed qfq series reaches here.
            if basis == "formal_manifest_qfq" or frame.attrs.get("adjustment") == "qfq":
                plan["adjustment_basis"] = "qfq"
            # A plan built for today's formal run expires at that session's close.
            session = str(formal.get("selection_date") or "")[:10]
            if session and not plan.get("valid_until"):
                plan["valid_until"] = f"{session}T15:00:00+08:00"
        plans[symbol] = plan


def _holding_decision(item: dict[str, Any], quote: dict[str, Any], plan: dict[str, Any],
                      snapshot_loader: Callable, fail_closed: bool) -> dict[str, Any]:
    price = quote.get("price")
    if fail_closed or not quote.get("price_actionable"):
        return {"action": "data_insufficient", "action_cn": "数据不足", "reason": "行情缺失或陈旧，暂不给价"}
    if not plan.get("available"):
        detail = "；".join(str(reason) for reason in (plan.get("blockers") or [])[:2])
        return {"action": "data_insufficient", "action_cn": "数据不足", "source": "data_quality",
                "reason": f"持仓计划不可用，{detail or '缺少有效交易计划'}，暂不给价"}
    snap = snapshot_loader(item["symbol"]) or {}
    cost = item.get("cost_price")
    pnl = round((price - cost) / cost * 100, 2) if price and cost and cost > 0 else None
    ma20 = _finite(snap.get("ma20", snap.get("MA20")))
    ma60 = _finite(snap.get("ma60", snap.get("MA60")))
    score, reasons = 0, []
    if ma60 and price < ma60 * 0.98:
        score += 2; reasons.append(f"跌破60日均线({ma60:.2f})")
    elif ma20 and price < ma20:
        score += 1; reasons.append(f"跌破20日均线({ma20:.2f})")
    if pnl is not None and pnl <= -10:
        score += 1; reasons.append(f"持仓浮亏{pnl:.1f}%")
    if (quote.get("change_pct") or 0) <= -5:
        score += 1; reasons.append(f"盘中下跌{quote.get('change_pct'):.1f}%")
    stop = _finite(plan.get("stop_loss"))
    target = _finite(plan.get("target_price"))
    if stop and price <= stop:
        comparison = "低于" if price < stop else "达到"
        action, reason, source = "sell", f"股价已{comparison}计划止损价 {display_price(stop)} 元", "hard_risk"
    elif target and price >= target:
        action, reason, source = "reduce", f"股价已到计划第一目标价 {display_price(target)} 元", "formal_signal"
    elif score >= 3:
        action, reason, source = "sell", "；".join(reasons), "portfolio_risk"
    elif score >= 1:
        action, reason, source = "reduce", "；".join(reasons), "portfolio_risk"
    else:
        action, reason, source = "hold", "未触及止损/止盈或技术减仓条件", "formal_signal"
    return {
        "action": action,
        "action_cn": {"hold": "不动", "reduce": "减仓", "sell": "卖出"}[action],
        "reason": reason,
        "source": source,
        "holding_pnl_pct": pnl,
    }


def _candidate_decision(quote: dict[str, Any], plan: dict[str, Any], fail_closed: bool) -> dict[str, Any]:
    price = quote.get("price")
    if fail_closed or not quote.get("price_actionable"):
        return {"action": "data_insufficient", "action_cn": "数据不足", "reason": "行情缺失或陈旧，暂不给价"}
    if not plan.get("available"):
        return {"action": "data_insufficient", "action_cn": "数据不足", "reason": "缺少有效 trade_plan，暂不给价"}
    low, high = _finite(plan.get("entry_low")), _finite(plan.get("entry_high"))
    stop, target = _finite(plan.get("stop_loss")), _finite(plan.get("target_price"))
    buy_approved = str(plan.get("candidate_action") or plan.get("action") or "") in {"buy", "add"}
    if stop and price <= stop:
        return {"action": "hold", "action_cn": "回避", "reason": f"股价已到止损参考价 {display_price(stop)} 元"}
    if target and price >= target:
        return {"action": "hold", "action_cn": "等待", "reason": f"已到第一目标 {target:.2f}，不追高"}
    if buy_approved and low is not None and high is not None and low <= price <= high:
        return {"action": "add", "action_cn": "买入", "reason": f"进入买入区 {low:.2f}-{high:.2f}"}
    trigger = (f"{low:.2f}-{high:.2f}" if low is not None and high is not None else "暂不给价")
    blockers = list(dict.fromkeys(str(x) for x in (plan.get("blockers") or []) if x))
    pending = "；".join(blockers[:2]) or str(plan.get("reason") or "计划批准条件未齐，等待复核")
    reason = (f"等待价格进入观察区 {trigger}" if buy_approved else
              f"观察区 {trigger}；暂不买入：{pending}")
    return {"action": "hold", "action_cn": "等待", "reason": reason}


def _event_state(previous: dict[str, Any]) -> dict[str, dict[str, Any]]:
    value = previous.get("trigger_state") or {}
    return {str(k): dict(v) for k, v in value.items() if isinstance(v, dict)}


def _transition(events: list, states: dict, key: str, active: bool, now: datetime,
                payload: dict, cooldown_minutes: int) -> None:
    old = states.get(key) or {}
    was_active = bool(old.get("active"))
    last = old.get("last_alerted_at")
    allowed = True
    if last:
        try:
            allowed = now - datetime.fromisoformat(str(last)) >= timedelta(minutes=cooldown_minutes)
        except (TypeError, ValueError):
            allowed = True
    # An unresolved risk gets a bounded reminder after the cooldown. A fresh
    # transition is immediate; one unchanged state cannot flood each poll.
    if active and (not was_active or allowed) and allowed:
        events.append({"state_key": key, **payload})
        old["last_alerted_at"] = now.isoformat(timespec="seconds")
    old["active"] = bool(active)
    states[key] = old


def _fmt_price(value: Any) -> str:
    value_text = display_price(value)
    return "暂不给价" if value_text == "待核验" else f"¥{value_text}"


def _row_price(row: dict[str, Any], key: str) -> str:
    """不可行动报价下不把历史计划价伪装成本轮可执行价。"""
    if not row.get("price_actionable") or row.get("action") == "data_insufficient":
        return "暂不给价"
    return _fmt_price(row.get(key))


def _trusted_event_name(event: dict[str, Any], snapshot: dict[str, Any]) -> str:
    """Use issuer names or same-snapshot evidence for the same listing."""
    code = event.get("symbol")
    inferred = security_key(code)
    if not inferred:
        return "名称待核验"
    item = event.get("item") or {}
    item_key = row_key(item) if isinstance(item, dict) else None
    rows = [row for section in ("holdings", "formal_top5", "formal_top15_watch")
            for row in snapshot.get(section) or [] if isinstance(row, dict)]
    if event.get("exchange") or security_key(code, infer=False):
        key = security_key(code, event.get("exchange"), infer=False)
    elif isinstance(item, dict) and _code(item.get("code") or item.get("symbol")) == inferred[1]:
        key = item_key
    else:
        matches = {row_key(row) for row in rows
                   if _code(row.get("code") or row.get("symbol")) == inferred[1]}
        key = next(iter(matches)) if len(matches) == 1 else inferred if not matches else None
    if not key:
        return "名称待核验"
    if key in DISCLOSED_NAMES:
        return DISCLOSED_NAMES[key]
    names = set()
    if item_key == key:
        names.add(valid_name(item.get("name"), key[1]))
    for row in rows:
        if row_key(row) == key:
            names.add(valid_name(row.get("name"), key[1]))
    names.discard("")
    return next(iter(names)) if len(names) == 1 else "名称待核验"


def _event_label(event: dict[str, Any], snapshot: dict[str, Any]) -> str:
    symbol = _code(event.get("symbol"))
    return f"{_trusted_event_name(event, snapshot)}（{symbol or '代码待核验'}）"


def _critical_stop_policy(
    rows: list[dict[str, Any]], previous: dict[str, Any],
    now: datetime, formal: dict[str, Any] | None = None,
    *, retryable: list | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Alert only for a newly crossed, executable hard stop; seed old risk silently.

    Two observations above 101% of the same stop rearm an episode. A changed
    plan starts a new baseline, so editing a stop cannot manufacture an alert.
    The state is saved with the decision snapshot and shared by fixed and light
    monitor runs. The archive idempotency key closes the remaining race.
    """
    formal = formal or {}
    formal_market_day = str((formal.get("metadata") or {}).get("market_as_of") or "")[:10]
    formal_run = str(formal.get("run_id") or "")
    old_rows = {str(row.get("symbol") or ""): row for row in previous.get("holdings") or []
                if isinstance(row, dict)}
    previous_policy = previous.get("critical_notification_policy") or {}
    old_states = previous_policy.get("states") or {}
    states: dict[str, dict[str, Any]] = {
        str(symbol): dict(state) for symbol, state in old_states.items()
        if isinstance(state, dict) and _code(symbol) == symbol
    } if isinstance(old_states, dict) else {}
    eligible: list[dict[str, Any]] = []
    silent = {"old_or_active_risk": 0, "guarded_or_unexecutable": 0,
              "sellability_or_trading_unverified": 0,
              "plan_or_price_basis_unverified": 0,
              "unverified_inputs": 0, "no_hard_stop": 0}
    active_count = 0
    verified_count = 0
    for row in rows:
        symbol = _code(row.get("symbol"))
        stop = _finite(row.get("stop_loss"))
        price = _finite(row.get("price"))
        prior = old_rows.get(symbol) or {}
        prior_stop = _finite(prior.get("stop_loss"))
        same_plan = bool(prior and prior.get("plan_as_of")
                         and prior.get("plan_as_of") == row.get("plan_as_of")
                         and prior_stop is not None and stop is not None
                         and abs(prior_stop - stop) < 0.005)
        try:
            quote_at = datetime.fromisoformat(str(row.get("quote_as_of") or ""))
            quote_timestamp_valid = (quote_at.tzinfo is not None
                                     and quote_at <= now + timedelta(minutes=1))
        except ValueError:
            quote_timestamp_valid = False
        quote_current = (row.get("price_actionable") is True
                         and str(row.get("quote_as_of") or "")[:10] == now.date().isoformat()
                         and bool(row.get("quote_provider"))
                         and row.get("quote_time_source") == "provider"
                         and quote_timestamp_valid)
        try:
            valid_until = datetime.fromisoformat(str(row.get("plan_valid_until") or ""))
            plan_unexpired = valid_until.tzinfo is not None and valid_until >= now
        except ValueError:
            plan_unexpired = False
        plan_current = (row.get("plan_available") is True
                        and stop is not None and stop > 0
                        and formal_run and row.get("selection_run_id") == formal_run
                        and formal_market_day and row.get("plan_as_of") == formal_market_day
                        and plan_unexpired
                        and row.get("plan_adjustment") == "qfq"
                        and row.get("quote_adjustment") == "qfq"
                        and "trade_plan" in str(row.get("price_basis") or ""))
        observed = bool(quote_current and plan_current and price is not None and price > 0)
        breached = bool(observed and price <= stop)
        old = old_states.get(symbol) if isinstance(old_states, dict) else None
        old = dict(old) if isinstance(old, dict) else {}
        if (not old or old.get("plan_as_of") != row.get("plan_as_of")
                or old.get("stop_loss") != stop or not same_plan
                or len(str(old.get("epoch") or "")) != 12):
            # Deployment, missing position and plan replacement are baselines.
            # A historical above-stop row alone cannot arm a new policy.
            old = {"active": False, "armed": False,
                   "recovery_count": 0, "last_recovery_quote_as_of": None,
                   "episode": int(old.get("episode") or 0),
                   "plan_as_of": row.get("plan_as_of"), "stop_loss": stop,
                   "epoch": uuid4().hex[:12]}
        was_active = bool(old.get("active"))
        if breached:
            active_count += 1
            executable = (
                (_finite(row.get("quantity")) or 0) > 0
                and (_finite(row.get("sellable_quantity")) or 0) > 0
                and row.get("sellability_source") == "broker"
                and str(row.get("sellability_as_of") or "")[:10] == now.date().isoformat()
                and row.get("tradeable") is True and not row.get("trading_blocked")
            )
            hard_stop = (row.get("action") == "sell"
                         and row.get("decision_source") == "hard_risk")
            if not hard_stop:
                silent["guarded_or_unexecutable"] += 1
            elif not executable:
                silent["sellability_or_trading_unverified"] += 1
            elif not was_active and old.get("armed"):
                verified_count += 1
                episode = int(old.get("episode") or 0) + 1
                epoch = str(old["epoch"])
                event = {"symbol": symbol, "trigger_type": "hard_risk_stop",
                         "final_action": "sell", "level": "critical",
                         "item": row, "episode": episode, "epoch": epoch,
                         "idempotency_key":
                             f"critical-stop:{symbol}:{epoch}:sell:{episode}"}
                eligible.append(event)
                old["episode"] = episode
            else:
                silent["old_or_active_risk"] += 1
                if retryable is not None and was_active and old.get("episode"):
                    epoch, episode = old["epoch"], old["episode"]
                    retryable.append({"symbol": symbol, "trigger_type": "hard_risk_stop",
                                      "final_action": "sell", "level": "critical", "item": row,
                                      "episode": episode, "epoch": epoch, "retry": True,
                                      "idempotency_key": f"critical-stop:{symbol}:{epoch}:sell:{episode}"})
            old["active"] = True
            old["armed"] = False
            old["recovery_count"] = 0
            old["last_recovery_quote_as_of"] = None
        elif observed and price > stop * 1.01:
            stamp = str(row.get("quote_as_of") or "")
            count = int(old.get("recovery_count") or 0)
            if stamp and stamp != old.get("last_recovery_quote_as_of"):
                count = min(2, count + 1)
                old["last_recovery_quote_as_of"] = stamp
            old["recovery_count"] = count
            if count >= 2:
                old["active"] = False
                old["armed"] = True
            silent["no_hard_stop"] += 1
        elif not observed:
            old["recovery_count"] = 0
            old["last_recovery_quote_as_of"] = None
            silent["plan_or_price_basis_unverified" if not plan_current else
                   "unverified_inputs"] += 1
        else:
            old["recovery_count"] = 0
            old["last_recovery_quote_as_of"] = None
            silent["no_hard_stop"] += 1
        states[symbol] = old
    from application.scheduled_snapshot import _critical_input_gaps
    gaps = {row["symbol"]: [key for key, count in _critical_input_gaps([row], now).items() if count]
            for row in rows}
    blocked = any(gaps.values()) or silent["plan_or_price_basis_unverified"] or silent["unverified_inputs"]
    policy = {
        "input_gaps": gaps,
        "input_gap_counts": _critical_input_gaps(rows, now),
        "eligible_symbols": [event["symbol"] for event in eligible],
        "version": CRITICAL_POLICY_VERSION,
        "mode": "critical_only",
        "active_level": ("critical" if verified_count else
                         "critical_risk_execution_unverified" if active_count else
                         "unverified" if silent["plan_or_price_basis_unverified"]
                         or silent["unverified_inputs"] else "none"),
        "delivery_gate": (
            "partial" if eligible and blocked else
            "disabled_missing_authoritative_inputs" if blocked else "ready"
        ),
        "active_hard_stop_count": active_count,
        "eligible_new_event_count": len(eligible),
        "criteria": ["new_crossing_after_two_recovery_quotes", "fresh_provider_quote",
                     "same_run_manifest_plan", "explicit_plan_valid_until",
                     "matching_qfq_price_basis", "broker_sellable_quantity",
                     "quote_tradeable", "final_hard_risk_sell"],
        "buy_side": "closed_no_verified_critical_buy_authority",
        "silent_reasons": silent,
        "states": states,
    }
    return policy, eligible


def format_critical_alert(event: dict[str, Any], snapshot: dict[str, Any]) -> tuple[str, str]:
    row = event["item"]
    return "盘中最高级止损风险", "\n".join([
        f"{_event_label(event, snapshot)}｜最终判断：卖出复核",
        f"同批现价：{_fmt_price(row.get('price'))}｜权威止损：{_fmt_price(row.get('stop_loss'))}",
        f"原因：{str(row.get('reason') or '触及权威止损')[:70]}",
        f"行情时点：{row.get('quote_as_of') or snapshot.get('generated_at') or '未知'}",
        "失效条件：行情过期、计划改变或持仓不可卖时停止使用；须人工核实可卖量与盘口；未发生交易。",
    ])


def _holding_guard_reason(row: dict[str, Any]) -> str:
    guard = row.get("action_guard") or {}
    codes = (guard.get("transition_reasons") or []) + (guard.get("current_limit_reasons") or [])
    explanations = {
        "multi_level_action_jump": "跨级升级需复核",
        "portfolio_upgrade_count_limit": "本轮升级数超限",
        "same_reason_upgrade_limit": "同因升级过密",
        "same_reason_action_limit": "本轮同类风险处理名额已满",
        "portfolio_sell_count_limit": "卖出动作数超限",
        "portfolio_action_count_limit": "总动作数超限",
    }
    if not codes:
        codes = guard.get("reasons") or []
        explanations.update({
            "same_trigger_concentration_limit": "本轮同类风险处理名额已满",
            "portfolio_turnover_sell_demoted": "本轮换手预算仅容许部分减仓",
            "portfolio_turnover_limit": "本轮换手预算已满",
            "turnover_denominator_unavailable": "仓位金额待核验",
        })
    return "、".join(dict.fromkeys(explanations.get(code, code) for code in codes)) or "本轮处理预算受限，原风险仍需复核"


def _holding_action_summary(row: dict[str, Any]) -> str:
    labels = {"hold": "不动", "reduce": "减仓", "sell": "卖出",
              "add": "加仓", "data_insufficient": "数据不足"}
    final = str(row.get("action") or "hold")
    requested = str(row.get("requested_action") or final)
    trigger = str(row.get("requested_reason") or row.get("reason") or "")[:75]
    final_reason = str(row.get("reason") or "")[:75]
    if requested != final:
        why = _holding_guard_reason(row)
        return (f"原始触发{labels.get(requested, requested)}({trigger})→"
                f"本轮判断{labels.get(final, final)}({why})；风险仍在，未发生交易")
    return f"本轮判断{labels.get(final, final)}({final_reason})；未发生交易"


def _decision_row(item: dict[str, Any], quote: dict[str, Any], plan: dict[str, Any],
                  decision: dict[str, Any], requested: dict[str, Any]) -> dict[str, Any]:
    return {
        **item,
        **quote,
        "action": decision.get("action"),
        "action_cn": decision.get("action_cn"),
        "reason": decision.get("reason"),
        "decision_source": decision.get("source") or decision.get("decision_source"),
        "requested_action": requested.get("action"),
        "requested_action_cn": requested.get("action_cn"),
        "requested_reason": str(requested.get("reason") or "")[:300],
        "requested_source": requested.get("source") or requested.get("decision_source"),
        "action_guard": decision.get("action_guard") or {},
        "reason_version": decision.get("reason_version") or ACTION_REASON_VERSION,
        "holding_pnl_pct": decision.get("holding_pnl_pct"),
        "entry_low": _finite(plan.get("entry_low")),
        "entry_high": _finite(plan.get("entry_high")),
        "stop_loss": _finite(plan.get("stop_loss")),
        "target_price": _finite(plan.get("target_price")),
        "target_price_2": _finite(plan.get("target_price_2")),
        "price_basis": plan.get("price_basis") or "数据不足，暂不给价",
        "plan_as_of": plan.get("plan_as_of"),
        "plan_valid_until": plan.get("valid_until"),
        "plan_adjustment": plan.get("adjustment_basis"),
        "plan_available": bool(plan.get("available")),
    }


def format_fixed_summary(snapshot: dict[str, Any], label: str) -> str:
    """展示同批权威快照，不在通知层生成交易判断。"""
    from notify.portfolio_report import render
    return render(snapshot, label)


def format_alert(event: dict[str, Any], snapshot: dict[str, Any]) -> tuple[str, str]:
    kind = event.get("trigger_type")
    labels = {
        "entry": "进入买入区", "stop": "触及止损", "target": "触及止盈",
        "action_escalation": "持仓动作升级", "sustained_risk": "持仓风险持续",
        "quote_degraded": "盘中关键数据降级",
    }
    title = f"盘中提醒：{labels.get(kind, kind)}"
    if kind == "quote_degraded":
        q = snapshot.get("data_quality") or {}
        def affected(symbols: list[str]) -> str:
            if not symbols:
                return "无"
            labels = [_event_label({"symbol": symbol}, snapshot) for symbol in symbols[:3]]
            if len(symbols) > 3:
                labels.append(f"另有{len(symbols) - 3}只见快照")
            return "、".join(labels)
        return title, (
            f"行情覆盖 {q.get('valid')}/{q.get('requested')}（{q.get('coverage', 0) * 100:.0f}%）\n"
            f"价格计划 {q.get('plan_available', 0)}/{q.get('plan_requested', 0)}\n"
            f"缺失:{affected(q.get('missing_symbols') or [])}\n"
            f"陈旧:{affected(q.get('stale_symbols') or [])}\n"
            f"计划不足:{affected(q.get('plan_missing_symbols') or [])}\n"
            "无效项已失败关闭：本轮不据此给明确买卖价"
        )
    row = event.get("item") or {}
    is_holding = "holding" in (row.get("sources") or [])
    entry = (f"¥{row['entry_low']:.2f}-{row['entry_high']:.2f}"
             if row.get("entry_low") is not None and row.get("entry_high") is not None else "暂不给价")
    body = [
        f"{_event_label(event, snapshot)} 当前{_fmt_price(row.get('price'))}",
        (f"动作：{_holding_action_summary(row)}" if is_holding else
         f"动作：{row.get('action_cn')}｜"
         f"{'买入触发参考' if row.get('action') == 'add' else '计划观察区(非买入指令)'}{entry}"),
        f"计划止损参考：{_fmt_price(row.get('stop_loss'))}｜第一目标参考：{_fmt_price(row.get('target_price'))}",
        f"依据：{row.get('reason') or row.get('price_basis')}",
        f"数据时点：{row.get('quote_as_of') or '未知'}",
        "参考价非委托/成交价；实际委托须另核盘口、复权和时点；不自动下单",
    ]
    return title, "\n".join(body)


def _notification_batches(events: list[dict[str, Any]], limit: int = 6):
    """Bound the QQ burst while preserving all risk events in the snapshot."""
    priority = {"stop": 5, "action_escalation": 4, "target": 3,
                "entry": 2, "sustained_risk": 1, "quote_degraded": 0}
    ordered = sorted(events, key=lambda event: -priority.get(event.get("trigger_type"), 0))
    return ordered[:limit], ordered[limit:]


def _overflow_alert(events: list[dict[str, Any]], snapshot: dict[str, Any]) -> tuple[str, str]:
    kinds = {}
    for event in events:
        kind = str(event.get("trigger_type") or "unknown")
        kinds[kind] = kinds.get(kind, 0) + 1
    kind_names = {"stop": "止损", "action_escalation": "动作升级", "target": "目标触发",
                  "entry": "买入触发", "sustained_risk": "持续风险", "quote_degraded": "数据降级"}
    counts = "、".join(f"{kind_names.get(kind, kind)}{count}" for kind, count in kinds.items())
    lines = [f"本轮另有{len(events)}项事件：{counts}；完整明细见盘中快照"]
    for event in events[:6]:
        kind = kind_names.get(str(event.get("trigger_type") or ""), "风险变化")
        row = event.get("item") or {}
        action = str(row.get("action_cn") or "").strip()
        label = ("行情池" if event.get("symbol") == "__pool__" else
                 _event_label(event, snapshot))
        lines.append(f"{label}｜{kind}" + (f"｜{action}" if action else ""))
    if len(events) > 6:
        lines.append(f"另有{len(events) - 6}项见完整盘中快照")
    lines.append(f"数据时点：{snapshot.get('generated_at') or '未知'}")
    lines.append("研究提醒；未发生交易")
    return "盘中提醒：其余风险汇总", "\n".join(lines)


def _market_information_cycle(current: datetime, previous: dict[str, Any],
                              snapshot_loader: Callable, market_loader: Callable | None,
                              notify_fn: Callable | None) -> tuple[dict[str, Any], dict[str, Any]]:
    from application.market_risk_notice import (
        accepted, current_indices, market_lines, newer_reference, transition,
    )
    market = (current_indices(current, market_loader)
              if market_loader is not None or notify_fn is None
              else {"status": "unavailable", "rows": []})
    try:
        report_reference = snapshot_loader("_scheduled_market_risk_reference") or {}
    except Exception:
        report_reference = {}
    old = newer_reference(previous.get("market_risk_state") or {}, report_reference,
                          current.date().isoformat())
    state, event = transition(market, old, current)
    if not event:
        return market, state
    body = "\n".join([*market_lines(market),
                      "市场信息提示；请结合账户风险复核，未发生交易"])
    try:
        if notify_fn is not None:
            receipt = notify_fn("市场风险提示", body)
        else:
            from notify.notification_router import send
            receipt = send(
                "market_risk", "市场风险提示", body, only_channels=["qq"], fallback=None,
                source="jobs.intraday_decision_monitor",
                idempotency_key=f"market-risk:{event['trade_date']}:{event['episode']}",
                business_as_of=event["as_of"], market_event=event)
        if (isinstance(receipt, dict) and receipt.get("qq") in
                {(True, "HTTP 200"), (True, "HTTP 204")}
                and getattr(receipt, "archive_status", None) == "recorded"):
            state = accepted(state, event, current)
    except Exception:
        LOGGER.exception("market information notification failed")
    return market, state


def run_cycle(*, now: datetime | None = None, allow_plan_build: bool = False,
              notify_changes: bool = True, quote_loader: Callable | None = None,
              market_loader: Callable | None = None,
              formal_loader: Callable | None = None, holdings_loader: Callable | None = None,
              snapshot_loader: Callable | None = None, snapshot_saver: Callable | None = None,
              notify_fn: Callable | None = None,
              holding_overrides: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    current = now or datetime.now(SHANGHAI)
    if current.tzinfo is None:
        current = current.replace(tzinfo=SHANGHAI)
    current = current.astimezone(SHANGHAI)
    if not trading_session(current):
        return {"status": "skipped", "reason": "outside_a_share_trading_session"}

    if formal_loader is None:
        from data.research_store import ResearchStore
        formal_loader = lambda: ResearchStore(ensure_schema=False).latest_formal_selection() or {}
    runtime_holdings = holdings_loader is None
    if holdings_loader is None:
        from portfolio_db import portfolio_db
        holdings_loader = lambda: portfolio_db.get_all_stocks() or []
    if quote_loader is None:
        import datahub
        quote_loader = datahub.quotes
    if snapshot_loader is None or snapshot_saver is None:
        from jobs import jobs_hub
        snapshot_loader = snapshot_loader or jobs_hub.get_indicator_snapshot
        snapshot_saver = snapshot_saver or jobs_hub.save_indicator_snapshot

    previous = snapshot_loader(SNAPSHOT_KEY) or {}
    market = {"status": "unavailable", "rows": []}
    market_state = previous.get("market_risk_state") or {}
    if notify_changes:
        market, market_state = _market_information_cycle(
            current, previous, snapshot_loader, market_loader, notify_fn)
    def early_skip(reason: str) -> dict[str, Any]:
        if notify_changes:
            snapshot_saver(SNAPSHOT_KEY, {**previous,
                "market_risk": market, "market_risk_state": market_state})
        return {"status": "skipped", "reason": reason,
                "market_risk": market, "market_risk_state": market_state}

    formal = formal_loader() or {}
    if str(formal.get("selection_date") or "")[:10] != current.date().isoformat():
        return early_skip("today_formal_selection_unavailable")
    raw_holdings = holdings_loader() or []
    pool = build_monitor_pool(formal, raw_holdings)
    plans = _plans_from_previous(previous, str(formal.get("run_id") or ""))
    if allow_plan_build:
        _build_missing_plans(formal, pool, plans, snapshot_loader)
    if not allow_plan_build and any(row["symbol"] not in plans for row in pool):
        return early_skip("awaiting_fixed_node_trade_plans")

    # 一个调用覆盖全池；此后不逐股回退。
    quotes = quote_loader([row["symbol"] for row in pool]) or {}
    named = with_snapshot_names({"monitor_pool": pool, "plans": plans}, display_names(quotes))
    pool, plans = named["monitor_pool"], named["plans"]
    if now is None:
        # A slow provider or manifest read must not move the observation clock backwards.
        current = datetime.now(SHANGHAI)
        if not trading_session(current):
            return early_skip("outside_a_share_trading_session")
    quality = assess_quotes(pool, quotes, current)
    from application.alert_inputs import bind_execution_evidence
    quality["execution_evidence"] = bind_execution_evidence(pool, quality["items"], formal.get("run_id"), current)
    plan_missing = [row["symbol"] for row in pool if not (plans.get(row["symbol"]) or {}).get("available")]
    quality["plan_requested"] = len(pool)
    quality["plan_available"] = len(pool) - len(plan_missing)
    quality["plan_coverage"] = round((len(pool) - len(plan_missing)) / len(pool), 4) if pool else 1.0
    quality["plan_missing_symbols"] = plan_missing
    if plan_missing and quality["status"] == "success":
        quality["status"] = "degraded"
    fail_closed = _coverage_blocked(quality)
    states = _event_state(previous)
    cooldown = max(60, int(os.getenv("INTRADAY_ALERT_COOLDOWN_MINUTES", "60")))
    events: list[dict[str, Any]] = []
    decisions: dict[str, dict[str, Any]] = {}
    previous_holdings = {
        str(row.get("symbol") or ""): row
        for row in (previous.get("holdings") or []) if isinstance(row, dict)
    } if str(previous.get("trade_date") or "") == current.date().isoformat() else {}
    # A release may add this new reminder state while the same risk has
    # already been visible in today's prior snapshot. Do not treat rollout as
    # a fresh trigger for every holding.
    for prior_symbol, prior_row in previous_holdings.items():
        key = f"{prior_symbol}:sustained_risk"
        if key not in states and _previous_requested_action(prior_row) in {"reduce", "sell"}:
            states[key] = {"active": True,
                           "last_alerted_at": previous.get("generated_at") or current.isoformat()}
    max_upgrades = _bounded_env_int("INTRADAY_MAX_ACTION_UPGRADES", 8, 1, 100)
    max_same_reason = _bounded_env_int("INTRADAY_MAX_SAME_REASON_UPGRADES", 3, 1, 100)
    upgrade_count = 0
    upgrade_families: dict[str, int] = {}
    current_action_state = {
        "max_actions": _bounded_env_int("INTRADAY_MAX_ACTIVE_HOLDING_ACTIONS", 8, 1, 100),
        "max_sells": _bounded_env_int("INTRADAY_MAX_ACTIVE_SELL_ACTIONS", 3, 1, 100),
        "max_same_reason": _bounded_env_int("INTRADAY_MAX_SAME_REASON_ACTIONS", 3, 1, 100),
        "action_count": 0,
        "sell_count": 0,
        "hard_risk_count": 0,
        "guarded_count": 0,
        "reason_counts": {},
    }

    for item in pool:
        symbol = item["symbol"]
        quote = quality["items"].get(symbol) or {}
        plan = plans.get(symbol) or {"available": False}
        is_holding = "holding" in (item.get("sources") or [])
        override = (holding_overrides or {}).get(symbol) if is_holding else None
        row_fail_closed = fail_closed or not plan.get("available")
        base_decision = (
            _holding_decision(item, quote, plan, snapshot_loader, fail_closed)
            if is_holding else _candidate_decision(quote, plan, fail_closed)
        )
        base_action = str(base_decision.get("action") or "hold")
        base_source = str(base_decision.get("source") or (
            "portfolio_risk" if base_action in {"reduce", "sell"} else "formal_signal"
        ))
        if (is_holding and isinstance(override, dict) and not row_fail_closed
                and quote.get("price_actionable")):
            from core.action_decision import resolve_action

            decision = resolve_action([
                {"source": base_source, "action": base_action,
                 "reason": base_decision.get("reason") or ""},
                {"source": override.get("decision_source") or "formal_signal",
                 "action": override.get("action") or "hold",
                 "reason": override.get("reason") or ""},
            ])
            decision["action_cn"] = {
                "hold": "不动", "reduce": "减仓", "sell": "卖出", "add": "加仓",
            }.get(decision["action"], "不动")
            decision["holding_pnl_pct"] = (
                override.get("holding_pnl_pct")
                if override.get("holding_pnl_pct") is not None
                else base_decision.get("holding_pnl_pct")
            )
            decision["action_guard"] = override.get("action_guard") or {}
        else:
            decision = base_decision
            decision["decision_source"] = base_source
        requested = dict(decision)
        if (is_holding and isinstance(override, dict)
                and str(decision.get("source") or decision.get("decision_source"))
                == "portfolio_action_guard"
                and override.get("original_action") in ACTION_RANK):
            requested["action"] = override["original_action"]
            requested["action_cn"] = {
                "hold": "不动", "reduce": "减仓", "sell": "卖出", "add": "加仓",
            }.get(override["original_action"], "不动")
            requested["reason"] = override.get("original_reason") or requested.get("reason")
            requested["source"] = override.get("original_source") or "formal_signal"
        decision["reason_version"] = ACTION_REASON_VERSION
        if is_holding and quote.get("price_actionable") and not row_fail_closed:
            prior = previous_holdings.get(symbol) or {}
            prior_action = str(prior.get("action") or "hold")
            prior_requested_action = _previous_requested_action(prior)
            proposed_action = str(decision.get("action") or "hold")
            prior_rank = ACTION_RANK.get(prior_requested_action, 0)
            proposed_rank = ACTION_RANK.get(proposed_action, 0)
            source = str(decision.get("source") or decision.get("decision_source") or base_source)
            family = _reason_family(decision.get("reason"))
            transition_reasons = []
            guarded_action = proposed_action
            if prior and source != "hard_risk" and proposed_rank > prior_rank:
                proposed_reason = str(decision.get("reason") or "")
                if proposed_rank - prior_rank > 1:
                    guarded_action = "reduce"
                    transition_reasons.append("multi_level_action_jump")
                if upgrade_count >= max_upgrades:
                    guarded_action = prior_action
                    transition_reasons.append("portfolio_upgrade_count_limit")
                elif upgrade_families.get(family, 0) >= max_same_reason:
                    guarded_action = prior_action
                    transition_reasons.append("same_reason_upgrade_limit")
                if ACTION_RANK.get(guarded_action, 0) > prior_rank:
                    upgrade_count += 1
                    upgrade_families[family] = upgrade_families.get(family, 0) + 1
                if guarded_action != proposed_action:
                    prior_guard = dict(decision.get("action_guard") or {})
                    decision["action"] = guarded_action
                    decision["action_cn"] = {
                        "hold": "不动", "reduce": "减仓", "sell": "卖出", "add": "加仓",
                    }.get(guarded_action, "不动")
                    decision["reason"] = "动作跃迁保护：本轮升级过快或同因触发过于集中"
                    decision["source"] = "portfolio_action_guard"
                    decision["decision_source"] = "portfolio_action_guard"
                    decision["action_guard"] = {
                        **prior_guard, "changed": True,
                        "transition_reasons": transition_reasons,
                        "previous_action": prior_action,
                        "previous_requested_action": prior_requested_action,
                        "proposed_action": proposed_action,
                        "original_reason": str(prior_guard.get("original_reason") or proposed_reason)[:300],
                    }
            decision = _apply_current_action_limit(decision, current_action_state)
        row = _decision_row(item, quote, plan, decision, requested)
        decisions[symbol] = row
        actionable = bool(quote.get("price_actionable")) and not fail_closed
        price = quote.get("price")
        entry = (actionable and not is_holding and decision.get("action") == "add")
        stop = actionable and bool(row.get("stop_loss")) and price <= row["stop_loss"]
        target = actionable and bool(row.get("target_price")) and price >= row["target_price"]
        for kind, active in (("entry", entry), ("stop", stop), ("target", target)):
            _transition(events, states, f"{symbol}:{kind}", bool(active), current,
                        {"trigger_type": kind, "symbol": symbol, "item": row}, cooldown)
        # Fixed nodes may have guarded a sell to reduce/hold. The polling
        # path has no holding override; comparing only the guarded final rank
        # would invent an upgrade for the same unresolved upstream sell request.
        prior_holding = previous_holdings.get(symbol) or {}
        old_rank = max(
            int((states.get(f"{symbol}:action") or {}).get("rank", 0)),
            ACTION_RANK.get(_previous_requested_action(prior_holding), 0)
            if prior_holding else 0,
        )
        new_rank = ACTION_RANK.get(str(row.get("action")), -1)
        for level in ("reduce", "sell"):
            escalation = (actionable and row.get("action") == level
                          and new_rank > old_rank)
            _transition(events, states, f"{symbol}:action_escalation:{level}", escalation,
                        current, {"trigger_type": "action_escalation", "symbol": symbol,
                                  "item": row}, cooldown)
        if is_holding:
            _transition(events, states, f"{symbol}:sustained_risk",
                        actionable and row.get("action") in {"reduce", "sell"}, current,
                        {"trigger_type": "sustained_risk", "symbol": symbol,
                         "item": row}, max(cooldown, 180))
        action_state = states.setdefault(f"{symbol}:action", {})
        action_state["rank"] = new_rank
        action_state["active"] = new_rank >= ACTION_RANK["reduce"]

    degraded = quality["status"] in {"degraded", "error"}
    _transition(events, states, "__pool__:quote_degraded", degraded, current,
                {"trigger_type": "quote_degraded", "symbol": "__pool__"}, cooldown)
    formal_top15, _, _, wencai = _formal_parts(formal)
    artifacts = formal.get("artifacts") or {}
    from analysis.independent_selector import (
        artifact_payload, comparison as compare_selection_lanes,
    )
    independent_selection = artifact_payload(artifacts)
    selection_comparison = compare_selection_lanes(
        formal_top15, independent_selection, wencai
    )
    # One quote can satisfy stop, target and action conditions together. Send
    # one highest-priority explanation per symbol while retaining every trigger
    # state and the complete decision row in the snapshot.
    event_priority = {"stop": 5, "target": 4, "action_escalation": 3,
                      "entry": 2, "sustained_risk": 1, "quote_degraded": 0}
    by_symbol = {}
    for event in events:
        symbol = event["symbol"]
        if (symbol not in by_symbol or event_priority.get(event["trigger_type"], 0)
                > event_priority.get(by_symbol[symbol]["trigger_type"], 0)):
            by_symbol[symbol] = event
    events = list(by_symbol.values())
    retryable = []
    critical_policy, critical_events = _critical_stop_policy(
        [decisions[row["symbol"]] for row in pool if "holding" in row.get("sources", [])],
        previous, current, formal, retryable=retryable,
    )
    snapshot = {
        "version": VERSION,
        "trade_date": current.date().isoformat(),
        "generated_at": current.isoformat(timespec="seconds"),
        "status": quality["status"],
        "selection_run_id": formal.get("run_id"),
        "selection_as_of": (formal.get("metadata") or {}).get("decision_at") or formal.get("selection_date"),
        "data_quality": {key: value for key, value in quality.items() if key != "items"},
        "holdings": [decisions[row["symbol"]] for row in pool if "holding" in row.get("sources", [])],
        "formal_top5": [decisions[row["symbol"]] for row in pool if "formal_top5" in row.get("sources", [])],
        "formal_top15_watch": [decisions[row["symbol"]] for row in pool if "formal_top15_watch" in row.get("sources", [])],
        "wencai_reference": wencai,
        "independent_selection": independent_selection,
        "selection_comparison": selection_comparison,
        "monitor_pool": pool,
        "plans": plans,
        "trigger_state": states,
        "events": [{key: value for key, value in event.items() if key != "item"} for event in events],
        "critical_notification_policy": critical_policy,
        "market_risk": market,
        "market_risk_state": market_state,
        "portfolio_action_guard": {
            "status": "applied",
            "reason_version": ACTION_REASON_VERSION,
            "max_ordinary_action_count": current_action_state["max_actions"],
            "max_ordinary_sell_count": current_action_state["max_sells"],
            "max_same_reason_count": current_action_state["max_same_reason"],
            "ordinary_action_count": current_action_state["action_count"],
            "ordinary_sell_count": current_action_state["sell_count"],
            "hard_risk_count": current_action_state["hard_risk_count"],
            "guarded_count": current_action_state["guarded_count"],
            "hard_risk_exempt": True,
        },
        "execution_boundary": "research_only_no_broker_no_auto_order",
    }
    if runtime_holdings:
        try:
            from application.portfolio_daily import count_positions
            from application.stock_budget import load_security_metadata
            from data.research_store import ResearchStore
            metadata = load_security_metadata(ResearchStore(ensure_schema=False), current.date().isoformat())
            snapshot["position_counts"] = count_positions(raw_holdings, metadata)
        except Exception:
            snapshot["position_counts"] = None
    try:
        from application.losna_research import latest_review
        snapshot["losna_review"] = latest_review(snapshot.get("selection_run_id"), now=current)
    except Exception:
        snapshot["losna_review"] = {}
    from application.critical_alerts import prepare_history
    sends = prepare_history(snapshot, previous, critical_events, retryable, enabled=notify_changes)
    snapshot_saver(SNAPSHOT_KEY, snapshot)

    if sends:
        for event, receipt in sends:
            title, body = format_critical_alert(event, snapshot)
            try:
                if notify_fn is not None:
                    result = notify_fn(title, body)
                else:
                    from notify.notification_router import send
                    result = send("alert", title, body,
                         source="jobs.intraday_decision_monitor",
                         idempotency_key=event["idempotency_key"],
                         critical_event={
                             "policy_version": CRITICAL_POLICY_VERSION,
                             "retry_of": event.get("retry_of"),
                             "level": event["level"],
                             "trigger_type": event["trigger_type"],
                             "final_action": event["final_action"],
                             "symbol": event["symbol"],
                             "episode": event["episode"],
                             "epoch": event["epoch"],
                         })
                status = getattr(result, "delivery_outcomes", {}).get("qq")
                receipt["message_id"] = getattr(result, "message_id", None)
                receipt["status"] = status if status in {"accepted", "failed"} else "unknown"
            except Exception:
                LOGGER.exception("critical intraday notification failed")
        snapshot_saver(SNAPSHOT_KEY, snapshot)
    return snapshot


def persisted_snapshot(snapshot_loader: Callable | None = None, *, now: datetime | None = None) -> dict[str, Any]:
    """Read the original baseline for the next cycle, including the original guarded actions."""
    if snapshot_loader is None:
        from jobs.jobs_hub import get_indicator_snapshot
        snapshot_loader = get_indicator_snapshot
    value = snapshot_loader(SNAPSHOT_KEY) or {}
    today = (shanghai_instant(now) or datetime.now(SHANGHAI)).date().isoformat()
    if value.get("trade_date") != today:
        return {"status": "missing", "reason": "today_intraday_snapshot_unavailable", "data": None}
    return {"status": value.get("status") or "success", "data": value}


def latest_snapshot(snapshot_loader: Callable | None = None, *, now: datetime | None = None) -> dict[str, Any]:
    """Recheck saved quotes on a private view. Never fetch, rearm alerts or promote a rejected quote."""
    current = shanghai_instant(now) or datetime.now(SHANGHAI)
    result = persisted_snapshot(snapshot_loader, now=current)
    if not result.get("data"):
        return result
    view = dict(result["data"])
    quality = dict(view.get("data_quality") or {})
    ttl = intraday_quote_ttl_minutes()
    if isinstance(quality.get("stale_minutes"), int) and quality["stale_minutes"] > 0:
        ttl = min(ttl, quality["stale_minutes"])
    quality.update(checked_at=current.isoformat(timespec="seconds"), stale_minutes=ttl,
                   quote_age_minutes=_quote_age(shanghai_instant(quality.get("quote_as_of")), current),
                   snapshot_age_minutes=_quote_age(shanghai_instant(view.get("generated_at")), current),
                   snapshot_valid=quality.get("valid"), snapshot_status=result["status"])
    sections = ("holdings", "formal_top5", "formal_top15_watch")
    valid, stale = set(), set(quality.get("stale_symbols") or [])
    missing = set(quality.get("missing_symbols") or [])
    for section in sections:
        view[section] = [dict(row) for row in view.get(section) or []]
        for row in view[section]:
            symbol = row["symbol"]
            stamp = shanghai_instant(row.get("quote_as_of"))
            row["quote_age_minutes"] = _quote_age(stamp, current)
            if symbol in missing:
                continue
            if (row.get("price_actionable") is True and _quote_current(stamp, current, ttl)
                    and row.get("quote_time_source") not in {"missing", "retrieved_at_invalid_provider_time"}):
                valid.add(symbol)
            else:
                stale.add(symbol)

    # A holding may also appear in the formal list. Count it once and gate both copies.
    valid -= stale | missing
    requested = quality.get("requested") or len(valid | stale | missing)
    coverage = len(valid) / requested if requested else 1.0
    status = result["status"]
    if status == "success" and (stale or coverage < 0.9):
        status = "degraded"
    quality.update(status=status, requested=requested, valid=len(valid), coverage=round(coverage, 4),
                   stale_symbols=sorted(stale))
    fail_closed = _coverage_blocked(quality)
    for section in sections:
        for row in view[section]:
            if row["symbol"] not in valid:
                row.update(price_actionable=False, price_usable=False, freshness="stale_or_missing",
                           price_context="unusable")
            elif not fail_closed:
                continue
            reason = "回读时行情缺失或陈旧，暂不给价" if not row.get("price_actionable") else "有效报价覆盖不足，暂不给价"
            row.update(action="data_insufficient", action_cn="数据不足", reason=reason,
                       decision_source="data_quality", requested_action="data_insufficient",
                       requested_action_cn="数据不足", requested_reason=reason, requested_source="data_quality")
    view.update(status=status, data_quality=quality)
    return {"status": status, "data": view}
