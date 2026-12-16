from __future__ import annotations

from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor
import sqlite3
from uuid import uuid4

from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
import pytest

from application.message_archive import MessageArchiveService
from data.research_store import ResearchStore
from notify import notification_router


def test_qq_budget_outlives_bridge_and_gateway_timeout_stays_unknown(monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setenv('QQ_WEBHOOK_URL', 'http://example.com/webhook/qq')
    calls = []
    monkeypatch.setattr(notification_router.requests, 'post', lambda *a, **kw: (
        calls.append(kw) or SimpleNamespace(status_code=504)))
    ok, result = notification_router._send_qq('标题', '完整正文')
    assert not ok and calls[0]['timeout'] > 25
    assert calls[0]['json']['markdown']['text'] == '完整正文'
    assert notification_router._receipt(ok, result) == {
        'status': 'unknown', 'http_status': 504, 'provider_code': None,
        'error_code': 'http_timeout_unknown'}


@pytest.fixture(autouse=True)
def exercise_archive_transport_below_investment_gate(monkeypatch):
    """Keep archive transport tests independent of the production signal gate."""
    monkeypatch.setattr(notification_router, "_certified_critical_event",
                        lambda *_args: True)


def service(tmp_path):
    path = str(tmp_path / "archive.db")
    store = ResearchStore(path, connect_fn=sqlite3.connect,
                          is_postgres=False, ensure_schema=True)
    return MessageArchiveService(store=store, key=Fernet.generate_key(),
                                 clock=lambda: datetime(2026, 9, 24, 5, 0, tzinfo=timezone.utc)), path


def prepare(svc, *, channel="qq", message_id=None, original="完整原稿：卖出 600001", final="摘要：卖出 600001",
            key="slot:20260924:1435"):
    return svc.prepare(message_id=message_id or uuid4().hex, source="test.source",
                       source_run_id="run-1", category="report", title="计划",
                       original_body=original, channel=channel, final_body=final,
                       idempotency_key=key, business_as_of="2026-09-24T14:35+08:00")


def test_encrypted_message_multi_channel_partial_and_export(tmp_path):
    svc, path = service(tmp_path)
    qq = prepare(svc)
    email = prepare(svc, channel="email", final="邮件全文")
    assert qq["message_id"] == email["message_id"]
    assert svc.start(qq["delivery_id"]) is True
    assert svc.start(qq["delivery_id"]) is False
    assert svc.finish(qq["delivery_id"], status="accepted", http_status=204) is True
    assert svc.start(email["delivery_id"]) is True
    assert svc.finish(email["delivery_id"], status="failed", error_code="provider_rejected") is True
    detail = svc.detail(qq["message_id"])
    assert detail["status"] == "partial"
    assert detail["original_body"] == "完整原稿：卖出 600001"
    assert {d["channel"]: d["status"] for d in detail["deliveries"]} == {
        "qq": "accepted", "email": "failed"}
    assert len(svc.list_messages(from_date="2026-09-24", to_date="2026-09-24")) == 1
    assert len(svc.list_messages()) == 1
    with open(path, "rb") as handle:
        raw = handle.read()
    assert "完整原稿".encode() not in raw
    assert "邮件全文".encode() not in raw


def test_same_slot_cannot_be_resent_or_changed(tmp_path):
    svc, _ = service(tmp_path)
    first = prepare(svc)
    assert svc.start(first["delivery_id"])
    replay = prepare(svc)
    assert replay["should_send"] is False
    assert replay["suppression_reason"] == "attempt_outcome_unknown"
    assert svc.detail(first["message_id"])["deliveries"][0]["suppressed_count"] == 1
    with pytest.raises(ValueError, match="idempotency_conflict"):
        prepare(svc, original="changed")
    with pytest.raises(ValueError, match="delivery_conflict"):
        prepare(svc, final="changed")


def test_archive_shanghai_day_and_order_accept_mixed_timestamp_formats(tmp_path, monkeypatch):
    from application import message_archive as archive_module
    from webui.notification_history import register_notification_history

    svc, path = service(tmp_path)
    stamps = [
        "2026-09-23T15:59:59+00:00",
        "2026-09-23T16:00:00+00:00",
        "2026-09-24 00:02:00",
        "2026-09-24T00:05:00+08:00",
        "2026-09-23T16:06:00Z",
        "2026-09-24T16:00:00+00:00",
    ]
    ids = [prepare(svc, key=f"day-filter:{i}")["message_id"] for i in range(len(stamps))]
    with sqlite3.connect(path) as conn:
        conn.executemany("UPDATE notification_messages SET generated_at=? WHERE message_id=?",
                         zip(stamps, ids))
    kwargs = {"from_date": "2026-09-24", "to_date": "2026-09-24"}
    rows = svc.list_messages(**kwargs)
    assert [row["message_id"] for row in rows] == ids[4:0:-1]
    assert all("title" not in row for row in rows)
    with pytest.raises(ValueError, match="message_archive_date_invalid"):
        svc.list_messages(from_date="2026-02-30")

    monkeypatch.setattr(archive_module, "MessageArchiveService", lambda: svc)
    monkeypatch.setattr(svc, "detail", lambda _: pytest.fail("list should only decrypt titles"))
    app = FastAPI()
    register_notification_history(app)
    body = TestClient(app).get("/notifications", params=kwargs).text
    assert "2026-09-24 00:06:00" in body and "2026-09-24 00:00:00" in body
    assert "2026-09-23" not in body and "完整原稿" not in body


@pytest.mark.parametrize("receipt,expected", [
    ((True, "HTTP 200"), None),
    ((False, "HTTP 504"), "notification_unconfirmed"),
])
def test_report_replay_uses_prior_receipt_without_resending(tmp_path, monkeypatch, receipt, expected):
    svc, _ = service(tmp_path)
    monkeypatch.setattr(notification_router, "archive_action", lambda action, body: (
        svc.prepare(**body) if action == "prepare" else
        {"started": svc.start(body["delivery_id"])} if action == "start" else
        {"recorded": svc.finish(**body)}))
    calls = []
    monkeypatch.setitem(notification_router.CHANNELS, "qq",
                        lambda title, body: (calls.append(body) or receipt))
    send = lambda: notification_router.send(
        "report", "盘后汇总", "实际报告", only_channels=["qq"], idempotency_key="postmarket:2026-09-24")
    assert notification_router.report_delivery_issue(send()) == expected
    repeated = send()
    assert repeated["qq"] == (False, "archive_suppressed")
    assert notification_router.report_delivery_issue(repeated) == expected
    assert calls == ["实际报告"]


def test_scheduled_shanghai_slot_archives_once_with_timezone_offset(tmp_path, monkeypatch):
    svc, _ = service(tmp_path)
    monkeypatch.setattr(notification_router, "archive_action", lambda action, body: (
        svc.prepare(**body) if action == "prepare" else
        {"started": svc.start(body["delivery_id"])} if action == "start" else
        {"recorded": svc.finish(**body)}))
    calls = []
    monkeypatch.setitem(notification_router.CHANNELS, "qq", lambda title, body: (
        calls.append(body) or (True, "HTTP 200")))
    kwargs = dict(only_channels=["qq"], fallback=None,
                  source="scripts.foliant_scheduled_snapshot",
                  idempotency_key="scheduled-qq:2026-10-12T14:35+08:00",
                  externally_deduplicated=True, original_body="完整原稿")

    first = notification_router.send("report", "定时报", "有界摘要", **kwargs)
    second = notification_router.send("report", "定时报", "有界摘要", **kwargs)

    assert first["qq"] == (True, "HTTP 200")
    assert first.archive_status == "recorded"
    assert second["qq"] == (False, "archive_suppressed")
    assert calls == ["有界摘要"]
    detail = svc.detail(first.message_id)
    assert detail["original_body"] == "完整原稿"
    assert detail["deliveries"][0]["status"] == "accepted"
    assert detail["deliveries"][0]["suppressed_count"] == 1


def test_archive_idempotency_key_still_rejects_unsafe_characters(tmp_path):
    svc, _ = service(tmp_path)
    with pytest.raises(ValueError, match="message_archive_idempotency_invalid"):
        prepare(svc, key="scheduled-qq:2026-10-12T14:35+08:00\nunsafe")


def test_critical_event_cannot_move_to_another_channel(tmp_path):
    svc, _ = service(tmp_path)
    key = "critical-stop:600001:aaaaaaaaaaaa:sell:1"
    first = prepare(svc, channel="qq", key=key)
    assert svc.start(first["delivery_id"]) is True
    assert svc.finish(first["delivery_id"], status="accepted", http_status=200) is True
    second = prepare(svc, channel="email", key=key)
    assert second["should_send"] is False
    assert second["suppression_reason"] == "critical_cross_channel_duplicate"
    detail = svc.detail(first["message_id"])
    assert len(detail["deliveries"]) == 1
    assert detail["deliveries"][0]["channel"] == "qq"
    assert detail["deliveries"][0]["suppressed_count"] == 1
    assert detail["deliveries"][0]["suppression_reason"] == "critical_cross_channel_duplicate"


def test_router_archives_original_and_each_submitted_body_without_sending(tmp_path, monkeypatch):
    svc, _ = service(tmp_path)
    calls = []
    monkeypatch.setattr(notification_router, "archive_action", lambda action, body: (
        svc.prepare(**body) if action == "prepare" else
        {"started": svc.start(body["delivery_id"])} if action == "start" else
        {"recorded": svc.finish(**body)}))
    monkeypatch.setitem(notification_router.CHANNELS, "qq", lambda title, body: (
        calls.append(("qq", body)) or (False, "HTTP 500")))
    monkeypatch.setitem(notification_router.CHANNELS, "email", lambda title, body: (
        calls.append(("email", body)) or (True, "ok")))
    result = notification_router.send("report", "计划", "短摘要", only_channels=["qq"],
                                      fallback="email", original_body="完整原稿",
                                      source="test.router", compact=False)
    assert calls == [("qq", "短摘要"), ("email", "短摘要")]
    detail = svc.detail(result.message_id)
    assert detail["original_body"] == "完整原稿"
    assert {d["channel"]: d["status"] for d in detail["deliveries"]} == {
        "qq": "failed", "email": "accepted"}
    assert next(d for d in detail["deliveries"] if d["channel"] == "email")["fallback_from"] == "qq"


def test_long_archive_is_full_in_storage_and_email_but_bounded_on_qq(tmp_path, monkeypatch):
    svc, _ = service(tmp_path)
    monkeypatch.setattr(notification_router, "archive_action", lambda action, body: (
        svc.prepare(**body) if action == "prepare" else
        {"started": svc.start(body["delivery_id"])} if action == "start" else
        {"recorded": svc.finish(**body)}))
    sent = {}
    for channel in ("email", "qq"):
        monkeypatch.setitem(notification_router.CHANNELS, channel, lambda title, body, ch=channel: (
            sent.__setitem__(ch, body) or (True, "ok")))
    long_body = "周报\n" + "\n".join(f"证据{i}：完整内容" for i in range(30))
    result = notification_router.send("archive", "周报", long_body,
                                      only_channels=["email", "qq"])
    assert sent["email"] == long_body
    assert len(sent["qq"].splitlines()) <= 6
    assert "完整正文" in sent["qq"]
    assert svc.detail(result.message_id)["original_body"] == long_body


def test_archive_unavailable_still_sends_alert(monkeypatch):
    monkeypatch.setattr(notification_router, "archive_action", lambda *_: (_ for _ in ()).throw(RuntimeError()))
    monkeypatch.setitem(notification_router.CHANNELS, "qq", lambda title, body: (True, "HTTP 200"))
    result = notification_router.send("alert", "告警", "正文", only_channels=["qq"])
    assert result["qq"][0] is True
    assert result.archive_status == "unrecorded"
    assert result.message_id is None


def test_identical_alert_from_two_paths_is_suppressed_and_changed_quote_delivers(tmp_path, monkeypatch):
    svc, _ = service(tmp_path)
    monkeypatch.setattr(notification_router, "archive_action", lambda action, body: (
        svc.prepare(**body) if action == "prepare" else
        {"started": svc.start(body["delivery_id"])} if action == "start" else
        {"recorded": svc.finish(**body)}))
    calls = []
    monkeypatch.setitem(notification_router.CHANNELS, "qq", lambda title, body: (
        calls.append(body) or (True, "HTTP 200")))
    first = notification_router.send("alert", "触及止损", "荣盛发展 当前¥1.21｜10:05:18",
                                     source="path.one", only_channels=["qq"])
    repeated = notification_router.send("alert", "触及止损", "荣盛发展 当前¥1.21｜10:05:18",
                                        source="path.two", only_channels=["qq"])
    changed = notification_router.send("alert", "触及止损", "荣盛发展 当前¥1.19｜10:25:18",
                                       source="path.two", only_channels=["qq"])
    assert first["qq"][0] is True
    assert repeated["qq"] == (False, "archive_suppressed")
    assert changed["qq"][0] is True
    assert len(calls) == 2
    assert svc.detail(first.message_id)["deliveries"][0]["suppression_reason"] == "prior_accepted"


def test_concurrent_identical_alert_claims_only_one_delivery(tmp_path, monkeypatch):
    svc, _ = service(tmp_path)
    monkeypatch.setattr(notification_router, "archive_action", lambda action, body: (
        svc.prepare(**body) if action == "prepare" else
        {"started": svc.start(body["delivery_id"])} if action == "start" else
        {"recorded": svc.finish(**body)}))
    deliveries = []
    monkeypatch.setitem(notification_router.CHANNELS, "qq", lambda title, body: (
        deliveries.append(body) or (True, "HTTP 200")))
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda source: notification_router.send(
            "alert", "触及止损", "荣盛发展 当前¥1.21｜10:05:18",
            source=source, only_channels=["qq"]), ["path.one", "path.two"]))
    assert len(deliveries) == 1
    assert sum(result["qq"][0] for result in results) == 1


