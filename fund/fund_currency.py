"""CNY market valuations of fund share classes, using dated confirmed quotes."""
from collections import defaultdict
from datetime import date
from decimal import Decimal, InvalidOperation
import math


def fund_currency(profile):
    # Historical domestic ledger rows use the original CNY accounting convention.
    return str((profile or {}).get("currency") or "CNY").upper()


def validate_fx(profile):
    quote = profile.get("cny_fx")
    if quote is None:
        return
    if (not isinstance(quote, dict) or quote.get("currency") != fund_currency(profile)
            or not isinstance(quote.get("source"), str) or not quote["source"].strip()
            or not isinstance(quote.get("rates"), dict) or not quote["rates"]):
        raise ValueError("汇率需要原币种、来源和按净值日期填写的人民币折算率")
    for day, value in quote["rates"].items():
        try:
            rate = Decimal(str(value))
            valid = date.fromisoformat(day).isoformat() == day and math.isfinite(float(rate)) and rate > 0
        except (InvalidOperation, TypeError, ValueError):
            valid = False
        if not valid:
            raise ValueError("无效的汇率日期或折算率")


def to_cny(value, profile, on):
    if value is None:
        return None
    currency = fund_currency(profile)
    if currency == "CNY":
        rate = 1
    else:
        quote = (profile or {}).get("cny_fx") or {}
        if quote.get("currency") != currency or not quote.get("source"):
            return None
        rate = quote.get("rates", {}).get(str(on)[:10])
    try:
        amount, rate = Decimal(str(value)), Decimal(str(rate))
        if amount.is_finite() and rate.is_finite() and rate > 0:
            converted = float(amount * rate)
            return converted if math.isfinite(converted) else None
    except (InvalidOperation, ValueError, OverflowError):
        pass
    return None


def daily_cny(result, info, profile):
    """Revalue the opening position at both FX marks; same-day flows use the closing mark."""
    pnl, opening = result["today_pnl"], result["previous_value"]
    if pnl is None:
        return None, None
    if fund_currency(profile) == "CNY":
        return pnl, opening
    closing_day = result["nav_date"]
    prior = 0 if not opening else to_cny(opening, profile, info.get("prev_nav_date"))
    current = to_cny(pnl + (opening or 0), profile, closing_day)
    return (round(current - prior, 2), prior) if prior is not None and current is not None else (None, None)


def market_value_cny(row):
    return to_cny(row.get("market_value", row.get("mv")), row.get("profile"), row.get("nav_date"))


def currency_subtotals(rows):
    totals = defaultdict(Decimal)
    for row in rows:
        value = row.get("market_value", row.get("mv"))
        if value is not None:
            totals[fund_currency(row.get("profile"))] += Decimal(str(value))
    return {key: round(float(value), 2) for key, value in totals.items()}
