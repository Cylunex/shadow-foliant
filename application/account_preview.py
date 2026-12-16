"""Authorized account read/preview facade shared by Web, MCP and Agent HTTP."""
from dataclasses import asdict
from datetime import datetime
from zoneinfo import ZoneInfo

from analysis.account_action_plan import AccountLimits, build_action_plan
from analysis.decision_evaluation import equity_rules
from application.decision_loop import DecisionLoopService
from application.results import clean_json, payload_hash


def _quote_timestamp(value):
    text = str(value or "").strip()
    if len(text) == 14 and text.isdigit():
        timestamp = datetime.strptime(text, "%Y%m%d%H%M%S")
    else:
        timestamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=ZoneInfo("Asia/Shanghai"))
    return timestamp


def account_quote_symbols(capsule, holdings, *, extra_symbols=()):
    """Return the deduplicated quote universe for one account snapshot."""
    return sorted({
        str(symbol)
        for symbol in (
            [row.get("symbol") or row.get("code") for row in holdings]
            + [row.get("symbol") or row.get("code")
               for row in (capsule.get("opportunity_set") or {}).get("top5", [])]
            + list(extra_symbols or ())
        )
        if str(symbol or "").isdigit() and len(str(symbol)) == 6
    })


def build_account_preview(*, owner_id, capsule, context, raw_quotes,
                          available_cash=None, allow_add=False, now=None,
                          quote_ttl_seconds=120, cash_basis=None,
                          quote_freshness_by_symbol=None, pricing_mode="intraday"):
    """Build the existing authoritative account plan from already loaded facts.

    This seam lets aggregate readers share exactly one batched quote request while
    preserving the same holdings/action-plan implementation used by Web and Agent HTTP.
    """
    if not owner_id:
        raise PermissionError("portfolio_scope_required")
    if not capsule:
        return {"status": "missing", "error_code": "formal_capsule_missing", "preview_only": True}
    holdings = context["holdings"]
    holdings = [{**r, "symbol": str(r.get("code") or "")} for r in holdings if float(r.get("quantity") or 0) > 0]
    if len(holdings) > 100:
        raise ValueError("portfolio_preview_size_limit")
    watermark = context["watermark"]
    now = now or datetime.now(ZoneInfo("Asia/Shanghai"))
    if isinstance(now, str):
        now = datetime.fromisoformat(now)
    quotes = {}
    quote_freshness_by_symbol = quote_freshness_by_symbol or {}
    for symbol, row in (raw_quotes or {}).items():
        stamp = row.get("quote_time") or row.get("observed_at") or row.get("retrieved_at")
        try:
            timestamp = _quote_timestamp(stamp)
            rules = equity_rules(symbol)
            quotes[symbol] = {"price": row.get("price"), "observed_at": timestamp.isoformat(),
                              "freshness": quote_freshness_by_symbol.get(symbol),
                              "execution_rules": asdict(rules) if rules else None,
                              "suspended": bool(row.get("suspended")) or row.get("volume") == 0,
                              "liquidity_budget": max(0, float(row.get("amount_wan") or 0) * 100),
                              "sell_blocked": bool(row.get("limit_down") and row.get("price", 0) <= row["limit_down"]),
                              "buy_blocked": bool(row.get("limit_up") and row.get("price", 0) >= row["limit_up"])}
        except (ValueError, TypeError):
            continue
    for holding in holdings:
        rules = equity_rules(holding["symbol"])
        holding["execution_rules"] = asdict(rules) if rules else None
        # Imported records are not a live broker sellability feed. Leave unknown
        # sellability unknown; never silently treat full holdings as sellable.
        holding.setdefault("sellable", None)
    quote_ttl_seconds = max(1, min(600, int(quote_ttl_seconds)))
    limits = AccountLimits(quote_ttl_seconds=quote_ttl_seconds)
    plan = build_action_plan(capsule, holdings, quotes, holdings_version=watermark,
                             now=now.isoformat(), cash=available_cash, allow_add=allow_add,
                             owner_id=owner_id, limits=limits, pricing_mode=pricing_mode)
    plan["cash_basis"] = (
        str(cash_basis) if cash_basis else
        "user_confirmed" if available_cash is not None else "unknown"
    )
    stamps = sorted(
        str(row.get("observed_at") or "") for row in quotes.values()
        if row.get("observed_at")
    )
    plan["pricing_snapshot"] = {
        "snapshot_id": payload_hash({
            symbol: {"price": row.get("price"), "observed_at": row.get("observed_at")}
            for symbol, row in sorted(quotes.items())
        }),
        "quote_count": len(quotes),
        "as_of": stamps[-1] if stamps else None,
        "oldest_as_of": stamps[0] if stamps else None,
        "quote_ttl_seconds": quote_ttl_seconds,
        "pricing_mode": pricing_mode,
        "freshness_counts": {
            freshness: sum(1 for row in quotes.values() if row.get("freshness") == freshness)
            for freshness in sorted({
                str(row.get("freshness")) for row in quotes.values() if row.get("freshness")
            })
        },
    }
    from analysis.portfolio_scenarios import risk_snapshot, stress, explain_actual_formal
    def usable_price(holding):
        quote = quotes.get(holding["symbol"], {})
        try:
            observed = datetime.fromisoformat(quote["observed_at"])
            age = (now - observed).total_seconds()
            same_session_close = (
                pricing_mode == "post_close"
                and quote.get("freshness") == "closing_current"
                and observed.astimezone(now.tzinfo).date() == now.date()
            )
            return (same_session_close or 0 <= age <= quote_ttl_seconds) and float(quote["price"]) > 0
        except (KeyError, ValueError, TypeError):
            return False
    priced = [h for h in holdings if usable_price(h)]
    snapshot = risk_snapshot(priced, {s: q["price"] for s, q in quotes.items() if q.get("price")}, cash=available_cash)
    snapshot["missing_prices"] = [h["symbol"] for h in holdings if h not in priced]
    snapshot["status"] = "partial" if snapshot["missing_prices"] else "complete"
    plan["risk_snapshot"] = snapshot
    plan["stress_scenarios"] = stress(snapshot) if not snapshot["missing_prices"] else []
    plan["actual_formal_difference"] = explain_actual_formal([h["symbol"] for h in holdings],
        [r["symbol"] for r in capsule["opportunity_set"]["top15"]])
    plan["missing_information"] = (["available_cash"] if available_cash is None else [])
    return plan


