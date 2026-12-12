"""Bound research journal SQL traffic independently of revision and work counts."""
import sqlite3

import pytest

from data.reliability_store import ReliabilityStore
from data.research_store import ResearchStore


@pytest.fixture
def journal(tmp_path):
    statements, fetched = [], []

    def connect(path):
        conn = sqlite3.connect(path)
        conn.set_trace_callback(statements.append)

        def trace_row(cursor, row):
            fetched.append(row)
            return row

        conn.row_factory = trace_row
        return conn

    store = ResearchStore(str(tmp_path / "research.db"), connect_fn=connect)
    statements.clear()
    fetched.clear()
    return ReliabilityStore(store), statements, fetched


def test_latest_revisions_only_cross_the_driver_boundary(journal):
    repo, statements, fetched = journal
    keys = [f"item-{i:03}" for i in range(501)]
    with repo.transaction() as cur:
        for identity in keys:
            old = repo.append(cur, "case", identity, "owner", {"text": "old"})
            repo.append(cur, "case", identity, "owner", {"text": "new"}, old)
        for kind, owner in (("case", "other"), ("other", "owner")):
            previous = None
            for _ in range(3):
                previous = repo.append(cur, kind, keys[0], owner, {"text": "private"}, previous)
    statements.clear()
    result = repo.get_many("case", iter([*keys, keys[0], "missing"]), owner="owner")
    assert result == {key: {"object_id": key, "revision": 2, "text": "new"} for key in keys}
    assert len(statements) == 2
    assert len(fetched) == len(keys)


def test_claim_updates_all_selected_work_once_in_priority_order(journal):
    repo, statements, _ = journal
    now = "2026-01-01T00:00:00+00:00"
    with repo.transaction() as cur:
        cur.executemany("INSERT INTO research_reliability_work VALUES (?,?,?,?,?,?,?,?)",
                        [(str(i), "execution", i, "pending", 0, now, "{}", now) for i in range(161)])
    statements.clear()
    selected = repo.claim("execution", now=now)
    assert [item["work_id"] for item in selected] == list(map(str, range(160)))
    assert all(item["attempt"] == 1 for item in selected)
    assert sum(query.startswith("UPDATE") for query in statements) == 1
    assert repo.claim("execution", now=now) == [{"work_id": "160", "attempt": 1}]
    statements.clear()
    assert repo.claim("execution", now=now) == []
    assert not any(query.startswith("UPDATE") for query in statements)
    retry = repo.claim("execution", now="2026-01-01T00:15:00+00:00", limit=1)
    assert retry == [{"work_id": "0", "attempt": 2}]


def test_claim_symbol_generator_preserves_scope_and_backoff(journal):
    repo, _, _ = journal
    now = "2026-01-01T00:00:00+00:00"
    for symbol, day in (("a", "today"), ("b", "today"), ("a", "tomorrow")):
        repo.enqueue("execution", f"{symbol}-{day}", {"symbol": symbol, "trade_date": day},
                     available_at=now)
    assert repo.claim("execution", now=now, symbols=iter(())) == []
    rows = repo.claim("execution", now=now, trade_date="today", symbols=iter(["a", "a"]))
    assert [(r["symbol"], r["trade_date"]) for r in rows] == [("a", "today")]
    remaining = repo.claim("execution", now=now)
    assert {(r["symbol"], r["trade_date"]) for r in remaining} == {("a", "tomorrow"), ("b", "today")}