def test_archive_conflict_and_unknown_idempotent_start_never_send(monkeypatch):
    from notify.archive_gateway import ArchiveConflict
    calls = []
    monkeypatch.setitem(notification_router.CHANNELS, "qq", lambda title, body: (
        calls.append(body) or (True, "HTTP 200")))
    monkeypatch.setattr(notification_router, "archive_action", lambda *_: (
        (_ for _ in ()).throw(ArchiveConflict())))
    conflict = notification_router.send("report", "计划", "正文", only_channels=["qq"],
                                        idempotency_key="fixed-slot")
    assert conflict["qq"] == (False, "archive_identity_conflict")
    monkeypatch.setattr(notification_router, "archive_action", lambda *_: (
        (_ for _ in ()).throw(RuntimeError())))
    uncertain = notification_router.send("report", "计划", "正文", only_channels=["qq"],
                                         idempotency_key="fixed-slot")
    assert uncertain["qq"] == (False, "archive_unavailable")
    assert calls == []


def test_direct_http_receipt_is_recorded_without_destination(tmp_path, monkeypatch):
    from notify import archive_gateway
    svc, path = service(tmp_path)
    monkeypatch.setattr(archive_gateway, "archive_action", lambda action, body: (
        svc.prepare(**body) if action == "prepare" else
        {"started": svc.start(body["delivery_id"])} if action == "start" else
        {"recorded": svc.finish(**body)}))
    assert archive_gateway.archived_call(
        channel="feishu", title="告警", original_body="全部原文",
        final_body='{"content":"提交正文"}',
        sender=lambda: {"ok": False, "http_status": 200,
                        "provider_code": "rejected", "error_code": "provider_rejected"},
        source="test.direct", category="alert") is False
    row = svc.list_messages()[0]
    delivery = svc.detail(row["message_id"])["deliveries"][0]
    assert (delivery["status"], delivery["http_status"], delivery["provider_code"]) == (
        "failed", 200, "rejected")
    assert "https://" not in open(path, "rb").read().decode("latin-1")


