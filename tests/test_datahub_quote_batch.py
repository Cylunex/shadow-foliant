from __future__ import annotations

import json
from contextlib import nullcontext
from unittest.mock import Mock, call, patch

import _bootstrap  # noqa: F401
import datahub


def test_invalid_prices_recover_only_missing_symbols_and_partial_batches_do_not_stick(monkeypatch):
    from data.sources import sina

    for source in ("fuyao", "zzshare", "eltdx", "tdx_python", "easy_tdx", "mairui", "moma"):
        monkeypatch.setattr(datahub, f"_{source}_available", lambda: False)
    monkeypatch.setattr("data.provider_governor.provider_slot", lambda *a, **kw: nullcontext())
    monkeypatch.setattr(datahub, "_STATS", {})
    monkeypatch.setattr(datahub, "_CACHE_ON", True)
    monkeypatch.setattr(datahub, "_name_remember", lambda rows: None)
    cache = {}
    monkeypatch.setattr(datahub, "_cache_get", lambda key, ttl: cache.get(key))
    monkeypatch.setattr(datahub, "_cache_put", lambda key, rows, ttl: cache.__setitem__(key, rows))
    adapter = Mock()
    adapter.get_quotes.return_value = {
        "600001": {"price": 10, "quote_time": "2026-10-20T10:00:00+08:00"},
        "600002": {"price": 0}, "600003": {"price": float("nan")},
        "600004": {"price": True}, "600005": {"price": float("inf")}, "600006": {"name": "丙"},
    }
    monkeypatch.setattr(datahub, "_adapter", lambda: adapter)
    fallback = Mock(return_value={"600001": {"price": 20}, "sh600002": {"price": 9}})
    monkeypatch.setattr(datahub, "_quotes_tencent", fallback)
    monkeypatch.setattr(datahub, "_quotes_eastmoney", lambda codes: {})
    monkeypatch.setattr(sina.C, "throttle", lambda *a: None)
    monkeypatch.setattr(sina.C, "http_get_text", lambda *a, **kw: 'var hq_str_sh600003="丙,0,9,0,0,0,0,0,0,0";')
    adapter.get_quotes_sina.side_effect = sina.quotes

    codes = ["600001", "sh600002", "600003", "600004", "600005", "600006", "600006"]
    result = datahub.quotes(codes)
    assert set(result) == {"600001", "600002"}
    assert result["600001"]["price"] == 10 and result["600001"]["quote_time_source"] == "provider"
    assert result["600002"]["source"] == "tencent"
    assert fallback.call_args_list == [call(["600002", "600003", "600004", "600005", "600006"])]
    assert not cache
    adapter.get_quotes.return_value = {f"60000{i}": {"price": str(i)} for i in range(1, 7)}
    first = datahub.quotes(codes)
    assert len(first) == 6 and first["600001"]["price"] == 1
    first["600001"]["price"] = 0
    second = datahub.quotes(codes=iter(codes[:-1]))
    assert len(second) == 6 and second["600001"]["price"] == 1
    second["600001"]["position"] = 42
    assert "position" not in datahub.quotes(codes)["600001"]
    assert adapter.get_quotes.call_count == 2


def test_quote_budget_never_rounds_remaining_time_up_to_a_second(monkeypatch):
    for source in ("fuyao", "zzshare", "eltdx", "tdx_python", "easy_tdx", "mairui", "moma"):
        monkeypatch.setattr(datahub, f"_{source}_available", lambda: False)
    monkeypatch.setenv("DATAHUB_QUOTES_BUDGET_SECONDS", "5")
    monkeypatch.setattr(datahub, "_time", Mock(monotonic=Mock(side_effect=[100, 104.75, 105])))
    route = Mock(return_value={})
    monkeypatch.setattr(datahub, "_route", route)
    assert datahub.quotes(["600001"], use_cache=False) == {}
    assert route.call_count == 1
    assert route.call_args.kwargs["timeout"] == 0.25


def test_partial_provider_batch_continues_for_missing_fund_and_preserves_batch_time():
    calls = []

    def route(_capability, sources, empty=None, timeout=None):
        name, thunk = sources[0]
        calls.append(name)
        if name == "a_stock":
            return {"600001": {"price": 10.0, "name": "甲"}}
        if name == "eastmoney":
            return {"510300": {"price": 4.2, "name": "ETF"}}
        return empty

    with patch.object(datahub, "_route", side_effect=route), \
            patch.object(datahub, "_name_remember"), \
            patch.object(datahub, "_fuyao_available", return_value=False), \
            patch.object(datahub, "_zzshare_available", return_value=False), \
            patch.object(datahub, "_eltdx_available", return_value=False), \
            patch.object(datahub, "_tdx_python_available", return_value=False), \
            patch.object(datahub, "_easy_tdx_available", return_value=False), \
            patch.object(datahub, "_mairui_available", return_value=False), \
            patch.object(datahub, "_moma_available", return_value=False):
        result = datahub.quotes.__wrapped__(["600001", "510300"])

    assert calls == ["a_stock", "tencent", "eastmoney"]
    assert set(result) == {"600001", "510300"}
    assert all(row.get("retrieved_at") for row in result.values())
    assert all(row.get("quote_time_source") == "batch_retrieved_at"
               for row in result.values())


