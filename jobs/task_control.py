#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Agent/Web 共用的手动任务控制层。

定时调度仍由 jobs_hub 负责；本模块只处理按需触发：
  - 提交后立即返回 run_id，不阻塞 MCP/HTTP
  - PostgreSQL 持久队列由常驻 jobs_hub 消费，提交进程退出也不会丢任务
  - worker 心跳 + 超时重入队，jobs_hub 重启后可恢复未完成任务
  - 支持幂等键，避免 Agent 重试造成同一任务重复执行
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import _bootstrap  # noqa: E402,F401

import json
import threading
import time
import traceback
import uuid
from contextlib import closing
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from application.sql_time import instant_sql
from db_compat import connect as db_connect, USE_POSTGRES
from jobs.task_health import SHANGHAI, scheduled_outcome
from jobs.task_history import dependency_satisfied, scheduled_today, today_bounds


_DB_PATH = _bootstrap.db_path('jobs_snapshots.db')
_INIT_LOCK = threading.Lock()
_INITIALIZED = False
_STALE_CHECK_LOCK = threading.Lock()
_LAST_STALE_CHECK = 0.0

_JOB_FN_ALIAS = {'wf_weekly_backtest': 'task_weekly_backtest'}
_SUBSTEP_FNS = {
    'wf_daily_strategy_scan': '_daily_strategy_scan',
    'wf_daily_candidate_pool': '_daily_candidate_pool',
    'wf_position_profit_check': '_position_profit_check',
    'wf_position_guard_check': '_position_guard_check',
}
_JOB_FN_ALIAS.update(_SUBSTEP_FNS)
_INLINE_PARENT = {
    'wf_daily_pattern_alert': 'portfolio_indicator_snapshot',
    'wf_overnight_to_rec': 'morning_strategy',
    'wf_selection_to_rec': 'unified_selection',
}


def _instant(column: str) -> str:
    return instant_sql(column, postgres=USE_POSTGRES)


def _job_started() -> str:
    return "started_at" if USE_POSTGRES else _instant("started_at")


def _now() -> str:
    return datetime.now(SHANGHAI).isoformat(timespec='seconds')


def _task_dependencies(task_name: str) -> Tuple[str, ...]:
    try:
        from automation_config import REGISTRY
        raw = REGISTRY.get(task_name, {}).get('depends_on') or ()
        if isinstance(raw, str):
            raw = (raw,)
        return tuple(str(name) for name in raw if name)
    except Exception:
        return ()


def _dependency_enabled(task_name: str) -> bool:
    try:
        from automation_config import is_enabled
        return bool(is_enabled(task_name))
    except Exception:
        # 配置层不可用时保持原有 fail-open 语义。
        return True


def _dependency_succeeded_today(task_name: str) -> bool:
    try:
        with closing(db_connect(_DB_PATH)) as conn:
            run = scheduled_today(conn.cursor(), task_name, postgres=USE_POSTGRES, prefer_success=True)
            return dependency_satisfied(run)
    except Exception:
        return False


def _dependency_active(task_name: str) -> Optional[Dict[str, Any]]:
    """已有手动/定时上游在排队或运行时复用它，避免重复执行重任务。"""
    if _scheduled_task_running(task_name):
        return {'task_name': task_name, 'status': 'running', 'kind': 'scheduled'}
    conn = None
    try:
        conn = db_connect(_DB_PATH)
        cur = conn.cursor()
        cur.execute(f'''
            SELECT run_id, status FROM manual_task_runs
            WHERE task_name = ? AND status IN ('queued', 'running')
            ORDER BY {_instant('requested_at')} DESC LIMIT 1
        ''', (task_name,))
        row = cur.fetchone()
        if row:
            return {
                'task_name': task_name, 'run_id': row[0],
                'status': str(row[1]), 'kind': 'manual',
            }
    except Exception:
        pass
    finally:
        if conn is not None:
            conn.close()
    return None


def _auto_submit_dependencies(task_name: str, max_attempts: int,
                              seen: set) -> List[Dict[str, Any]]:
    """为 Agent/Web 手动任务补齐未完成上游，保证单 worker 也不会依赖死锁。"""
    results: List[Dict[str, Any]] = []
    for dependency in _task_dependencies(task_name):
        if dependency in seen:
            chain = ' -> '.join(list(seen) + [dependency])
            raise ValueError(f'任务依赖存在循环: {chain}')
        if not _dependency_enabled(dependency):
            results.append({'task_name': dependency, 'status': 'disabled'})
            continue
        if _dependency_succeeded_today(dependency):
            results.append({'task_name': dependency, 'status': 'satisfied'})
            continue
        active = _dependency_active(dependency)
        if active:
            results.append(active)
            continue
        run = _submit_task(
            dependency,
            requested_by='dependency',
            idempotency_key=f'auto:{datetime.now(SHANGHAI).date().isoformat()}:{dependency}',
            max_attempts=max_attempts,
            seen=seen | {task_name},
        )
        results.append({
            'task_name': dependency,
            'status': run.get('status'),
            'run_id': run.get('run_id'),
            'duplicate': bool(run.get('duplicate')),
        })
    return results