def test_analysis_email_and_webhook_share_one_logical_message(tmp_path, monkeypatch):
    from notify import archive_gateway
    from notify import notification_service
    from notify.notification_service import NotificationService
    real_archive_call = archive_gateway.archived_call
    monkeypatch.setattr(notification_service, "archived_call", lambda **kwargs:
                        real_archive_call(**{**kwargs, "source": "test.portfolio_transport"}))
    svc, _ = service(tmp_path)
    monkeypatch.setattr(archive_gateway, "archive_action", lambda action, body: (
        svc.prepare(**body) if action == "prepare" else
        {"started": svc.start(body["delivery_id"])} if action == "start" else
        {"recorded": svc.finish(**body)}))
    service_obj = NotificationService.__new__(NotificationService)
    service_obj.config = {'email_enabled': True, 'webhook_enabled': True,
                          'webhook_url': 'https://private.invalid/hook',
                          'webhook_type': 'feishu', 'webhook_keyword': '通知'}
    monkeypatch.setattr(service_obj, '_send_email_unarchived', lambda *_: True)
    monkeypatch.setattr(service_obj, '_send_webhook_unarchived', lambda *_: {
        'ok': True, 'http_status': 200, 'provider_code': 'accepted', 'error_code': None})
    assert service_obj.send_analysis_result('分析', '原稿') is True
    rows = svc.list_messages()
    assert len(rows) == 1
    detail = svc.detail(rows[0]['message_id'])
    assert detail['status'] == 'accepted'
    assert {d['channel'] for d in detail['deliveries']} == {'email', 'feishu'}


