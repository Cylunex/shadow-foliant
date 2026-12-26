"""Cross-layer checks for recurring operations failures, without live notifications."""
from __future__ import annotations

from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from types import SimpleNamespace

from application.scheduled_notification import ScheduledNotificationService
from application.message_archive import MessageArchiveService
from application.scheduled_report_contract import REPORT_MAX_DELIVERED_LINES
from data.research_store import ResearchStore
from jobs.automation_config import REGISTRY
from jobs.task_health import effective_task_run, summarize_task_health
from scripts.foliant_scheduled_snapshot import qq_payload
from scripts.verify_release_readiness import verify


def _report():
    return {
        "trading_day": {"date": "2026-10-13"},
        "formal_selection": {"status": "complete", "formal_top5": [
            {"symbol": f"600{i:03d}", "name": f"正式{i}"} for i in range(5)]},
        "independent_selection": {"status": "complete", "top5": [
            {"symbol": f"000{i:03d}", "name": f"独立{i}"} for i in range(5)]},
        "trade_plans": {"holding_actions_authority": {"status": "current"},
                        "holding_actions": [
                            {"symbol": f"601{i:03d}", "name": f"观察{i}",
                             "action": "sell", "reason": "规则观察"} for i in range(20)]},
    }


@pytest.fixture(params=("sqlite", "postgres"))
def report_store(request, tmp_path):
    if request.param == "sqlite":
        yield ResearchStore(str(tmp_path / "research.db"), connect_fn=sqlite3.connect,
                            is_postgres=False, ensure_schema=True)
        return
    if os.getenv("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("PostgreSQL integration is opt-in")
    from core.db_compat import _PGConnection
    from psycopg2 import sql
    schema = "test_report_closure_" + uuid.uuid4().hex
    admin = _PGConnection()
    admin._conn.cursor().execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    admin.commit()

    def connect(_name=None):
        conn = _PGConnection()
        conn._conn.cursor().execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
        return conn

    try:
        yield ResearchStore(connect_fn=connect, is_postgres=True, ensure_schema=True)
    finally:
        admin._conn.cursor().execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
        admin.commit()
        admin.close()


@pytest.fixture
def runs(report_store):
    from application.run_repository import RunRepository

    return RunRepository(connect_fn=lambda _: report_store.connect(),
                         is_postgres=report_store._is_postgres)


def _queue_run(runs, key):
    return runs.create_or_get(
        actor_id="owner", capability="foliant.selection.preview", run_kind="selection",
        idempotency_key=key, request_payload={}, resource_uri_factory=lambda identity: identity,
    ).run["run_id"]


def test_legacy_timestamps_and_compact_offsets_share_one_instant(runs):
    instant = runs._instant("stamp")
    with runs.connect() as conn:
        for stamp in ("2026-01-05 08:00:00", "2026-01-05 00:00:00+00",
                      "2026-01-05 01:00:00+0100", "2026-01-04T19:00:00-05:00 "):
            row = conn.execute(
                f"SELECT {instant}={runs._instant('?')} FROM (SELECT CAST(? AS TEXT) AS stamp) t",
                ("2026-01-05T00:00:00Z", stamp),
            ).fetchone()
            assert row[0], stamp


def test_run_recovery_uses_actual_instants_and_closes_only_the_expired_attempt(runs):
    identity = _queue_run(runs, "retry")
    now = datetime.now(timezone.utc)
    future = (now + timedelta(minutes=20)).astimezone(timezone(timedelta(hours=-10))).isoformat()
    past = (now - timedelta(minutes=20)).astimezone(timezone(timedelta(hours=14))).isoformat()
    shanghai = (now - timedelta(minutes=20)).astimezone(timezone(timedelta(hours=8)))
    with runs.connect() as conn:
        conn.execute("UPDATE foliant_runs SET next_attempt_at=?", (future,))
    assert runs.claim_next("worker") is None
    with runs.connect() as conn:
        conn.execute("UPDATE foliant_runs SET next_attempt_at=?", (past,))
    first = runs.claim_next("worker")
    assert first["attempt"] == 1
    with runs.connect() as conn:
        conn.execute("UPDATE foliant_runs SET lease_until=?", (future,))
    assert runs.claim_next("other") is None
    with runs.connect() as conn:
        conn.execute("UPDATE foliant_runs SET lease_until=?", (shanghai.replace(tzinfo=None).isoformat(),))
    assert runs.count_active("owner") == 1
    assert runs.count_active("other") == 0
    with runs.connect() as conn:
        assert conn.execute("SELECT status FROM foliant_run_attempts").fetchone()[0] == "running"
    second = runs.claim_next("other")
    assert second["run_id"] == identity and second["attempt"] == 2
    with runs.connect() as conn:
        rows = conn.execute("SELECT status,error_code FROM foliant_run_attempts ORDER BY attempt")
        assert [tuple(row) for row in rows] == [("expired", "worker_lease_expired"), ("running", None)]
        conn.execute("UPDATE foliant_runs SET lease_until=?", (past,))
    assert runs.claim_next("worker") is None
    assert runs.get(identity)["status"] == "failed"
    assert runs.count_active("owner") == 0
    with runs.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM foliant_run_attempts WHERE status='expired' "
                            "AND completed_at IS NOT NULL").fetchone()[0] == 2