_QUEUE_UPGRADES = {
    'attempts': 'INTEGER NOT NULL DEFAULT 0',
    'max_attempts': 'INTEGER NOT NULL DEFAULT 2',
    'worker_id': 'TEXT',
    'heartbeat_at': 'TEXT',
}
_QUEUE_INDEXES = {
    'idx_manual_task_runs_recent': 'requested_at',
    'idx_manual_task_runs_task': 'task_name, requested_at',
    'idx_manual_task_runs_queue': 'status, requested_at',
}


def _queue_schema(cur):
    if USE_POSTGRES:
        cur.execute("""
            SELECT ARRAY(SELECT attname FROM pg_attribute
                         WHERE attrelid = queue.id AND attnum > 0 AND NOT attisdropped),
                   ARRAY(SELECT c.relname FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
                         WHERE i.indrelid = queue.id AND i.indisvalid)
            FROM (SELECT to_regclass('manual_task_runs') AS id) queue
        """)
        columns, indexes = cur.fetchone()
        return set(columns), set(indexes)
    cur.execute('PRAGMA table_info(manual_task_runs)')
    columns = {row[1] for row in cur.fetchall()}
    cur.execute('PRAGMA index_list(manual_task_runs)')
    return columns, {row[1] for row in cur.fetchall()}


def _ensure_queue_schema(cur):
    # ADD COLUMN IF NOT EXISTS 也会申请 AccessExclusiveLock，回放时可中断备库导出。
    columns, indexes = _queue_schema(cur)
    if USE_POSTGRES:
        if _QUEUE_UPGRADES.keys() <= columns and _QUEUE_INDEXES.keys() <= indexes:
            return
        # 仅缺表、缺列或缺索引时串行初始化，等锁期间其它进程可能已补齐。
        cur.execute("SELECT pg_advisory_xact_lock(hashtext('foliant.manual_task_runs'))")
        columns, indexes = _queue_schema(cur)
    else:
        # 仅供隔离单测在显式注入临时连接时先于 jobs_hub 初始化。
        cur.execute('''
            CREATE TABLE IF NOT EXISTS job_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_name TEXT NOT NULL,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                status TEXT NOT NULL,
                error TEXT
            )
        ''')
        cur.execute('''
            CREATE TABLE IF NOT EXISTS indicator_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol TEXT NOT NULL,
                snapshot_date TEXT NOT NULL,
                indicators TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(symbol, snapshot_date)
            )
        ''')
    if not columns:
        cur.execute('''
            CREATE TABLE IF NOT EXISTS manual_task_runs (
                run_id TEXT PRIMARY KEY,
                task_name TEXT NOT NULL,
                requested_by TEXT NOT NULL,
                idempotency_key TEXT,
                status TEXT NOT NULL,
                requested_at TEXT NOT NULL,
                started_at TEXT,
                finished_at TEXT,
                result_json TEXT,
                error TEXT,
                attempts INTEGER NOT NULL DEFAULT 0,
                max_attempts INTEGER NOT NULL DEFAULT 2,
                worker_id TEXT,
                heartbeat_at TEXT,
                UNIQUE(requested_by, task_name, idempotency_key)
            )
        ''')
    else:
        guard = ' IF NOT EXISTS' if USE_POSTGRES else ''
        for name, ddl in _QUEUE_UPGRADES.items():
            if name not in columns:
                cur.execute(f'ALTER TABLE manual_task_runs ADD COLUMN{guard} {name} {ddl}')
    for name, fields in _QUEUE_INDEXES.items():
        if name not in indexes:
            cur.execute(f'CREATE INDEX IF NOT EXISTS {name} ON manual_task_runs({fields})')


def _init_db() -> None:
    global _INITIALIZED
    if _INITIALIZED:
        return
    with _INIT_LOCK:
        if _INITIALIZED:
            return
        with closing(db_connect(_DB_PATH)) as conn:
            _ensure_queue_schema(conn.cursor())
            conn.commit()
        _INITIALIZED = True


def _resolve_task(name: str):
    if name in _INLINE_PARENT:
        parent = _INLINE_PARENT[name]
        raise ValueError(
            f'「{name}」是并入「{parent}」的内联子步骤，不能单独触发；请触发「{parent}」'
        )
    from jobs import jobs_hub
    fn_name = _JOB_FN_ALIAS.get(name, f'task_{name}')
    fn = getattr(jobs_hub, fn_name, None)
    if fn is None or not callable(fn):
        raise ValueError(f'未知或不可手动触发的任务: {name}')
    return fn


def _json_value(value: Any) -> Optional[str]:
    if value is None:
        return None
    try:
        text = json.dumps(value, ensure_ascii=False, default=str)
    except Exception:
        text = json.dumps({'repr': repr(value)}, ensure_ascii=False)
    # 防止异常任务把大段报告重复塞进运行表；完整业务结果应进入 artifact/业务表。
    if len(text) <= 20000:
        return text
    summary = {'truncated': True, 'length': len(text), 'preview': text[:9000]}
    if isinstance(value, dict) and 'job_status' in value:
        summary['job_status'] = str(value['job_status'])[:64]
    return json.dumps(summary, ensure_ascii=False)