def test_protected_route_page_detail_and_export_are_read_only(tmp_path, monkeypatch):
    from application import message_archive as archive_module
    from webui.message_archive_routes import register_message_archive_routes

    svc, _ = service(tmp_path)
    row = prepare(svc)
    monkeypatch.setattr(archive_module, "MessageArchiveService", lambda: svc)
    app = FastAPI()
    register_message_archive_routes(
        app, agent_result=lambda data: JSONResponse(data),
        agent_error=lambda exc: JSONResponse({"error": type(exc).__name__}, status_code=400))
    client = TestClient(app)
    page = client.get("/api/machine/v1/agent/message-archive",
                      params={"from_date": "2026-09-24", "to_date": "2026-09-24"})
    assert page.status_code == 200
    assert page.json()["data"]["rows"][0]["message_id"] == row["message_id"]
    assert "original_body" not in page.text
    detail = client.get("/api/machine/v1/agent/message-archive/" + row["message_id"])
    assert detail.json()["data"]["original_body"] == "完整原稿：卖出 600001"
    assert detail.headers["cache-control"] == "no-store"
    conflict_body = {
        "message_id": uuid4().hex, "source": "test.source", "source_run_id": "run-1",
        "category": "report", "title": "计划", "original_body": "变化的原稿",
        "channel": "qq", "final_body": "摘要：卖出 600001",
        "idempotency_key": "slot:20260924:1435",
    }
    conflict = client.post("/api/machine/v1/agent/message-archive/prepare",
                           json=conflict_body)
    assert conflict.status_code == 409
    export = client.get("/api/machine/v1/agent/message-archive/export",
                        params={"from_date": "2026-09-24", "to_date": "2026-09-24"})
    assert export.status_code == 200
    assert "完整原稿" in export.text
    assert export.headers["cache-control"] == "no-store"
    assert svc.detail(row["message_id"])["deliveries"][0]["status"] == "pending"


