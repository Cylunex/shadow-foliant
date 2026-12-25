"""Bounded dividend adapter. Dividend endpoint coverage is NOT all-action coverage."""
from application.results import payload_hash


def normalize_dividends(rows, symbol, *, start, end, observed_at):
    events, gaps = [], []
    for row in rows:
        ex = str(row.get("ex_date") or "")
        ex = f"{ex[:4]}-{ex[4:6]}-{ex[6:8]}" if len(ex) == 8 else ex
        if not start <= ex <= end:
            continue
        if row.get("div_proc") != "实施":
            continue
        # cash_div_tax is gross and cash_div may not represent the holder's final
        # tax. Keep source facts, never silently invent net entitlement or quantity.
        event = {"symbol": symbol, "ex_date": ex, "record_date": row.get("record_date"),
                 "payment_date": row.get("pay_date"), "gross_cash_per_share": row.get("cash_div_tax"),
                 "reported_cash_per_share": row.get("cash_div"), "stock_div": row.get("stk_div"),
                 "provider": "tushare", "observed_at": observed_at, "status": "requires_entitlement_and_tax"}
        event["event_id"] = payload_hash({k: v for k, v in event.items() if k != "observed_at"})
        events.append(event)
        gaps.append({"event_id": event["event_id"], "reason": "net_entitlement_unconfirmed"})
    return {"symbol": symbol, "start": start, "end": end, "status": "SUCCESS" if events else "EMPTY",
            "events": events, "gaps": gaps, "scope": ["dividends"], "pagination_complete": False,
            "corporate_actions_complete": False, "reason": "dividend_endpoint_is_not_all_actions"}


def fetch_dividends(symbol, *, start, end, observed_at):
    from data.sources.tushare import _pro, _ts_code
    from data.source_contracts import source_call
    api = _pro()
    if api is None:
        return {"symbol": symbol, "status": "UNAVAILABLE", "corporate_actions_complete": False}
    with source_call("tushare", "dividend"):
        frame = api.dividend(ts_code=_ts_code(symbol), fields="ts_code,div_proc,record_date,ex_date,pay_date,cash_div,cash_div_tax,stk_div")
    return normalize_dividends(frame.to_dict("records"), symbol, start=start, end=end, observed_at=observed_at)


def coverage_complete(receipt, *, symbol, day, events):
    return bool(receipt and receipt.get("symbol") == symbol and receipt.get("start", "9999") <= day
                <= receipt.get("end", "0000") and receipt.get("status") in {"SUCCESS", "EMPTY"}
                and receipt.get("pagination_complete") and receipt.get("source_evidence")
                and set(receipt.get("scope", [])) >= {"dividends", "splits", "rights", "reorganizations", "delistings"}
                and receipt.get("corporate_actions_complete") is not False
                and not receipt.get("gaps") and all(e.get("settlement_verified") for e in events)
                and (not receipt.get("events") or receipt["events"] == events))


def distribution_snapshot(start, end):
    """Ex-date discovery only. Never infer tax, net dividends or actual deliveries."""
    from data.sources.eastmoney import equity_action_rows
    from datetime import date, timedelta

    sources = {}
    events = {}
    for name, report in (("distributions", "RPT_SHAREBONUS_DET"), ("rights", "RPT_IPO_ALLOTMENT")):
        # A longer window keeps sparse allotment reports distinguishable from
        # a provider error. Only events in the requested window are indexed.
        lookback = 180 if name == "rights" else 14
        since = min(start, (date.fromisoformat(end) - timedelta(days=lookback)).isoformat())
        try:
            rows = equity_action_rows(report, since, end)
            matched = {}
            for row in rows:
                ex = row["EX_DIVIDEND_DATE"][:10]
                if ex < start:
                    continue
                if name == "distributions" and row.get("ASSIGN_PROGRESS") != "实施分配":
                    raise ValueError("distribution_status_unknown")
                symbol = row["SECURITY_CODE"]
                event = dict(symbol=symbol, ex_date=ex, record_date=(row.get("EQUITY_RECORD_DATE") or "")[:10],
                             provider="eastmoney", report=report, status="requires_entitlement_and_tax",
                             source_hash=payload_hash(row))
                if name == "distributions":
                    event.update(gross_cash_per_ten=row.get("PRETAX_BONUS_RMB"),
                                 bonus_shares_per_ten=row.get("BONUS_RATIO"),
                                 transfer_shares_per_ten=row.get("IT_RATIO"),
                                 plan=row.get("IMPL_PLAN_PROFILE"))
                else:
                    event.update(placing_ratio=row.get("PLACING_RATIO"), issue_price=row.get("ISSUE_PRICE"),
                                 listing_date=(row.get("LISTING_DATE") or "")[:10])
                event["event_id"] = payload_hash(event)
                matched[(symbol, ex)] = event
            sources[name] = dict(report=report, start=since, end=end, rows=len(rows),
                                 source_hash=payload_hash(rows), pagination_complete=True)
            for key, event in matched.items():
                events.setdefault(key, []).append(event)
        except Exception as exc:
            sources[name] = dict(report=report, pagination_complete=False, error=type(exc).__name__)
    return sources, events


def distribution_evidence(symbol, day, snapshot, *, observed_at):
    sources, events = snapshot
    scope = [name for name, info in sources.items() if info["pagination_complete"]
             and info["start"] <= day <= info["end"]]
    if not scope:
        raise ValueError("no_action_evidence")
    return dict(symbol=symbol, start=day, end=day, observed_at=observed_at,
                provider="eastmoney", status="PARTIAL", scope=scope,
                source_evidence=sources, events=events.get((symbol, day), []),
                corporate_actions_complete=False, reason="limited_action_scope")
