"""Web and mobile readers share fresh values even under concurrent requests."""

from concurrent.futures import Future, ThreadPoolExecutor
from threading import Event
from unittest.mock import Mock, call

import pytest

from webui import api_server, read_cache
from webui.portfolio_quotes import portfolio_quotes


@pytest.fixture(autouse=True)
def isolated_cache(monkeypatch):
    monkeypatch.setattr(read_cache, "_MEM_CACHE", {})
    monkeypatch.setattr(read_cache, "_NEXT_PRUNE", 0)
    monkeypatch.setattr("cache.cache_get", lambda key: None)
    monkeypatch.setattr("cache.cache_set", lambda key, value, ttl: None)


@pytest.mark.parametrize("failure", [False, True])
def test_concurrent_miss_shares_one_read_and_can_retry(monkeypatch, failure):
    waiting = Event()

    class TrackedFuture(Future):
        def result(self, timeout=None):
            waiting.set()
            return super().result(timeout=2)

    def compute():
        assert waiting.wait(timeout=2)
        if failure:
            raise ValueError("provider unavailable")
        return 42

    monkeypatch.setattr(read_cache, "Future", TrackedFuture)
    source = Mock(side_effect=compute)
    with ThreadPoolExecutor(max_workers=2) as pool:
        reads = [pool.submit(read_cache._cache_or, "shared", 10, source) for _ in range(2)]
        for read in reads:
            if failure:
                with pytest.raises(ValueError, match="provider unavailable"):
                    read.result(timeout=3)
            else:
                assert read.result(timeout=3) == 42
    source.assert_called_once_with()
    assert read_cache._cache_or("shared", 10, lambda: 43) == (43 if failure else 42)


def test_stalled_reader_cannot_block_retries_or_overwrite_a_fresh_result(monkeypatch):
    now = 1000
    monkeypatch.setattr(read_cache, "monotonic", lambda: now)
    writes = Mock()
    monkeypatch.setattr("cache.cache_set", writes)
    started, release = Event(), Event()

    def stalled():
        started.set()
        assert release.wait(timeout=2)
        return "late"

    with ThreadPoolExecutor(max_workers=1) as pool:
        slow = pool.submit(read_cache._cache_or, "shared", 600, stalled)
        try:
            assert started.wait(timeout=2)
            now += read_cache._READ_TIMEOUT
            assert read_cache._cache_or("shared", 600, lambda: "fresh") == "fresh"
        finally:
            release.set()
        assert slow.result(timeout=2) == "late"
    assert read_cache._cache_or("shared", 600, lambda: "miss") == "fresh"
    writes.assert_called_once_with("shared", "fresh", 600)


def test_recursive_read_fails_fast_across_nested_keys_and_deadline_pool():
    read = read_cache._cache_or

    def repeat(key):
        with pytest.raises(RuntimeError, match="recursive read"):
            read(key, 10, lambda: 1)
        return 2

    assert read("outer", 10, lambda: read("inner", 10, lambda: repeat("outer"))) == 2
    assert read("pool", 10, lambda: read_cache._with_deadline(
        lambda: repeat("pool"), 1, None)) == 2


def test_cache_bounds_live_entries_and_prunes_expired_revisions(monkeypatch):
    now = 1000
    monkeypatch.setattr(read_cache, "monotonic", lambda: now)
    monkeypatch.setattr(read_cache, "_MAX_ENTRIES", 3)
    read = read_cache._cache_or
    assert read("holdings", 120, lambda: 1) == 1
    read("inactive", 120, lambda: 2)
    read("snapshot:v1", 10, lambda: 3)
    assert read("holdings", 120, lambda: 4) == 1
    read("snapshot:v2", 10, lambda: 5)
    assert set(read_cache._MEM_CACHE) == {"holdings", "snapshot:v1", "snapshot:v2"}
    now += 10
    assert read("snapshot:v2", 10, lambda: 6) == 6
    now += 50
    read("snapshot:v3", 10, lambda: 7)
    assert set(read_cache._MEM_CACHE) == {"holdings", "snapshot:v3"}


def test_expired_queued_call_never_fetches(monkeypatch):
    release = Event()
    fetch = Mock()
    with ThreadPoolExecutor(max_workers=1) as pool:
        monkeypatch.setattr(read_cache, "_DEADLINE_POOL", pool)
        pool.submit(release.wait, 2)
        try:
            assert read_cache._with_deadline(fetch, 0, {}) == {}
        finally:
            release.set()
    fetch.assert_not_called()


def test_xray_reuses_quotes_but_recalculates_on_holding_changes(monkeypatch):
    holdings = [{"code": f"{i:06d}", "quantity": 1, "cost_price": 8} for i in range(1, 24)]
    source = Mock(side_effect=lambda codes: {code: {"price": 10} for code in codes})
    monkeypatch.setattr("portfolio_db.portfolio_db.get_all_stocks", lambda: holdings)
    monkeypatch.setattr("datahub.quotes", source)
    assert api_server.portfolio_xray()["data"]["total_mv"] == 230
    holdings[0]["quantity"] = 2
    assert api_server.portfolio_xray()["data"]["total_mv"] == 240
    assert len(portfolio_quotes(holdings)) == 23
    source.assert_called_once_with([row["code"] for row in holdings])


def test_small_news_page_does_not_truncate_sentiment_or_larger_pages(monkeypatch):
    stale = {"market_flash": [{"title": "old"}], "market_news_senti": {"total_news": 1},
             "news_ai": {"analysis": "old"}}
    monkeypatch.setattr("cache.cache_get", stale.get)
    monkeypatch.setattr(api_server, "_llm_analyze", lambda *a, **kw: {"analysis": "new"})
    source = Mock(side_effect=lambda n: [{"title": str(i)} for i in range(n)])
    monkeypatch.setattr("datahub.market_news", source)
    assert api_server.market_flash_news(0)["data"] == []
    assert len(api_server.market_flash_news(2)["data"]) == 2
    assert api_server.market_news_sentiment()["data"]["total_news"] == 60
    assert api_server.market_news_ai()["data"]["analysis"] == "new"
    assert len(api_server.market_flash_news(75)["data"]) == 75
    assert len(api_server.market_flash_news(3)["data"]) == 3
    assert source.call_args_list == [call(60), call(75)]


def test_empty_news_does_not_cache_an_empty_sentiment(monkeypatch):
    monkeypatch.setattr("datahub.market_news", Mock(side_effect=[[], [{"title": "示例"}]]))
    assert api_server.market_news_sentiment()["data"]["total_news"] == 0
    assert api_server.market_news_sentiment()["data"]["total_news"] == 1
