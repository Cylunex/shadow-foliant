"""End-to-end archive readback and slot retries using local storage only."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
import sqlite3
from threading import Barrier
from uuid import uuid4

from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
import pytest

from application import message_archive
from application.scheduled_notification import ScheduledNotificationService
from scripts.foliant_scheduled_snapshot import qq_payload
from test_operations_closure import _report, report_store  # noqa: F401
from webui.message_archive_routes import register_message_archive_routes
from webui.notification_history import register_notification_history


NOW = datetime.fromisoformat("2026-10-13T11:25:30+08:00")
BASE = "/api/machine/v1/agent/message-archive"


@pytest.fixture
def archive(report_store):
    return message_archive.MessageArchiveService(store=report_store, key=Fernet.generate_key(), clock=lambda: NOW)


def _rendered():
    payload = qq_payload(_report())
    title, body = payload["parts"][0]
    return {"source": "test.rendered", "source_run_id": "test", "category": payload["category"],
            "title": title, "original_body": payload["content"], "final_body": body}


def _client(archive, monkeypatch):
    monkeypatch.setattr(message_archive, "MessageArchiveService", lambda: archive)
    app = FastAPI()
    register_message_archive_routes(app, agent_result=JSONResponse,
                                    agent_error=lambda exc: JSONResponse({"error": type(exc).__name__}, 400))
    register_notification_history(app)
    return TestClient(app)


def test_archive_inflight_and_concurrent_channel_status(archive, monkeypatch):
    client = _client(archive, monkeypatch)
    body = _rendered()
    first = {**body, "message_id": uuid4().hex, "channel": "qq", "idempotency_key": "report:concurrent"}
    qq = client.post(BASE + "/prepare", json=first).json()["data"]
    other = {**first, "message_id": uuid4().hex, "channel": "email"}
    email = client.post(BASE + "/prepare", json=other).json()["data"]
    assert email["message_id"] == qq["message_id"]
    for delivery in (qq, email):
        assert client.post(BASE + "/start", json={"delivery_id": delivery["delivery_id"]}).json()["data"]["started"]
    assert archive.detail(qq["message_id"])["status"] == "unknown"
    assert archive.list_messages()[0]["status"] == "unknown"
    assert not client.post(BASE + "/prepare", json=first).json()["data"]["should_send"]
    barrier = Barrier(2)

    def finish(delivery):
        barrier.wait(timeout=5)
        return archive.finish(delivery["delivery_id"], status="accepted", http_status=200)

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert all(pool.map(finish, (qq, email)))
    detail = client.get(BASE + "/" + qq["message_id"]).json()["data"]
    assert detail["status"] == "accepted"
    assert [d["channel"] for d in detail["deliveries"]] == ["email", "qq"]
    assert all(d["status"] == "accepted" for d in detail["deliveries"])
    assert not archive.finish(email["delivery_id"], status="failed")
    assert archive.list_messages()[0]["status"] == "accepted"


def test_detail_does_not_mix_states_when_a_receipt_arrives_mid_read(archive, monkeypatch):
    if not archive.store._is_postgres:
        with sqlite3.connect(archive.store.path) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
    notice = archive.prepare(**_rendered(), message_id=uuid4().hex, channel="qq")
    assert archive.start(notice["delivery_id"])
    decrypt = archive._decrypt

    def finish_between_queries(ciphertext):
        monkeypatch.setattr(archive, "_decrypt", decrypt)
        assert archive.finish(notice["delivery_id"], status="accepted")
        return decrypt(ciphertext)

    monkeypatch.setattr(archive, "_decrypt", finish_between_queries)
    during = archive.detail(notice["message_id"])
    assert during["status"] == "unknown"
    assert during["deliveries"][0]["status"] == "sending"
    after = archive.detail(notice["message_id"])
    assert after["status"] == after["deliveries"][0]["status"] == "accepted"


def test_silent_retry_returns_confirmed_receipt_and_hides_future_slots(report_store):
    service = ScheduledNotificationService(store=report_store, clock=lambda: NOW)
    data = {"slot": "2026-10-13T11:25+08:00", "actor_id": "writer"}
    first = service.record_silent(**data)
    assert first["recorded"] and first["delivery_status"] == "silent"
    assert service.record_silent(**data) == first
    later = ScheduledNotificationService(store=report_store,
        clock=lambda: datetime.fromisoformat("2026-10-13T14:35:30+08:00"))
    later.record_silent(slot="2026-10-13T14:35+08:00", actor_id="writer")
    assert service.audit(actor_id="reader", days=1)[0]["notification_slot"] == data["slot"]


def test_archive_pagination_keeps_date_scope_and_batches_export(archive, monkeypatch):
    client = _client(archive, monkeypatch)
    body = _rendered()
    keys = [f"{i:032x}" for i in range(51)]
    for key in keys:
        archive.prepare(**body, message_id=key, channel="qq")
    archive.prepare(**body, message_id=keys[-1], channel="email")
    kwargs = {"from_date": "2026-10-13", "to_date": "2026-10-13", "limit": 50}
    queries = []
    if not archive.store._is_postgres:
        def connect(path):
            conn = sqlite3.connect(path)
            conn.set_trace_callback(queries.append)
            return conn

        monkeypatch.setattr(archive.store, "_connect_fn", connect)
    page = client.get(BASE, params=kwargs).json()["data"]
    assert page["has_more"] and len(page["rows"]) == 50
    assert all("title" not in row and "original_body" not in row for row in page["rows"])
    if not archive.store._is_postgres:
        assert len(queries) == 1
        queries.clear()
    result = client.get(BASE + "/export", params=kwargs)
    assert result.headers["x-archive-page-count"] == "50"
    assert result.headers["x-archive-has-more"] == "true"
    rows = [json.loads(line) for line in result.text.splitlines()]
    assert [row["message_id"] for row in rows] == keys[:0:-1]
    assert all(row["original_body"] == body["original_body"] for row in rows)
    assert [item["channel"] for item in rows[0]["deliveries"]] == ["email", "qq"]
    assert all(len(row["deliveries"]) == 1 for row in rows[1:])
    if not archive.store._is_postgres:
        assert sum(sql.startswith('SELECT') for sql in queries) == 11
    final = client.get(BASE + "/export", params={**kwargs, "offset": 50})
    assert final.headers["x-archive-has-more"] == "false"
    assert json.loads(final.text)["message_id"] == keys[0]
    html = client.get("/notifications", params=kwargs).text
    assert "下一页" in html and "from_date=2026-10-13" in html
    exact = client.get("/notifications", params={**kwargs, "offset": 1}).text
    assert "下一页" not in exact and "上一页" in exact
    suffix = "?from_date=2026-10-13&amp;to_date=2026-10-13&amp;offset=1"
    assert f'notifications/{keys[-2]}{suffix}' in exact
    detail = client.get("/notifications/" + keys[-2], params={**kwargs, "offset": 1}).text
    assert f'../notifications{suffix}' in detail
