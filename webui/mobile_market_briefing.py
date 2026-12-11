"""Project the stored morning briefing into the personal mobile reader's market views."""
from __future__ import annotations

import math
import re

_INDEX_QUOTE = re.compile(r"(-?\d+(?:\.\d+)?)\s*\(([+-]?\d+(?:\.\d+)?)%\)")
_STOCK_CODE = re.compile(r"(?:(?:SH|SZ|BJ)\.?\d{6}|\d{6}(?:\.(?:SH|SS|SZ|BJ))?)", re.IGNORECASE)


def _label(value):
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text if text and len(text) <= 80 and text.isprintable() else None


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    try:
        number = float(value)
    except (ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _rows(value, limit):
    if isinstance(value, list):
        for index, row in enumerate(value[:limit], start=1):
            if isinstance(row, dict):
                yield index, row


def _sectors(rows):
    return [
        {"name": name, "change_pct": _number(row.get("涨跌幅")), "leader": _label(row.get("领涨"))}
        for _, row in _rows(rows, 20) if (name := _label(row.get("板块")))
    ]


def _holding_signals(value, *, selling):
    signals = []
    for _, row in _rows(value, 30):
        code = _label(row.get("code")) or ""
        if not _STOCK_CODE.fullmatch(code):
            continue
        signal = {"code": code, "name": _label(row.get("name"))}
        if selling:
            reasons = row.get("sell_reasons")
            signal["score"] = _number(row.get("sell_score"))
            signal["reasons"] = [text for item in reasons[:8] if (text := _label(item))] if isinstance(reasons, list) else []
        else:
            signal["reason"] = _label(row.get("buy_reason"))
        signals.append(signal)
    return signals


def read_market_briefing():
    from core.briefing import cached_briefing

    saved = cached_briefing(force=False) or {}
    market = saved.get("market")
    market = market if isinstance(market, dict) else {}
    indices = []
    for _, row in _rows(market.get("indices"), 32):
        name = _label(row.get("name"))
        quote = _INDEX_QUOTE.fullmatch(_label(row.get("v")) or "")
        if name and quote:
            indices.append({"name": name, "value": _number(quote[1]), "change_pct": _number(quote[2])})

    candidates = []
    for rank, row in _rows(saved.get("buy"), 50):
        code = _label(row.get("code")) or ""
        if _STOCK_CODE.fullmatch(code):
            candidates.append({
                "rank": rank, "code": code, "name": _label(row.get("name")),
                "price": _number(row.get("price")), "score": _number(row.get("composite")),
            })

    has_signals = any(isinstance(saved.get(key), list) for key in ("sell", "hold_buy"))
    signals_status = "unavailable" if not has_signals or saved.get("sell_error") else "partial" if saved.get("partial") else "complete"
    return {
        "saved_at": saved.get("_cached_at"),
        "indices": indices,
        "sectors_up": _sectors(market.get("sector_top")),
        "sectors_down": _sectors(market.get("sector_bottom")),
        "candidates": candidates,
        "holding_signals_status": signals_status,
        "sell": _holding_signals(saved.get("sell"), selling=True),
        "hold_buy": _holding_signals(saved.get("hold_buy"), selling=False),
    }