def test_cancel_prevents_late_writes_and_child_startup(runs, monkeypatch):
    from application import run_worker

    identity = _queue_run(runs, "cancel")
    claimed = runs.claim_next("worker")
    owner = {"worker_id": "worker", "fencing_token": claimed["fencing_token"]}
    assert runs.cancel(identity, "owner")
    monkeypatch.setattr(run_worker, "RunRepository", lambda **_: runs)
    monkeypatch.setattr(run_worker, "execute_run_payload", lambda _: pytest.fail("cancelled run executed"))
    run_worker._execute_claimed(claimed, **owner)
    assert not runs.progress(identity)
    assert not runs.complete(identity, {}, event_type="preview.completed", **owner)
    assert not runs.fail(identity, "late_error", **owner)
    assert not runs.pending_outbox()
    with runs.connect() as conn:
        conn.execute("UPDATE foliant_runs SET lease_until='2000-01-01T00:00:00Z'")
    assert runs.claim_next("other") is None
    assert runs.get(identity)["status"] == "cancelled"


def test_outbox_failure_keeps_retry_budget_and_allows_next_event(runs):
    from application.outbox import OutboxPublisher

    for key in ("retry", "other"):
        identity = _queue_run(runs, key)
        assert runs.mark_running(identity)
        assert runs.complete(identity, {}, event_type=key)
    calls = []

    def publish(event, _payload):
        calls.append(event)
        if event == "retry":
            raise RuntimeError("temporary failure")

    publisher = OutboxPublisher(runs, publish)
    assert publisher.publish_once() == 1
    assert sorted(calls) == ["other", "retry"]
    pending, = runs.pending_outbox()
    assert pending["attempts"] == 1
    assert runs.claim_outbox("other") is None
    with runs.connect() as conn:
        conn.execute("UPDATE foliant_domain_outbox SET lease_until='2000-01-01T00:00:00Z' "
                     "WHERE published_at IS NULL")
    assert runs.claim_outbox("other")["event_id"] == pending["event_id"]


def test_rendered_full_report_claims_through_real_http_route_and_deduplicates(report_store, monkeypatch):
    from application import scheduled_notification as module
    from webui.scheduled_snapshot_routes import register_scheduled_snapshot_routes
    service = ScheduledNotificationService(
        store=report_store, clock=lambda: datetime.fromisoformat("2026-10-13T11:25:00+08:00"))
    monkeypatch.setattr(module, "ScheduledNotificationService", lambda: service)
    app = FastAPI()

    @app.middleware("http")
    async def identity(request, call_next):
        request.state.agent_identity = SimpleNamespace(agent_id="fixture")
        return await call_next(request)

    register_scheduled_snapshot_routes(app, agent_result=lambda value: value,
                                       agent_error=lambda exc: {"error": str(exc)})
    client = TestClient(app)
    payload = qq_payload(_report())
    assert payload["delivered_lines"] > 24
    claim = {key: payload[key] for key in (
        "payload_hash", "original_lines", "delivered_lines", "category", "version")}
    claim["notification_slot"] = "2026-10-13T11:25+08:00"
    base = "/api/machine/v1/agent/scheduled-snapshot/notification-"
    response = client.post(base + "claim", json=claim)
    assert response.status_code == 200
    assert response.json()["data"]["should_send"] is True
    start = {key: claim[key] for key in ("payload_hash", "notification_slot")}
    assert client.post(base + "start", json=start).json()["data"]["started"] is True
    assert client.post(base + "start", json=start).json()["data"]["started"] is False
    assert client.post(base + "finish", json=start | {
        "status": "delivered", "http_status": 200}).json()["data"]["recorded"] is True
    replay = client.post(base + "claim", json=claim).json()["data"]
    assert replay["prior_sent"] is True and replay["should_send"] is False
    claim["delivered_lines"] = REPORT_MAX_DELIVERED_LINES + 1
    assert client.post(base + "claim", json=claim).status_code == 422
    with pytest.raises(ValueError, match="line_count_invalid"):
        service.claim(slot=start["notification_slot"], actor_id="fixture",
                      **{key: claim[key] for key in payload if key in claim})