def _decode_result(value: Any) -> Any:
    if value in (None, ''):
        return None
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except Exception:
        return value


_RUN_KEYS = (
    'run_id', 'task_name', 'requested_by', 'idempotency_key', 'status',
    'requested_at', 'started_at', 'finished_at', 'result_json', 'error',
    'attempts', 'max_attempts', 'worker_id', 'heartbeat_at',
)
_RUN_COLUMNS = ', '.join(_RUN_KEYS)


def _row_to_dict(row) -> Dict[str, Any]:
    out = dict(zip(_RUN_KEYS, row))
    out['result'] = _decode_result(out.pop('result_json', None))
    return out


def recover_stale_runs(stale_after_seconds: int = 180) -> Dict[str, int]:
    """回收失联 worker。

    有剩余尝试次数的任务回到 queued；超过 max_attempts 才标 interrupted。
    正常长任务由独立心跳线程续期，不会因运行时间长被误回收。
    """
    _init_db()
    global _LAST_STALE_CHECK
    with _STALE_CHECK_LOCK:
        now_mono = time.monotonic()
        if _LAST_STALE_CHECK and now_mono - _LAST_STALE_CHECK < 60:
            return {'requeued': 0, 'interrupted': 0}
    cutoff = (datetime.now(SHANGHAI) - timedelta(seconds=stale_after_seconds)).isoformat(
        timespec='seconds')
    now = _now()
    heartbeat = _instant("COALESCE(heartbeat_at, started_at, requested_at)")
    with closing(db_connect(_DB_PATH)) as conn:
        cur = conn.cursor()
        cur.execute(f'''
            UPDATE manual_task_runs
            SET status = 'queued', worker_id = NULL, heartbeat_at = NULL,
                started_at = NULL, error = 'worker 心跳超时，已自动重新入队'
            WHERE status = 'running'
              AND {heartbeat} < {_instant('?')}
              AND attempts < max_attempts
        ''', (cutoff,))
        requeued = cur.rowcount
        cur.execute(f'''
            UPDATE manual_task_runs
            SET status = 'interrupted', finished_at = ?, worker_id = NULL,
                error = COALESCE(error, 'worker 心跳超时且已达到最大尝试次数')
            WHERE status = 'running'
              AND {heartbeat} < {_instant('?')}
              AND attempts >= max_attempts
        ''', (now, cutoff))
        interrupted = cur.rowcount
        # 兼容旧 worker/提交失败留下的“已耗尽但仍 queued”记录。
        cur.execute('''
            UPDATE manual_task_runs
            SET status = 'interrupted', finished_at = ?, worker_id = NULL,
                error = COALESCE(error, '已达到最大尝试次数')
            WHERE status = 'queued' AND attempts >= max_attempts
        ''', (now,))
        interrupted += cur.rowcount
        conn.commit()
    with _STALE_CHECK_LOCK:
        _LAST_STALE_CHECK = time.monotonic()
    return {'requeued': requeued, 'interrupted': interrupted}


def _find_run(condition: str, params: tuple) -> Optional[Dict[str, Any]]:
    with closing(db_connect(_DB_PATH)) as conn:
        cur = conn.cursor()
        cur.execute(f'SELECT {_RUN_COLUMNS} FROM manual_task_runs WHERE {condition} LIMIT 1', params)
        row = cur.fetchone()
        return _row_to_dict(row) if row else None


def get_task_run(run_id: str) -> Optional[Dict[str, Any]]:
    _init_db()
    return _find_run('run_id = ?', (run_id,))


def list_task_runs(task_name: str = '', limit: int = 30) -> List[Dict[str, Any]]:
    _init_db()
    limit = max(1, min(int(limit), 200))
    where = 'WHERE task_name = ?' if task_name else ''
    with closing(db_connect(_DB_PATH)) as conn:
        cur = conn.cursor()
        cur.execute(f'''
            SELECT {_RUN_COLUMNS} FROM manual_task_runs {where}
            ORDER BY {_instant('requested_at')} DESC, run_id DESC LIMIT ?
        ''', (task_name, limit) if task_name else (limit,))
        return [_row_to_dict(row) for row in cur]


def _existing_idempotent_run(requested_by: str, task_name: str,
                             idempotency_key: str) -> Optional[Dict[str, Any]]:
    if not idempotency_key:
        return None
    return _find_run('requested_by = ? AND task_name = ? AND idempotency_key = ?',
                     (requested_by, task_name, idempotency_key))


