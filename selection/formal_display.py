"""Presentation fields bound to the same immutable valuation inputs as the ranking."""
import logging
import re

from data.valuation_contract import number


_MISSING_PE = re.compile(
    r"(?:(?<![a-z])P\.?E\.?\s*(?:\(?TTM\)?)?|市盈率)[\s（()）]*"
    r"(?:数据|数值|指标)?(?:为|仍|暂)?(?:未知|缺失|不详|未提供|不可得|暂无)",
    re.IGNORECASE,
)


def frozen_pe_ttm(store, metadata, codes):
    manifest_id = metadata.get("manifest_id")
    as_of = str(metadata.get("valuation_as_of") or "")
    if not manifest_id or not as_of or not codes:
        return {}
    try:
        frame = store.load_valuations_from_manifest(manifest_id, symbols=codes)
    except Exception as exc:
        # The published membership is still available if this optional read fails.
        logging.getLogger(__name__).warning("Frozen display valuation unavailable: %s", type(exc).__name__)
        return {}
    values = {}
    for row in frame.itertuples(index=False):
        if row.quality_status != "ok" or str(row.trade_date)[:10] != as_of:
            continue
        pe = number(row.pe_ttm)
        if pe:
            values.setdefault(str(row.symbol), set()).add(pe)
    return {code: next(iter(prices)) for code, prices in values.items() if len(prices) == 1}


def formal_display_rows(store, formal):
    artifacts = formal.get("artifacts") or {}

    def rows(name):
        return [row for row in (artifacts.get(name) or {}).get("payload") or []
                if isinstance(row, dict)]

    def code(row):
        return str(row.get("symbol") or row.get("code") or "")

    top15, top5 = rows("formal_top15"), rows("formal_top5")
    overlay = {code(row): row for row in rows("display_overlay")}
    reviews = {code(row): row for row in rows("ai_review")}
    metadata = formal.get("metadata") or {}
    prices = frozen_pe_ttm(store, metadata, {code(row) for row in top15 + top5})

    def decorate(row):
        symbol = code(row)
        display = {**overlay.get(symbol, {}), **reviews.get(symbol, {}), **row}
        if metadata.get("manifest_id"):
            display["pe_ttm"] = prices.get(symbol)
            pe = display["pe_ttm"]
            review = reviews.get(symbol, {})
            if pe is not None and any(_MISSING_PE.search(str(reason or "")) for reason in
                                      (display.get("debate_reason"), review.get("reason"))):
                note = f"当期冻结市盈率为 {pe:.2f}。原点评称市盈率缺失，其结论待复核。"
                display.update(debate_reason=note, debate_verdict="待复核", debate_confidence=None)
                for key, value in (("reason", note), ("verdict", "待复核"), ("confidence", None), ("action", None)):
                    if key in review and display.get(key) == review[key]:
                        display[key] = value
        elif "pe_ttm" in display:
            display["pe_ttm"] = number(display["pe_ttm"]) or None
        return display

    return [decorate(row) for row in top15], [decorate(row) for row in top5]
