import json
import os

from core import briefing
from webui.mobile_market_briefing import read_market_briefing


def test_missing_and_partial_saved_briefings_never_start_a_scan(tmp_path, monkeypatch):
    path = tmp_path / "saved.json"
    monkeypatch.setattr(briefing, "_cache_path", lambda: str(path))

    def fail_scan(*args, **kwargs):
        raise AssertionError("a saved briefing read must never start a scan")

    monkeypatch.setattr(briefing, "build_briefing", fail_scan)
    empty = {"saved_at": None, "indices": [], "sectors_up": [], "sectors_down": [], "candidates": [],
             "sell": [], "hold_buy": [], "holding_signals_status": "unavailable"}
    assert read_market_briefing() == empty
    path.write_text("incomplete", encoding="utf-8")
    assert read_market_briefing() == empty
    path.write_text(json.dumps({"scanned": 0, "buy": [None, {"code": "000001", "price": float("nan")}]}))
    result = read_market_briefing()
    assert result["saved_at"] == int(path.stat().st_mtime)
    assert result["candidates"] == [{"rank": 2, "code": "000001", "name": None, "price": None, "score": None}]


def test_saved_market_sections_project_only_public_quote_and_candidate_fields(tmp_path, monkeypatch):
    path = tmp_path / "saved.json"
    monkeypatch.setattr(briefing, "_cache_path", lambda: str(path))
    secret = "private-document-or-holding"
    path.write_text(json.dumps({
        "scanned": 13, "partial": True, "notes": secret,
        "hold_buy": [{"name": secret}, {"code": "000001", "name": "样例", "buy_reason": "企稳", "analysis": secret}],
        "sell": [{"reason": secret}, {"code": "600001", "name": "样例二", "sell_score": 2,
                                     "sell_reasons": ["破位", None, "x" * 81], "note": secret}],
        "market": {
            "indices": [{"name": "上证指数", "v": "3201.24 (+1.20%)", "comment": secret}],
            "sector_top": [{"板块": "银行", "涨跌幅": 2.31, "领涨": "样例银行", "source": secret}],
            "sector_bottom": [{"板块": "运输", "涨跌幅": -1.2}],
        },
        "buy": [
            {"code": "SZ000001", "name": "样例", "composite": 0, "price": 10.1, "analysis": secret},
            {"code": secret, "name": secret},
        ],
    }), encoding="utf-8")
    os.utime(path, (1_700_000_000, 1_700_000_000))
    result = read_market_briefing()
    assert result == {
        "saved_at": 1_700_000_000,
        "indices": [{"name": "上证指数", "value": 3201.24, "change_pct": 1.2}],
        "sectors_up": [{"name": "银行", "change_pct": 2.31, "leader": "样例银行"}],
        "sectors_down": [{"name": "运输", "change_pct": -1.2, "leader": None}],
        "candidates": [{"rank": 1, "code": "SZ000001", "name": "样例", "price": 10.1, "score": 0.0}],
        "holding_signals_status": "partial",
        "sell": [{"code": "600001", "name": "样例二", "score": 2.0, "reasons": ["破位"]}],
        "hold_buy": [{"code": "000001", "name": "样例", "reason": "企稳"}],
    }
    assert secret not in repr(result)