def _submit_task(task_name: str, requested_by: str, idempotency_key: str,
                 max_attempts: int, seen: set) -> Dict[str, Any]:
    _resolve_task(task_name)  # 提交前先校验，避免产生永远 queued 的脏记录
    _init_db()
    requested_by = (requested_by or 'agent').strip()[:40]
    idempotency_key = (idempotency_key or '').strip()[:160]
    max_attempts = max(1, min(int(max_attempts), 5))

    existing = _existing_idempotent_run(requested_by, task_name, idempotency_key)
    if existing:
        return {'accepted': True, 'duplicate': True, **existing}

    dependencies = _auto_submit_dependencies(task_name, max_attempts, seen)

    run_id = uuid.uuid4().hex
    conn = db_connect(_DB_PATH)
    cur = conn.cursor()
    try:
        cur.execute('''
            INSERT INTO manual_task_runs(
                run_id, task_name, requested_by, idempotency_key, status, requested_at,
                attempts, max_attempts
            ) VALUES (?, ?, ?, ?, 'queued', ?, 0, ?)
        ''', (run_id, task_name, requested_by, idempotency_key or None, _now(), max_attempts))
        conn.commit()
    except Exception:
        conn.rollback()
        conn.close()
        # 两个 Agent 并发提交相同幂等键时，由唯一约束裁决，返回胜出的记录。
        existing = _existing_idempotent_run(requested_by, task_name, idempotency_key)
        if existing:
            return {'accepted': True, 'duplicate': True, **existing}
        raise
    conn.close()

    return {
        'accepted': True,
        'duplicate': False,
        'run_id': run_id,
        'task_name': task_name,
        'status': 'queued',
        'poll_after_seconds': 2,
        'dependencies': dependencies,
    }


def submit_task(task_name: str, requested_by: str = 'agent',
                idempotency_key: str = '', max_attempts: int = 2) -> Dict[str, Any]:
    """提交后台任务并立即返回。

    相同来源+任务+幂等键只执行一次；有上游依赖时自动补齐，并由领取器保证上游先跑。
    """
    return _submit_task(task_name, requested_by, idempotency_key, max_attempts, seen=set())


def _write_claim(run: Dict[str, Any], changes: str, params: tuple) -> bool:
    # 同一 worker 也可能重新领取同一个 run。旧尝试不能续期、退回或覆盖新尝试。
    with closing(db_connect(_DB_PATH)) as conn:
        cur = conn.cursor()
        cur.execute(f'''
            UPDATE manual_task_runs SET {changes}
            WHERE run_id = ? AND status = 'running' AND worker_id = ? AND attempts = ?
        ''', (*params, run['run_id'], run['worker_id'], run['attempts']))
        updated = cur.rowcount == 1
        conn.commit()
        return updated


def _finish_run(run: Dict[str, Any], status: str, result: Any = None, error: str = None) -> bool:
    now = _now()
    return _write_claim(run, '''
        status = ?, finished_at = ?, heartbeat_at = ?, result_json = ?, error = ?
    ''', (status, now, now, _json_value(result), error))


def _latest_job_outcome(task_name: str, started_at: str) -> Optional[Dict[str, Any]]:
    with closing(db_connect(_DB_PATH)) as conn:
        cur = conn.cursor()
        cur.execute(f'''
            SELECT status, error FROM job_runs
            WHERE job_name = ? AND {_job_started()} >= {_instant('?')}
            ORDER BY id DESC LIMIT 1
        ''', (task_name, started_at))
        row = cur.fetchone()
        return {'status': row[0], 'error': row[1]} if row else None


def claim_next_task(worker_id: str) -> Optional[Dict[str, Any]]:
    """原子领取一条依赖已满足的任务，等待上游的任务不阻塞后续队列。"""
    _init_db()
    recover_stale_runs()
    worker_id = (worker_id or 'jobs_hub').strip()[:120]
    with closing(db_connect(_DB_PATH)) as conn:
        cur = conn.cursor()
        if not USE_POSTGRES:
            cur.execute('BEGIN IMMEDIATE')
        run = _claim_ready(cur, worker_id)
        conn.commit()
        return run


def _claim_ready(cur, worker_id):
    # 依赖由任务名决定。同一轮领取只检查一次等待中的任务名，
    # 避免队首大量重复请求耗尽批次，也避免跳过刚被移出队列的行。
    pending = set()
    lock = 'FOR UPDATE SKIP LOCKED' if USE_POSTGRES else ''
    while True:
        exclude = f"AND task_name NOT IN ({','.join('?' for _ in pending)})" if pending else ''
        cur.execute(f'''
            SELECT run_id, task_name FROM manual_task_runs
            WHERE status = 'queued' AND attempts < max_attempts {exclude}
            ORDER BY {_instant('requested_at')}, run_id LIMIT 50 {lock}
        ''', tuple(pending))
        rows = cur.fetchall()
        for run_id, task_name in rows:
            if task_name in pending:
                continue
            decision = _queue_dependency_decision(task_name, cur)
            if decision['state'] == 'pending':
                pending.add(task_name)
                continue
            if decision['state'] == 'blocked':
                details = '; '.join(
                    f"{item['dependency']}={item.get('reason')}"
                    for item in decision['details'])
                cur.execute('''
                    UPDATE manual_task_runs
                    SET status = 'skipped', finished_at = ?,
                        error = ?, worker_id = NULL, heartbeat_at = NULL
                    WHERE run_id = ? AND status = 'queued'
                ''', (_now(), f'dependency_failed: {details}'[:1000], run_id))
                continue
            now = _now()
            cur.execute(f'''
                UPDATE manual_task_runs
                SET status = 'running', started_at = ?, heartbeat_at = ?,
                    worker_id = ?, attempts = attempts + 1, error = NULL
                WHERE run_id = ? AND status = 'queued'
                RETURNING {_RUN_COLUMNS}
            ''', (now, now, worker_id, run_id))
            row = cur.fetchone()
            return _row_to_dict(row) if row else None
        if len(rows) < 50:
            return None