def test_rendered_parts_archive_and_partial_slot_never_replays(report_store, monkeypatch):
    from cryptography.fernet import Fernet
    from notify import notification_router
    from scripts import foliant_scheduled_snapshot as cli

    snapshot = _report()
    snapshot["trade_plans"]["holding_actions"] = [
        {"symbol": f"601{i:03d}", "name": f"观察{i}", "action": "sell",
         "decision_source": "hard_risk" if i == 59 else "portfolio_risk",
         "reason": "止损" if i == 59 else "组合风险"} for i in range(60)]
    snapshot["quotes"] = {"captured_at": "2026-10-13T11:25:00+08:00", "rows": []}
    snapshot["as_of"] = {"captured_at": "2026-10-13T11:25:00+08:00"}
    snapshot["run_id"] = "fixture-run"
    payload = qq_payload(snapshot)
    assert payload["part_count"] >= 2
    assert payload["parts"][0][1].index("601059｜") < payload["parts"][0][1].index("601000｜")
    assert all(len(body.encode("utf-8")) <= 4096 for _, body in payload["parts"])

    archive = MessageArchiveService(store=report_store, key=Fernet.generate_key())
    def archive_action(action, data):
        if action == "prepare":
            return archive.prepare(**data)
        if action == "start":
            return {"started": archive.start(data["delivery_id"])}
        return {"recorded": archive.finish(**data)}
    monkeypatch.setattr(notification_router, "archive_action", archive_action)
    monkeypatch.setattr(cli, "qq_preflight", lambda _: None)
    sent = []
    monkeypatch.setitem(notification_router.CHANNELS, "qq", lambda title, body: (
        sent.append(body) or (True, "HTTP 200")))
    slot = "2026-10-13T11:25+08:00"
    service = ScheduledNotificationService(store=report_store,
        clock=lambda: datetime.fromisoformat("2026-10-13T11:25:00+08:00"))
    claim = service.claim(slot=slot, payload_hash=payload["payload_hash"],
        original_lines=payload["original_lines"], delivered_lines=payload["delivered_lines"],
        part_count=payload["part_count"], category="report", version=payload["version"],
        actor_id="fixture")
    assert claim["should_send"]
    assert service.start(slot=slot, payload_hash=payload["payload_hash"], actor_id="fixture")["started"]
    result = cli.send_qq(snapshot, payload=payload, notification_slot=slot)
    assert result["delivery_status"] == "delivered"
    assert result["message_archive_status"] == "recorded"
    assert result["accepted_part_count"] == payload["part_count"] == len(sent)
    for index in range(1, len(sent) + 1):
        message = archive.detail(result["message_archive_id"] if index == len(sent) else
            _message_id_for_part(report_store, slot, payload["payload_hash"], index))
        assert message["original_body"] == payload["content"]
        assert message["deliveries"][0]["final_body"] == sent[index - 1]
        assert message["deliveries"][0]["status"] == "accepted"
    assert service.finish(slot=slot, payload_hash=payload["payload_hash"], actor_id="fixture",
        status=result["delivery_status"], http_status=result["http_status"],
        accepted_part_count=result["accepted_part_count"],
        message_archive_status=result["message_archive_status"],
        message_archive_id=result["message_archive_id"])["recorded"]
    replay = service.claim(slot=slot, payload_hash=payload["payload_hash"],
        original_lines=payload["original_lines"], delivered_lines=payload["delivered_lines"],
        part_count=payload["part_count"], category="report", version=payload["version"],
        actor_id="fixture")
    assert not replay["should_send"]
    assert replay["message_archive_status"] == "recorded"
    assert replay["accepted_part_count"] == payload["part_count"]


