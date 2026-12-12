"""Policy-bound net evidence from comparable, contemporaneous model ledgers.

An indicative NAV, missing calendar session or crossing policy version is not
promotion evidence. No price-label fallback is permitted here.
"""
from datetime import datetime
import json
from math import isfinite

from analysis.research_governance import evidence_summary, rolling_validation
from application.market_prices import SHANGHAI, last_closed_day, shanghai_instant
from application.results import payload_hash


def _verified_nav(row, policy_hash):
    if (not row or row.get("status") != "verified" or row.get("policy_transition")
            or row.get("data_class", "strict_observed_pit") != "strict_observed_pit"
            or row.get("fusion_policy_hash", row.get("policy_hash")) != policy_hash):
        return False
    nav = row.get("net_asset_value")
    try:
        amount = float(nav)
        return not isinstance(nav, bool) and amount > 0 and isfinite(amount)
    except (TypeError, ValueError, OverflowError):
        return False


def _ledger_summary(*, name, ledger, baseline, calendar, policy_hash,
                    horizon_days, trials_attempted):
    marks = {row["trade_date"]: row for row in ledger.get("marks", [])}
    observations = []
    # Overlapping windows share all but one date. Any gap resets both arms.
    consecutive = 0
    for offset, end in enumerate(calendar):
        if not _verified_nav(marks.get(end), policy_hash) or not _verified_nav(baseline.get(end), policy_hash):
            consecutive = 0
            continue
        consecutive += 1
        if consecutive <= horizon_days:
            continue
        start = calendar[offset - horizon_days]
        excess = (
            (float(marks[end]["net_asset_value"])
             / float(marks[start]["net_asset_value"]) - 1)
            - (float(baseline[end]["net_asset_value"])
               / float(baseline[start]["net_asset_value"]) - 1)
        ) * 100
        observations.append({
            "status": "matured", "data_class": "strict_observed_pit",
            "strategy_version": policy_hash, "symbol": name,
            "label_start": start, "label_end": end,
            "net_excess_return_pct": excess,
        })
    summary = evidence_summary(observations, trials_attempted=trials_attempted)
    folds = rolling_validation(observations, train_days=40, validation_days=20)
    fold_results = [
        evidence_summary(fold["validation"], trials_attempted=trials_attempted)
        for fold in folds
    ]
    summary["promotion_ready"] = summary["promotion_ready"] and bool(fold_results) and all(
        row["mean_net_excess_pct"] is not None
        and row["mean_net_excess_pct"] > 0
        for row in fold_results
    )
    summary.update({
        "evidence_kind": "executable_net",
        "evidence_policy_hash": policy_hash,
        "rolling_folds": fold_results,
        "blocker": (
            None if summary["promotion_ready"]
            else "net_evidence_or_rolling_validation_not_ready"
        ),
        "cost_included": True,
        "cost_basis": "model_ledger_realized_fees_and_execution_rules",
        "benchmark_baseline": "pit_only",
        "benchmark_excess_pct": summary.get("mean_net_excess_pct"),
    })
    summary["evidence_snapshot_id"] = payload_hash(summary)
    return summary


