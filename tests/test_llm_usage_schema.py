import os
import sqlite3
from uuid import uuid4

import pytest

from core import llm_usage


def test_sqlite_legacy_usage_preserves_rows_and_adds_missing_cache_column(tmp_path, monkeypatch):
    path = tmp_path / 'usage.db'
    monkeypatch.setattr(llm_usage, '_table_ready', False)
    monkeypatch.setattr(llm_usage, 'USE_POSTGRES', False)
    monkeypatch.setattr(llm_usage, '_connect', lambda _: sqlite3.connect(path))
    with sqlite3.connect(path) as conn:
        conn.execute('CREATE TABLE llm_usage (ts TEXT, cache_hit_tokens INTEGER)')
        conn.execute("INSERT INTO llm_usage VALUES ('sample', 9)")
    llm_usage._ensure_table()
    assert llm_usage._table_ready
    with sqlite3.connect(path) as conn:
        assert conn.execute('SELECT cache_hit_tokens, cache_miss_tokens FROM llm_usage').fetchone() == (9, 0)


@pytest.mark.skipif(os.getenv('RUN_POSTGRES_INTEGRATION') != '1', reason='isolated PostgreSQL required')
def test_postgres_usage_initialization_migrates_once_then_works_read_only(monkeypatch):
    from core.db_compat import _PGConnection

    schema = 'test_usage_' + uuid4().hex
    with _PGConnection() as conn:
        conn.execute(f'CREATE SCHEMA {schema}')

    def connect(_):
        conn = _PGConnection()
        conn.execute(f'SET search_path TO {schema}')
        return conn

    monkeypatch.setattr(llm_usage, '_table_ready', False)
    monkeypatch.setattr(llm_usage, '_connect', connect)
    try:
        llm_usage.record('sample', 'local:test', cache_hit_tokens=7)
        assert llm_usage._table_ready
        with connect(None) as conn:
            conn.execute('ALTER TABLE llm_usage DROP COLUMN cache_miss_tokens')
        llm_usage._table_ready = False
        llm_usage.record('sample', 'local:test', cache_miss_tokens=3)
        assert llm_usage._table_ready

        def read_only(_):
            conn = connect(None)
            conn.execute('SET TRANSACTION READ ONLY')
            return conn

        monkeypatch.setattr(llm_usage, '_connect', read_only)
        llm_usage._table_ready = False
        totals = llm_usage.summary()['totals']
        assert (totals['calls'], totals['cache_hit_tokens'], totals['cache_miss_tokens']) == (2, 7, 3)
    finally:
        with _PGConnection() as conn:
            conn.execute(f'DROP SCHEMA {schema} CASCADE')