def _message_id_for_part(store, slot, batch_hash, index):
    conn = store.connect()
    try:
        cur = conn.cursor()
        cur.execute("SELECT message_id FROM notification_messages WHERE idempotency_key=?",
                    (f"scheduled-qq:{slot}:{batch_hash[:16]}:{index}",))
        return cur.fetchone()[0]
    finally:
        conn.close()


def test_second_part_failure_stays_partial_and_blocks_same_slot(report_store, monkeypatch):
    from cryptography.fernet import Fernet
    from notify import notification_router
    from scripts import foliant_scheduled_snapshot as cli

    snapshot = _report()
    snapshot["trade_plans"]["holding_actions"] *= 4
    # Distinct symbols are required because the renderer deduplicates holdings.
    snapshot["trade_plans"]["holding_actions"] = [
        {"symbol": f"603{i:03d}", "name": f"风险{i}", "action": "reduce",
         "reason": "组合风险"} for i in range(65)]
    payload = qq_payload(snapshot)
    assert payload["part_count"] >= 2
    archive = MessageArchiveService(store=report_store, key=Fernet.generate_key())
    monkeypatch.setattr(notification_router, "archive_action", lambda action, data: (
        archive.prepare(**data) if action == "prepare" else
        {"started": archive.start(data["delivery_id"])} if action == "start" else
        {"recorded": archive.finish(**data)}))
    monkeypatch.setattr(cli, "qq_preflight", lambda _: None)
    calls = []
    def sender(_title, body):
        calls.append(body)
        return (True, "HTTP 200") if len(calls) == 1 else (False, "HTTP 503")
    monkeypatch.setitem(notification_router.CHANNELS, "qq", sender)
    slot = "2026-10-13T11:25+08:00"
    service = ScheduledNotificationService(store=report_store,
        clock=lambda: datetime.fromisoformat("2026-10-13T11:25:00+08:00"))
    metadata = {"slot": slot, "payload_hash": payload["payload_hash"],
        "original_lines": payload["original_lines"],
        "delivered_lines": payload["delivered_lines"], "part_count": payload["part_count"],
        "category": "report", "version": payload["version"], "actor_id": "fixture"}
    assert service.claim(**metadata)["should_send"]
    assert service.start(slot=slot, payload_hash=payload["payload_hash"], actor_id="fixture")["started"]
    result = cli.send_qq(snapshot, payload=payload, notification_slot=slot)
    assert result["delivery_status"] == "partial"
    assert result["sent"] is False and result["accepted_part_count"] == 1
    assert len(calls) == 2
    assert service.finish(slot=slot, payload_hash=payload["payload_hash"], actor_id="fixture",
        status=result["delivery_status"], http_status=result["http_status"],
        error_code=result["error_code"],
        accepted_part_count=result["accepted_part_count"],
        message_archive_status=result["message_archive_status"],
        message_archive_id=result["message_archive_id"])["recorded"]
    replay = service.claim(**metadata)
    assert replay["should_send"] is False and replay["delivery_status"] == "partial"
    assert replay["accepted_part_count"] == 1
    assert replay["message_archive_status"] == "partial"
    assert archive.detail(_message_id_for_part(report_store, slot, payload["payload_hash"], 1))[
        "deliveries"][0]["status"] == "accepted"
    assert archive.detail(_message_id_for_part(report_store, slot, payload["payload_hash"], 2))[
        "deliveries"][0]["status"] == "failed"


def test_paused_optional_jobs_are_visible_without_false_failure():
    tasks = [{"name": name, "enabled": False, "core": REGISTRY[name]["core"],
              "last_run": {"status": "error", "finished_at": "2026-09-20T13:00:00+08:00"}}
             for name in ("weekend_portfolio", "weekly_analysis")]
    result = summarize_task_health(tasks)
    assert result["failed_recent"] == [] and result["disabled_core"] == []
    assert result["paused"] == ["weekend_portfolio", "weekly_analysis"]
    tasks.append({"name": "unified_selection", "enabled": False, "core": True})
    assert summarize_task_health(tasks)["disabled_core"] == ["unified_selection"]