def _scheduled_task_running(task_name: str) -> bool:
    """读取同进程 jobs_hub 的运行表；不可用时由数据库状态继续判断。"""
    for module_name in ('jobs.jobs_hub', 'jobs_hub'):
        module = sys.modules.get(module_name)
        if module is not None and task_name in getattr(module, '_TASK_START_TS', {}):
            return True
    return False


def _queue_dependency_decision(task_name: str, cur) -> Dict[str, Any]:
    dependencies = _task_dependencies(task_name)
    states = []
    for dependency in dependencies:
        if not _dependency_enabled(dependency):
            states.append({'state': 'ready', 'dependency': dependency, 'reason': 'disabled'})
            continue
        scheduled = scheduled_today(cur, dependency, postgres=USE_POSTGRES, prefer_success=True)
        if dependency_satisfied(scheduled):
            states.append({'state': 'ready', 'dependency': dependency, 'reason': 'success'})
            continue
        cur.execute('''
            SELECT 1 FROM manual_task_runs
            WHERE task_name = ? AND status IN ('queued', 'running') LIMIT 1
        ''', (dependency,))
        if cur.fetchone() or _scheduled_task_running(dependency):
            states.append({'state': 'pending', 'dependency': dependency, 'reason': 'active'})
            continue
        if not scheduled:
            # 解析任务或启动子进程时就失败，可能还来不及写入 job_runs。
            cur.execute(f'''
                SELECT status, error FROM manual_task_runs
                WHERE task_name = ? AND {_instant('finished_at')} >= {_instant('?')}
                  AND {_instant('finished_at')} < {_instant('?')}
                ORDER BY {_instant('finished_at')} DESC, run_id DESC LIMIT 1
            ''', (dependency, *today_bounds()))
            row = cur.fetchone()
            if row:
                # 已结束但没有任务日志，不能放行依赖，也不能再等待已退出的执行器。
                reason = 'missing_job_run' if row[0] == 'success' else row[0]
                scheduled = {'status': reason, 'error': row[1]}
        if scheduled:
            states.append({
                'state': 'blocked', 'dependency': dependency,
                'reason': scheduled['status'], 'error': scheduled['error'],
            })
        else:
            states.append({'state': 'pending', 'dependency': dependency,
                           'reason': 'not_started'})
    blocked = [item for item in states if item['state'] == 'blocked']
    pending = [item for item in states if item['state'] == 'pending']
    return {
        'state': 'blocked' if blocked else 'pending' if pending else 'ready',
        'details': blocked or pending or states,
    }


def _renew_claim(run: Dict[str, Any]) -> bool:
    return _write_claim(run, 'heartbeat_at = ?', (_now(),))


def _heartbeat_loop(run: Dict[str, Any], stop: threading.Event, interval: int = 30) -> None:
    while not stop.wait(interval):
        try:
            if not _renew_claim(run):
                break
        except Exception:
            continue


def requeue_claimed_task(run: Dict[str, Any], reason: str) -> bool:
    """jobs_hub 领取后若提交线程池失败，释放回队列或在耗尽时终止。"""
    return _write_claim(run, '''
        status = CASE WHEN attempts < max_attempts THEN 'queued' ELSE 'interrupted' END,
        worker_id = NULL, heartbeat_at = NULL, started_at = NULL, error = ?,
        finished_at = CASE WHEN attempts < max_attempts THEN NULL ELSE ? END
    ''', ((reason or 'worker submit failed')[:1000], _now()))


