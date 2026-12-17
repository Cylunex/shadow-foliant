"""Read the personal ledger's recorded asset values without inventing a balance."""

import logging
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from threading import BoundedSemaphore
from time import perf_counter

from fund.fund_contracts import TZ
from fund.fund_currency import fund_currency, market_value_cny
from fund.fund_portfolio import potential_fund_duplicate

log = logging.getLogger(__name__)
_ASSET_READS = ThreadPoolExecutor(max_workers=6, thread_name_prefix="mobile-assets")
_SOURCE_SLOTS = {name: BoundedSemaphore(2) for name in ("stocks", "funds", "cash")}
_READ_TIMEOUT_SECONDS = 10


def _amount(value):
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        return None
    return amount if amount.is_finite() and amount >= 0 else None


def asset_business_day(value):
    try:
        if isinstance(value, datetime):
            parsed = value
        elif isinstance(value, date):
            return value.isoformat()
        elif not isinstance(value, str):
            return None
        elif len(value) == 10:
            return date.fromisoformat(value).isoformat()
        else:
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
        return None, (perf_counter() - started) * 1000, "unavailable"
    return value, (perf_counter() - started) * 1000, None


def _positions(kind, rows, *, exited=(), excluded=(), value=lambda row: row.get("mv"), stamp, error=None):
    if rows is None:
        return {"kind": kind, "amount": None, "status": "unavailable", "reason": error or "unavailable"}
    included = [row for row in rows if not potential_fund_duplicate(row, excluded)]
    values = [(amount, asset_business_day(stamp(row))) for row in included if (amount := _amount(value(row))) is not None]
    dates = sorted(when for _, when in values if when)
    amount = sum((amount for amount, _ in values), Decimal(0)) if values or not included else None
    changes = []
    for row in included + list(exited):
        change_value = row.get("today_pnl")
        if kind == "funds" and fund_currency(row.get("profile")) != "CNY":
            change_value = row.get("today_pnl_cny")
        when = asset_business_day(row.get("quote_as_of") if kind == "stocks" else row.get("nav_date"))
        if not when or change_value is None or (kind == "stocks" and _amount(value(row)) is None):
            continue
        try:
            change = Decimal(str(change_value))
        except InvalidOperation:
            continue
        if change.is_finite():
            changes.append((when, change))
    anomalies = sum(bool(row.get("quote_anomaly")) for row in included)
    latest = max((when for when, _ in changes), default=None)
    latest_changes = [change for when, change in changes if when == latest]
    return {
        "kind": kind, "amount": amount, "status": "complete" if len(values) == len(included) else "partial",
        "position_count": len(rows), "valued_count": len(values), "excluded_count": len(rows) - len(included),
        "dated_count": len(dates), "as_of_from": dates[0] if dates else None, "as_of_to": dates[-1] if dates else None,
        **({"anomaly_count": anomalies} if anomalies else {}),
        **({"daily_pnl_position_count": len(included) + len(exited)} if exited or len(included) != len(rows) else {}),
        **({"daily_pnl": f"{sum(latest_changes, Decimal(0)):.2f}", "daily_pnl_on": latest,
            "daily_pnl_count": len(latest_changes)} if latest_changes else {}),
    }


def _cash(date_limit):
    from application.account_reconciliation import AccountReconciliation
    from data.research_store import ResearchStore

    store = ResearchStore(ensure_schema=False)
    local = datetime.now(TZ)
    try:
        event_date = store.expected_market_as_of(date_limit, inclusive=(local.hour, local.minute) >= (9, 15))
    except Exception:
        event_date = None
    result = AccountReconciliation(store).mobile_cash(
        owner="portfolio-primary", through=date_limit, event_date=event_date,
    )
    if not event_date:
        result["cash_events_basis"] = "calendar_unavailable"
    return result