def test_latest_run_compares_real_instants_including_legacy_shanghai_times():
    scheduled = {"status": "error", "finished_at": "2026-10-13T11:00:00+08:00"}
    manual = {"status": "success", "finished_at": "2026-10-13T04:00:00Z"}
    assert effective_task_run({"last_run": scheduled, "manual_run": manual}) is manual
    scheduled["finished_at"] = "2026-10-13 13:00:00"
    assert effective_task_run({"last_run": scheduled, "manual_run": manual}) is scheduled
    manual["status"] = "running"
    assert effective_task_run({"last_run": scheduled, "manual_run": manual}) is manual


def test_recent_failure_limit_prioritizes_latest_actual_failure():
    tasks = [{"name": name, "enabled": True, "last_run": {
        "status": "error", "finished_at": stamp}} for name, stamp in (
            ("older", "2026-10-13T11:00:00+08:00"),
            ("newer", "2026-10-13T04:00:00Z"))]
    result = summarize_task_health(tasks, recent_limit=1)
    assert result["failed_count"] == 2
    assert result["failed_recent"][0]["name"] == "newer"


def test_release_gate_requires_exact_revision_and_real_health():
    revision = "a" * 40
    payload = {"ready": True, "revision": revision, "checks": {
        name: {"ok": True} for name in ("database", "manual_queue", "revision")}}
    assert verify(payload, expected_revision=revision)
    for change in ({"ready": False}, {"ready": "true"}, {"revision": "b" * 40},
                   {"checks": {}}, {"revision": "b" * 40, "note": revision}):
        assert not verify(payload | change, expected_revision=revision)
    broken = deepcopy(payload)
    broken["checks"]["manual_queue"]["ok"] = False
    assert not verify(broken, expected_revision=revision)
    assert verify({"ready": False, "checks": {"warehouse": False}})
    assert not verify({"ready": "false", "checks": {"warehouse": False}})
    script = Path(__file__).resolve().parents[1] / "scripts/verify_release_readiness.py"
    result = subprocess.run([sys.executable, str(script), "--expected-revision", revision],
                            input='{"ready": "private-invalid-response"}', text=True,
                            capture_output=True, timeout=10)
    assert result.returncode == 1
    assert "private-invalid-response" not in result.stderr
    assert "private-invalid-response" not in result.stdout


@pytest.fixture
def manual_queue(report_store, monkeypatch):
    from jobs import task_control

    monkeypatch.setattr(task_control, "db_connect", lambda _: report_store.connect())
    monkeypatch.setattr(task_control, "USE_POSTGRES", report_store._is_postgres)
    monkeypatch.setattr(task_control, "_INITIALIZED", False)
    monkeypatch.setattr(task_control, "_LAST_STALE_CHECK", 0.0)
    task_control._init_db()
    if report_store._is_postgres:
        with closing(report_store.connect()) as conn:
            conn.cursor().execute("""CREATE TABLE job_runs (
                id BIGSERIAL PRIMARY KEY, job_name TEXT, started_at TIMESTAMPTZ,
                finished_at TIMESTAMPTZ, status TEXT, error TEXT)""")
            conn.commit()
    return task_control


def test_manual_queue_cold_start_under_backup_lock(report_store, manual_queue, monkeypatch):
    """A fresh worker must not attempt DDL when the queue is already current."""
    def connect(_):
        conn = report_store.connect()
        if report_store._is_postgres:
            conn.cursor().execute("SET LOCAL lock_timeout = '500ms'")
        else:
            conn.execute("PRAGMA query_only = ON")
        return conn

    monkeypatch.setattr(manual_queue, "db_connect", connect)
    with closing(report_store.connect()) as reader:
        if report_store._is_postgres:
            reader.cursor().execute("LOCK TABLE manual_task_runs IN ACCESS SHARE MODE")
        manual_queue._INITIALIZED = False
        manual_queue._init_db()
        assert manual_queue._INITIALIZED
        if report_store._is_postgres:
            def read_only(path):
                conn = connect(path)
                conn.cursor().execute("SET TRANSACTION READ ONLY")
                return conn

            monkeypatch.setattr(manual_queue, "db_connect", read_only)
            manual_queue._INITIALIZED = False
            manual_queue._init_db()
            assert manual_queue._INITIALIZED


