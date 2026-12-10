"""Read the personal ledger's recorded asset values without inventing a balance."""

import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from time import perf_counter

from fund.fund_contracts import TZ
from fund.fund_portfolio import potential_fund_duplicate

log = logging.getLogger(__name__)
_ASSET_READS = ThreadPoolExecutor(max_workers=6, thread_name_prefix="mobile-assets")


def _amount(value):
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        return None
    return amount if amount.is_finite() and amount >= 0 else None


def _date(value):
    if not isinstance(value, str):
        return None
    try:
        if len(value) == 10:
            return date.fromisoformat(value).isoformat()
        parsed = datetime.fromisoformat(value)
        return parsed.astimezone(TZ).date().isoformat() if parsed.tzinfo else parsed.date().isoformat()
    except ValueError:
        return None


def _load(kind, read):
    started = perf_counter()
    try:
        value = read()
    except Exception as exc:
        # A failed source leaves that asset class unknown. Keep the other readings usable.
        log.warning("Mobile asset source unavailable: %s (%s)", kind, type(exc).__name__)
        value = None
    return value, (perf_counter() - started) * 1000


def _positions(kind, rows, *, excluded=(), value=lambda row: row.get("mv"), stamp):
    if rows is None:
        return {"kind": kind, "amount": None, "status": "unavailable"}
    included = [row for row in rows if not potential_fund_duplicate(row, excluded)]
    values = [(amount, _date(stamp(row))) for row in included if (amount := _amount(value(row))) is not None]
    dates = sorted(when for _, when in values if when)
    amount = sum((amount for amount, _ in values), Decimal(0)) if values or not rows else None
    changes = []
    for row in included:
        when = _date(row.get("quote_as_of") if kind == "stocks" else row.get("nav_date"))
        if not when or _amount(value(row)) is None or row.get("today_pnl") is None:
            continue
        try:
            change = Decimal(str(row["today_pnl"]))
        except InvalidOperation:
            continue
        if change.is_finite():
            changes.append((when, change))
    latest = max((when for when, _ in changes), default=None)
    latest_changes = [change for when, change in changes if when == latest]
    return {
        "kind": kind, "amount": amount, "status": "complete" if len(values) == len(rows) else "partial",
        "position_count": len(rows), "valued_count": len(values), "excluded_count": len(rows) - len(included),
        "dated_count": len(dates), "as_of_from": dates[0] if dates else None, "as_of_to": dates[-1] if dates else None,
        **({"daily_pnl": f"{sum(latest_changes, Decimal(0)):.2f}", "daily_pnl_on": latest,
            "daily_pnl_count": len(latest_changes)} if latest_changes else {}),
    }


def _cash(date_limit):
    from application.account_reconciliation import AccountReconciliation
    from data.research_store import ResearchStore

    return AccountReconciliation(ResearchStore(ensure_schema=False)).latest_cash_balance(
        owner="portfolio-primary", through=date_limit,
    )


def combined_overview(read_stocks, read_funds, *, timings=None):
    today = datetime.now(TZ).date().isoformat()
    readers = {
        "stocks": lambda: read_stocks()["holdings"],
        "funds": lambda: [
            row for row in read_funds()["holdings"] if (_amount(row.get("shares")) or Decimal(0)) > 0
        ],
        "cash": lambda: _cash(today),
    }
    reads = {kind: _ASSET_READS.submit(_load, kind, read) for kind, read in readers.items()}
    stocks, stock_ms = reads["stocks"].result()
    funds, fund_ms = reads["funds"].result()
    cash, cash_ms = reads["cash"].result()
    cash = cash or {}
    if timings is not None:
        timings.update(stocks=stock_ms, funds=fund_ms, cash=cash_ms)

    cash_date = _date(cash.get("as_of"))
    cash_amount = _amount(cash.get("amount")) if cash_date and cash.get("status") == "confirmed" else None
    components = [
        _positions(
            "stocks", stocks, excluded={str(row["code"]) for row in funds or ()},
            stamp=lambda row: row.get("quote_as_of") or row.get("valuation_date"),
        ),
        _positions(
            "funds", funds, stamp=lambda row: row.get("nav_date"),
            value=lambda row: row.get("mv") if row.get("profile", {}).get("currency") in (None, "CNY") else None,
        ),
        {
            "kind": "cash", "amount": cash_amount, "status": "complete" if cash_amount is not None and cash_date else "unavailable",
            "reason": cash.get("status", "unavailable"), "as_of_from": cash_date, "as_of_to": cash_date,
        },
    ]
    known = [item["amount"] for item in components if item["amount"] is not None]
    known_total = sum(known, Decimal(0)) if known else None
    complete = all(item["status"] == "complete" for item in components)
    for item in components:
        if item["amount"] is not None:
            item["amount"] = f"{item['amount']:.2f}"
    total = f"{known_total:.2f}" if known_total is not None else None
    return {
        "currency": "CNY", "as_of": today, "status": "complete" if complete else "partial",
        "total": total if complete else None, "known_total": total, "components": components,
    }