def preview_account(*, owner_id, available_cash=None, allow_add=False):
    """Load facts server-side; cash override is explicit user-confirmed cash only."""
    if not owner_id:
        raise PermissionError("portfolio_scope_required")
    from portfolio_db import portfolio_db
    import datahub
    service = DecisionLoopService()
    capsule = service.capsule()
    if not capsule:
        return {"status": "missing", "error_code": "formal_capsule_missing", "preview_only": True}
    context = portfolio_db.action_preview_context()
    symbols = account_quote_symbols(capsule, context.get("holdings") or [])
    raw = datahub.quotes(symbols)
    if portfolio_db.action_preview_context()["watermark"] != context["watermark"]:
        return {"status": "stale", "error_code": "holdings_changed_during_preview",
                "preview_only": True, "summary": "持仓在取行情期间变化，请重新计算", "alternatives": []}
    return build_account_preview(
        owner_id=owner_id,
        capsule=capsule,
        context=context,
        raw_quotes=raw,
        available_cash=available_cash,
        allow_add=allow_add,
    )


def account_books(days=30):
    """One read contract for all private entrypoints; no mixing model and real money."""
    from portfolio.daily_pnl import get_recent
    from analysis.decision_evaluation import money
    days = max(1, min(365, int(days)))
    rows = get_recent(max(days, 60))
    summary = {}
    if rows:
        latest = rows[-1]
        period = rows[-days:]
        pnls = [money(r["total_daily_pnl"]) for r in period]
        month = latest["snap_date"][:7]
        month_rows = [r for r in rows if r["snap_date"].startswith(month)]
        summary = {"latest": latest,
                   "mtd_pnl": float(sum((money(r["total_daily_pnl"]) for r in month_rows), money(0))),
                   "period_pnl": float(sum(pnls, money(0))), "period_days": len(period),
                   "mtd_partial_fund_days": sum(r.get("fund_pending_count", 0) > 0 for r in month_rows),
                   "period_partial_fund_days": sum(r.get("fund_pending_count", 0) > 0 for r in period),
                   "win_rate": round(sum(p > 0 for p in pnls) / len(pnls) * 100, 1),
                   "best_day": float(max(pnls)), "worst_day": float(min(pnls))}
        summary["as_of"] = latest["snap_date"]
        summary["mtd_days"] = len(month_rows)
        summary["mtd_status"] = "partial" if summary["mtd_partial_fund_days"] else "complete"
        summary["period_status"] = "partial" if summary["period_partial_fund_days"] else "complete"
        summary["partial_metrics"] = (["mtd_pnl"] if summary["mtd_partial_fund_days"] else []) + (
            ["period_pnl", "win_rate", "best_day", "worst_day"] if summary["period_partial_fund_days"] else [])
        summary["oldest_partial_day"] = next((r["snap_date"] for r in rows
                                               if r.get("fund_pending_count", 0) and r['snap_date'] >= min(period[0]['snap_date'], month_rows[0]['snap_date'])), None)
    warning = "证券子账户收盘口径，未包括全账户现金存取，不与模型账本相加"
    if summary.get("partial_metrics"):
        warning += (f"。截至{latest['snap_date']}，当日基金已更新{latest.get('fund_fresh_count', 0)}/"
                    f"{latest.get('fund_total_count', 0)}，月内{summary['mtd_partial_fund_days']}天、"
                    f"区间{summary['period_partial_fund_days']}天缺更，标记的统计仅含已更新部分")
    return {"schema_version": "account-books-v1", "scope": "securities_only",
            "summary": summary, "series": rows[-days:], "snapshot_id": payload_hash(rows),
            "metric_version": "existing-watermarked-account-v1",
            "full_account_reconciliation": "unavailable_without_broker_cash_events",
            "warning": warning}