def test_manual_queue_migrates_missing_fields_and_indexes(report_store, manual_queue):
    with closing(report_store.connect()) as conn:
        cur = conn.cursor()
        cur.execute("DROP INDEX idx_manual_task_runs_queue")
        cur.execute("ALTER TABLE manual_task_runs DROP COLUMN heartbeat_at")
        cur.execute("ALTER TABLE manual_task_runs DROP COLUMN max_attempts")
        cur.execute("""INSERT INTO manual_task_runs
            (run_id, task_name, requested_by, status, requested_at, attempts)
            VALUES ('old', 'sample', 'fixture', 'queued', '2026-01-01', 1)""")
        conn.commit()
    manual_queue._INITIALIZED = False
    manual_queue._init_db()
    with closing(report_store.connect()) as conn:
        cur = conn.cursor()
        cur.execute("SELECT attempts, max_attempts, heartbeat_at FROM manual_task_runs WHERE run_id='old'")
        assert tuple(cur.fetchone()) == (1, 2, None)
        if report_store._is_postgres:
            cur.execute("SELECT to_regclass('idx_manual_task_runs_queue') IS NOT NULL")
            assert cur.fetchone()[0]
        else:
            cur.execute("PRAGMA index_list(manual_task_runs)")
            assert 'idx_manual_task_runs_queue' in {r[1] for r in cur.fetchall()}


def test_task_catalog_retains_sparse_runs_and_orders_by_actual_instant(report_store, manual_queue):
    task_control = manual_queue
    conn = report_store.connect()
    try:
        cur = conn.cursor()
        cur.executemany("INSERT INTO job_runs (job_name,started_at,status) VALUES (?,?,?)", [
            ("sparse", "2026-10-21T01:30:00Z", "partial"),
            *[("frequent", "2026-10-22T03:00:00Z", "success")] * 250,
        ])
        cur.executemany("""INSERT INTO manual_task_runs
            (run_id,task_name,requested_by,status,requested_at) VALUES (?,?,'fixture',?,?)""", [
            ("older", "sparse", "success", "2026-10-21T09:00:00"),
            ("newer", "sparse", "timeout", "2026-10-21T02:00:00Z"),
            ("active", "frequent", "running", "2026-10-21T01:00:00Z"),
            ("done", "frequent", "success", "2026-10-21T02:00:00Z"),
        ])
        conn.commit()
    finally:
        conn.close()
    sparse, frequent = task_control.enrich_task_catalog([{"name": "sparse"}, {"name": "frequent"}])
    assert sparse["last_run"]["status"] == "partial"
    assert sparse[sparse["effective_source"]]["status"] == "timeout"
    assert frequent[frequent["effective_source"]]["run_id"] == "active"
    assert task_control.list_task_runs("sparse", limit=1)[0]["run_id"] == "newer"


def test_claim_reaches_ready_work_behind_waiting_queue(report_store, manual_queue, monkeypatch):
    checks = []

    def dependencies(name):
        checks.append(name)
        return ("upstream",) if name == "child" else ()

    monkeypatch.setattr(manual_queue, "_task_dependencies", dependencies)
    monkeypatch.setattr(manual_queue, "_dependency_enabled", lambda _: True)
    with closing(report_store.connect()) as conn:
        conn.cursor().executemany("""INSERT INTO manual_task_runs
            (run_id,task_name,requested_by,status,requested_at) VALUES (?,?,'fixture','queued',?)""", [
            *[(str(i), "child", "2026-10-21T01:00:00Z") for i in range(55)],
            ("parent", "upstream", "2026-10-21T01:01:00Z"),
        ])
        conn.commit()
    assert manual_queue.claim_next_task("worker")["run_id"] == "parent"
    assert checks.count("child") == 1