@pytest.mark.parametrize("transport_timeout", [False, True])
def test_legacy_dingtalk_route_archives_qq_gateway_timeout_without_fallback(tmp_path, monkeypatch, transport_timeout):
    from types import SimpleNamespace
    import notification_service

    svc, _ = service(tmp_path)
    request_id = str(uuid4())
    config = {"webhook_enabled": True, "webhook_type": "dingtalk",
              "webhook_url": "http://example.com/webhook/qq"}
    monkeypatch.setattr(notification_service, "NotificationService",
                        lambda: SimpleNamespace(config=config))
    calls = []

    def post(_url, **kwargs):
        calls.append(kwargs)
        if transport_timeout:
            raise notification_router.requests.ReadTimeout()
        return SimpleNamespace(status_code=504, json=lambda: {
            "ok": False, "backend": "hermes", "request_id": request_id,
        })

    def archive(action, payload):
        if action == "start":
            return {"started": svc.start(payload["delivery_id"])}
        if action == "finish":
            return {"recorded": svc.finish(**payload)}
        return svc.prepare(**payload)

    monkeypatch.setattr(notification_router.requests, "post", post)
    monkeypatch.setattr(notification_router, "archive_action", archive)
    monkeypatch.setitem(notification_router.CHANNELS, "dingtalk", notification_router._send_dingtalk_via_legacy)
    monkeypatch.setitem(notification_router.CHANNELS, "qq", lambda *_: pytest.fail("fallback after unknown"))
    args = dict(only_channels=["dingtalk", "dingtalk"], fallback="qq", source="job.test", idempotency_key="fixture:qq-timeout")
    result = notification_router.send("report", "盘后测试", "完整正文", **args)
    notification_router.send("report", "盘后测试", "完整正文", **args)
    assert len(calls) == 1 and calls[0]["timeout"] > 25
    delivery = svc.detail(result.message_id)["deliveries"][0]
    assert (delivery["channel"], delivery["target_label"]) == ("dingtalk", "qq")
    assert delivery.get("gateway_request_id") == (None if transport_timeout else request_id)
    assert delivery["status"] == "unknown"
    assert delivery["http_status"] == (None if transport_timeout else 504)


