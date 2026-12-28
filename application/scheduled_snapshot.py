"""Bounded, read-only snapshot for repository-external scheduled consumers."""

from __future__ import annotations

from datetime import datetime
import math
import os
import re
from typing import Any, Callable
from zoneinfo import ZoneInfo

from application.account_preview import (
    account_quote_symbols,
    build_account_preview,
)
from application.results import clean_json, payload_hash, provenance, tool_result
from application.daily_review import DAILY_REVIEW_POLICY, build_daily_review, holdings_fingerprint
from application.industry_classification import classify_holdings
from application.stock_budget import (
    STOCK_BUDGET_BASIS,
    default_metadata_reader,
    derive_stock_budget,
)


EXPECTED_WENCAI_STRATEGIES = (
    "低价擒牛", "低估值", "主力资金", "小市值", "净利增长",
)
INDEPENDENT_CURRENT_VERSION = "codex-independent-v2"
INDEPENDENT_PREVIOUS_VERSION = "codex-independent-v1"
INDEPENDENT_WEIGHT_CONTRACT = {
    "fundamental_quality": 30, "medium_trend": 25, "valuation": 20,
    "flow_liquidity": 15, "risk_discount": 10,
}
POST_CLOSE_REVIEW_HOUR = 20
POST_CLOSE_REVIEW_MINUTE = 45
POST_CLOSE_JOBS = (
    "portfolio_indicator_snapshot", "eod_outcomes", "daily_backtest",
    "research_data_sync_retry", "closing_trade_plans",
)
REQUIRED_STRATEGY_HORIZONS = (1, 3, 5, 10, 20)
REQUIRED_STRATEGY_METRICS = (
    "median_net_excess_pct", "net_excess_win_loss_ratio", "benchmark_excess_pct",
)
REQUIRED_COMPARISON_SOURCES = ("formal", "independent", "wencai")
REQUIRED_EVIDENCE_STRATA = ("industry", "market_regime", "score_bucket")
REQUIRED_SCORE_BUCKETS = ("high", "medium", "low")
MIN_STRATEGY_FEEDBACK_SAMPLES = 30
MIN_PERFORMANCE_FACTOR_DEVIATION = 0.05
MAX_STRATEGY_MULTIPLIER_STEP = 0.05
_SENSITIVE_TEXT = re.compile(
    r"(?i)(bearer\s+\S+|postgres(?:ql)?://\S+|https?://\S+|"
    r"(?:token|secret|password|cookie)\s*[:=]\s*\S+|"
    r"server at\s+[\"'][^\"']+[\"'](?:,\s*port\s+\d+)?)"
)


def _redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): _redact(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_redact(item) for item in value]
    if isinstance(value, str):
        return _SENSITIVE_TEXT.sub("[redacted]", value)
    return value


def _status(value: Any, default: str = "missing") -> str:
    state = str((value or {}).get("status") or default).lower() if isinstance(value, dict) else default
    return state if state in {
        "complete", "success", "stale", "missing", "degraded", "partial",
        "pending", "not_applicable", "blocked", "review_required",
    } else default


def _candidate(row: Any) -> dict[str, Any]:
    if not isinstance(row, dict):
        return {}
    allowed = (
        "symbol", "code", "name", "rank", "score", "total_score", "final_score",
        "assigned_lane", "source_labels", "technical_state", "trade_plan",
        "score_components", "tradeability", "data_quality", "industry",
    )
    value = {key: row.get(key) for key in allowed if key in row}
    symbol = str(value.get("symbol") or value.get("code") or "")
    value["symbol"] = symbol
    value.pop("code", None)
    return clean_json(value)


def _trade_plan(row: Any) -> dict[str, Any]:
    if not isinstance(row, dict):
        return {}
    allowed = (
        "available", "action", "action_cn", "market_action", "entry_low", "entry_high",
        "stop_loss", "target_price", "target_price_2", "current_price", "plan_as_of",
        "price_basis", "plan_generated_at", "horizon", "horizon_cn", "risk_reward_ratio",
        "suggested_position_pct", "blockers",
    )
    return clean_json({key: row.get(key) for key in allowed if key in row})


def _holding(row: Any) -> dict[str, Any]:
    if not isinstance(row, dict):
        return {}
    allowed = ("code", "symbol", "name", "cost_price", "quantity", "created_at", "updated_at")
    value = {key: row.get(key) for key in allowed if key in row}
    value["symbol"] = str(value.get("symbol") or value.get("code") or "")
    value.pop("code", None)
    return clean_json(value)


def _quote(symbol: str, row: Any) -> dict[str, Any]:
    if not isinstance(row, dict):
        row = {}
    allowed = (
        "name", "price", "last_close", "change_pct", "open", "high", "low", "volume", "amount_wan",
        "quote_time", "observed_at", "retrieved_at", "quote_time_source", "source",
        "suspended", "limit_up", "limit_down",
    )
    value = {key: row.get(key) for key in allowed if key in row}
    value["symbol"] = symbol
    value["as_of"] = (row.get("quote_time") or row.get("observed_at")
                      or row.get("retrieved_at"))
    return clean_json(value)


def _source_symbols(rows: list[dict[str, Any]]) -> list[str]:
    return sorted({
        symbol
        for row in rows
        if (symbol := str(row.get("symbol") or row.get("code") or "").strip()).isdigit()
        and len(symbol) == 6
    })