def test_reclaimed_attempt_rejects_late_worker_writes(report_store, manual_queue, monkeypatch):
    queue = manual_queue
    calls = []
    monkeypatch.setattr(queue, "_resolve_task", lambda _: lambda: calls.append("stale"))
    submission = queue.submit_task("fixture")
    first = queue.claim_next_task("same-worker")

    def reclaim(*args):
        now = datetime.now(timezone.utc)
        stale = (now - timedelta(minutes=10)).astimezone(timezone(timedelta(hours=14)))
        with closing(report_store.connect()) as conn:
            cur = conn.cursor()
            cur.execute("UPDATE manual_task_runs SET heartbeat_at=?", (stale.isoformat(),))
            cur.execute("""INSERT INTO manual_task_runs
                (run_id,task_name,requested_by,status,requested_at)
                VALUES ('fresh','fixture','fixture','running',?)""", (now.isoformat(),))
            conn.commit()
        queue._LAST_STALE_CHECK = 0.0
        assert queue.recover_stale_runs()["requeued"] == 1
        current = queue.claim_next_task("same-worker")
        calls.append(current["run_id"])
        return {"status": "success"}

    queue.execute_claimed_task(first, reclaim)
    assert calls == [submission["run_id"]]
    queue.execute_claimed_task(first)
    assert not queue.requeue_claimed_task(first, "late submit failure")
    row = queue.get_task_run(first["run_id"])
    assert (row["status"], row["attempts"], row["result"]) == ("running", 2, None)
    assert calls == [submission["run_id"]]
    assert queue.get_task_run("fresh")["status"] == "running"


@pytest.mark.parametrize("status, reason", [("interrupted", "interrupted"), ("success", "missing_job_run")])
def test_unlogged_upstream_result_closes_downstream(manual_queue, monkeypatch, status, reason):
    queue = manual_queue
    monkeypatch.setattr(queue, "_resolve_task", lambda _: lambda: None)
    monkeypatch.setattr(queue, "_dependency_enabled", lambda _: True)
    monkeypatch.setattr(queue, "_task_dependencies", lambda name: ("parent",) if name == "child" else ())
    child = queue.submit_task("child")
    parent = queue.claim_next_task("worker")
    queue.execute_claimed_task(parent, lambda *_: {"status": status})
    assert queue.get_task_run(parent["run_id"])["status"] == status
    assert queue.claim_next_task("worker") is None
    downstream = queue.get_task_run(child["run_id"])
    assert downstream["status"] == "skipped"
    assert reason in downstream["error"]


def test_dependencies_require_complete_result_in_shanghai_business_day(manual_queue, report_store):
    from jobs.task_history import today_bounds

    start = datetime.fromisoformat(today_bounds()[0])
    name = "daily_pnl_snapshot"

    def add(minutes, status, detail):
        when = (start + timedelta(minutes=minutes)).astimezone(timezone.utc).isoformat()
        with closing(report_store.connect()) as conn:
            conn.cursor().execute("""INSERT INTO job_runs
                (job_name, started_at, finished_at, status, error) VALUES (?,?,?,?,?)""",
                (name, when, when, status, detail))
            conn.commit()

    add(-1, "success", "fund=3/3/")
    add(1, "success", "fund=2/3/")
    assert not manual_queue._dependency_succeeded_today(name)
    add(2, "success", "fund=3/3/")
    add(3, "error", "retry failed")
    assert manual_queue._dependency_succeeded_today(name)


def test_runner_does_not_reuse_another_attempt_log(monkeypatch):
    from jobs import isolated_runtime, jobs_hub

    monkeypatch.setenv("FOLIANT_ALLOW_INLINE_TASKS", "1")
    monkeypatch.setattr(jobs_hub, "_latest_job_run_since", lambda *_: pytest.fail("read twice"))

    def partial_task():
        isolated_runtime.record_outcome("daily_pnl_snapshot", "success", "fund=1/2/")

    run = jobs_hub._run_with_log("daily_pnl_snapshot", partial_task)
    assert run["status"] == "partial"
    assert run["metrics"]["fund_pending_count"] == 1
    monkeypatch.setitem(jobs_hub._TASK_START_TS, "daily_backtest", 1)
    assert jobs_hub._run_with_log("daily_backtest", lambda: pytest.fail())["status"] == "skipped"


def test_legacy_timeout_and_degraded_logs_are_not_successes():
    from jobs.task_health import scheduled_outcome

    assert scheduled_outcome({"status": "error", "error": "execution_timeout: 10s"})["status"] == "timeout"
    outcome = scheduled_outcome({"status": "success", "error": "degraded closing_plans=degraded"})
    assert outcome["status"] == "degraded"


def test_large_manual_result_is_still_valid_json():
    import json
    from jobs.task_control import _json_value

    encoded = _json_value({"job_status": "partial", "payload": '"\\' * 20000})
    assert len(encoded) <= 20000
    assert json.loads(encoded)["job_status"] == "partial"
    assert json.loads(encoded)["truncated"] is True