def combined_overview(read_stocks, read_funds, *, timings=None):
    today = datetime.now(TZ).date().isoformat()

    def stock_data():
        result = read_stocks()
        return result["holdings"], result.get("trading_day")

    readers = {
        "stocks": stock_data,
        "funds": lambda: read_funds()["holdings"],
        "cash": lambda: _cash(today),
    }
    reads = {}
    results = {}
    started = perf_counter()
    for kind, read in readers.items():
        slot = _SOURCE_SLOTS[kind]
        if not slot.acquire(blocking=False):
            results[kind] = None, 0, "busy"
            continue
        try:
            future = _ASSET_READS.submit(_load, kind, read)
        except Exception:
            slot.release()
            raise
        future.add_done_callback(lambda _, slot=slot: slot.release())
        reads[kind] = future
    finished, _ = wait(reads.values(), timeout=max(0, _READ_TIMEOUT_SECONDS - (perf_counter() - started)))
    elapsed = (perf_counter() - started) * 1000
    for kind, future in reads.items():
        if future in finished:
            results[kind] = future.result()
        else:
            future.cancel()
            results[kind] = None, elapsed, "timeout"
    stocks, stock_ms, stock_error = results["stocks"]
    stocks, trading = stocks if stocks is not None else (None, None)
    funds, fund_ms, fund_error = results["funds"]
    exited = [row for row in funds or () if _amount(row.get("shares")) == 0]
    if funds is not None:
        funds = [row for row in funds if (_amount(row.get("shares")) or Decimal(0)) > 0]
    # Retain market value of active stocks, suppress only overlapping exit-day P&L.
    exit_dates = {str(row["code"]): asset_business_day(row.get("nav_date")) for row in exited
                  if row.get("today_pnl") is not None or row.get("today_pnl_cny") is not None}
    if stocks and exit_dates:
        stocks = [{**row, "today_pnl": None} if potential_fund_duplicate(row, exit_dates)
                  and exit_dates[str(row["code"])] and exit_dates[str(row["code"])] == asset_business_day(row.get("quote_as_of"))
                  else row for row in stocks]
    uncertain = {str(row["code"]) for row in stocks or () if funds is None
                 and potential_fund_duplicate(row, {str(row["code"])})}
    cash, cash_ms, cash_error = results["cash"]
    cash = cash or {}
    if timings is not None:
        timings.update(stocks=stock_ms, funds=fund_ms, cash=cash_ms)

    cash_date = asset_business_day(cash.get("as_of"))
    cash_amount = _amount(cash.get("amount")) if cash_date and cash.get("status") == "confirmed" else None
    cash_reason = cash_error or cash.get("status", "unavailable")
    components = [
        _positions(
            "stocks", stocks, excluded={str(row["code"]) for row in funds or ()} | uncertain,
            stamp=lambda row: row.get("quote_as_of") or row.get("valuation_date"), error=stock_error,
        ),
        _positions(
            "funds", funds, stamp=lambda row: row.get("nav_date"), error=fund_error,
            value=market_value_cny, exited=exited,
        ),
        {
            **({"cash_events_basis": cash["cash_events_basis"]} if cash.get("cash_events_basis") else {}),
            **({"cash_events": cash["cash_events"]} if cash.get("cash_events") else {}),
            "kind": "cash", "amount": cash_amount, "status": "complete" if cash_amount is not None and cash_date else "unavailable",
            "reason": cash_reason, "as_of_from": cash_date, "as_of_to": cash_date,
        },
    ]
    if funds is None and stocks:
        components[0].update(status="partial", reason="fund_overlap_unverified")
        if uncertain and components[0]["excluded_count"] == len(stocks):
            components[0]["amount"] = None
    if trading and funds is not None:
        fund_codes = {str(row["code"]) for row in funds} | {
            code for code, day in exit_dates.items() if day and day == trading.get("date")}
        if not any(potential_fund_duplicate({"code": code}, fund_codes) for code in trading["codes"]):
            components[0]["trading_day"] = trading
    known = [item["amount"] for item in components if item["amount"] is not None]
    known_total = sum(known, Decimal(0)) if known else None
    complete = all(item["status"] == "complete" for item in components[:2]) and (
        cash_amount is not None or cash_reason == "missing"
    )
    total_scope = ("cash_and_securities" if cash_amount is not None else "securities_only") if complete else None
    for item in components:
        if item["amount"] is not None:
            item["amount"] = f"{item['amount']:.2f}"
    total = f"{known_total:.2f}" if known_total is not None else None
    return {
        "currency": "CNY", "as_of": today, "status": "complete" if complete else "partial",
        "total": total if complete else None, "total_scope": total_scope, "known_total": total, "components": components,
    }