def _source_quote_coverage(
    symbols: list[str], quote_by_symbol: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    requested = sorted(set(symbols))
    available = [
        symbol for symbol in requested
        if (quote_by_symbol.get(symbol) or {}).get("price") is not None
    ]
    missing = sorted(set(requested) - set(available))
    return {
        "status": (
            "not_applicable" if not requested else
            "complete" if not missing else "degraded"
        ),
        "requested_count": len(requested),
        "available_count": len(available),
        "coverage": round(len(available) / len(requested), 6) if requested else None,
        "missing_symbols": missing,
    }


def _action_plan(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {"status": "missing", "preview_only": True}
    allowed = (
        "schema_version", "status", "error_code", "preview_only", "summary", "created_at",
        "expires_at", "cash_basis", "blockers", "missing_information", "risk_snapshot",
        "stress_scenarios", "actual_formal_difference", "alternatives", "rejected_candidates",
        "pricing_snapshot",
    )
    return clean_json({key: value.get(key) for key in allowed if key in value})


def _critical_input_gaps(rows: Any, now: datetime) -> dict[str, int]:
    """Count missing alert authority without changing the portfolio preview verdict."""
    holdings = [row for row in rows or [] if isinstance(row, dict)]
    gaps = {
        "explicit_plan_valid_until": 0,
        "matching_qfq_price_basis": 0,
        "broker_sellable_quantity": 0,
        "verified_tradeability": 0,
    }
    for row in holdings:
        valid_until = _parse_datetime(row.get("plan_valid_until"))
        if valid_until is None or valid_until.tzinfo is None or valid_until < now:
            gaps["explicit_plan_valid_until"] += 1
        if (row.get("plan_adjustment") != "qfq"
                or row.get("quote_adjustment") != "qfq"
                or "trade_plan" not in str(row.get("price_basis") or "")):
            gaps["matching_qfq_price_basis"] += 1
        sellable = _finite_number(row.get("sellable_quantity"))
        if (sellable is None or sellable <= 0
                or row.get("sellability_source") != "broker"
                or str(row.get("sellability_as_of") or "")[:10] != now.date().isoformat()):
            gaps["broker_sellable_quantity"] += 1
        if row.get("tradeable") is not True or row.get("trading_blocked"):
            gaps["verified_tradeability"] += 1
    return gaps


def _finite_number(value: Any) -> float | None:
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError):
        return None


def _parse_datetime(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None


def _job_datetime(value: Any) -> datetime | None:
    parsed = _parse_datetime(value)
    if parsed is None:
        return None
    zone = ZoneInfo("Asia/Shanghai")
    return parsed.replace(tzinfo=zone) if parsed.tzinfo is None else parsed.astimezone(zone)


def _plan_rebuild_evidence(plan: dict[str, Any], session_date: str) -> dict[str, Any]:
    """Separate plan generation time from its underlying daily-bar date."""
    generated_at = plan.get("plan_generated_at") or plan.get("_snapshot_generated_at")
    generated = _parse_datetime(generated_at)
    if generated is not None:
        zone = ZoneInfo("Asia/Shanghai")
        generated = generated.replace(tzinfo=zone) if generated.tzinfo is None else generated.astimezone(zone)
    generated_after_close = bool(
        plan.get("plan_generated_at") and generated
        and generated.date().isoformat() == session_date
        and (generated.hour, generated.minute) >= (15, 0)
    )
    input_as_of = str(plan.get("plan_as_of") or "")[:10] or None
    input_current = bool(input_as_of and input_as_of == session_date)
    cached_at = _parse_datetime(plan.get("input_cached_at"))
    if cached_at is not None:
        zone = ZoneInfo("Asia/Shanghai")
        cached_at = (cached_at.replace(tzinfo=zone) if cached_at.tzinfo is None
                     else cached_at.astimezone(zone))
    cache_after_close = bool(cached_at and cached_at.date().isoformat() == session_date
                             and (cached_at.hour, cached_at.minute) >= (15, 0)
                             and generated and cached_at <= generated)
    close_input_proven = bool(
        plan.get("price_basis") == "post_close_cached_qfq"
        and cache_after_close and isinstance(plan.get("input_hash"), str)
        and len(plan["input_hash"]) == 64
    )
    blockers = []
    if generated is None or not plan.get("plan_generated_at"):
        blockers.append("trade_plan_generation_time_missing")
    elif not generated_after_close:
        blockers.append("trade_plan_not_rebuilt_after_close")
    if not input_current:
        blockers.append("trade_plan_input_market_date_not_current")
    if input_current and not close_input_proven:
        blockers.append("trade_plan_input_provenance_missing")
    return {
        "status": "current_close_rebuild" if not blockers else "historical_reference",
        "plan_generated_at": generated_at,
        "plan_input_market_as_of": input_as_of,
        "generated_after_close": generated_after_close,
        "input_includes_session_close": input_current,
        "close_input_proven": close_input_proven,
        "blockers": blockers,
    }


def _job_run(row: Any) -> dict[str, Any]:
    """Project a job run without exposing free-form error text."""
    if not isinstance(row, dict):
        return {}
    raw_status = str(row.get("status") or "missing").lower()
    status = raw_status if raw_status in {
        "success", "error", "failed", "skipped", "running", "pending",
        "timeout", "interrupted", "degraded", "partial", "not_applicable",
    } else "missing"
    metrics: dict[str, Any] = {}
    if row.get("job_name") == "daily_pnl_snapshot":
        from jobs.task_health import scheduled_outcome
        outcome = scheduled_outcome({**row, "status": status})
        status = outcome["status"]
        metrics.update(outcome.get("metrics") or {})
    detail = str(row.get("error") or "")
    patterns = {
        "recommendations_checked": r"\bchecked=(\d+)",
        "recommendation_targets_hit": r"\btp=(\d+)",
        "recommendation_stops_hit": r"\bsl=(\d+)",
        "signals_evaluated": r"\beval=(\d+)",
        "signals_hit": r"\bhit=(\d+)",
        "signals_missed": r"\bmiss=(\d+)",
    }
    for name, pattern in patterns.items():
        match = re.search(pattern, detail)
        if match:
            metrics[name] = int(match.group(1))
    partial_failures = [
        code for code, marker in (
            ("recommendation_outcome_failed", "rec_err="),
            ("decision_signal_outcome_failed", "signal_err="),
            ("decision_loop_failed", "decision_loop_err="),
            ("external_research_outcome_failed", "external_err="),
        )
        if marker in detail
    ]
    master_quality = re.search(r"\bmaster_quality=([a-zA-Z0-9_-]+)", detail)
    industry_coverage = re.search(r"\bindustry_coverage=([0-9.]+)%", detail)
    if master_quality:
        metrics["master_quality"] = master_quality.group(1)
        if master_quality.group(1) != "ok":
            partial_failures.append("security_master_incomplete")
    if industry_coverage:
        metrics["industry_coverage"] = float(industry_coverage.group(1)) / 100
        if metrics["industry_coverage"] < .90:
            partial_failures.append("industry_coverage_insufficient")
    if "partial:" in detail and not partial_failures:
        partial_failures.append("required_input_incomplete")
    if partial_failures and status == "success":
        status = "degraded"
    completion_semantics = "required_success"
    if (str(row.get("job_name") or "") == "research_data_sync_retry"
            and raw_status == "skipped" and "already complete" in detail.lower()):
        status = "not_applicable"
        completion_semantics = "upstream_daily_market_already_complete"
    from jobs.task_health import eod_model_metrics
    metrics.update(eod_model_metrics(detail))
    if metrics.get("decision_loop_status", "complete") not in {"complete", "success", "error"}:
        partial_failures.append("decision_loop_incomplete")
        if status == "success":
            status = "degraded"
    closing_plans = re.search(r"\bclosing_plans=([a-zA-Z0-9_-]+)", detail)
    closing_available = re.search(r"\bavailable=(\d+)", detail)
    closing_requested = re.search(r"\brequested=(\d+)", detail)
    if closing_plans:
        metrics["closing_plan_status"] = closing_plans.group(1)[:40]
        if closing_available:
            metrics["closing_plans_available"] = int(closing_available.group(1))
        if closing_requested:
            metrics["closing_plans_requested"] = int(closing_requested.group(1))
        if closing_plans.group(1) != "complete":
            partial_failures.append("closing_plan_coverage_incomplete")
            if status == "success":
                status = "degraded"
    terminal = raw_status in {"success", "error", "failed", "skipped", "timeout",
                             "interrupted", "degraded", "partial", "not_applicable"}
    terminal_verified = bool(terminal and row.get("finished_at"))
    if terminal and not terminal_verified:
        partial_failures.append("terminal_timestamp_missing")
        if status in {"success", "not_applicable"}:
            status = "degraded"
    return clean_json({
        "job_name": row.get("job_name"),
        "status": status,
        "started_at": row.get("started_at"),
        "finished_at": row.get("finished_at"),
        "metrics": metrics,
        "partial_failure_codes": partial_failures,
        "completion_semantics": completion_semantics,
        "terminal_verified": terminal_verified,
    })


def _report_phase(now: datetime, trading_day: dict[str, Any]) -> str:
    if trading_day.get("confirmed") and not trading_day.get("is_trading_day"):
        return "closed_day"
    minute = now.hour * 60 + now.minute
    if minute < 15 * 60:
        return "intraday"
    if minute < POST_CLOSE_REVIEW_HOUR * 60 + POST_CLOSE_REVIEW_MINUTE:
        return "post_close_pending"
    return "post_close_review"


def _quote_coverage_complete(quotes: dict[str, Any] | None) -> bool:
    quotes = quotes or {}
    requested = int(quotes.get("requested_count") or 0)
    available = int(quotes.get("available_count") or 0)
    return (requested > 0 and available == requested
            and str(quotes.get("status") or "") in {"complete", "success"})


def _optional_quote_provider_degradations(
        cockpit: dict[str, Any], quotes: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Report a failed auxiliary quote source without weakening coverage truth."""
    if not _quote_coverage_complete(quotes):
        return []
    sources = ((cockpit.get("datahub") or {}).get("sources") or {})
    primary = sources.get("quotes:a_stock") or {}
    auxiliary = sources.get("quotes:fuyao_aicubes") or {}
    if int(primary.get("ok") or 0) < 1 or int(auxiliary.get("streak_fail") or 0) < 1:
        return []
    return [{
        "source": "quotes:fuyao_aicubes",
        "role": "auxiliary",
        "fallback_source": "quotes:a_stock",
        "fallback_coverage": "complete",
        "failure_code": auxiliary.get("failure_code"),
        "failure_category": auxiliary.get("failure_category"),
        "http_status": auxiliary.get("http_status"),
    }]


def _cockpit_quality_for_phase(
        cockpit: dict[str, Any], phase: str, quotes: dict[str, Any] | None = None) -> str:
    """Classify real blockers separately from covered auxiliary-source failures."""
    state = str(cockpit.get("status") or "missing")
    reasons = set(cockpit.get("degradation_reasons") or [])
    if (state == "degraded" and reasons
            and reasons <= ({"optional_quote_provider_degraded",
                            "fresh_market_add_signal_missing"}
                           if phase == "closed_day" else
                           {"optional_quote_provider_degraded"})
            and _quote_coverage_complete(quotes)):
        return "complete"
    if phase not in {"post_close_pending", "post_close_review", "closed_day"}:
        return state
    tasks = cockpit.get("tasks") or {}
    if (state == "degraded"
            and (phase == "closed_day" or
                 "intraday_market_add_signal_expired_after_close" in
                 (cockpit.get("expected_phase_degradations") or []))
            and reasons <= {"optional_quote_provider_degraded"}
            and not (tasks.get("failed_recent") or [])
            and not (tasks.get("disabled_core") or [])
            and not (tasks.get("running_manual") or [])):
        policy = cockpit.get("portfolio_policy") or {}
        signal = policy.get("market_add_signal") or {}
        if policy.get("fail_closed") and signal.get("stale"):
            return "complete"
    return state


def _project_expected_post_close_gate_expiry(
        cockpit: dict[str, Any], phase: str, today: str) -> None:
    """Distinguish an expired successful intraday gate from a source failure.

    This only changes the scheduled report projection. The live portfolio buy
    guard remains fail-closed after its 120-minute intraday TTL.
    """
    if phase not in {"post_close_pending", "post_close_review"}:
        return
    policy = cockpit.get("portfolio_policy") or {}
    signal = policy.get("market_add_signal") or {}
    breadth = signal.get("breadth") or {}
    if not (policy.get("fail_closed") and signal.get("stale")
            and signal.get("date") == today
            and signal.get("report_slot") == "14:35"
            and signal.get("source_status") == "success"
            and not signal.get("source_failure_code")
            and isinstance(breadth, dict) and breadth.get("available")):
        return
    dimensions = cockpit.get("blocking_dimensions") or []
    for row in dimensions:
        if (isinstance(row, dict)
                and row.get("dimension") == "fresh_market_add_signal"
                and row.get("status") == "stale_or_missing"
                and not row.get("source_failure_code")):
            row["status"] = "expected_expired_after_close"
            row["source_status"] = "success"
    cockpit["degradation_reasons"] = [
        reason for reason in cockpit.get("degradation_reasons") or []
        if reason != "fresh_market_add_signal_missing"
    ]
    expected = cockpit.setdefault("expected_phase_degradations", [])
    if "intraday_market_add_signal_expired_after_close" not in expected:
        expected.append("intraday_market_add_signal_expired_after_close")


def _outcome_evidence(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {"status": "missing", "dimension": "source_type", "buckets": []}
    allowed = (
        "bucket", "bucket_cn", "n", "hit", "miss", "neutral", "win_rate_pct",
        "avg_ret_pct", "directional_n", "minimum_feedback_samples", "sample_status",
        "posterior_hit_rate_pct", "performance_factor",
    )
    buckets = [
        clean_json({key: row.get(key) for key in allowed if key in row})
        for row in (value.get("buckets") or [])[:100]
        if isinstance(row, dict)
    ]
    return {
        "status": "degraded" if value.get("error") else "complete",
        "dimension": "source_type",
        "lookback_days": value.get("days"),
        "buckets": buckets,
    }


def _strategy_evidence(value: Any) -> dict[str, Any]:
    values = value if isinstance(value, list) else [value]
    values = [item for item in values if isinstance(item, dict)]
    if not values:
        return {
            "status": "missing", "strategies": [], "horizons": [],
            "required_horizons_days": list(REQUIRED_STRATEGY_HORIZONS),
            "missing_horizons_days": list(REQUIRED_STRATEGY_HORIZONS),
            "required_metrics": list(REQUIRED_STRATEGY_METRICS),
            "required_sources": list(REQUIRED_COMPARISON_SOURCES),
        }
    allowed = (
        "strategy_id", "lane", "strategy_version", "metric_version", "sample_size",
        "independent_dates", "nonoverlapping_price_intervals", "effective_samples",
        "promotion_blocker", "symbol_count", "win_rate_pct", "avg_return_pct",
        "median_return_pct", "win_loss_ratio", "benchmark_excess_pct",
        "median_net_excess_pct", "net_excess_win_loss_ratio",
        "mean_net_excess_pct", "conservative_lower_bound_pct", "date_blocks",
        "evidence_kind", "evidence_policy_hash", "cost_included", "cost_basis",
        "benchmark_baseline", "promotion_ready", "blocker",
        "benchmark_sample_size", "worst_drawdown_pct", "worst_mae_pct",
    )
    horizons = []
    all_strategies = []
    available_horizons = []
    metric_gaps: dict[str, list[str]] = {}
    effective_samples = 0
    for index, item in enumerate(values):
        requested_horizon = item.get("_requested_horizon_days")
        try:
            horizon = int(requested_horizon or item.get("horizon_days") or 0)
        except (TypeError, ValueError):
            horizon = 0
        strategies = [
            clean_json({key: row.get(key) for key in allowed if key in row})
            for row in (item.get("strategies") or [])[:100]
            if isinstance(row, dict)
        ]
        for row in strategies:
            row["median_net_excess_pct"] = row.get(
                "median_net_excess_pct", row.get("median_return_pct")
            )
            row["net_excess_win_loss_ratio"] = row.get(
                "net_excess_win_loss_ratio", row.get("win_loss_ratio")
            )
            row["promotion_blocker"] = row.get("promotion_blocker") or row.get("blocker")
            row["horizon_days"] = horizon or None
            effective_samples += int(row.get("effective_samples") or 0)
        if horizon in REQUIRED_STRATEGY_HORIZONS and strategies:
            available_horizons.append(horizon)
        missing_metrics = sorted({
            metric for row in strategies for metric in REQUIRED_STRATEGY_METRICS
            if row.get(metric) is None
        })
        if missing_metrics:
            metric_gaps[str(horizon or index)] = missing_metrics
        horizons.append(clean_json({
            "horizon_days": horizon or None,
            "status": "complete" if strategies and not missing_metrics else "degraded",
            "strategy_count": len(strategies),
            "missing_metrics": missing_metrics,
            "strategies": strategies,
        }))
        all_strategies.extend(strategies)
    primary = next(
        (item for item in values if int(item.get("_requested_horizon_days")
                                        or item.get("horizon_days") or 0) == 5),
        values[0],
    )
    comparison = primary.get("portfolio_comparison") or {}
    evidence_summary_keys = (
        "status", "reason_code", "effective_samples", "entry_dates", "date_blocks",
        "mean_net_excess_pct", "median_net_excess_pct",
        "net_excess_win_loss_ratio", "benchmark_excess_pct",
        "conservative_lower_bound_pct", "cost_included", "cost_basis",
        "benchmark_baseline", "evidence_policy_hash", "evidence_snapshot_id",
    )
    source_outcomes = {
        str(source): clean_json({
            key: outcome.get(key) for key in evidence_summary_keys if key in outcome
        })
        for source, outcome in (primary.get("source_outcomes") or {}).items()
        if isinstance(outcome, dict)
    }
    supplied_sources = {
        source for source, outcome in source_outcomes.items()
        if isinstance(outcome, dict) and outcome.get("status") == "complete"
        and int(outcome.get("effective_samples") or 0) > 0
    }
    missing_sources = [
        source for source in REQUIRED_COMPARISON_SOURCES if source not in supplied_sources
    ]
    missing_horizons = sorted(set(REQUIRED_STRATEGY_HORIZONS) - set(available_horizons))
    missing_components = []
    if missing_horizons:
        missing_components.append("required_horizons")
    if metric_gaps:
        missing_components.append("required_metrics")
    if missing_sources:
        missing_components.append("three_source_outcome_strata")
    primary_strata = primary.get("strata") or {}
    stratum_status = {}
    for dimension in REQUIRED_EVIDENCE_STRATA:
        buckets = primary_strata.get(dimension) or {}
        mature = {
            str(label): clean_json({
                key: row.get(key) for key in evidence_summary_keys if key in row
            })
            for label, row in buckets.items()
            if (isinstance(row, dict) and row.get("status") == "sufficient"
                and int(row.get("effective_samples") or 0) >= 20)
        }
        missing_buckets = (
            sorted(set(REQUIRED_SCORE_BUCKETS) - set(mature))
            if dimension == "score_bucket" else []
        )
        complete = bool(mature) and not missing_buckets
        stratum_status[dimension] = {
            "status": "complete" if complete else "unavailable",
            "buckets": mature,
            "missing_buckets": missing_buckets,
            "reason_code": (
                None if complete else
                "forward_executable_stratum_evidence_unavailable"
            ),
        }
    missing_strata = [
        name for name, item in stratum_status.items()
        if item["status"] != "complete"
    ]
    if missing_strata:
        missing_components.append("required_outcome_strata")
    if effective_samples == 0:
        missing_components.append("independent_effective_samples")
    status = "complete" if not missing_components else "degraded"
    return clean_json({
        "status": status,
        "horizon_days": 5,
        "lookback_days": primary.get("lookback_days"),
        "evidence_snapshot_id": payload_hash({
            "snapshots": [item.get("evidence_snapshot_id") for item in values],
            "required_horizons": REQUIRED_STRATEGY_HORIZONS,
        }),
        "strategies": [row for row in all_strategies if row.get("horizon_days") == 5],
        "horizons": horizons,
        "required_horizons_days": list(REQUIRED_STRATEGY_HORIZONS),
        "available_horizons_days": sorted(set(available_horizons)),
        "missing_horizons_days": missing_horizons,
        "required_metrics": list(REQUIRED_STRATEGY_METRICS),
        "missing_metrics_by_horizon": metric_gaps,
        "required_sources": list(REQUIRED_COMPARISON_SOURCES),
        "available_source_outcomes": sorted(supplied_sources),
        "missing_source_outcomes": missing_sources,
        "source_outcomes": source_outcomes,
        "required_strata": list(REQUIRED_EVIDENCE_STRATA),
        "strata": stratum_status,
        "missing_strata": missing_strata,
        "effective_samples": effective_samples,
        "missing_components": missing_components,
        "completeness_semantics": (
            "job_success_does_not_imply_statistical_completeness"
        ),
        "evidence_contract": primary.get("evidence_contract") or {
            "data_class": "unverified",
            "cost_included": False,
            "benchmark_baseline": None,
        },
        "diagnostic_candidate_outcomes": clean_json({
            key: (primary.get("diagnostic_candidate_outcomes") or {}).get(key)
            for key in (
                "evidence_snapshot_id", "horizon_days", "lookback_days",
                "evidence_kind", "promotion_eligible", "reason_code",
            )
        }),
        "portfolio_comparison": {
            "matured_runs": comparison.get("matured_runs"),
            "avg_satellite_marginal_pct": comparison.get("avg_satellite_marginal_pct"),
        },
    })


class ScheduledSnapshotService:
    """Compose existing use cases without introducing a second data-access path."""

    def __init__(
        self,
        *,
        store: Any = None,
        selection_reader: Callable[[], dict[str, Any]] | None = None,
        cockpit_reader: Callable[..., dict[str, Any]] | None = None,
        context_reader: Callable[[], dict[str, Any]] | None = None,
        capsule_reader: Callable[[], dict[str, Any] | None] | None = None,
        intraday_reader: Callable[[], dict[str, Any]] | None = None,
        closing_plan_reader: Callable[[], dict[str, Any]] | None = None,
        intraday_projector: Callable[..., dict[str, Any]] | None = None,
        external_research_reader: Callable[[], dict[str, Any]] | None = None,
        quote_loader: Callable[[list[str]], dict[str, Any]] | None = None,
        market_loader: Callable | None = None,
        market_reference_loader: Callable | None = None,
        job_runs_reader: Callable[..., list[dict[str, Any]]] | None = None,
        outcome_stats_reader: Callable[..., dict[str, Any]] | None = None,
        strategy_evidence_reader: Callable[..., dict[str, Any]] | None = None,
        cash_reader: Callable[[], dict[str, Any]] | None = None,
        security_metadata_reader: Callable[[str], dict[str, Any]] | None = None,
        peer_history_loader: Callable[[str], Any] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.store = store
        self.selection_reader = selection_reader
        self.cockpit_reader = cockpit_reader
        self.context_reader = context_reader
        self.capsule_reader = capsule_reader
        self.intraday_reader = intraday_reader
        self.closing_plan_reader = closing_plan_reader
        self.intraday_projector = intraday_projector
        self.external_research_reader = external_research_reader
        self.quote_loader = quote_loader
        self.market_loader = market_loader
        self.market_reference_loader = market_reference_loader
        self._quote_loader_injected = quote_loader is not None
        self.job_runs_reader = job_runs_reader
        self.outcome_stats_reader = outcome_stats_reader
        self.strategy_evidence_reader = strategy_evidence_reader
        self.cash_reader = cash_reader
        self.security_metadata_reader = security_metadata_reader
        self.peer_history_loader = peer_history_loader
        self.clock = clock or (lambda: datetime.now(ZoneInfo("Asia/Shanghai")))

    def _project_intraday_from_loaded_facts(
        self, *, now: datetime, context: dict[str, Any], raw_quotes: dict[str, Any],
        previous: dict[str, Any],
    ) -> dict[str, Any]:
        """Re-evaluate intraday actions with this request's single quote batch.

        The projection is deliberately read-only: it neither persists trigger state
        nor emits notifications. This prevents a scheduled report from combining a
        newly fetched quote batch with holding actions generated by an older batch.
        """
        if self.intraday_projector is not None:
            return self.intraday_projector(
                now=now, context=context, raw_quotes=raw_quotes, previous=previous,
            ) or {}
        try:
            raw_formal = self.store.latest_formal_selection() or {}
            if not raw_formal:
                return {}
            from jobs import jobs_hub
            from jobs.intraday_decision_monitor import SNAPSHOT_KEY, run_cycle

            def snapshot_loader(key: str) -> dict[str, Any]:
                if key == SNAPSHOT_KEY:
                    return previous
                return jobs_hub.get_indicator_snapshot(key) or {}

            return run_cycle(
                now=now,
                allow_plan_build=False,
                notify_changes=False,
                formal_loader=lambda: raw_formal,
                holdings_loader=lambda: list(context.get("holdings") or []),
                quote_loader=lambda symbols: {
                    symbol: raw_quotes.get(symbol) or raw_quotes.get(str(symbol).zfill(6)) or {}
                    for symbol in symbols
                },
                snapshot_loader=snapshot_loader,
                snapshot_saver=lambda _key, _value: None,
            )
        except Exception:
            return {}

    def _dependencies(self):
        if self.store is None:
            from data.research_store import ResearchStore

            self.store = ResearchStore(ensure_schema=False)
        if self.selection_reader is None:
            from application.services import SelectionRunService

            self.selection_reader = SelectionRunService(store=self.store).latest_formal
        if self.cockpit_reader is None:
            from jobs.task_control import agent_cockpit

            self.cockpit_reader = agent_cockpit
        if self.context_reader is None:
            from portfolio_db import portfolio_db

            self.context_reader = portfolio_db.action_preview_context
        if self.capsule_reader is None:
            from application.decision_loop import DecisionLoopService

            self.capsule_reader = DecisionLoopService(self.store).capsule
        if self.intraday_reader is None:
            from jobs.intraday_decision_monitor import persisted_snapshot

            self.intraday_reader = persisted_snapshot
        if self.closing_plan_reader is None:
            from jobs.closing_trade_plans import latest_snapshot as closing_snapshot

            self.closing_plan_reader = closing_snapshot
        if self.external_research_reader is None:
            from application.external_research import ExternalIndependentResearchService

            self.external_research_reader = ExternalIndependentResearchService(
                store=self.store
            ).latest_data
        if self.quote_loader is None:
            import datahub

            self.quote_loader = datahub.quotes
        if self.job_runs_reader is None:
            from jobs.task_control import recent_scheduled_runs

            self.job_runs_reader = recent_scheduled_runs
        if self.outcome_stats_reader is None:
            from analysis.decision_signal import outcome_stats

            self.outcome_stats_reader = outcome_stats
        if self.strategy_evidence_reader is None:
            from application.model_evidence import scheduled_strategy_evidence

            self.strategy_evidence_reader = lambda **kwargs: scheduled_strategy_evidence(
                self.store, **kwargs,
            )
        if self.cash_reader is None:
            from application.account_reconciliation import AccountReconciliation

            reconciliation = AccountReconciliation(self.store)
            self.cash_reader = lambda: reconciliation.latest_cash_balance(
                owner="portfolio-primary"
            )
        if self.security_metadata_reader is None:
            self.security_metadata_reader = default_metadata_reader(self.store)
        if self.peer_history_loader is None:
            import datahub

            self.peer_history_loader = lambda symbol: datahub.kline(
                symbol, "1y", "1d", adjust="qfq", cache_only=True,
            )

    @staticmethod
    def _missing(code: str, hint: str) -> dict[str, Any]:
        return {"status": "missing", "error_code": code, "repair_hint": hint}

    def _trading_day(self, today: str) -> dict[str, Any]:
        try:
            consensus = self.store.calendar_consensus(today, inclusive=True)
        except Exception:
            return self._missing(
                "calendar_evidence_unavailable",
                "Restore PostgreSQL access and refresh two-source trade-calendar evidence.",
            ) | {"date": today, "confirmed": False, "is_trading_day": None,
                 "basis": "unavailable"}
        coverage = str(consensus.get("coverage_through_date") or "")
        confirmed = bool(
            consensus.get("ready")
            and int(consensus.get("covered_provider_count") or 0) >= 2
            and coverage >= today
        )
        if not confirmed:
            return self._missing(
                "calendar_consensus_incomplete",
                "Refresh and persist two independent calendar sources through the target date.",
            ) | {"date": today, "confirmed": False, "is_trading_day": None,
                 "basis": "two_source_consensus_required", "as_of": coverage or None,
                 "provider_count": int(consensus.get("covered_provider_count") or 0)}
        latest_open = consensus.get("latest_confirmed_open_date")
        try:
            next_open = self.store.next_confirmed_open_date(today)
        except Exception:
            next_open = None
        return {
            "status": "complete",
            "date": today,
            "confirmed": True,
            "is_trading_day": str(latest_open or "") == today,
            "latest_confirmed_open_date": latest_open,
            "next_confirmed_open_date": next_open,
            "basis": "two_source_calendar_consensus",
            "as_of": coverage,
            "provider_count": int(consensus.get("covered_provider_count") or 0),
        }

    def _cockpit(self) -> dict[str, Any]:
        try:
            value = self.cockpit_reader(recent_limit=5, compact=True) or {}
        except Exception:
            return self._missing(
                "cockpit_unavailable", "Check the Foliant application database and jobs runtime.",
            )
        data = value.get("data") or {}
        tasks = data.get("tasks") or {}
        projected = {
            "status": _status(value, "degraded"),
            "tasks": {
                "total": tasks.get("total"),
                "failed_recent": [
                    {key: row.get(key) for key in ("name", "status", "at")}
                    for row in (tasks.get("failed_recent") or [])[:5]
                    if isinstance(row, dict)
                ],
                "disabled_core": list(tasks.get("disabled_core") or [])[:20],
                "paused": list(tasks.get("paused") or [])[:100],
                "running_manual": [
                    {key: row.get(key) for key in ("task_name", "run_id", "status")}
                    for row in (tasks.get("running_manual") or [])[:10]
                    if isinstance(row, dict)
                ],
            },
            "holding_count": data.get("holding_count"),
            "active_recommendation_count": data.get("active_recommendation_count"),
            "active_signal_count": data.get("active_signal_count"),
            "datahub": data.get("datahub"),
            "portfolio_policy": data.get("portfolio_policy"),
            "degradation_reasons": list(data.get("degradation_reasons") or [])[:20],
            "blocking_dimensions": list(data.get("blocking_dimensions") or [])[:20],
            "strategy_deployment": data.get("strategy_deployment"),
            "as_of": (value.get("meta") or {}).get("as_of"),
        }
        return clean_json(projected)

    @staticmethod
    def _formal(value: dict[str, Any], trading_day: dict[str, Any]) -> dict[str, Any]:
        data = value.get("data") or {}
        top15 = [_candidate(row) for row in data.get("formal_top15") or []]
        top5 = [_candidate(row) for row in data.get("formal_top5") or []]
        fusion_policy = ((data.get("strategy_inputs") or {}).get("fusion_policy") or {})

        def declare_local_sources(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
            for row in rows:
                labels = [str(label) for label in row.get("source_labels") or []]
                row["source_label_details"] = [{
                    "name": label,
                    "namespace": (
                        "local_pit_core" if label == "本地PIT" else
                        "local_technical_genome" if label == "技术基因组" else
                        "local_strategy"
                    ),
                    "role": "membership_nomination_input",
                } for label in labels]
                row["source_labels_role"] = "local_nomination_inputs"
                row["external_reference_input"] = False
            return rows

        top15 = declare_local_sources(top15)
        top5 = declare_local_sources(top5)
        source_partitions = {
            "local_pit_core": [
                row["symbol"] for row in top15
                if any(item["namespace"] == "local_pit_core"
                       for item in row.get("source_label_details") or [])
            ],
            "local_strategy": [
                row["symbol"] for row in top15
                if any(item["namespace"] == "local_strategy"
                       for item in row.get("source_label_details") or [])
            ],
            "local_technical_genome": [
                row["symbol"] for row in top15
                if any(item["namespace"] == "local_technical_genome"
                       for item in row.get("source_label_details") or [])
            ],
        }
        state = _status(value)
        selection_date = str(data.get("selection_date") or "")
        expected = str(trading_day.get("latest_confirmed_open_date") or "")
        warnings = list(value.get("warnings") or [])
        if state in {"complete", "success"} and expected and selection_date < expected:
            state = "stale"
            warnings.append("formal selection predates the latest confirmed open date")
        elif (state in {"complete", "success"}
              and trading_day.get("confirmed")
              and not trading_day.get("is_trading_day")):
            state = "historical_reference"
            warnings.append("formal selection is a previous open day reference")
        return {
            "status": "complete" if state == "success" else state,
            "selection_date": selection_date or None,
            "market_as_of": (value.get("provenance") or {}).get("market_as_of"),
            "run_id": (value.get("provenance") or {}).get("run_id"),
            "selection_identity": "formal_local_pit_fusion",
            "display_name": "正式本地PIT融合榜",
            "strategy_version": fusion_policy.get("version") or "local-fusion-v2",
            "source_boundary": {
                "membership_inputs": [
                    "local_pit_core", "local_strategy",
                    "local_technical_genome",
                ],
                "external_references_excluded": [
                    "wencai", "miaoxiang", "external_independent_research",
                ],
                "source_labels_semantics": "local_membership_nomination_inputs",
                "wencai_can_change_membership_rank_or_score": False,
            },
            "source_partitions": source_partitions,
            "formal_top15": top15[:15],
            "formal_top5": top5[:5],
            "as_of": value.get("provenance") or {},
            "warnings": [str(item)[:300] for item in warnings[:10]],
            "input_quality": data.get("input_quality") or {},
        }

    @staticmethod
    def _wencai(selection_value: dict[str, Any]) -> dict[str, Any]:
        payload = (((selection_value.get("data") or {}).get("references") or {}).get("wencai") or {})
        selection_date = str((selection_value.get('data') or {}).get('selection_date') or '').replace('-', '')
        strategies = payload.get("strategies") or {}
        rows = []
        for name in EXPECTED_WENCAI_STRATEGIES:
            raw = strategies.get(name) or {}
            picks = [_candidate(row) for row in (raw.get("picks") or [])]
            rows.append({
                "name": name,
                "strategy_id": raw.get("strategy_id"),
                "strategy_version": raw.get("strategy_version"),
                "status": str(raw.get("status") or "missing"),
                "failure_code": raw.get("failure_code"),
                "started_at": raw.get("started_at"),
                "finished_at": raw.get("finished_at"),
                "elapsed_seconds": raw.get("elapsed_seconds"),
                "cache_key": raw.get("cache_key"),
                "cache_age_seconds": raw.get("cache_age_seconds"),
                "result_as_of": raw.get("result_as_of"),
                "result_as_of_role": (
                    'previous_trading_day_reference'
                    if str(raw.get('result_as_of') or '').replace('-', '')[:8] < selection_date
                    and str(raw.get('result_as_of') or '').replace('-', '')[:8].isdigit()
                    and len(selection_date) == 8 else
                    'current_trading_day_reference'
                    if str(raw.get('result_as_of') or '').replace('-', '')[:8] == selection_date
                    and len(selection_date) == 8 else None
                ),
                "circuit_scope": raw.get("circuit_scope"),
                "picks": picks[:15],
            })
        present = sum(1 for row in rows if row["status"] != "missing")
        ready = sum(1 for row in rows if row["status"] in {"ready", "trial_verified"})
        trial = payload.get("source_mode") == "openapi_trial"
        trial_data = sum(1 for row in rows
                         if row["status"] in {"trial_verified", "trial_unverified"})
        trial_verified = sum(1 for row in rows if row["status"] == "trial_verified")
        trial_pending = trial and payload.get("status") == "pending"
        try:
            import datahub

            fuyao = clean_json(datahub.fuyao_capabilities() or {})
        except Exception:
            fuyao = {"configured": False, "enabled": False, "capabilities": {}}
        fuyao_configured = bool(fuyao.get("configured") and fuyao.get("enabled"))
        return {
            "status": (("pending" if trial_pending else
                        "trial_verified" if trial_verified == 5 else
                        "trial_partially_verified" if trial_verified else
                        "trial_unverified" if trial_data else "degraded") if trial else
                       ("missing" if present == 0 else "complete" if ready == 5 else "degraded")),
            "provider": "iwencai_openapi" if trial else "iwencai_reference_adapter",
            "source_mode": "openapi_trial" if trial else "legacy",
            "trial_data_groups": trial_data if trial else 0,
            "semantic_verified_groups": trial_verified if trial else None,
            "semantic_equivalence_verified": (
                bool(payload.get("semantic_equivalence_verified")) if trial else None
            ),
            "availability_reason": payload.get("availability_reason") if trial else None,
            "availability": "ready" if ready == 5 else "long_term_degraded",
            "reference_only": True,
            "reference_affects_membership": False,
            "blocks_snapshot_quality": False,
            "expected_groups": 5,
            "present_groups": present,
            "ready_groups": ready,
            "strategies": rows,
            "as_of": payload.get("executed_at"),
            "degradation_boundary": {
                "formal_selection_unaffected": True,
                "no_synthetic_results": True,
                "retry_policy": "bounded_scheduled_attempts_only",
            },
            "official_replacement_contract": {
                "provider": "fuyao_aicubes",
                "status": "configured" if fuyao_configured else "not_configured",
                "identity": "distinct_official_provider_not_wencai",
                "must_preserve_provider_identity": True,
                "must_not_be_labeled_as_wencai": True,
                "dimensions": {
                    "capital_flow": (fuyao.get("capital_flow") or {}).get("status")
                                    or "degraded",
                    "valuation": "connected" if fuyao_configured else "not_configured",
                    "financial_growth": "connected" if fuyao_configured else "not_configured",
                    "market_attention": "connected" if fuyao_configured else "not_configured",
                    "tradeability": "connected" if fuyao_configured else "not_configured",
                },
            },
        }

    @staticmethod
    def _iwencai_openapi_shadow(selection_value: dict[str, Any], formal: dict[str, Any]) -> dict[str, Any]:
        payload = (((selection_value.get('data') or {}).get('references') or {})
                   .get('iwencai_openapi_shadow') or {})
        configured = bool(os.getenv('IWENCAI_API_KEY', '').strip()
                          or os.getenv('IWENCAI_API_KEY_FILE', '').strip())
        trial_active = (
            os.getenv('WENCAI_REFERENCE_SOURCE', 'legacy').strip().lower()
            == 'openapi_trial'
        )
        replacement_status = (
            'trial_active_semantic_unverified' if trial_active else
            'entitlement_or_semantic_blocked'
        )
        try:
            from data.provider_governor import budget_snapshot
            budget = (budget_snapshot() or {}).get('iwencai_openapi') or {}
            usage = {
                'calls_today': budget.get('count'),
                'hard_daily_limit': budget.get('configured_daily_limit'),
                'status': budget.get('status'),
            }
        except Exception:
            usage = {'calls_today': None, 'hard_daily_limit': 70, 'status': 'unavailable'}
        if not isinstance(payload, dict) or not payload:
            return {
                'status': 'pending' if configured else 'credential_missing',
                'provider': 'iwencai_openapi', 'ready_groups': 0, 'groups': [],
                'data_groups': 0, 'usage': usage,
                'reference_only': True, 'replacement_ready': False,
                'reference_mode': 'openapi_trial' if trial_active else 'shadow_validation',
                'trial_authorized': trial_active,
                'replacement_status': replacement_status,
                'expected_market_as_of': formal.get('market_as_of'),
                'market_as_of_verified_groups': 0,
                'valid_semantic_sample_day': False,
                'required_user_options': [] if trial_active else [
                    'upgrade_entitlement', 'retain_legacy_reference',
                    'explicitly_authorize_strategy_redefinition',
                ],
            }
        current = str(payload.get('selection_run_id') or '') == str(formal.get('run_id') or '')
        selection_date = str(formal.get('selection_date') or '').replace('-', '')
        groups = []
        for raw in (payload.get('groups') or [])[:5]:
            if not isinstance(raw, dict):
                continue
            projected = {key: raw.get(key) for key in (
                'name', 'status', 'query_hash', 'requested_at', 'data_as_of',
                'pages_fetched', 'reported_count', 'returned_count',
                'http_status', 'schema_valid', 'chunks_info_present',
                'condition_count', 'max_conditions_ok', 'parsed_conditions_present',
                'parsed_conditions_verified', 'local_conditions_verified',
                'required_numeric_fields', 'sort_verified', 'stock_scope_verified',
                'sort_field_as_of', 'pagination_complete', 'as_of_verified',
                'target_top_n', 'top_n_coverage', 'eligible_top_n_count',
                'financial_periods_verified', 'capital_flow_metric_verified',
                'financial_period_evidence', 'threshold_conditions_verified',
                'yoy_baseline_verified', 'yoy_baseline_evidence',
                'market_as_of_expected', 'market_as_of_verified',
                'condition_evidence', 'query_contract_verified',
                'ranking_verified', 'semantic_verified', 'verification_stage',
                'scope_rejected_sample_count', 'scope_rejection_counts',
                'field_evidence', 'sort_evidence', 'failure_reasons', 'audit_warnings',
                'pick_details',
                'legacy_status', 'overlap_top5_count', 'comparison_available',
            )}
            data_as_of = str(raw.get('data_as_of') or '').replace('-', '')[:8]
            projected['data_as_of_role'] = (
                'previous_trading_day_reference' if data_as_of.isdigit()
                and len(selection_date) == 8 and data_as_of < selection_date else
                'current_trading_day_reference' if data_as_of == selection_date
                and len(selection_date) == 8 else None
            )
            groups.append(projected)
        semantic_verified_groups = (
            int(payload.get('semantic_verified_groups') or 0) if current else 0
        )
        semantic_verified = semantic_verified_groups == len(EXPECTED_WENCAI_STRATEGIES)
        market_as_of_verified_groups = sum(
            bool(row.get('market_as_of_verified')) for row in groups
        )
        effective_replacement_status = (
            str(payload.get('replacement_status') or '') if current else ''
        ) or replacement_status
        return clean_json({
            'status': str(payload.get('status') or 'missing') if current else 'stale',
            'provider': 'iwencai_openapi', 'ready_groups': int(payload.get('ready_groups') or 0) if current else 0,
            'semantic_verified_groups': semantic_verified_groups,
            'expected_market_as_of': payload.get('expected_market_as_of')
                                     or formal.get('market_as_of'),
            'market_as_of_verified_groups': market_as_of_verified_groups,
            'data_groups': int(payload.get('data_groups') or 0) if current else 0,
            'usage': usage,
            'groups': groups, 'as_of': payload.get('executed_at'),
            'sampled_at': payload.get('sampled_at'),
            'sampling_slot': str(payload.get('sampling_slot') or '')[:16],
            'reference_only': True, 'reference_affects_membership': False,
            'replacement_ready': bool(current and payload.get('replacement_ready')
                                      and semantic_verified),
            'reference_mode': 'openapi_trial' if trial_active else 'shadow_validation',
            'trial_authorized': trial_active,
            'replacement_status': effective_replacement_status,
            'valid_semantic_sample_day': bool(
                current and payload.get('valid_semantic_sample_day') and semantic_verified
            ),
            'required_user_options': [] if trial_active else [
                'upgrade_entitlement', 'retain_legacy_reference',
                'explicitly_authorize_strategy_redefinition',
            ],
            'replacement_gates': (
                [gate for gate in (payload.get('replacement_gates') or [])
                 if gate != 'two_full_trading_days'][:8]
                if trial_active else list(payload.get('replacement_gates') or [])[:8]
            ),
        })

    @staticmethod
    def _miaoxiang(selection_value: dict[str, Any], formal: dict[str, Any],
                   job_runs: list[dict[str, Any]], *, now: datetime | None = None) -> dict[str, Any]:
        references = ((selection_value.get('data') or {}).get('references') or {})
        payload = references.get('miaoxiang') or {}
        review = references.get('miaoxiang_review') or {}
        configured = bool(os.getenv('EM_API_KEY', '').strip())
        strategies = payload.get('strategies') or {}
        date = str(formal.get('selection_date') or '')
        latest = next((row for row in job_runs if isinstance(row, dict)
                       and row.get('job_name') == 'mx_selection_review'
                       and str(row.get('started_at') or '')[:10] == date), {})
        before_scheduled_run = bool(
            now and now.date().isoformat() == date
            and (now.hour, now.minute) < (10, 30)
        )
        review_current = bool(date and str(review.get('executed_at') or '')[:10] == date)
        rows = (review.get('rows') or []) if review_current else []
        counts = {'buy': 0, 'watch': 0, 'avoid': 0, 'failed': 0}
        for row in rows[:5]:
            if not isinstance(row, dict):
                continue
            verdict = str(row.get('verdict') or '')
            summary = str(row.get('summary') or '').lstrip()
            if verdict == '✅ 买入':
                counts['buy'] += 1
            elif verdict == '❌ 规避':
                counts['avoid'] += 1
            elif verdict == '诊断失败' or (verdict == '⚠️ 观望' and
                    (summary.startswith("{'error':") or summary.startswith('{"error":'))):
                counts['failed'] += 1
            elif verdict == '⚠️ 观望':
                counts['watch'] += 1
        current = bool(date and str(payload.get('executed_at') or '')[:10] == date)
        ready = sum(row.get('status') == 'ready' for row in strategies.values()
                    if isinstance(row, dict))
        formal_symbols = {str(row.get('symbol') or '') for row in formal.get('formal_top5') or []}
        overlaps = [{
            'name': str(name)[:40],
            'status': str(row.get('status') or 'missing')[:32],
            'count': len(row.get('picks') or []),
            'formal_top5_overlap_count': len(formal_symbols & {
                str(pick.get('symbol') or '') for pick in (row.get('picks') or [])
                if isinstance(pick, dict)
            }),
        } for name, row in list(strategies.items())[:5] if isinstance(row, dict)]
        status = ('credential_missing' if not configured else
                  'pending' if before_scheduled_run and not current else
                  'missing' if not payload else
                  'stale' if not current else
                  'degraded' if payload.get('error') or ready < 5 or not review_current or counts['failed'] else
                  'complete')
        return clean_json({
            'status': status, 'provider': 'eastmoney_miaoxiang',
            'job_status': str(latest.get('status') or 'not_run_today')[:32],
            'scheduled_after': '10:30 Asia/Shanghai',
            'as_of': payload.get('executed_at') if current else None,
            'ready_groups': ready if current else 0, 'expected_groups': 5,
            'diagnosis': counts if current else {'buy': 0, 'watch': 0, 'avoid': 0, 'failed': 0},
            'notification_policy': 'disagreement_only',
            'notification_reason': (
                'awaiting_scheduled_run' if before_scheduled_run and not current else
                'not_run' if not current or not review_current else
                'diagnosis_failed' if counts['failed'] else
                'disagreement_triggered' if counts['avoid'] else
                'no_disagreement_no_push'
            ),
            'strategy_comparison': overlaps if current else [],
            'reference_only': True, 'reference_affects_membership': False,
        })

    @staticmethod
    def _independent(
        selection_value: dict[str, Any],
        expected_market_as_of: str | None = None,
        selection_date: str | None = None,
    ) -> dict[str, Any]:
        data = selection_value.get("data") or {}
        payload = ((data.get("references") or {}).get("independent") or {})
        ready = payload.get("status") == "ready"
        expected = str(expected_market_as_of or "").strip()
        market_as_of = str(payload.get("market_as_of") or "").strip()
        status = "complete" if ready else "missing"
        reason = payload.get("reason")
        warnings: list[str] = []
        if status == "complete" and expected:
            if market_as_of != expected:
                status = "stale"
                reason = reason or "independent result date mismatch"
                warnings.append(
                    f"independent_selection.market_as_of({market_as_of or 'missing'}) != "
                    f"formal_selection_date({expected})"
                )
        strategy_version = str(payload.get("strategy_version") or "") or None
        weights = clean_json(payload.get("weights") or {})
        weight_contract_preserved = all(
            weights.get(name) == expected
            for name, expected in INDEPENDENT_WEIGHT_CONTRACT.items()
        )
        return {
            "status": status,
            "availability": payload.get("status") or "unavailable",
            "reason": reason,
            "strategy_id": payload.get("strategy_id"),
            "strategy_version": strategy_version,
            "strategy_hash": payload.get("strategy_hash"),
            "manifest_id": payload.get("manifest_id"),
            "input_snapshot_id": payload.get("input_snapshot_id"),
            "input_provenance": clean_json(payload.get("input_provenance") or {}),
            "market_as_of": payload.get("market_as_of"),
            "market_as_of_role": "selection_input_market_date",
            "selection_session_date": selection_date,
            "expected_market_as_of": expected,
            "weights": weights,
            "version_compatibility": {
                "current_version": INDEPENDENT_CURRENT_VERSION,
                "previous_version": INDEPENDENT_PREVIOUS_VERSION,
                "status": (
                    "current" if strategy_version == INDEPENDENT_CURRENT_VERSION else
                    "legacy_compatible_read_only" if strategy_version == INDEPENDENT_PREVIOUS_VERSION else
                    "unknown"
                ),
                "weight_contract": dict(INDEPENDENT_WEIGHT_CONTRACT),
                "weight_contract_preserved": weight_contract_preserved,
                "v2_change": "industry_neutral_cross_sectional_comparison",
                "historical_results_rewritten": False,
                "external_overlay_must_match_exact_base_version": True,
                "migration_note": (
                    "Plans must request codex-independent-v2; v1 overlays remain historical only. "
                    "Weights stay 30/25/20/15/10 and no historical ranking is backfilled."
                ),
            },
            "top15": [_candidate(row) for row in (payload.get("top15") or [])][:15],
            "top5": [_candidate(row) for row in (payload.get("top5") or [])][:5],
            "independence_boundary": payload.get("independence_boundary"),
            "comparison": clean_json(data.get("selection_comparison") or {}),
            "warnings": [item[:300] for item in warnings][:10],
        }

    @staticmethod
    def _candidate_follow_up(
        formal: dict[str, Any], quote_rows: list[dict[str, Any]],
        trade_plans: dict[str, dict[str, Any]] | None = None,
        stock_budget: dict[str, Any] | None = None,
        phase: str = "intraday",
    ) -> list[dict[str, Any]]:
        quote_by_symbol = {str(row.get("symbol") or ""): row for row in quote_rows}
        trade_plans = trade_plans or {}
        stock_budget = stock_budget or {}
        result = []
        for candidate in formal.get("formal_top15") or []:
            symbol = str(candidate.get("symbol") or "")
            quote = quote_by_symbol.get(symbol) or {}
            embedded_plan = candidate.get("trade_plan") or {}
            persisted_plan = trade_plans.get(symbol) or {}
            trade_plan = embedded_plan or persisted_plan
            plan_source = (
                "formal_artifact" if embedded_plan else
                "current_intraday_snapshot" if persisted_plan and phase == "intraday" else
                "historical_intraday_reference" if persisted_plan else
                "missing"
            )
            plan_available = bool(trade_plan) and trade_plan.get("available") is not False
            blockers = []
            if formal.get("status") not in {"complete", "success"}:
                blockers.append("formal_selection_not_current")
            if quote.get("freshness") not in {"actionable", "closing_current"}:
                blockers.append("quote_stale_or_missing")
            if not plan_available:
                blockers.append("trade_plan_missing")
            budget_blockers = list(stock_budget.get("buy_side_blockers") or [])
            blockers.extend(item for item in budget_blockers if item not in blockers)
            available_cash = _finite_number(stock_budget.get("available_cash_cny"))
            total_budget = _finite_number(stock_budget.get("total_budget_cny"))
            quote_price = _finite_number(quote.get("price"))
            max_order_value = (
                min(available_cash, total_budget * 0.15, total_budget * 0.10)
                if available_cash is not None and total_budget is not None else None
            )
            max_quantity = None
            if max_order_value is not None and quote_price and quote_price > 0:
                try:
                    from analysis.decision_evaluation import equity_rules

                    rules = equity_rules(symbol)
                    step = int(rules.buy_step) if rules else 100
                    max_quantity = int(max_order_value / quote_price) // step * step
                except Exception:
                    max_quantity = None
            result.append(clean_json({
                "symbol": symbol,
                "name": candidate.get("name"),
                "rank": candidate.get("rank"),
                "status": "blocked" if blockers else "ready",
                "quote_as_of": quote.get("as_of"),
                "quote_freshness": quote.get("freshness") or "stale_or_missing",
                "trade_plan_available": plan_available,
                "trade_plan_source": plan_source,
                "trade_plan": _trade_plan(trade_plan),
                "stock_budget_constraint": {
                    "status": "ready" if not budget_blockers else "blocked",
                    "cash_basis": stock_budget.get("basis"),
                    "available_cash_cny": available_cash,
                    "max_order_value_cny": (
                        round(max_order_value, 2) if max_order_value is not None else None
                    ),
                    "max_quantity_before_fees": max_quantity,
                    "position_limit_pct": 15,
                    "turnover_limit_pct": 10,
                    "preview_only": True,
                },
                "blockers": blockers,
            }))
        return result[:15]

    @staticmethod
    def _next_premarket_check(
        formal: dict[str, Any], independent: dict[str, Any] | None = None,
        target_session_date: str | None = None,
    ) -> dict[str, Any]:
        checks = [
            "refresh_two_source_calendar_consensus",
            "revalidate_formal_selection_freshness",
            "refresh_batch_quotes_and_tradeability",
            "confirm_cash_and_sellable_quantities",
            "rebuild_preview_if_portfolio_watermark_changed",
        ]
        if (independent or {}).get("status") not in {"complete", "success", "missing", "not_applicable"}:
            checks.append("revalidate_independent_selection_freshness")
        return {
            "status": "required" if formal.get("formal_top15") else "missing",
            "target_session_date": target_session_date,
            "date_basis": (
                "two_source_calendar_consensus"
                if target_session_date else
                "next_confirmed_open_date_unavailable"
            ),
            "checks": checks[:10],
            "preview_only": True,
            "auto_execution": False,
        }

    @staticmethod
    def _source_comparison(
        selection_value: dict[str, Any], formal: dict[str, Any],
        independent: dict[str, Any], wencai: dict[str, Any],
    ) -> dict[str, Any]:
        raw = clean_json(
            ((selection_value.get("data") or {}).get("selection_comparison") or {})
        )
        availability = {
            "formal": formal.get("status") in {"complete", "success"}
                      and bool(formal.get("formal_top15")),
            "independent": independent.get("status") in {"complete", "success"},
            "wencai": int(wencai.get("ready_groups") or 0) == len(EXPECTED_WENCAI_STRATEGIES),
        }
        pair_dependencies = {
            "formal_independent": ("formal", "independent"),
            "formal_wencai": ("formal", "wencai"),
            "independent_wencai": ("independent", "wencai"),
        }
        source_sets = {
            "formal": {
                str(row.get("symbol") or "") for row in formal.get("formal_top15") or []
                if row.get("symbol")
            },
            "independent": {
                str(row.get("symbol") or "") for row in independent.get("top15") or []
                if row.get("symbol")
            },
            "wencai": {
                str(row.get("symbol") or "")
                for group in wencai.get("strategies") or []
                for row in group.get("picks") or [] if row.get("symbol")
            },
        }
        for source in REQUIRED_COMPARISON_SOURCES:
            availability[source] = bool(availability[source] and source_sets[source])

        def computed_pair(left_name: str, right_name: str) -> dict[str, Any]:
            left, right = source_sets[left_name], source_sets[right_name]
            return {
                "intersection": sorted(left & right),
                f"{left_name}_only": sorted(left - right),
                f"{right_name}_only": sorted(right - left),
            }

        raw_pairs = raw.get("pairwise") or {}
        pairs = {}
        origins = {}
        for name, required in pair_dependencies.items():
            if not all(availability[source] for source in required):
                continue
            if raw_pairs.get(name):
                pairs[name] = clean_json(raw_pairs[name])
                origins[name] = "selection_artifact"
            else:
                pairs[name] = computed_pair(*required)
                origins[name] = "scheduled_snapshot_same_payload"
        triple = raw.get("triple") if all(availability.values()) else None
        triple_origin = "selection_artifact" if triple else None
        if all(availability.values()) and not triple:
            formal_set = source_sets["formal"]
            independent_set = source_sets["independent"]
            wencai_set = source_sets["wencai"]
            triple = {
                "intersection": sorted(formal_set & independent_set & wencai_set),
                "formal_only": sorted(formal_set - independent_set - wencai_set),
                "independent_only": sorted(independent_set - formal_set - wencai_set),
                "wencai_only": sorted(wencai_set - formal_set - independent_set),
            }
            triple_origin = "scheduled_snapshot_same_payload"
        expected_pairs = [
            name for name, required in pair_dependencies.items()
            if all(availability[source] for source in required)
        ]
        missing_pairs = [name for name in expected_pairs if name not in pairs]
        missing_components = []
        if missing_pairs:
            missing_components.append("pairwise_comparisons")
        if all(availability.values()) and not triple:
            missing_components.append("triple_comparison")
        return clean_json({
            "status": "complete" if not missing_components else "degraded",
            "selection_date": formal.get("selection_date"),
            "availability": availability,
            "unavailable_sources": [name for name, ready in availability.items() if not ready],
            "pairwise": pairs,
            "triple": triple,
            "coverage": {
                "expected_pairwise": expected_pairs,
                "available_pairwise": sorted(pairs),
                "missing_pairwise": missing_pairs,
                "triple_required": all(availability.values()),
                "triple_available": bool(triple),
                "component_origins": origins | ({"triple": triple_origin} if triple_origin else {}),
                "missing_components": missing_components,
            },
            "reference_only": True,
            "formal_membership_unchanged": True,
        })

    @staticmethod
    def _external_research(
        raw: dict[str, Any], *, formal: dict[str, Any], independent: dict[str, Any],
        wencai: dict[str, Any],
    ) -> dict[str, Any]:
        raw = clean_json(raw or {})
        overlay = raw.get("overlay") or {}
        current = bool(
            raw.get("status") == "ready"
            and overlay.get("selection_run_id") == formal.get("run_id")
            and overlay.get("base_strategy_version") == independent.get("strategy_version")
            and overlay.get("base_input_snapshot_id") == independent.get("input_snapshot_id")
        )
        stale_reason_codes = []
        if overlay:
            if raw.get("status") != "ready":
                stale_reason_codes.append("external_research_not_ready")
            if overlay.get("selection_run_id") != formal.get("run_id"):
                stale_reason_codes.append("formal_selection_run_mismatch")
            if overlay.get("base_strategy_version") != independent.get("strategy_version"):
                stale_reason_codes.append("independent_strategy_version_mismatch")
            if overlay.get("base_input_snapshot_id") != independent.get("input_snapshot_id"):
                stale_reason_codes.append("independent_input_snapshot_mismatch")
        historical_top15 = [_candidate(row) | {
            "base_rank": row.get("base_rank"),
            "base_score": row.get("base_score"),
            "event_adjustment": row.get("event_adjustment"),
            "risk_veto": bool(row.get("risk_veto")),
            "final_score": row.get("final_score"),
            "evidence_ids": list(row.get("evidence_ids") or [])[:100],
        } for row in (overlay.get("top15") or [])][:15]
        # Keep only provenance for a stale overlay. Its rankings and overlaps
        # must not be consumable as today's independent research conclusion.
        external_top15 = historical_top15 if current else []
        formal_top5 = {str(row.get("symbol") or "") for row in formal.get("formal_top5") or []}
        independent_top5 = {
            str(row.get("symbol") or "") for row in independent.get("top5") or []
        }
        external_top5 = {str(row.get("symbol") or "") for row in external_top15[:5]}
        wencai_top = {
            str(row.get("symbol") or "")
            for group in wencai.get("strategies") or []
            for row in group.get("picks") or []
        } if int(wencai.get("ready_groups") or 0) == len(EXPECTED_WENCAI_STRATEGIES) else set()
        comparison = {
            "formal_external_top5": sorted(formal_top5 & external_top5),
            "independent_external_top5": sorted(independent_top5 & external_top5),
            "wencai_external_top5": sorted(wencai_top & external_top5) if wencai_top else None,
        } if current else None
        return clean_json({
            "status": "complete" if current else "stale" if overlay else "missing",
            "stale_reason_codes": stale_reason_codes if not current else [],
            "base_strategy_version": overlay.get("base_strategy_version"),
            "expected_base_strategy_version": independent.get("strategy_version"),
            "base_input_snapshot_id": overlay.get("base_input_snapshot_id"),
            "expected_base_input_snapshot_id": independent.get("input_snapshot_id"),
            "channel": raw.get("channel") or "codex-external-independent-v1",
            "overlay_id": overlay.get("overlay_id"),
            "idempotency_key": overlay.get("idempotency_key")
            or (raw.get("idempotency") or {}).get("key"),
            "selection_run_id": overlay.get("selection_run_id"),
            "decision_as_of": overlay.get("decision_as_of"),
            "ranking_locked_at": overlay.get("ranking_locked_at"),
            "market_regime": overlay.get("market_regime") if current else None,
            "historical_top15_count": len(historical_top15) if not current else 0,
            "top15": external_top15,
            "top5": external_top15[:5],
            "evidence": list(raw.get("evidence") or [])[:100] if current else [],
            "news_watchlist": list(raw.get("news_watchlist") or [])[:100] if current else [],
            "tuning_proposals": list(raw.get("tuning_proposals") or [])[:50] if current else [],
            "outcomes": raw.get("outcomes") or {"buckets": []},
            "comparison": comparison,
            "identity_boundary": overlay.get("identity_boundary"),
            "formal_membership_unchanged": True,
            "external_can_create_execution_price": False,
            "human_review_required": True,
            "auto_apply": False,
            "auto_execution": False,
        })

    @staticmethod
    def _holdings_review(
        *, due: bool, trading_day: dict[str, Any], holdings: list[dict[str, Any]],
        quote_rows: list[dict[str, Any]], plans: dict[str, dict[str, Any]],
        pricing_snapshot: dict[str, Any],
    ) -> dict[str, Any]:
        base = {
            "review_date": trading_day.get("date"),
            "pricing_snapshot": pricing_snapshot,
            "purpose": "new_plan_close_reference_check_not_session_trigger_history",
            "session_trigger_history_source": "daily_review",
            "preview_only": True,
            "auto_execution": False,
        }
        if not due:
            return base | {"status": "pending", "rows": []}
        if trading_day.get("confirmed") and not trading_day.get("is_trading_day"):
            return base | {"status": "not_applicable", "rows": []}
        quote_by_symbol = {str(row.get("symbol") or ""): row for row in quote_rows}
        rows = []
        for holding in holdings:
            symbol = str(holding.get("symbol") or holding.get("code") or "")
            quote = quote_by_symbol.get(symbol) or {}
            freshness = str(quote.get("freshness") or "stale_or_missing")
            close_price = (
                _finite_number(quote.get("price"))
                if freshness in {"actionable", "closing_current"} else None
            )
            cost = _finite_number(holding.get("cost_price"))
            pnl = (
                round((close_price - cost) / cost * 100, 2)
                if close_price is not None and cost and cost > 0 else None
            )
            plan = plans.get(symbol) or {}
            rebuild = _plan_rebuild_evidence(plan, str(trading_day.get("date") or ""))
            plan_usable = bool(plan and plan.get("available") is True
                               and rebuild["status"] == "current_close_rebuild")
            stop = _finite_number(plan.get("stop_loss")) if plan_usable else None
            target = _finite_number(plan.get("target_price")) if plan_usable else None
            if close_price is None:
                action, reason, state = "data_insufficient", "当日收盘价不可用", "blocked"
            elif not plan_usable:
                action, reason, state = "data_insufficient", "权威交易计划不可用，暂不给价", "blocked"
            elif stop is not None and close_price <= stop:
                action, reason, state = "sell", "收盘价触及计划止损", "reviewed"
            elif target is not None and close_price >= target:
                action, reason, state = "reduce", "收盘价触及计划第一目标", "reviewed"
            elif str(plan.get("action") or "") in {"sell", "reduce"}:
                action = str(plan.get("action"))
                reason = str(plan.get("reason") or "沿用规则计划的风险动作")[:300]
                state = "reviewed"
            else:
                action, reason, state = "hold", "收盘未触及止损或止盈阈值", "reviewed"
            blockers = []
            if close_price is None:
                blockers.append("closing_quote_unavailable")
            if not plan:
                blockers.append("trade_plan_missing")
            elif plan.get("available") is not True:
                blockers.append("trade_plan_unavailable")
                blockers.extend(code for code in plan.get("blockers") or []
                                if isinstance(code, str) and code.startswith("closing_"))
            elif rebuild["status"] != "current_close_rebuild":
                blockers.extend(rebuild["blockers"])
            rows.append(clean_json({
                "symbol": symbol,
                "name": holding.get("name"),
                "quantity": holding.get("quantity"),
                "cost_price": cost,
                "reference_close": close_price,
                "quote_as_of": quote.get("as_of"),
                "quote_freshness": freshness,
                "holding_pnl_pct": pnl,
                "daily_observation_available": close_price is not None,
                "plan_review_available": close_price is not None and plan_usable,
                "status": "degraded" if blockers else state,
                "action": action,
                "action_cn": {
                    "hold": "不动", "reduce": "减仓", "sell": "卖出",
                    "data_insufficient": "数据不足",
                }[action],
                "reason": reason,
                "stop_loss": stop,
                "target_price": target,
                "blockers": blockers,
            }))
        complete = all(row.get("status") == "reviewed" for row in rows)
        blocked = [row for row in rows if row.get("blockers")]
        return clean_json(base | {
            "status": "complete" if complete else "degraded",
            "count": len(rows),
            "reviewed_count": len(rows) - len(blocked),
            "daily_observed_count": sum(
                row["daily_observation_available"] for row in rows
            ),
            "blocked_count": len(blocked),
            "unusable_trade_plan_symbols": [
                row["symbol"] for row in blocked
                if set(row["blockers"]) & {
                    "trade_plan_missing", "trade_plan_unavailable",
                    "trade_plan_generation_time_missing",
                    "trade_plan_not_rebuilt_after_close",
                    "trade_plan_input_market_date_not_current",
                    "trade_plan_input_provenance_missing",
                }
            ][:20],
            "rows": rows[:100],
            "price_basis": "same_trading_day_close_snapshot",
        })

    @staticmethod
    def _next_session_plan(
        *, due: bool, trading_day: dict[str, Any], formal: dict[str, Any],
        holdings: list[dict[str, Any]], quote_rows: list[dict[str, Any]],
        plans: dict[str, dict[str, Any]], pricing_snapshot: dict[str, Any],
    ) -> dict[str, Any]:
        base = {
            "based_on_session": trading_day.get("date"),
            "pricing_snapshot": pricing_snapshot,
            "target_session_date": trading_day.get("next_confirmed_open_date"),
            "target_date_basis": (
                "two_source_calendar_consensus"
                if trading_day.get("next_confirmed_open_date") else
                "next_confirmed_open_date_unavailable"
            ),
            "preview_only": True,
            "auto_execution": False,
            "execution_preconditions": [
                "refresh_next_session_quotes",
                "confirm_cash_and_sellable_quantities",
                "revalidate_portfolio_watermark",
            ],
        }
        if not due:
            return base | {"status": "pending", "rows": []}
        if trading_day.get("confirmed") and not trading_day.get("is_trading_day"):
            return base | {"status": "not_applicable", "rows": []}
        quote_by_symbol = {str(row.get("symbol") or ""): row for row in quote_rows}
        formal_current = (formal.get("status") in {"complete", "success"}
                          and formal.get("selection_date") == trading_day.get("date"))
        candidates = {str(row.get("symbol") or ""): row
                      for row in (formal.get("formal_top15") or []) if formal_current}
        items: dict[str, dict[str, Any]] = {}
        for holding in holdings:
            symbol = str(holding.get("symbol") or holding.get("code") or "")
            items[symbol] = {
                "symbol": symbol, "name": holding.get("name"),
                "sources": ["holding"], "formal_rank": None,
            }
        for symbol, candidate in candidates.items():
            item = items.setdefault(symbol, {
                "symbol": symbol, "name": candidate.get("name"),
                "sources": [], "formal_rank": candidate.get("rank"),
            })
            item["name"] = item.get("name") or candidate.get("name")
            item["formal_rank"] = candidate.get("rank")
            item["sources"].append("formal_top15")
        rows = []
        for symbol, item in items.items():
            candidate = candidates.get(symbol) or {}
            candidates_for_plan = [plans.get(symbol) or {}, candidate.get("trade_plan") or {}]
            plan = next((item for item in candidates_for_plan
                         if item.get("available") is True and _plan_rebuild_evidence(
                             item, str(trading_day.get("date") or "")
                         )["status"] == "current_close_rebuild"), None)
            plan = plan or candidate.get("trade_plan") or plans.get(symbol) or {}
            plan_usable = bool(plan and plan.get("available") is True)
            rebuild = _plan_rebuild_evidence(plan, str(trading_day.get("date") or ""))
            plan_current = plan_usable and rebuild.get("status") == "current_close_rebuild"
            quote = quote_by_symbol.get(symbol) or {}
            freshness = str(quote.get("freshness") or "stale_or_missing")
            close_price = (
                _finite_number(quote.get("price"))
                if freshness in {"actionable", "closing_current"} else None
            )
            entry_low = _finite_number(plan.get("entry_low")) if plan_current else None
            entry_high = _finite_number(plan.get("entry_high")) if plan_current else None
            blockers = []
            if close_price is None:
                blockers.append("closing_quote_unavailable")
            if not plan:
                blockers.append("trade_plan_missing")
            elif plan.get("available") is not True:
                blockers.append("trade_plan_unavailable")
                blockers.extend(code for code in plan.get("blockers") or []
                                if isinstance(code, str) and code.startswith("closing_"))
            elif rebuild.get("status") != "current_close_rebuild":
                blockers.extend(rebuild.get("blockers") or [])
            rows.append(clean_json(item | {
                "status": "blocked" if blockers else "ready",
                "reference_close": close_price,
                "quote_as_of": quote.get("as_of"),
                "quote_freshness": freshness,
                "buy_zone": (
                    {"low": entry_low, "high": entry_high}
                    if entry_low is not None and entry_high is not None else None
                ),
                "sell_levels": {
                    "stop_loss": _finite_number(plan.get("stop_loss")) if plan_current else None,
                    "first_target": _finite_number(plan.get("target_price")) if plan_current else None,
                    "second_target": _finite_number(plan.get("target_price_2")) if plan_current else None,
                },
                "planned_action": (plan.get("action") or "hold") if plan_current else None,
                "planned_action_cn": (plan.get("action_cn") or "不动") if plan_current else "待核验",
                "plan_reason": str(plan.get("reason") or "")[:300] if plan_current else "",
                "historical_reference_plan": _trade_plan(plan) if plan_usable and not plan_current else None,
                "plan_price_basis": plan.get("price_basis") if plan_usable else None,
                "plan_generated_at": rebuild.get("plan_generated_at") if plan_usable else None,
                "plan_input_market_as_of": (
                    rebuild.get("plan_input_market_as_of") if plan_usable else None
                ),
                "plan_rebuild_status": rebuild.get("status") if plan_usable else "missing",
                "plan_authority": (
                    "next_session_reference" if rebuild.get("status") == "current_close_rebuild"
                    else "historical_reference"
                ) if plan_usable else "none",
                "blockers": blockers,
            }))
        rows.sort(key=lambda row: (
            0 if "holding" in (row.get("sources") or []) else 1,
            int(row.get("formal_rank") or 9999), str(row.get("symbol") or ""),
        ))
        complete = bool(rows) and all(row.get("status") == "ready" for row in rows)
        blocked = [row for row in rows if row.get("blockers")]
        not_rebuilt = [
            row for row in rows if row.get("plan_rebuild_status") == "historical_reference"
        ]
        rebuilt = [
            row for row in rows if row.get("plan_rebuild_status") == "current_close_rebuild"
        ]
        return clean_json(base | {
            "status": "complete" if complete else "degraded" if rows else "missing",
            "count": len(rows),
            "ready_count": len(rows) - len(blocked),
            "blocked_count": len(blocked),
            "current_close_rebuilt_count": len(rebuilt),
            "historical_reference_count": len(not_rebuilt),
            "not_rebuilt_trade_plan_symbols": [row["symbol"] for row in not_rebuilt][:20],
            "unusable_trade_plan_symbols": [
                row["symbol"] for row in blocked
                if set(row["blockers"]) & {
                    "trade_plan_missing", "trade_plan_unavailable",
                    "trade_plan_generation_time_missing",
                    "trade_plan_not_rebuilt_after_close",
                    "trade_plan_input_market_date_not_current",
                    "trade_plan_input_provenance_missing",
                }
            ][:20],
            "rows": rows[:115],
            "price_basis": "same_trading_day_close_plus_persisted_rule_plan",
            "readiness_semantics": (
                "ready_requires_plan_generated_after_close_from_same_session_daily_input"
            ),
        })

    @staticmethod
    def _adjustment_proposals(outcomes: dict[str, Any], strategies: dict[str, Any]) -> dict[str, Any]:
        blocked_strategies = [
            {
                "strategy_id": row.get("strategy_id"),
                "effective_samples": int(row.get("effective_samples") or 0),
                "blocker": row.get("promotion_blocker") or "independent_evidence_insufficient",
            }
            for row in strategies.get("strategies") or []
            if (row.get("promotion_blocker")
                or int(row.get("effective_samples") or 0) < MIN_STRATEGY_FEEDBACK_SAMPLES)
        ]
        proposals = []
        evidence_ready = (
            not blocked_strategies
            and all(item.get("status") == "complete" for item in (outcomes, strategies))
        )
        for row in (outcomes.get("buckets") or []) if evidence_ready else []:
            directional_n = int(row.get("directional_n") or 0)
            factor = float(row.get("performance_factor") or 1.0)
            deviation = abs(factor - 1.0)
            if (row.get("sample_status") != "evaluated"
                    or directional_n < MIN_STRATEGY_FEEDBACK_SAMPLES
                    or deviation + 1e-9 < MIN_PERFORMANCE_FACTOR_DEVIATION):
                continue
            bounded = max(
                1.0 - MAX_STRATEGY_MULTIPLIER_STEP,
                min(1.0 + MAX_STRATEGY_MULTIPLIER_STEP, factor),
            )
            proposals.append({
                "source_type": row.get("bucket"),
                "direction": "upweight" if bounded > 1.0 else "downweight",
                "observed_performance_factor": factor,
                "proposed_multiplier": round(bounded, 4),
                "directional_samples": directional_n,
                "status": "review_required",
                "rationale": "posterior_feedback_crossed_conservative_threshold",
            })
        return clean_json({
            "status": "complete" if all(
                item.get("status") == "complete" for item in (outcomes, strategies)
            ) else "degraded",
            "proposal_count": len(proposals),
            "proposals": proposals[:50],
            "blocked_strategy_count": len(blocked_strategies),
            "blocked_strategies": blocked_strategies[:100],
            "guardrails": {
                "scope": "long_term_strategy_parameters",
                "minimum_directional_samples": MIN_STRATEGY_FEEDBACK_SAMPLES,
                "minimum_performance_factor_deviation": MIN_PERFORMANCE_FACTOR_DEVIATION,
                "maximum_multiplier_step": MAX_STRATEGY_MULTIPLIER_STEP,
                "human_review_required": True,
                "auto_apply": False,
                "evidence_complete_required": True,
            },
        })

    def _post_close_review(
        self, now: datetime, trading_day: dict[str, Any],
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        due = (now.hour, now.minute) >= (POST_CLOSE_REVIEW_HOUR, POST_CLOSE_REVIEW_MINUTE)
        base = {
            "due": due,
            "available_after": "20:45 Asia/Shanghai",
            "review_date": now.date().isoformat(),
            "daily_review_policy": dict(DAILY_REVIEW_POLICY),
        }
        if not due:
            pending = base | {
                "status": "pending",
                "conclusion": "盘后闭环尚未到生成时间。",
                "jobs": [],
                "decision_signal_evidence": {"status": "pending", "buckets": []},
                "selection_strategy_evidence": {"status": "pending", "strategies": []},
            }
            proposals = {
                "status": "pending", "proposal_count": 0, "proposals": [],
                "guardrails": {"human_review_required": True, "auto_apply": False},
            }
            return pending, proposals
        if trading_day.get("confirmed") and not trading_day.get("is_trading_day"):
            closed = base | {
                "status": "not_applicable",
                "conclusion": "已确认非交易日，无当日盘后闭环。",
                "jobs": [],
                "decision_signal_evidence": {"status": "not_applicable", "buckets": []},
                "selection_strategy_evidence": {"status": "not_applicable", "strategies": []},
            }
            proposals = {
                "status": "not_applicable", "proposal_count": 0, "proposals": [],
                "guardrails": {"human_review_required": True, "auto_apply": False},
            }
            return closed, proposals

        today = now.date().isoformat()
        try:
            raw_runs = self.job_runs_reader(limit=200) or []
        except Exception:
            raw_runs = []
        latest_rows: dict[str, dict[str, Any]] = {}
        for row in raw_runs:
            if not isinstance(row, dict):
                continue
            job_name = str(row.get("job_name") or "")
            started = _job_datetime(row.get("started_at") or row.get("finished_at"))
            if (job_name not in (*POST_CLOSE_JOBS, "research_data_sync")
                    or not started or started.date().isoformat() != today
                    or started > now):
                continue
            prior = latest_rows.get(job_name) or {}
            stamp = _job_datetime(row.get("finished_at")) or started
            prior_stamp = _job_datetime(prior.get("finished_at") or prior.get("started_at"))
            if not prior_stamp or stamp >= prior_stamp:
                latest_rows[job_name] = row
        latest = {name: _job_run(row) for name, row in latest_rows.items()}
        jobs = [latest.get(name) or {"job_name": name, "status": "missing"}
                for name in POST_CLOSE_JOBS]

        try:
            outcomes = _outcome_evidence(
                self.outcome_stats_reader(
                    dimension="source_type", days=180, ensure_tables=False,
                )
            )
        except Exception:
            outcomes = {"status": "missing", "dimension": "source_type", "buckets": []}
        try:
            strategy_values = []
            for horizon in REQUIRED_STRATEGY_HORIZONS:
                try:
                    value = self.strategy_evidence_reader(
                        horizon_days=horizon, lookback_days=180,
                    )
                except Exception:
                    value = {"status": "missing", "strategies": []}
                if isinstance(value, dict):
                    value = dict(value)
                    value["_requested_horizon_days"] = horizon
                strategy_values.append(value)
            strategies = _strategy_evidence(strategy_values)
        except Exception:
            strategies = {"status": "missing", "strategies": []}
        proposals = self._adjustment_proposals(outcomes, strategies)

        jobs_complete = all(
            row.get("status") in {"success", "not_applicable"} for row in jobs
        )
        evidence_complete = all(
            section.get("status") == "complete" for section in (outcomes, strategies)
        )
        status = "complete" if (
            jobs_complete and evidence_complete and trading_day.get("confirmed")
        ) else "degraded"
        evaluated = sum(
            1 for row in outcomes.get("buckets") or []
            if row.get("sample_status") == "evaluated"
        )
        conclusion = (
            f"盘后闭环完成：后验有效分桶 {evaluated} 个，"
            f"长期参数调整建议 {proposals.get('proposal_count') or 0} 项，均需人工审核；"
            "每日选股和操作计划按当日证据另行复盘。"
            if status == "complete" else
            "盘后闭环不完整：按当日已有有效数据逐项复盘和调整建议；"
            "缺失输入仅限制相关项目，长期参数另按后验门槛审核。"
        )
        review = base | {
            "status": status,
            "research_sync_primary": latest.get("research_data_sync") or {
                "job_name": "research_data_sync", "status": "missing",
            },
            "conclusion": conclusion,
            "jobs": jobs,
            "closing_trade_plans_job": latest.get("closing_trade_plans") or {
                "job_name": "closing_trade_plans", "status": "missing",
                "terminal_verified": False,
            },
            "decision_signal_evidence": outcomes,
            "selection_strategy_evidence": strategies,
        }
        if status != "complete":
            proposals["status"] = "degraded"
        return clean_json(review), clean_json(proposals)

    def read(self, *, owner_id: str) -> dict[str, Any]:
        if not owner_id:
            raise PermissionError("portfolio_scope_required")
        try:
            self._dependencies()
        except Exception:
            snapshot = {
                "schema_version": "scheduled-agent-snapshot-v1",
                "status": "missing",
                "trading_day": self._missing(
                    "runtime_configuration_missing",
                    "Run this read through configured Foliant Agent HTTP; do not use a local empty database.",
                ),
                "cockpit": {"status": "missing"},
                "formal_selection": {"status": "missing", "formal_top15": [], "formal_top5": []},
                "independent_selection": {"status": "missing", "top15": [], "top5": []},
                "wencai_reference": {"status": "missing", "reference_only": True, "strategies": []},
                "iwencai_openapi_shadow": {"status": "missing", "reference_only": True,
                                            "replacement_ready": False,
                                            "replacement_status": (
                                                "trial_active_semantic_unverified"
                                                if os.getenv("WENCAI_REFERENCE_SOURCE", "legacy").strip().lower()
                                                == "openapi_trial" else
                                                "entitlement_or_semantic_blocked"
                                            ),
                                            "valid_semantic_sample_day": False, "groups": []},
                "miaoxiang_reference": {"status": "missing", "reference_only": True,
                                         "strategy_comparison": []},
                "external_independent_research": {
                    "status": "missing", "channel": "codex-external-independent-v1",
                    "top15": [], "top5": [], "news_watchlist": [],
                    "tuning_proposals": [], "auto_apply": False, "auto_execution": False,
                },
                "holdings": {"status": "missing", "rows": []},
                "portfolio_industry": {"status": "missing", "rows": [], "industry_coverage_gate": False},
                "trade_plans": {
                    "status": "missing", "formal": [], "portfolio_risk": {},
                    "formal_candidate_follow_up": [], "next_premarket_check": {"status": "missing"},
                },
                "quotes": {"status": "missing", "rows": []},
                "post_close_review": {"status": "missing", "jobs": []},
                "holdings_review": {"status": "missing", "rows": []},
                "next_session_plan": {"status": "missing", "rows": []},
                "source_comparison": {"status": "missing", "pairwise": {}},
                "strategy_adjustment_proposals": {
                    "status": "missing", "proposal_count": 0, "proposals": [],
                    "guardrails": {"human_review_required": True, "auto_apply": False},
                },
                "as_of": {"captured_at": self.clock().isoformat(timespec="seconds")},
                "quality": {"status": "missing", "error_code": "runtime_configuration_missing"},
            }
            return tool_result(
                summary="Scheduled snapshot is unavailable because the Foliant runtime is not configured.",
                resource_uri="shadow://foliant/reports/scheduled-snapshot-missing",
                status="missing",
                provenance_value=provenance(run_id="scheduled-snapshot-missing"),
                warnings=["runtime configuration is missing"], data=snapshot,
                model_payload=snapshot,
            )

        now = self.clock()
        zone = ZoneInfo("Asia/Shanghai")
        now = now.replace(tzinfo=zone) if now.tzinfo is None else now.astimezone(zone)
        today = now.date().isoformat()
        trading_day = self._trading_day(today)
        phase = _report_phase(now, trading_day)
        cockpit = self._cockpit()
        cockpit["raw_status"] = cockpit.get("status")
        try:
            selection_value = self.selection_reader() or {}
        except Exception:
            selection_value = {"status": "missing", "data": None, "warnings": []}
        formal = self._formal(selection_value, trading_day)
        wencai = self._wencai(selection_value)
        openapi_shadow = self._iwencai_openapi_shadow(selection_value, formal)
        try:
            mx_runs = self.job_runs_reader(limit=200) or []
        except Exception:
            mx_runs = []
        miaoxiang = self._miaoxiang(selection_value, formal, mx_runs, now=now)
        independent = self._independent(
            selection_value, expected_market_as_of=formal.get("market_as_of"),
            selection_date=formal.get("selection_date"),
        )
        source_comparison = self._source_comparison(
            selection_value, formal, independent, wencai,
        )
        try:
            external_raw = self.external_research_reader() or {}
        except Exception:
            external_raw = {"status": "missing"}
        external_research = self._external_research(
            external_raw, formal=formal, independent=independent, wencai=wencai,
        )
        source_comparison["availability"]["external_independent"] = (
            external_research.get("status") == "complete"
        )
        if not source_comparison["availability"]["external_independent"]:
            unavailable = source_comparison.get("unavailable_sources") or []
            if "external_independent" not in unavailable:
                unavailable.append("external_independent")
            source_comparison["unavailable_sources"] = unavailable
        source_comparison["external_top5"] = (
            external_research.get("comparison")
            if external_research.get("status") == "complete" else None
        )

        try:
            context = self.context_reader() or {"holdings": [], "watermark": ""}
            holding_rows = [_holding(row) for row in (context.get("holdings") or [])
                            if float(row.get("quantity") or 0) > 0]
            holdings = {
                "status": "complete", "portfolio_ref": "primary",
                "count": len(holding_rows), "rows": holding_rows[:100],
                "as_of": now.isoformat(timespec="seconds"),
                "authoritative_source": "portfolio_db.action_preview_context",
            }
        except Exception:
            context = None
            holding_rows = []
            holdings = self._missing(
                "portfolio_unavailable", "Verify the portfolio-primary grant and PostgreSQL runtime.",
            ) | {"rows": []}

        try:
            capsule = self.capsule_reader()
        except Exception:
            capsule = None

        quote_sources = {
            "holdings": _source_symbols(holding_rows),
            "formal_top15": _source_symbols(formal.get("formal_top15") or []),
            "independent_top15": _source_symbols(independent.get("top15") or []),
            "external_overlay_top15": _source_symbols(
                external_research.get("top15") or []
                if external_research.get("status") == "complete" else []
            ),
        }
        extra = sorted({
            symbol for source in quote_sources.values() for symbol in source
        })
        symbols = account_quote_symbols(capsule or {}, holding_rows, extra_symbols=extra)
        raw_quotes: dict[str, Any] = {}
        quote_state = "complete"
        if symbols:
            try:
                raw_quotes = self.quote_loader(symbols) or {}
                if len(raw_quotes) < len(symbols):
                    quote_state = "degraded"
            except Exception:
                quote_state = "missing"
        pricing_at = self.clock()
        if pricing_at.tzinfo is None:
            pricing_at = pricing_at.replace(tzinfo=ZoneInfo("Asia/Shanghai"))
        pricing_at = pricing_at.astimezone(ZoneInfo("Asia/Shanghai"))
        quote_rows = [_quote(symbol, raw_quotes.get(symbol)) for symbol in symbols]
        quote_mode = (
            "post_close"
            if trading_day.get("confirmed") and trading_day.get("is_trading_day")
            and (now.hour, now.minute) >= (15, 0)
            else "intraday"
        )
        try:
            from jobs.intraday_decision_monitor import assess_quotes

            quote_quality = assess_quotes(
                [{"symbol": symbol} for symbol in symbols], raw_quotes, pricing_at,
                mode=quote_mode,
            )
            by_symbol = quote_quality.get("items") or {}
            for row in quote_rows:
                assessed = by_symbol.get(row["symbol"]) or {}
                row["as_of"] = assessed.get("quote_as_of") or row.get("as_of")
                row["freshness"] = assessed.get("freshness") or "stale_or_missing"
            quote_state = quote_quality.get("status") or quote_state
        except Exception:
            quote_quality = {}
        quotes = {
            "status": quote_state,
            "requested_count": len(symbols),
            "available_count": sum(1 for row in quote_rows if row.get("price") is not None),
            "batch_count": 1 if symbols else 0,
            "rows": quote_rows[:150],
            "as_of": max((str(row.get("as_of") or "") for row in quote_rows), default="") or None,
            "missing_by_asset_type": quote_quality.get("missing_by_asset_type") or {},
            "unsupported_asset_symbols": quote_quality.get("unsupported_asset_symbols") or [],
        }
        quotes["missing_symbols"] = [
            row["symbol"] for row in quote_rows if row.get("price") is None
        ]
        quotes["missing_count"] = len(quotes["missing_symbols"])
        from application.market_risk_notice import current_indices
        market_risk = (current_indices(pricing_at, self.market_loader,
                                      post_close=quote_mode == "post_close")
                       if self.market_loader is not None or not self._quote_loader_injected
                       else {"status": "unavailable", "rows": []})
        market_risk_reference = {}
        if self.market_reference_loader is not None or not self._quote_loader_injected:
            try:
                if self.market_reference_loader is not None:
                    market_risk_reference = self.market_reference_loader() or {}
                else:
                    from jobs.jobs_hub import get_indicator_snapshot
                    market_risk_reference = (
                        get_indicator_snapshot("_scheduled_market_risk_reference") or {})
            except Exception:
                pass
        quote_by_symbol = {row["symbol"]: row for row in quote_rows}
        quotes["source_coverage"] = {
            source: _source_quote_coverage(source_symbols, quote_by_symbol)
            for source, source_symbols in quote_sources.items()
        }
        independent_missing = (
            quotes["source_coverage"]["independent_top15"]["missing_symbols"]
        )
        external_missing = (
            quotes["source_coverage"]["external_overlay_top15"]["missing_symbols"]
        )
        external_research["quote_coverage"] = (
            quotes["source_coverage"]["external_overlay_top15"]
        )
        external_current = external_research.get("status") == "complete"
        external_research["pricing_guard"] = {
            "status": (
                "not_applicable" if not external_current else
                "blocked" if independent_missing or external_missing else "research_only"
            ),
            "ranking_preserved": external_current,
            "execution_price_available": False,
            "missing_symbols": (
                sorted(set(independent_missing) | set(external_missing))
                if external_current else []
            ),
            "blockers": (
                ["external_overlay_not_current"] if not external_current else
                ["independent_or_external_quote_coverage_incomplete"]
                if independent_missing or external_missing else
                ["external_channel_has_no_execution_price_authority"]
            ),
        }
        cockpit["optional_provider_degradations"] = (
            _optional_quote_provider_degradations(cockpit, quotes)
        )
        _project_expected_post_close_gate_expiry(cockpit, phase, today)
        cockpit["phase_quality_status"] = _cockpit_quality_for_phase(
            cockpit, phase, quotes,
        )
        if cockpit["phase_quality_status"] != cockpit.get("status"):
            reasons = set(cockpit.get("degradation_reasons") or [])
            expected = (
                ["auxiliary_quote_provider_failed_with_complete_fallback"]
                if reasons == {"optional_quote_provider_degraded"} else
                ["intraday_market_add_signal_expired_after_close"]
            )
            cockpit["expected_phase_degradations"] = list(dict.fromkeys(
                (cockpit.get("expected_phase_degradations") or []) + expected
            ))

        try:
            cash_fact = self.cash_reader() or {}
        except Exception:
            cash_fact = {"status": "missing", "reason": "cash_reader_unavailable"}
        try:
            security_metadata = self.security_metadata_reader(today) or {}
        except Exception:
            security_metadata = {
                "stock_symbols": set(), "fund_symbols": set(),
                "sources": [], "errors": ["security_metadata_reader_unavailable"],
            }
        stock_budget = derive_stock_budget(
            holding_rows, quote_rows, security_metadata,
        )
        classifications = stock_budget.get("classifications") or {}
        for row in holding_rows:
            row["asset_class"] = classifications.get(str(row.get("symbol") or "").zfill(6),
                                                      "unknown")
        portfolio_industry = classify_holdings(
            holding_rows, stock_budget.get("classifications") or {}, as_of=now.isoformat(),
            expected_market_date=(
                trading_day.get("latest_confirmed_open_date") or today
            ),
            history_loader=self.peer_history_loader,
            allow_prior_close=phase in {"intraday", "post_close_pending"},
        )
        available_cash = stock_budget.get("available_cash_cny")
        preview_context = context
        if context is not None and stock_budget.get("status") == "complete":
            classifications = stock_budget.get("classifications") or {}
            preview_context = {
                **context,
                "holdings": [
                    row for row in (context.get("holdings") or [])
                    if classifications.get(
                        str(row.get("code") or row.get("symbol") or "").zfill(6)
                    ) == "stock"
                ],
            }

        if context is None:
            account_plan = {"status": "missing", "preview_only": True,
                            "error_code": "portfolio_unavailable"}
        elif not capsule:
            account_plan = {"status": "missing", "preview_only": True,
                            "error_code": "formal_capsule_missing"}
        else:
            try:
                refreshed = self.context_reader() or {}
                if refreshed.get("watermark") != context.get("watermark"):
                    account_plan = {"status": "stale", "preview_only": True,
                                    "error_code": "holdings_changed_during_preview",
                                    "alternatives": []}
                else:
                    account_plan = build_account_preview(
                        owner_id=owner_id, capsule=capsule, context=preview_context,
                        raw_quotes=raw_quotes, available_cash=available_cash,
                        allow_add=False, now=pricing_at,
                        cash_basis=(
                            STOCK_BUDGET_BASIS if available_cash is not None else None
                        ),
                        quote_ttl_seconds=int(
                            float(quote_quality.get("stale_minutes") or 8) * 60
                        ),
                        quote_freshness_by_symbol={
                            row["symbol"]: row.get("freshness") for row in quote_rows
                        },
                        pricing_mode=quote_mode,
                    )
            except Exception:
                account_plan = {"status": "degraded", "preview_only": True,
                                "error_code": "portfolio_risk_unavailable"}

        pricing_snapshot = (
            account_plan.get("pricing_snapshot")
            if isinstance(account_plan, dict) else None
        ) or {}
        quotes["snapshot_id"] = pricing_snapshot.get("snapshot_id")
        quotes["oldest_usable_as_of"] = quote_quality.get("quote_as_of")
        quotes["quote_ttl_seconds"] = pricing_snapshot.get("quote_ttl_seconds")
        quotes["latest_as_of"] = quotes.get("as_of")
        quotes["as_of"] = pricing_snapshot.get("oldest_as_of") or quotes.get("as_of")
        quotes["captured_at"] = pricing_at.isoformat(timespec="seconds")
        closing_pricing_snapshot = clean_json({
            "snapshot_id": quotes.get("snapshot_id"),
            "as_of": quotes.get("as_of"),
            "latest_as_of": quotes.get("latest_as_of"),
            "captured_at": quotes.get("captured_at"),
            "mode": quote_mode,
        })

        try:
            intraday_value = self.intraday_reader() or {}
            intraday = intraday_value.get("data") or {}
        except Exception:
            intraday = {}
        intraday_quote_binding = "persisted_reference"
        if (phase == "intraday" and context is not None
                and formal.get("status") == "complete"
                and formal.get("selection_date") == today
                and quote_quality.get("status") in {"complete", "success"}
                and account_plan.get("status") not in {"missing", "stale"}):
            projected_intraday = self._project_intraday_from_loaded_facts(
                now=pricing_at, context=context, raw_quotes=raw_quotes, previous=intraday,
            )
            if (projected_intraday.get("trade_date") == today
                    and projected_intraday.get("status") not in {"error", "skipped"}
                    and str(projected_intraday.get("selection_run_id") or "")
                    == str(formal.get("run_id") or "")):
                intraday = projected_intraday
                intraday_quote_binding = "same_snapshot_quote_batch"
        monitor_market = intraday.get("market_risk_state") or {}
        if (monitor_market.get("trade_date") == today
                and monitor_market.get("accepted_indices")
                and str(monitor_market.get("accepted_at") or "") >
                    str(market_risk_reference.get("accepted_at") or "")):
            market_risk_reference = {
                "trade_date": today, "indices": monitor_market["accepted_indices"],
                "level": monitor_market.get("accepted_level"),
                "accepted_at": monitor_market.get("accepted_at"),
            }
        plan_run_matches = bool(
            formal.get("status") == "complete"
            and formal.get("selection_date") == today
            and formal.get("run_id")
            and str(intraday.get("selection_run_id") or "") == str(formal.get("run_id"))
        )
        persisted_plans = (intraday.get("plans") or {}) if plan_run_matches else {}
        review_plans = {
            str(symbol): (dict(plan) | {
                "_snapshot_generated_at": intraday.get("generated_at"),
            }) for symbol, plan in persisted_plans.items()
            if isinstance(plan, dict)
        }
        for candidate in formal.get("formal_top15") or []:
            symbol = str(candidate.get("symbol") or "")
            if (formal.get("status") in {"complete", "success"}
                    and formal.get("selection_date") == today
                    and isinstance(candidate.get("trade_plan"), dict)):
                review_plans[symbol] = dict(candidate["trade_plan"])
        formal_plans = [
            {"symbol": row.get("symbol"),
             "trade_plan": row.get("trade_plan") or persisted_plans.get(row.get("symbol"))}
            for row in formal.get("formal_top15") or []
            if row.get("trade_plan") or persisted_plans.get(row.get("symbol"))
        ]
        plan_projection = _action_plan(account_plan)
        critical_projection = (
            intraday.get("critical_notification_policy") or {}
            if phase == "intraday" and intraday_quote_binding == "same_snapshot_quote_batch"
            else {}
        )
        critical_input_gaps = (
            _critical_input_gaps(intraday.get("holdings"), pricing_at)
            if critical_projection else {}
        )
        critical_alert_blockers = [
            key for key, count in critical_input_gaps.items() if count
        ]
        if not critical_projection or critical_projection.get("delivery_gate") != "ready":
            critical_alert_blockers.insert(0, "critical_notification_policy_unverified")
        raw_plan_blockers = list(plan_projection.get("blockers") or [])
        buy_blockers = [item for item in raw_plan_blockers if item == "cash_unknown"]
        operational_blockers = [item for item in raw_plan_blockers if item != "cash_unknown"]
        plan_projection["blockers"] = operational_blockers
        plan_projection["blocker_scope"] = "portfolio_risk_preview_only"
        plan_projection["buy_blockers"] = buy_blockers
        plan_projection["sell_blockers"] = list(dict.fromkeys(
            operational_blockers + critical_alert_blockers
        ))
        plan_projection["critical_alert_gate"] = (
            critical_projection.get("delivery_gate") or "unverified"
        )
        plan_projection["critical_alert_blockers"] = critical_alert_blockers
        plan_projection["critical_input_gap_counts"] = critical_input_gaps
        plan_state = str(plan_projection.get("status") or "complete")
        if plan_projection.get("error_code") or operational_blockers:
            plan_state = "degraded" if plan_state not in {"missing", "stale"} else plan_state
        risk_snapshot_state = str(
            (plan_projection.get("risk_snapshot") or {}).get("status") or "missing"
        )
        pricing_state = str(quote_quality.get("status") or quote_state)
        fixed_budget_plan_complete = bool(
            stock_budget.get("status") == "complete"
            and available_cash is not None
            and plan_state == "complete"
            and not operational_blockers
            and not plan_projection.get("error_code")
            and not (plan_projection.get("missing_information") or [])
            and risk_snapshot_state == "complete"
            and pricing_state in {"complete", "success"}
        )
        intraday_actions_current = intraday_quote_binding == "same_snapshot_quote_batch"
        if phase == "closed_day":
            trade_plan_state = "not_applicable"
        elif phase == "intraday":
            trade_plan_state = (
                plan_state if plan_state in {"missing", "stale"} else
                "complete" if plan_state == "complete"
                and (intraday_actions_current or fixed_budget_plan_complete) else
                "degraded"
            )
        else:
            trade_plan_state = "pending"
        candidate_follow_up = self._candidate_follow_up(
            formal, quote_rows, trade_plans=review_plans,
            stock_budget=stock_budget, phase=phase,
        )
        trade_plans = {
            "status": trade_plan_state,
            "status_basis": (
                "confirmed_non_trading_day"
                if phase == "closed_day" else
                "current_intraday_actions"
                if trade_plan_state == "complete" and intraday_actions_current else
                "fixed_stock_budget_risk_and_pricing_complete"
                if trade_plan_state == "complete" and fixed_budget_plan_complete else
                "required_trade_plan_input_incomplete"
                if trade_plan_state != "pending" else "phase_pending"
            ),
            "optional_degradations": (
                [{
                    "code": "holding_actions_not_bound_to_current_quotes",
                    "affects_snapshot_quality": False,
                }]
                if phase == "intraday" and not intraday_actions_current else []
            ),
            "phase": phase,
            "formal": formal_plans[:15],
            "formal_candidate_follow_up": candidate_follow_up,
            "next_premarket_check": self._next_premarket_check(
                formal, independent=independent,
                target_session_date=trading_day.get("next_confirmed_open_date"),
            ),
            "portfolio_risk": plan_projection,
            # After the close these are stale intraday decisions, not the
            # current holding review. Omit their bulky rows; the dedicated
            # holdings_review and next_session_plan carry post-close evidence.
            "holding_actions": (
                clean_json(intraday.get("holdings") or [])[:100]
                if phase == "intraday" else []
            ),
            "holding_actions_omitted_count": (
                min(100, len(intraday.get("holdings") or []))
                if phase != "intraday" else 0
            ),
            "portfolio_action_guard": clean_json(
                intraday.get("portfolio_action_guard") or {}
            ),
            "holding_actions_authority": {
                "status": (
                    "current" if phase == "intraday"
                    and intraday_quote_binding == "same_snapshot_quote_batch" else
                    "stale_or_missing" if phase == "intraday" else
                    "historical_reference"
                ),
                "as_of": intraday.get("generated_at"),
                "quote_binding": intraday_quote_binding,
                "pricing_snapshot_id": quotes.get("snapshot_id"),
                "reason": (
                    "same_request_quotes_then_intraday_decisions"
                    if phase == "intraday"
                    and intraday_quote_binding == "same_snapshot_quote_batch" else
                    "persisted_intraday_decisions_not_bound_to_current_quotes"
                    if phase == "intraday" else
                    "intraday_decisions_are_not_authoritative_after_close"
                ),
                "scope": "same_batch_research_decisions_only",
                "critical_alert_gate": plan_projection["critical_alert_gate"],
                "critical_alert_blockers": critical_alert_blockers,
            },
            "intraday_as_of": intraday.get("generated_at"),
            "intraday_plan_binding": {
                "status": (
                    "current" if plan_run_matches and phase == "intraday" else
                    "historical_reference" if plan_run_matches else "stale_or_missing"
                ),
                "selection_run_id": intraday.get("selection_run_id"),
                "expected_run_id": formal.get("run_id"),
                "quote_binding": intraday_quote_binding,
                "pricing_snapshot_id": quotes.get("snapshot_id"),
            },
            "cash_policy": {
                "cash_basis": STOCK_BUDGET_BASIS,
                "cash_status": stock_budget.get("status") or "blocked",
                "cash_as_of": stock_budget.get("as_of"),
                "stock_budget": stock_budget,
                "new_or_add_positions_allowed": False,
                "conservative_reductions_allowed": True,
                "buy_side": {
                    "status": "preview_only" if available_cash is not None else "blocked",
                    "blockers": list(stock_budget.get("buy_side_blockers") or []),
                },
                "sell_side": {
                    "status": "available",
                    "blockers": operational_blockers,
                    "scope": "conservative_reduction_preview_only",
                    "critical_alert_gate": plan_projection["critical_alert_gate"],
                    "critical_alert_blockers": critical_alert_blockers,
                },
                "affects_snapshot_quality": False,
                "broker_cash_source": "unavailable",
                "broker_cash_balance": False,
                "legacy_cash_fact": {
                    "status": cash_fact.get("status") or "missing",
                    "role": "non_blocking_metadata",
                    "affects_snapshot_quality": False,
                },
                "user_declared_total_budget_cny": stock_budget.get("total_budget_cny"),
                "reason": (
                    "scheduled_preview_never_enables_additions"
                    if available_cash is not None else
                    "cash_unknown_blocks_additions_but_not_risk_reduction_preview"
                ),
            },
            "decision_boundary": {
                "status": (
                    "pricing_only"
                    if cockpit.get("blocking_dimensions") else "preview_only"
                ),
                "blocking_dimensions": [
                    row.get("dimension")
                    for row in cockpit.get("blocking_dimensions") or []
                ],
                "blocked_actions": sorted({
                    action
                    for row in cockpit.get("blocking_dimensions") or []
                    for action in (row.get("affected_decisions") or [])
                }),
                "auto_execution": False,
            },
            "source_contracts": {
                "position_truth": {
                    "source": "portfolio_db.action_preview_context",
                    "authoritative_for": "holdings_and_portfolio_watermark",
                },
                "portfolio_snapshot": {
                    "source": "portfolio.portfolio_snapshot",
                    "authoritative_for": "historical_portfolio_nav",
                    "invoked": False,
                },
                "position_guardian": {
                    "source": "portfolio.position_guardian",
                    "authoritative_for": "add_trigger_review",
                    "invoked": False,
                },
                "exit_advisor": {
                    "source": "portfolio.exit_advisor",
                    "authoritative_for": "exit_priority_review",
                    "invoked": False,
                },
                "current_holding_actions": {
                    "source": (
                        "jobs.intraday_decision_monitor.same_quote_batch_projection"
                        if intraday_quote_binding == "same_snapshot_quote_batch" else
                        "jobs.intraday_decision_monitor.latest_snapshot"
                    ),
                    "authoritative_for": (
                        "current_read_only_intraday_decisions"
                        if intraday_quote_binding == "same_snapshot_quote_batch" else
                        "persisted_intraday_reference"
                    ),
                    "quote_binding": intraday_quote_binding,
                },
                "cash_balance": {
                    "source": "application.stock_budget.derive_stock_budget",
                    "authoritative_for": "stock_budget_available_cash_preview_only",
                    "basis": STOCK_BUDGET_BASIS,
                    "status": stock_budget.get("status") or "blocked",
                    "broker_cash_balance": False,
                    "legacy_confirmed_cash_fact_status": cash_fact.get("status") or "missing",
                    "legacy_confirmed_cash_fact_role": "non_blocking_metadata",
                    "legacy_confirmed_cash_fact_affects_snapshot_quality": False,
                },
            },
            "preview_only": True,
            "auto_execution": False,
            "pricing_status": pricing_state,
            "pricing_context": quote_quality.get("mode") or "intraday",
            "current_authority": (
                "intraday_rule_plan" if phase == "intraday" and intraday_actions_current else
                "fixed_budget_preview" if phase == "intraday" and fixed_budget_plan_complete else
                "none_unverified_intraday" if phase == "intraday" else
                "none_non_trading_day" if phase == "closed_day" else
                "pending_post_close_review"
            ),
        }

        post_close_review, adjustment_proposals = self._post_close_review(now, trading_day)
        daily_review = build_daily_review(
            now=pricing_at, trading_day=trading_day, holdings=holding_rows,
            quotes=quote_rows, formal=formal, previous=intraday,
            holdings_available=holdings.get("status") == "complete",
        )
        review_due = bool(post_close_review.get("due"))
        next_plans = dict(review_plans)
        closing_binding = "not_due"
        if review_due:
            try:
                closing = self.closing_plan_reader() or {}
            except Exception:
                closing = {}
            if not isinstance(closing, dict):
                closing = {}
            closing_binding = "missing_or_mismatched"
            closing_holdings_match = bool(
                holding_rows and closing.get("pool_scope") == "holdings_only"
                and closing.get("holdings_fingerprint") == holdings_fingerprint(holding_rows)
            )
            closing_selection_match = bool(formal.get("run_id")
                and closing.get("selection_run_id") == formal["run_id"])
            if (closing.get("schema_version") == "closing-trade-plans-v1"
                    and closing.get("trade_date") == today
                    and isinstance(closing.get("plans"), dict)
                    and (closing_selection_match or closing_holdings_match)):
                holding_symbols = _source_symbols(holding_rows)
                next_plans.update({symbol: plan for symbol, plan in (closing.get("plans") or {}).items()
                                   if isinstance(plan, dict)
                                   and (closing_selection_match or symbol in holding_symbols)})
                closing_binding = ("same_session_and_selection" if closing_selection_match
                                   else "same_session_and_holdings")
                # Positions recorded after the 20:20 batch are absent from its
                # immutable pool. Rebuild only those positions from local cached
                # bars; the builder rejects prior-day bars and pre-close caches.
                missing_holdings = [row for row in holding_rows
                                    if str(row.get("symbol") or row.get("code") or "")
                                    not in closing["plans"]]
                if missing_holdings:
                    try:
                        from jobs.closing_trade_plans import build_closing_plans
                        late = build_closing_plans(
                            formal={"run_id": formal.get("run_id"), "selection_date": today},
                            holdings=missing_holdings, now=now,
                            budget_seconds=10,
                        )
                        next_plans.update(late.get("plans") or {})
                    except Exception:
                        pass
        holdings_review = self._holdings_review(
            due=review_due, trading_day=trading_day, holdings=holding_rows,
            quote_rows=quote_rows, plans=next_plans,
            pricing_snapshot=closing_pricing_snapshot,
        )
        next_session_plan = self._next_session_plan(
            due=review_due, trading_day=trading_day, formal=formal,
            holdings=holding_rows, quote_rows=quote_rows, plans=next_plans,
            pricing_snapshot=closing_pricing_snapshot,
        )
        next_session_plan["closing_plan_binding"] = closing_binding
        post_close_review["holdings_review_status"] = holdings_review.get("status")
        post_close_review["daily_observed_holding_count"] = holdings_review.get(
            "daily_observed_count", 0,
        )
        post_close_review["next_session_plan_status"] = next_session_plan.get("status")
        post_close_review["source_comparison_status"] = source_comparison.get("status")
        if phase == "post_close_review":
            trade_plans["status"] = next_session_plan.get("status") or "degraded"
            trade_plans["status_basis"] = (
                "next_session_plan_complete" if trade_plans["status"] == "complete"
                else "next_session_plan_incomplete"
            )
            trade_plans["current_authority"] = "next_session_plan"
            trade_plans["post_close_blocked_count"] = next_session_plan.get("blocked_count", 0)
            trade_plans["post_close_unusable_trade_plan_symbols"] = (
                next_session_plan.get("unusable_trade_plan_symbols") or []
            )[:20]

        section_status = {
            "trading_day": trading_day.get("status"),
            "cockpit": cockpit.get("phase_quality_status") or cockpit.get("status"),
            "formal_selection": formal.get("status"),
            "independent_selection": independent.get("status"),
            "wencai_reference": wencai.get("status"),
            "iwencai_openapi_shadow": openapi_shadow.get("status"),
            "miaoxiang_reference": miaoxiang.get("status"),
            "external_independent_research": external_research.get("status"),
            "holdings": holdings.get("status"),
            "trade_plans": trade_plans.get("status"),
            "quotes": quotes.get("status"),
            "post_close_review": post_close_review.get("status"),
            "holdings_review": holdings_review.get("status"),
            "next_session_plan": next_session_plan.get("status"),
            "source_comparison": source_comparison.get("status"),
            "strategy_adjustment_proposals": adjustment_proposals.get("status"),
        }
        optional_sections = (
            "wencai_reference", "iwencai_openapi_shadow", "miaoxiang_reference",
            "external_independent_research",
        )
        pending_allowed = {
            "post_close_review", "holdings_review", "next_session_plan",
            "strategy_adjustment_proposals",
        }
        if phase == "post_close_pending":
            pending_allowed.add("trade_plans")
        healthy_states = {"complete", "success", "not_applicable"}
        blocking_sections = [
            name for name, value in section_status.items()
            if name not in optional_sections
            and value not in healthy_states
            and not (value == "pending" and name in pending_allowed)
        ]
        healthy = not blocking_sections
        captured_at = pricing_at.isoformat(timespec="seconds")
        snapshot = {
            "schema_version": "scheduled-agent-snapshot-v1",
            "status": "complete" if healthy else "degraded",
            "phase": phase,
            "trading_day": trading_day,
            "cockpit": cockpit,
            "formal_selection": formal,
            "independent_selection": independent,
            "wencai_reference": wencai,
            "iwencai_openapi_shadow": openapi_shadow,
            "miaoxiang_reference": miaoxiang,
            "external_independent_research": external_research,
            "holdings": holdings,
            "portfolio_industry": portfolio_industry,
            "trade_plans": trade_plans,
            "notification_policy": {
                "version": "critical-only-action-required-v1",
                "mode": "critical_only",
                "active_level": critical_projection.get("active_level") or "unverified",
                "delivery_gate": critical_projection.get("delivery_gate") or "unverified",
                "eligible_new_event_count": min(100, int(
                    critical_projection.get("eligible_new_event_count") or 0
                )),
                "silent_reasons": {
                    key: min(100, int(value)) for key, value in
                    (critical_projection.get("silent_reasons") or {}).items()
                    if isinstance(key, str) and type(value) is int and value >= 0
                },
                "criteria": ["new_authoritative_hard_stop", "final_sell",
                             "fresh_same_batch_quote", "same_run_plan_with_explicit_ttl",
                             "matching_qfq_price_basis", "broker_sellable_quantity",
                             "verified_tradeability"],
                "scheduled_delivery": "silent_monitor_owns_critical_events",
                "report_delivery": "scheduled_slot_report",
                "critical_event_delivery": "intraday_monitor_only",
                "silent_reason": (
                    "critical_input_unverified" if critical_projection.get("delivery_gate")
                    == "disabled_missing_authoritative_inputs" else
                    "no_new_critical_event" if critical_projection
                    and not critical_projection.get("eligible_new_event_count") else
                    "critical_event_monitor_owned" if critical_projection else
                    "non_intraday_or_unverified_inputs"
                ),
            },
            "quotes": quotes,
            "market_risk": market_risk,
            "market_risk_reference": market_risk_reference,
            "post_close_review": post_close_review,
            "holdings_review": holdings_review,
            "daily_review": daily_review,
            "next_session_plan": next_session_plan,
            "source_comparison": source_comparison,
            "strategy_adjustment_proposals": adjustment_proposals,
            "as_of": {
                "captured_at": captured_at,
                "calendar": trading_day.get("as_of"),
                "formal_selection": formal.get("selection_date"),
                "independent_selection": independent.get("market_as_of"),
                "wencai": wencai.get("as_of"),
                "iwencai_openapi_shadow": openapi_shadow.get("as_of"),
                "miaoxiang": miaoxiang.get("as_of"),
                "external_independent_research": external_research.get("decision_as_of"),
                "holdings": holdings.get("as_of"),
                "portfolio_industry_peers": (
                    (portfolio_industry.get("peer_data_quality") or {}).get(
                        "expected_market_date"
                    )
                ),
                "quotes": quotes.get("as_of"),
                "post_close_review": (
                    captured_at if post_close_review.get("due") else None
                ),
            },
            "quality": {
                "status": "complete" if healthy else "degraded",
                "phase": phase,
                "sections": section_status,
                "blocking_sections": blocking_sections,
                "optional_degradations": [
                    name for name in optional_sections
                    if section_status.get(name) not in healthy_states
                ],
                "optional_source_degradations": [
                    row.get("source")
                    for row in cockpit.get("optional_provider_degradations") or []
                ],
                "pending_is_normal": phase in {"intraday", "post_close_pending"},
            },
        }
        snapshot = _redact(snapshot)
        snapshot_id = payload_hash(snapshot)
        return tool_result(
            summary=("Scheduled Foliant snapshot is complete."
                     if healthy else "Scheduled Foliant snapshot is degraded; inspect section quality."),
            resource_uri=f"shadow://foliant/reports/scheduled-{snapshot_id[:24]}",
            status="complete" if healthy else "degraded",
            provenance_value=provenance(
                run_id=f"scheduled-{snapshot_id[:16]}", decision_at=captured_at,
                market_as_of=formal.get("selection_date"),
                input_manifest_id=(selection_value.get("provenance") or {}).get("input_manifest_id"),
                policy_hash=(selection_value.get("provenance") or {}).get("policy_hash"),
                code_revision=(selection_value.get("provenance") or {}).get("code_revision"),
            ),
            warnings=blocking_sections,
            data=snapshot,
            model_payload=snapshot,
        )