def execute_claimed_task(run: Dict[str, Any], task_runner=None) -> None:
    """由 jobs_hub worker 执行已领取任务并回写最终状态。

    task_runner 由 jobs_hub 传入 `_run_with_log`，复用任务级硬超时和告警；
    留空主要供独立测试，直接调用任务函数。
    """
    if not _renew_claim(run):
        return
    run_id = run['run_id']
    task_name = run['task_name']
    started_at = str(run.get('started_at') or _now())
    stop = threading.Event()
    heartbeat = threading.Thread(
        target=_heartbeat_loop,
        args=(run, stop),
        name=f'task-heartbeat-{run_id[:8]}',
        daemon=True,
    )
    heartbeat.start()
    try:
        fn = _resolve_task(task_name)
        value = task_runner(task_name, fn) if task_runner else fn()
        # jobs_hub 已读取本次执行结果，避免再查一次同名任务而串入其他尝试的状态。
        if task_runner and isinstance(value, dict) and 'status' in value:
            outcome = value
        else:
            outcome = _latest_job_outcome(task_name, started_at)
            if not outcome:
                outcome = value if isinstance(value, dict) and 'status' in value else {'status': 'success'}
        outcome = scheduled_outcome({**outcome, 'job_name': task_name})
        job_status = outcome['status']
        final_status = {
            'success': 'success', 'complete': 'success', 'timeout': 'timeout',
            'skipped': 'skipped', 'degraded': 'degraded', 'partial': 'partial',
            'interrupted': 'interrupted',
        }.get(job_status, 'error')
        result = {'job_status': job_status}
        if 'metrics' in outcome:
            result['metrics'] = outcome['metrics']
        if value is not None and not task_runner:
            result['return_value'] = value
        _finish_run(run, final_status, result, outcome.get('error'))
    except Exception as exc:
        _finish_run(run, 'error', error=f'{type(exc).__name__}: {exc}\n{traceback.format_exc()[-4000:]}')
    finally:
        stop.set()


def recent_scheduled_runs(limit: int = 200) -> List[Dict[str, Any]]:
    """读取 jobs_hub 的最近运行记录，不触发任何外部数据请求。"""
    limit = max(1, min(int(limit), 1000))
    try:
        conn = db_connect(_DB_PATH)
        cur = conn.cursor()
        cur.execute('''
            SELECT job_name, started_at, finished_at, status, error
            FROM job_runs ORDER BY id DESC LIMIT ?
        ''', (limit,))
        rows = cur.fetchall()
        conn.close()
        return [
            scheduled_outcome({
                'job_name': row[0], 'started_at': row[1], 'finished_at': row[2],
                'status': row[3], 'error': row[4], 'kind': 'scheduled',
            })
            for row in rows
        ]
    except Exception:
        return []


def _catalog_runs():
    """One scheduled and manual result per task, independent of other jobs' frequency."""
    _init_db()
    conn = db_connect(_DB_PATH)
    try:
        cur = conn.cursor()
        manual_time = _instant("requested_at")
        scheduled_time = _job_started()
        cur.execute(f"""
            SELECT job_name, started_at, finished_at, status, error FROM (
                SELECT job_name, started_at, finished_at, status, error,
                       ROW_NUMBER() OVER (PARTITION BY job_name ORDER BY {scheduled_time} DESC, id DESC) AS rn
                FROM job_runs
            ) ranked WHERE rn=1""")
        scheduled = {
            row[0]: scheduled_outcome({
                'job_name': row[0], 'started_at': row[1], 'finished_at': row[2],
                'status': row[3], 'error': row[4], 'kind': 'scheduled',
            }) for row in cur.fetchall()
        }
        cur.execute(f"""
            SELECT {_RUN_COLUMNS} FROM manual_task_runs WHERE run_id IN (
                SELECT run_id FROM (
                    SELECT run_id, ROW_NUMBER() OVER (PARTITION BY task_name
                        ORDER BY CASE WHEN status IN ('queued', 'running') THEN 0 ELSE 1 END,
                                 {manual_time} DESC, run_id DESC) AS rn
                    FROM manual_task_runs
                ) ranked WHERE rn=1
            )""")
        manual = {row[1]: _row_to_dict(row) for row in cur.fetchall()}
        return scheduled, manual
    finally:
        conn.close()


