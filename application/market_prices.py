"""Shared daily quote validity and reference-price display semantics."""
from datetime import datetime, timedelta
from decimal import Decimal
import math
from zoneinfo import ZoneInfo

SHANGHAI = ZoneInfo("Asia/Shanghai")


def shanghai_instant(value):
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed.replace(tzinfo=SHANGHAI) if parsed.tzinfo is None else parsed.astimezone(SHANGHAI)
    except (TypeError, ValueError):
        return None


def market_session(now: datetime, latest_open: str | None) -> tuple[str, str]:
    """A-share auction session, independent of quote freshness or the host timezone."""
    local = shanghai_instant(now)
    if local.weekday() >= 5:
        return "closed", "weekend"
    if not latest_open:
        return "unknown", "calendar_unavailable"
    if latest_open != local.date().isoformat():
        return "closed", "non_trading_day"
    minute = local.hour * 60 + local.minute
    for end, session, phase in (
        (555, "pre_open", "before_auction"),
        (565, "trading", "opening_auction"),
        (570, "break", "opening_break"),
        (690, "trading", "morning"),
        (780, "break", "lunch"),
        (897, "trading", "afternoon"),
        (900, "trading", "closing_auction"),
    ):
        if minute < end:
            return session, phase
    return "closed", "after_close"


def last_closed_day(now: datetime):
    """Calendar cutoff for daily labels. The trading calendar still determines sessions."""
    local = now.replace(tzinfo=SHANGHAI) if now.tzinfo is None else now.astimezone(SHANGHAI)
    return local.date() - timedelta(days=local.hour < 15)


def current_day_price(quote, now):
    if isinstance(quote.get("price"), bool):
        return None
    try:
        price = float(quote.get("price"))
        instant = datetime.fromisoformat(str(quote.get("as_of") or "").replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if (not math.isfinite(price) or price <= 0 or instant.tzinfo is None
            or quote.get("freshness") not in {"actionable", "closing_current"}):
        return None
    local = now.replace(tzinfo=SHANGHAI) if now.tzinfo is None else now.astimezone(SHANGHAI)
    return price if instant.astimezone(SHANGHAI).date() == local.date() and instant <= local else None


def format_reference_price(price):
    """Keep sub-cent fund quotes visible instead of rounding them to stock ticks."""
    value = Decimal(str(price))
    places = max(2, min(4, -value.normalize().as_tuple().exponent))
    return f"¥{value:.{places}f}"