def model_strategy_evidence(store, policy_hash, *, horizon_days=5):
    if type(horizon_days) is not int or not 1 <= horizon_days <= 20:
        raise ValueError("invalid_evidence_horizon")
    now = datetime.now(SHANGHAI)
    conn = store.connect()
    try:
        cur = conn.cursor()
        # Every trial counts, but unrelated books need not transfer full position histories.
        cur.execute("""SELECT baseline, updated_at,
                    CASE WHEN baseline='pit_only' OR baseline LIKE ? OR baseline LIKE ? OR baseline LIKE ?
                    THEN payload END FROM research_model_portfolios ORDER BY baseline""",
                    ("strategy:%", "source:%", "stratum:%"))
        ledgers = {}
        trial_count = 0
        for name, stamp, raw in cur:
            trial_count += 1
            if raw is not None:
                updated = shanghai_instant(stamp)
                ledgers[name] = json.loads(raw) if updated and updated <= now else {}
        baseline = {row["trade_date"]: row for row in ledgers.get("pit_only", {}).get("marks", [])}
        calendar = []
        if baseline:
            through = min(max(baseline), last_closed_day(now).isoformat())
            cur.execute("SELECT trade_date FROM research_trade_calendar WHERE trade_date BETWEEN ? AND ? "
                        "ORDER BY trade_date", (min(baseline), through))
            calendar = [str(r[0]) for r in cur.fetchall()]
    finally:
        conn.close()
    results = []
    for name, ledger in ledgers.items():
        if not name.startswith("strategy:"):
            continue
        summary = _ledger_summary(
            name=name, ledger=ledger, baseline=baseline, calendar=calendar,
            policy_hash=policy_hash, horizon_days=horizon_days,
            trials_attempted=trial_count,
        )
        summary["strategy_id"] = name.split(":", 1)[1]
        results.append(summary)

    source_outcomes = {}
    for source, ledger_name in {
        "formal": "source:formal",
        "independent": "source:independent",
        "wencai": "source:wencai",
    }.items():
        ledger = ledgers.get(ledger_name)
        if not ledger:
            source_outcomes[source] = {
                "status": "unavailable",
                "reason_code": "forward_source_model_portfolio_missing",
                "effective_samples": 0,
            }
            continue
        summary = _ledger_summary(
            name=ledger_name, ledger=ledger, baseline=baseline, calendar=calendar,
            policy_hash=policy_hash, horizon_days=horizon_days,
            trials_attempted=trial_count,
        )
        summary["status"] = (
            "complete" if summary.get("status") == "sufficient" else "unavailable"
        )
        if summary["status"] == "unavailable":
            summary["reason_code"] = "forward_source_evidence_not_matured"
        source_outcomes[source] = summary

    strata = {name: {} for name in ("industry", "score_bucket", "market_regime")}
    prefixes = {
        "industry": "stratum:industry:",
        "score_bucket": "stratum:score:",
        "market_regime": "stratum:market_regime:",
    }
    for dimension, prefix in prefixes.items():
        for ledger_name, ledger in ledgers.items():
            if not ledger_name.startswith(prefix):
                continue
            label = ledger_name[len(prefix):]
            strata[dimension][label] = _ledger_summary(
                name=ledger_name, ledger=ledger, baseline=baseline,
                calendar=calendar, policy_hash=policy_hash,
                horizon_days=horizon_days, trials_attempted=trial_count,
            )

    return {
        "strategies": results,
        "source_outcomes": source_outcomes,
        "strata": strata,
        "evidence_snapshot_id": payload_hash({
            "strategies": results, "sources": source_outcomes, "strata": strata,
        }),
        "source": "forward_verified_model_accounts",
        "horizon_days": horizon_days,
        "evidence_contract": {
            "data_class": "strict_observed_pit",
            "cost_included": True,
            "benchmark_baseline": "pit_only",
            "independence": "one_mean_per_entry_date_and_nonoverlapping_intervals",
            "historical_backfill_allowed": False,
        },
    }


def scheduled_strategy_evidence(store, *, horizon_days=5, lookback_days=180):
    """Keep price-label diagnostics separate from promotion evidence."""
    diagnostic = store.selection_strategy_evidence(
        horizon_days=horizon_days, lookback_days=lookback_days,
    )
    policy = store.load_active_strategy_policy()
    policy_hash = str((policy or {}).get("policy_hash") or "")
    if policy_hash:
        executable = model_strategy_evidence(
            store, policy_hash, horizon_days=horizon_days,
        )
    else:
        executable = {
            "strategies": [], "source_outcomes": {},
            "strata": {name: {} for name in ("industry", "score_bucket", "market_regime")},
            "source": "forward_verified_model_accounts",
            "horizon_days": horizon_days,
            "evidence_snapshot_id": payload_hash({"reason": "active_policy_missing"}),
            "evidence_contract": {
                "data_class": "strict_observed_pit", "cost_included": True,
                "benchmark_baseline": "pit_only", "historical_backfill_allowed": False,
            },
            "unavailable_reason": "active_policy_missing",
        }
    executable["lookback_days"] = lookback_days
    executable["diagnostic_candidate_outcomes"] = {
        **diagnostic,
        "evidence_kind": "price_label_diagnostic",
        "promotion_eligible": False,
        "reason_code": "not_independent_executable_net_evidence",
    }
    return executable