def enrich_task_catalog(tasks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Attach the latest observations and identify the effective run for browser consumers."""
    from jobs.task_health import scheduled_for_catalog
    scheduled_latest, manual_latest = _catalog_runs()
    enabled = {task["name"] for task in tasks if task.get("enabled")}
    out = []
    for task in tasks:
        item = dict(task)
        item['last_run'] = scheduled_for_catalog(item['name'], scheduled_latest, enabled)
        item['manual_run'] = manual_latest.get(item.get('name'))
        current = effective_task_run(item)
        item['effective_source'] = 'manual_run' if current and current is item['manual_run'] else 'last_run'
        try:
            _resolve_task(item.get('name', ''))
            item['triggerable'] = True
            item['trigger_note'] = ''
        except Exception as exc:
            item['triggerable'] = False
            item['trigger_note'] = str(exc)
        out.append(item)
    return out


def effective_task_run(task: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Compare actual instants; queued/running manual work keeps precedence."""
    from jobs.task_health import effective_task_run as select_run
    return select_run(task)


def latest_selection_artifact() -> Dict[str, Any]:
    """Read the single authoritative formal selection and optional display overlay.

    ``selection_artifacts`` is the source of truth.  The legacy indicator snapshot
    is consulted only for presentation fields and can never supply or reorder the
    formal candidates.
    """
    from agent_contract import envelope
    from data.research_store import ResearchStore

    store = ResearchStore(ensure_schema=False)
    formal = store.latest_formal_selection()
    if not formal:
        return envelope(
            {'picks': [], 'rows': [], 'final_picks': [], 'final_rows': []},
            status='missing', warnings=['尚无正式综合选股产物'],
            sources=['selection_artifacts'], artifact_type='unified_selection',
            as_of=None)

    artifacts = formal.get('artifacts') or {}
    top15 = (artifacts.get('formal_top15') or {}).get('payload') or []
    top5 = (artifacts.get('formal_top5') or {}).get('payload') or []
    overlay = (artifacts.get('display_overlay') or {}).get('payload') or {}
    external = (artifacts.get('external_reference') or {}).get('payload') or {}
    local_strategy_reference = (
        (artifacts.get('local_strategy_nominations') or {}).get('payload')
        or (artifacts.get('local_strategy_reference') or {}).get('payload') or {}
    )
    genome_nominations = (
        (artifacts.get('genome_nominations') or {}).get('payload') or {}
    )
    fusion_policy = (artifacts.get('fusion_policy') or {}).get('payload') or {}
    from selection.reference_display import wencai_reference
    wencai_strategy_runs = wencai_reference(artifacts)
    from analysis.independent_selector import (
        artifact_payload, comparison as compare_selection_lanes,
    )
    independent_selection = artifact_payload(artifacts)
    selection_comparison = compare_selection_lanes(
        top15, independent_selection, wencai_strategy_runs
    )
    miaoxiang_review = (
        (artifacts.get('miaoxiang_review') or {}).get('payload') or {}
    )
    miaoxiang_strategy_runs = (
        (artifacts.get('miaoxiang_strategy_runs') or {}).get('payload') or {}
    )
    ai_review = (artifacts.get('ai_review') or {}).get('payload') or {}
    metadata = formal.get('metadata') or {}
    from selection.formal_display import formal_display_rows
    top15_display, top5_display = formal_display_rows(store, formal)

    data = {
        'run_id': formal.get('run_id'),
        'snapshot_id': metadata.get('snapshot_id'),
        'manifest_id': metadata.get('manifest_id'),
        'rule_version': metadata.get('rule_version'),
        'policy_hash': metadata.get('policy_hash'),
        'selection_date': formal.get('selection_date'),
        'market_as_of': metadata.get('market_as_of'),
        'picks': [str(row.get('symbol')) for row in top15 if row.get('symbol')],
        'rows': top15_display,
        'final_picks': [str(row.get('symbol')) for row in top5 if row.get('symbol')],
        'final_rows': top5_display,
        'display_overlay': overlay,
        'external_reference': external,
        'local_strategy_reference': local_strategy_reference,
        'local_strategy_nominations': local_strategy_reference,
        'genome_nominations': genome_nominations,
        'fusion_policy': fusion_policy,
        'lane_counts': metadata.get('lane_counts') or {},
        'wencai_strategy_runs': wencai_strategy_runs,
        'independent_selection': independent_selection,
        'selection_comparison': selection_comparison,
        'miaoxiang_strategy_runs': miaoxiang_strategy_runs,
        'miaoxiang_review': miaoxiang_review,
        'ai_review': ai_review,
        'artifacts': {
            name: {
                key: value for key, value in artifact.items() if key != 'payload'
            }
            for name, artifact in artifacts.items()
        },
    }

    warnings = []
    required = ('formal_top15', 'formal_top5')
    missing = [name for name in required if name not in artifacts]
    if missing:
        warnings.append('正式产物不完整: ' + ','.join(missing))
    snapshot_date = str(formal.get('selection_date') or '')
    today_date = datetime.now(SHANGHAI).date()
    expected_weekend_snapshot = False
    try:
        snapshot_day = datetime.strptime(snapshot_date[:10], '%Y-%m-%d').date()
        expected_weekend_snapshot = (today_date.weekday() >= 5
                                     and snapshot_day.weekday() == 4
                                     and 1 <= (today_date - snapshot_day).days <= 2)
    except Exception:
        pass
    if snapshot_date != today_date.isoformat() and not expected_weekend_snapshot:
        warnings.append(f'最近正式产物来自 {snapshot_date}，不是今天')
    return envelope(
        data,
        status=('success' if not warnings else
                'failed' if missing else 'stale'),
        warnings=warnings,
        sources=['selection_runs', 'selection_artifacts', 'selection_input_manifests'],
        artifact_type='unified_selection',
        snapshot_date=snapshot_date,
        as_of=metadata.get('decision_at') or snapshot_date,
    )


def agent_cockpit(recent_limit: int = 5, compact: bool = True, *, include_jobs: bool = False) -> Dict[str, Any]:
    """Agent 的只读总览：任务健康、选股产物、持仓/推荐/信号数量和数据源状态。"""
    from agent_contract import envelope
    warnings: List[str] = []
    degradation_reasons: List[str] = []
    data: Dict[str, Any] = {}

    def warn(message: str, reason: str) -> None:
        warnings.append(message)
        if reason not in degradation_reasons:
            degradation_reasons.append(reason)

    try:
        from automation_config import list_all
        jobs = enrich_task_catalog(list_all())
        from jobs.task_health import summarize_task_health
        health = summarize_task_health(jobs, recent_limit=recent_limit)
        data['tasks'] = health
        if include_jobs:
            from jobs.task_health import task_issues
            health['issues'] = task_issues(jobs)
            health['catalog'] = [
                {**{key: job.get(key) for key in ('name', 'cn', 'depends_on', 'enabled')},
                 'status': (effective_task_run(job) or {}).get('status')}
                for job in jobs
            ]
        if health['failed_count']:
            warn(f"{health['failed_count']} 个启用任务最近一次运行异常或未完成", 'recent_task_failures')
        if health['disabled_core']:
            warn(f"{len(health['disabled_core'])} 个核心任务已关闭", 'disabled_core_tasks')
    except Exception as exc:
        warn(f'任务状态读取失败: {exc}', 'task_status_unavailable')

    selection = latest_selection_artifact()
    if compact and isinstance(selection.get('data'), dict):
        selection = dict(selection)
        selection['data'] = dict(selection['data'])
        for key, value in list(selection['data'].items()):
            if isinstance(value, list) and len(value) > 8:
                selection['data'][key] = value[:8]
                selection['data'][f'{key}_total'] = len(value)
    data['selection'] = selection
    for warning in selection.get('meta', {}).get('warnings') or []:
        warn(str(warning), 'selection_warning')

    try:
        from portfolio_db import portfolio_db
        data['holding_count'] = len(portfolio_db.get_all_stocks() or [])
    except Exception as exc:
        data['holding_count'] = None
        warn(f'持仓读取失败: {exc}', 'holdings_unavailable')

    try:
        from ai_recommendation_monitor import list_active
        active = list_active(limit=recent_limit)
        data['active_recommendations'] = active
        data['active_recommendation_count'] = len(active)
    except Exception as exc:
        data['active_recommendations'] = []
        data['active_recommendation_count'] = None
        warn(f'推荐池读取失败: {exc}', 'recommendations_unavailable')

    try:
        from decision_signal import list_signals
        signals = list_signals(status='active', limit=recent_limit)
        data['active_signals'] = signals
        data['active_signal_count'] = len(signals)
    except Exception as exc:
        data['active_signals'] = []
        data['active_signal_count'] = None
        warn(f'决策信号读取失败: {exc}', 'decision_signals_unavailable')

    try:
        import datahub
        data['datahub'] = {
            'sources': datahub.source_stats(),
            'cache': datahub.cache_stats(),
        }
    except Exception as exc:
        data['datahub'] = None
        warn(f'数据层健康度读取失败: {exc}', 'datahub_health_unavailable')

    try:
        from portfolio_policy import status as portfolio_policy_status
        data['portfolio_policy'] = portfolio_policy_status()
        if (data['portfolio_policy'].get('fail_closed')
                and datetime.now(SHANGHAI).weekday() < 5):
            warn('高仓位模式下尚无今日加仓判断，自动买入已按保守规则关闭',
                 'fresh_market_add_signal_missing')
            _market_signal = data['portfolio_policy'].get('market_add_signal') or {}
            data['blocking_dimensions'] = [{
                'dimension': 'fresh_market_add_signal',
                'status': ('source_failed' if _market_signal.get('source_failure_code')
                           else 'stale_or_missing'),
                'source_failure_code': _market_signal.get('source_failure_code'),
                'affected_decisions': ['new_positions', 'add_positions'],
                'decision_boundary': 'pricing_only_no_buy_authorization',
            }]
    except Exception as exc:
        data['portfolio_policy'] = None
        warn(f'仓位策略读取失败: {exc}', 'portfolio_policy_unavailable')

    try:
        from llm_usage import summary as llm_usage_summary
        usage = llm_usage_summary(days=7)
        data['llm_telemetry'] = usage.get('totals') if usage.get('enabled') else None
        if not usage.get('enabled') or (usage.get('sources') or {}).get('platform_status') in {'partial', 'unavailable'}:
            warn('模型用量记录不完整', 'llm_telemetry_unavailable')
    except Exception as exc:
        data['llm_telemetry'] = None
        warn(f'LLM 遥测读取失败: {exc}', 'llm_telemetry_unavailable')

    try:
        from analysis.strategy_genome import get_live_strategy_set
        live = get_live_strategy_set() or {}
        meta = live.get('base_meta') or {}
        data['strategy_deployment'] = {
            'base_total': len(live.get('base') or {}),
            'evolved_base': sum(1 for row in meta.values()
                                if (row.get('generation') or 0) > 0),
            'default_fallback': [sid for sid, row in meta.items()
                                 if (row.get('generation') or 0) == 0],
            'composed': live.get('composed') or [],
        }
    except Exception as exc:
        data['strategy_deployment'] = None
        warn(f'策略部署集读取失败: {exc}', 'strategy_deployment_unavailable')

    data['degradation_reasons'] = degradation_reasons

    return envelope(
        data,
        status='degraded' if warnings else 'success',
        warnings=warnings,
        sources=['job_runs', 'manual_task_runs', 'indicator_snapshots',
                 'portfolio', 'ai_recommendations', 'decision_signals', 'datahub',
                 'strategy_variants'],
    )
