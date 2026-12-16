"""Read optional, operator-controlled execution evidence without changing prices or positions."""
from datetime import datetime, timedelta
import json
import math
import os
from pathlib import Path


def _instant(value):
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return stamp if stamp.tzinfo else None
    except ValueError:
        return None


def _number(value):
    return type(value) in (int, float) and abs(value) < 10 ** 20 and math.isfinite(value)


def bind_execution_evidence(pool, quotes, run_id, now):
    """Never infer sellability from position size, or a quotation basis from volume."""
    path = os.getenv("FOLIANT_INTRADAY_EVIDENCE_FILE")
    if not path:
        return {"status": "not_configured"}
    try:
        with Path(path).open("rb") as stream:
            raw = stream.read(2_000_001)
            if len(raw) > 2_000_000:
                return {"status": "invalid_size"}
            data = json.loads(raw)
        if (not isinstance(data, dict) or data.get("version") != 1 or not run_id
                or data.get("selection_run_id") != run_id or not isinstance(data.get("holdings"), dict)):
            return {"status": "wrong_snapshot"}
    except (OSError, ValueError):
        return {"status": "unavailable"}
    matched = 0
    for position in pool:
        code = position["symbol"]
        proof = data["holdings"].get(code)
        quote = quotes.get(code)
        if ("holding" not in position["sources"] or not isinstance(proof, dict)
                or not isinstance(quote, dict) or proof.get("exchange") != position["exchange"]
                or position["exchange"] in (None, "", "unknown")):
            continue
        at = _instant(proof.get("sellability_as_of"))
        sellable = proof.get("sellable_quantity")
        if (proof.get("sellability_source") != "broker" or not proof.get("broker_receipt")
                or not at or at.astimezone(now.tzinfo).date() != now.date()
                or not timedelta(0) <= now - at <= timedelta(minutes=8)
                or not _number(proof.get("quantity")) or proof["quantity"] != position["quantity"]
                or not _number(sellable) or not 0 <= sellable <= position["quantity"]):
            continue
        if (not quote.get("price_actionable") or quote.get("quote_time_source") != "provider"
                or not proof.get("quote_receipt") or not proof.get("quote_provider")
                or proof["quote_provider"] != quote.get("quote_provider")
                or not _instant(proof.get("quote_as_of"))
                or _instant(proof.get("quote_as_of")) != _instant(quote.get("quote_as_of"))
                or not _number(proof.get("price")) or proof["price"] != quote.get("price")
                or proof.get("adjustment_basis") != "qfq" or quote.get("quote_adjustment") not in ("", "qfq")
                or type(proof.get("tradeable")) is not bool):
            continue
        if position.get("sellability_source") and position.get("sellable_quantity") != sellable:
            continue
        position.update(sellability_source="broker", sellable_quantity=sellable,
                        sellability_as_of=at.astimezone(now.tzinfo).isoformat())
        quote.update(quote_adjustment="qfq", tradeable=proof["tradeable"] and not quote.get("trading_blocked"))
        matched += 1
    return {"status": "checked", "matched": matched}
