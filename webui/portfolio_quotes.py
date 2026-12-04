"""Share the Web and mobile holdings quote cache and source."""

from application.market_prices import shanghai_instant
from webui.read_cache import _cache_or, _with_deadline


def portfolio_quotes(holdings):
    codes = sorted({str(row["code"]) for row in holdings if row.get("code")})
    if not codes:
        return {}

    def fetch():
        import datahub

        return datahub.quotes(codes)

    return _cache_or(f"pf_quotes:{','.join(codes)}", 8,
                     lambda: _with_deadline(fetch, 8, {}), keep=bool) or {}


def portfolio_quote_time(quote):
    value = str(quote.get("quote_time") or quote.get("observed_at") or "").strip()
    if len(value) == 14 and value.isdigit():
        # Tencent timestamps are local market time, as opposed to epoch-based ISO values.
        value = f"{value[:4]}-{value[4:6]}-{value[6:8]}T{value[8:10]}:{value[10:12]}:{value[12:]}"
    return shanghai_instant(value)
