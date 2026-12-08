"""Display names for exchange-listed holdings and their plans."""
from __future__ import annotations

import re
from collections.abc import Mapping

from data.sources._common import a_prefix, em_secid

_EXCHANGES = {
    'sh': 'sh', 'sse': 'sh', 'xshg': 'sh', '上海证券交易所': 'sh', '沪市': 'sh',
    'sz': 'sz', 'szse': 'sz', 'xshe': 'sz', '深圳证券交易所': 'sz', '深市': 'sz',
    'bj': 'bj', 'bse': 'bj', 'xbse': 'bj', '北京证券交易所': 'bj', '北交所': 'bj',
}

# Fund manager's 2026-05-21 product summary, section 1 (expanded on-exchange name).
# https://static.cninfo.com.cn/finalpage/2026-05-21/1225318783.PDF#page=1
DISCLOSED_NAMES = {('sz', '164902'): '交银添利 LOF'}


def security_key(code: object, exchange: object = None, *, infer: bool = True) -> tuple[str, str] | None:
    value = str(code or '').strip().lower()
    prefix, suffix = '', ''
    if not value.isascii() or not value.isdigit():
        match = re.fullmatch(r'([a-z]+)[.]?([0-9]{6})|([0-9]{6})[.]([a-z]+)', value)
        if not match:
            return None
        prefix, value, suffix = match[1] or '', match[2] or match[3], match[4] or ''
    if len(value) > 6:
        return None
    value = value.zfill(6)
    declared = {str(part).strip().lower() for part in (prefix, suffix, exchange) if part}
    markets = {_EXCHANGES.get(part) for part in declared}
    if markets:
        if None in markets or len(markets) != 1:
            return None
        return next(iter(markets)), value
    if infer:
        # Use the market conventions already used by the A-share/fund providers.
        market = 'sh' if em_secid(value).startswith('1.') else a_prefix(value)
        return market, value
    return None


def row_key(row: Mapping, *, code: object = None, infer: bool = True) -> tuple[str, str] | None:
    return security_key(row.get('code') or row.get('symbol') or code, row.get('exchange'), infer=infer)


def valid_name(value: object, code: str) -> str:
    name = ' '.join(str(value or '').split())
    if (not name or len(name) > 40 or name == code or name.isdigit()
            or name.lower() in {'none', 'nan', 'null', 'unknown', 'etf', 'n/a'}
            or name in {'未知', '待确认', '股票', '基金', '-', '--'}
            or any(ord(char) < 32 or char in '|｜<>' for char in name)):
        return ''
    return name


def quote_names(quotes: Mapping | None) -> dict[tuple[str, str], str]:
    names = {}
    for code, quote in (quotes or {}).items():
        if not isinstance(quote, Mapping):
            continue
        # Bare code keys from providers without market metadata are insufficient.
        key = security_key(code, quote.get('exchange'), infer=False)
        name = valid_name(quote.get('name'), key[1]) if key else ''
        if name:
            names[key] = name
    return names


def display_names(quotes: Mapping | None = None) -> dict[tuple[str, str], str]:
    import datahub

    return {**datahub.cached_listed_names(), **quote_names(quotes), **DISCLOSED_NAMES}


def _with_name(row, name):
    return {**row, 'name': name} if name and name != row.get('name') else row


def with_display_name(row, names):
    return _with_name(row, names.get(row_key(row)))


def with_snapshot_names(snapshot, names=None):
    """Project names on already saved decisions without mutating the artifact."""
    names = display_names() if names is None else names
    result = dict(snapshot)
    identities = {}
    for section in ('holdings', 'formal_top5', 'formal_top15_watch', 'monitor_pool'):
        rows = snapshot.get(section)
        if isinstance(rows, list):
            named_rows = []
            for row in rows:
                if not isinstance(row, Mapping):
                    named_rows.append(row)
                    continue
                key = row_key(row)
                symbol = key or security_key(row.get('code') or row.get('symbol'))
                if symbol:
                    identities.setdefault(symbol[1], set()).add(key)
                named_rows.append(_with_name(row, names.get(key)))
            result[section] = named_rows
    plans = snapshot.get('plans')
    if isinstance(plans, Mapping):
        updated = {}
        for code, plan in plans.items():
            key = row_key(plan, code=code) if isinstance(plan, Mapping) else None
            if key and not row_key(plan, code=code, infer=False):
                plan_key = security_key(code, infer=False)
                if plan_key and plan_key[1] == key[1]:
                    key = plan_key
                else:
                    matches = identities.get(key[1], {key})
                    key = next(iter(matches)) if len(matches) == 1 else None
            updated[code] = _with_name(plan, names[key]) if key in names else plan
        result['plans'] = updated
    return result
