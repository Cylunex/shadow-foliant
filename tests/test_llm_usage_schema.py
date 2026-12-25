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


def test_usage_merges_sdk_receipts_by_request_and_shanghai_day(tmp_path, monkeypatch):
    import json
    from datetime import datetime, timedelta, timezone

    db, outbox = tmp_path / 'usage.db', tmp_path / 'usage.jsonl'
    monkeypatch.setattr(llm_usage, '_table_ready', False)
    monkeypatch.setattr(llm_usage, 'USE_POSTGRES', False)
    monkeypatch.setattr(llm_usage, '_connect', lambda _: sqlite3.connect(db))
    monkeypatch.setenv('SHADOW_LLM_USAGE_OUTBOX', str(outbox))
    llm_usage.record('plan_execute', 'direct:test', 8, 2)
    stamp = (datetime.now(timezone.utc) - timedelta(days=2)).replace(hour=17)
    day = (stamp + timedelta(hours=8)).date().isoformat()
    event = dict(app_id='foliant', agent_id='foliant-plan-execute', request_id='opaque-id',
                 started_at=stamp.isoformat(), status='success', input_tokens=80, output_tokens=20,
                 cached_tokens=53, provider='local', actual_model='model', body='private-body')
    events = [event, event, dict(event, app_id='other', request_id='foreign'),
              dict(event, started_at=(stamp - timedelta(days=9)).isoformat(), request_id='old'),
              dict(event, request_id='failed', status='error', input_tokens=None,
                   output_tokens=None, cached_tokens=None)]
    outbox.write_text(''.join(json.dumps(value) + '\n' for value in events))
    result = llm_usage.summary(7)
    assert result['sources'] == {'direct_calls': 1, 'platform_calls': 2, 'platform_status': 'ok'}
    assert result['totals']['calls'] == 3 and result['totals']['failure_calls'] == 1
    assert result['totals']['total_tokens'] == 110
    assert result['totals']['cache_hit_tokens'] == 53
    assert result['totals']['cache_miss_tokens'] == 27
    assert result['by_day'][0]['day'] == day and result['by_day'][0]['calls'] == 2
    assert result['recent'][0]['provider'] == 'direct'
    assert result['by_call_type'][0]['calls'] == 3
    assert 'opaque-id' not in str(result) and 'private-body' not in str(result)
    assert llm_usage.summary(7) == result
    with outbox.open('ab') as stream:
        stream.write(b'{"incomplete":')
    partial = llm_usage.summary(7)
    assert partial['sources']['platform_status'] == 'partial'
    assert partial['totals'] == result['totals']
    outbox.unlink()
    missing = llm_usage.summary(7)
    assert missing['sources']['platform_status'] == 'unavailable'
    assert missing['totals']['total_tokens'] == 10