def test_critical_retry_checks_failed_delivery_and_preserves_original(tmp_path, monkeypatch):
    from application.critical_alerts import archive_receipts, SOURCE
    from jobs.intraday_decision_monitor import CRITICAL_POLICY_VERSION, format_critical_alert
    from test_critical_notification_policy import row, TZ
    svc, _ = service(tmp_path)
    monkeypatch.setattr("data.research_store.ResearchStore", lambda **_: svc.store)
    monkeypatch.setattr(notification_router, "archive_action", lambda action, body: (
        svc.prepare(**body) if action == "prepare" else
        {"started": svc.start(body["delivery_id"])} if action == "start" else
        {"recorded": svc.finish(**body)}))
    calls = []
    def channel(title, content):
        calls.append(content)
        return (False, "HTTP 503") if len(calls) == 1 else (True, "HTTP 200")
    monkeypatch.setitem(notification_router.CHANNELS, "qq", channel)
    event = {"policy_version": CRITICAL_POLICY_VERSION, "level": "critical",
             "trigger_type": "hard_risk_stop", "final_action": "sell",
             "symbol": "600001", "epoch": "a" * 12, "episode": 1}
    key = "critical-stop:600001:aaaaaaaaaaaa:sell:1"
    holding = row(datetime(2026, 10, 9, 10, 5, tzinfo=TZ), price=8.9)
    title, content = format_critical_alert(dict(event, item=holding), {"holdings": [holding]})
    def send(**extra):
        return notification_router.send("alert", title, content, source=SOURCE,
            idempotency_key=key, critical_event={**event, **extra})
    send()
    first = archive_receipts([key])[key]
    assert first["status"] == "failed"
    send(retry_of="unrelated")
    assert len(calls) == 1
    send(retry_of=first["delivery_id"])
    send(retry_of=first["delivery_id"])
    rows = archive_receipts([key, key + ":retry1"])
    assert len(calls) == 2 and rows[key]["status"] == "failed"
    assert rows[key + ":retry1"]["status"] == "accepted"
    assert rows[key + ":retry1"]["retry_of"] == first["delivery_id"]
