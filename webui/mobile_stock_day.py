"""Mobile trading-day result from reconciled quantities, before account-only cash events."""

import json
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from application.market_prices import SHANGHAI, shanghai_instant


def _number(value, *, signed=False):
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        return None
    return amount if amount.is_finite() and (signed or amount >= 0) else None


def trade_fees(row):
    extra = row.get("extra") if isinstance(row.get("extra"), dict) else {}
    fees = [_number(extra.get(key) if row.get(key) in (None, "") else row[key]) for key in ("commission", "tax")]
    return None if None in fees else sum(fees)


def _money(value):
    return str(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def trading_day_result(holdings, snapshots, trade_page, *, today=None):
    """Return an all-or-nothing comparison. Never assume a missing fee or position is zero."""
    today = today or datetime.now(SHANGHAI).date()
    stamps = [shanghai_instant(row.get("quote_as_of")) for row in holdings]
    if any(not stamp for stamp in stamps) or len({stamp.date() for stamp in stamps}) > 1:
        return None
    day = stamps[0].date() if stamps else today
    if day > today or day.weekday() >= 5 or any(str(s["snap_date"]) > day.isoformat() for s in snapshots):
        return None
    # Only use an adjacent session as a baseline. Across a holiday, withhold the comparison.
    previous = day - timedelta(days=3 if day.weekday() == 0 else 1)
    snapshot = next((row for row in snapshots if str(row.get("snap_date")) == previous.isoformat()), None)
    opening = {}
    if snapshot is not None:
        rows = json.loads(snapshot.get("holdings_json") or "null")
        if not isinstance(rows, list) or len(rows) != snapshot.get("n_stocks"):
            return None
        for row in rows:
            code = row["code"]
            qty, price = _number(row.get("qty")), _number(row.get("price"))
            if not qty or not price or row.get("price_source") != "quote" or code in opening:
                return None
            opening[code] = qty, price

    closing = {}
    for row, stamp in zip(holdings, stamps):
        code = row["code"]
        qty, price = _number(row.get("quantity")), _number(row.get("price"))
        if not qty or not price or code in closing or row.get("valuation_basis") != "quote":
            return None
        # An intraday or adjusted snapshot can disagree with the quote's prior close.
        if code in opening and row.get("today_pnl") is not None:
            change = _number(row["today_pnl"], signed=True)
            if change is None or abs(change - qty * (price - opening[code][1])) > Decimal("0.01"):
                return None
        closing[code] = qty, price, stamp

    page = trade_page(start_on=day, end_on=day, limit=500)["data"]
    if page.get("next_cursor"):
        return None
    fills = [row for row in page["records"] if row.get("position_effect") != "record_only"]
    if not fills:
        return None  # Without trading, keep the existing quote comparison.
    positions = {code: qty for code, (qty, _) in opening.items()}
    bought = sold = fees = Decimal(0)
    for row in sorted(fills, key=lambda r: int(r["id"])):
        code = row["code"]
        qty, amount, price = (_number(row.get(k)) for k in ("quantity", "amount", "price"))
        charge = trade_fees(row)
        at = shanghai_instant(row.get("trade_time"))
        if (row.get("position_effect") not in ("apply", None) or row.get("trade_type") not in ("买入", "卖出") or not qty or not amount or not price
                or charge is None or not at or at.date() != day or abs(qty * price - amount) > Decimal("0.01")
                or (code in closing and closing[code][2] < at)):
            return None
        buy = row["trade_type"] == "买入"
        delta = qty if buy else -qty
        after = positions.get(code, Decimal(0)) + delta
        # Imported position snapshots prove that each fill was applied, including new and closed positions.
        if (after < 0 or _number(row.get("pos_quantity")) != after
                or _number(row.get("delta_qty"), signed=True) != delta):
            return None
        positions[code] = after
        if buy:
            bought += amount
        else:
            sold += amount
        fees += charge
    if {code: qty for code, qty in positions.items() if qty} != {code: row[0] for code, row in closing.items()}:
        return None
    start = sum((q * p for q, p in opening.values()), Decimal(0))
    end = sum((q * p for q, p, _ in closing.values()), Decimal(0))
    return {"date": day.isoformat(), "opening_mv": _money(start), "closing_mv": _money(end),
            "purchases": _money(bought), "sales": _money(sold), "fees": _money(fees), "trade_count": len(fills),
            "net": _money(end - start - bought + sold - fees), "codes": sorted(positions)}