def test_atomic_quote_sources_remain_available_when_composite_bucket_is_empty():
    calls = []

    def route(_capability, sources, empty=None, timeout=None):
        name, thunk = sources[0]
        calls.append(name)
        if name == "a_stock":
            return {}
        if name == "tencent":
            return {"159516": {"price": 0.666, "name": "ETF"}}
        return empty

    with patch.object(datahub, "_route", side_effect=route), \
            patch.object(datahub, "_name_remember"), \
            patch.object(datahub, "_fuyao_available", return_value=False), \
            patch.object(datahub, "_zzshare_available", return_value=False), \
            patch.object(datahub, "_eltdx_available", return_value=False), \
            patch.object(datahub, "_tdx_python_available", return_value=False), \
            patch.object(datahub, "_easy_tdx_available", return_value=False), \
            patch.object(datahub, "_mairui_available", return_value=False), \
            patch.object(datahub, "_moma_available", return_value=False):
        result = datahub.quotes.__wrapped__(["159516"])

    assert calls == ["a_stock", "tencent"]
    assert result["159516"]["source"] == "tencent"


def test_sina_prefix_maps_shenzhen_lof_without_exchange_collision():
    from data.sources._common import sina_code

    assert sina_code("159516") == "sz159516"
    assert sina_code("160723") == "sz160723"
    assert sina_code("510880") == "sh510880"


def test_listed_name_cache_separates_exchanges_and_rejects_unqualified_names(monkeypatch):
    from data.listed_security_names import display_names, with_display_name

    cache = {}
    monkeypatch.setattr(datahub, "_cache_get", lambda key, _ttl: cache.get(key))
    monkeypatch.setattr(datahub, "_cache_put", lambda key, value, _ttl: cache.__setitem__(
        key, json.loads(json.dumps(value))))
    datahub._name_remember({"000001": {"exchange": "sh", "name": "沪市名称"}})
    datahub._name_remember({"000001": {"exchange": "sz", "name": "深市名称"}})
    datahub._name_remember({"000001": {"name": "未提供交易所的名称"}})

    names = display_names()
    assert with_display_name({"code": "000001.SZ"}, names)["name"] == "深市名称"
    assert with_display_name({"code": "000001", "exchange": "SSE"}, names)["name"] == "沪市名称"
    conflict = {"code": "000001.SZ", "exchange": "SSE", "name": "原名"}
    assert with_display_name(conflict, names) == conflict


def test_fuyao_partial_batch_falls_through_and_priority_is_configurable():
    calls = []

    def route(_capability, sources, empty=None, timeout=None):
        name, thunk = sources[0]
        calls.append(name)
        if name == "fuyao_aicubes":
            return {"600001": {"price": 10.0, "quote_time": "2026-09-14T15:00:00+08:00"}}
        if name == "a_stock":
            return {"510300": {"price": 4.2}}
        return empty

    with patch.dict("os.environ", {"FUYAO_AICUBES_PRIORITY_TIER": "1"}), \
            patch.object(datahub, "_route", side_effect=route), \
            patch.object(datahub, "_name_remember"), \
            patch.object(datahub, "_fuyao_available", return_value=True), \
            patch.object(datahub, "_zzshare_available", return_value=False), \
            patch.object(datahub, "_eltdx_available", return_value=False), \
            patch.object(datahub, "_tdx_python_available", return_value=False), \
            patch.object(datahub, "_easy_tdx_available", return_value=False), \
            patch.object(datahub, "_mairui_available", return_value=False), \
            patch.object(datahub, "_moma_available", return_value=False):
        result = datahub.quotes.__wrapped__(["600001", "510300"])

    assert calls == ["a_stock", "fuyao_aicubes"]
    assert set(result) == {"600001", "510300"}
    assert result["600001"]["quote_time_source"] == "provider"


def test_fuyao_route_stats_expose_only_allowlisted_failure_diagnostics():
    from data.sources import fuyao_aicubes

    datahub._STATS.clear()
    try:
        with patch.object(fuyao_aicubes, "capability_status", return_value={
            "capabilities": {"snapshot": {
                "status": "degraded",
                "code": 5001,
                "failure_category": "upstream_unavailable",
                "http_status": 200,
                "request_id": "request_safe",
                "message": "must not leak",
            }},
        }):
            diagnostic = datahub._failure_diagnostic("quotes", "fuyao_aicubes")
        datahub._record("quotes:fuyao_aicubes", False, .2, diagnostic)
        stats = datahub.source_stats()["quotes:fuyao_aicubes"]
    finally:
        datahub._STATS.clear()

    assert stats["failure_code"] == 5001
    assert stats["failure_category"] == "upstream_unavailable"
    assert stats["http_status"] == 200
    assert stats["request_id"] == "request_safe"
    assert "message" not in stats
    assert "must not leak" not in repr(stats)
