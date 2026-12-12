"""Calendar-day cash flows and unitized drawdowns shared by report engines."""
from collections import defaultdict
from datetime import date, datetime
from itertools import accumulate
import math
from zoneinfo import ZoneInfo


def _business_day(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            value = value.astimezone(ZoneInfo("Asia/Shanghai"))
        value = value.date()
    if not isinstance(value, date):
        raise ValueError("expected a cash flow date")
    return value


def annual_irr(cashflows, *, allow_intermediate_sales=False):
    """Return (fractional ACT/365 rate, reason). Suppress ambiguous annualizations."""
    try:
        daily = defaultdict(list)
        for day, amount in cashflows:
            value = float(amount)
            if not math.isfinite(value):
                return None, "invalid_cashflow"
            daily[_business_day(day)].append(value)
        net = [(d, math.fsum(values)) for d, values in sorted(daily.items())]
        flows = [(d, amount) for d, amount in net if amount]
        if len(flows) < 2:
            return None, "insufficient_cashflows"
        span = (flows[-1][0] - flows[0][0]).days
        if span < 30:
            return None, "short_window"
        times = [(d - flows[0][0]).days / 365 for d, _ in flows]
    except (ValueError, TypeError, OverflowError):
        return None, "invalid_cashflow"

    scale = max(abs(v) for _, v in flows)
    amounts = [v / scale for _, v in flows]
    switches = sum((a > 0) != (b > 0) for a, b in zip(amounts, amounts[1:]))
    if not switches:
        return None, "insufficient_cashflows"
    if switches > 1:
        # For stock accounts, allow interim sales when every pre-terminal prefix
        # is invested and every post-opening suffix repays capital. This makes
        # terminal value decreasing for r>=0 and present value decreasing for r<0.
        if (not allow_intermediate_sales
                or any(v >= 0 for v in accumulate(amounts[:-1]))
                or any(v <= 0 for v in accumulate(reversed(amounts[1:])))):
            return None, "ambiguous_cashflows"

    def npv(rate):
        # For a negative rate scale to the final date to avoid huge discount factors.
        anchor = times[-1] if rate < 0 else 0
        log_rate = math.log1p(rate)
        return math.fsum(v * math.exp((anchor - t) * log_rate) for t, v in zip(times, amounts))

    low, high = -0.9999, 10.0
    left, right = npv(low), npv(high)
    if left == 0 or right == 0:
        return (low if left == 0 else high), None
    if (left < 0) == (right < 0):
        return None, "no_bracket"
    for _ in range(60):
        mid = (low + high) / 2
        value = npv(mid)
        if value == 0 or high - low < 1e-12:
            break
        if (value < 0) == (left < 0):
            low = mid
        else:
            high = mid
    return mid, None


def drawdown_details(dated_values):
    """Track the deepest episode and the current distance from the last high."""
    peak = None
    peak_day = trough_day = recovered = max_peak_day = None
    worst = current = 0.0
    for day, value in dated_values:
        if peak is None or value >= peak or math.isclose(value, peak, rel_tol=1e-12):
            if trough_day and not recovered:
                recovered = day
            peak, peak_day = value, day
            current = 0.0
            continue
        current = value / peak - 1
        if current < worst:
            worst = current
            max_peak_day, trough_day, recovered = peak_day, day, None
    return {
        "max_drawdown_pct": round(worst * 100, 2),
        "dd_peak_date": max_peak_day,
        "dd_trough_date": trough_day,
        "dd_recover_date": recovered,
        "current_drawdown_pct": round(current * 100, 2),
        "current_peak_date": peak_day if current < 0 else None,
    }
