"""Per-event audit and one bounded retry, separate from the portfolio summary."""
from datetime import date, datetime, timedelta

SOURCE = "jobs.intraday_decision_monitor"


def archive_receipts(keys):
    """Read only matching transport metadata, never decrypt a message."""
    from data.research_store import ResearchStore
    keys = sorted(set(keys))
    if not keys:
        return {}
    conn = ResearchStore(ensure_schema=False).connect()
    try:
        cur = conn.cursor()
        result = {}
        for offset in range(0, len(keys), 200):
            batch = keys[offset:offset + 200]
            cur.execute("""SELECT m.idempotency_key,m.message_id,d.delivery_id,d.status,
                                  d.attempted_at,d.acknowledged_at,d.retry_of
                           FROM notification_messages m JOIN notification_deliveries d
                           ON d.message_id=m.message_id WHERE m.source=? AND d.channel='qq'
                           AND m.category='alert' AND m.idempotency_key IN ("""
                        + ",".join("?" for _ in batch) + ") ORDER BY d.attempted_at ASC NULLS FIRST, d.delivery_id", (SOURCE, *batch))
            for key, message, delivery, status, started, finished, retry in cur.fetchall():
                result[key] = {"message_id": message, "delivery_id": delivery,
                               "status": status if status in ("accepted", "failed") else "unknown",
                               "attempted_at": started, "acknowledged_at": finished, "retry_of": retry}
        return result
    finally:
        conn.close()


def reconcile(items, lookup=archive_receipts):
    keys = [row["attempt_key"] for row in items if row.get("attempt_key")]
    if not keys:
        return
    try:
        receipts = lookup(keys)
    except Exception:
        receipts = {}
    for item in items:
        key = item.get("attempt_key")
        if not key:
            continue
        receipt = receipts.get(key)
        if receipt:
            item.update(receipt, archive_verified=True)
        elif item.get("status") not in ("accepted", "failed", "not_attempted"):
            item["status"] = "unknown"


def prepare_history(snapshot, previous, new_events, retryable, *, enabled, lookup=archive_receipts):
    now = datetime.fromisoformat(snapshot["generated_at"])
    history = [dict(row) for row in previous.get("notification_history", [])] if (
        previous.get("trade_date") == snapshot["trade_date"]) else []
    policy = snapshot["critical_notification_policy"]
    # Persist the original eligibility even if a later cycle changes the plan.
    for event in snapshot["events"]:
        symbol = event["symbol"]
        history.append({"symbol": symbol, "at": snapshot["generated_at"], "kind": event["trigger_type"],
                        "state_key": event.get("state_key"), "status": "snapshot_only",
                        "input_gaps": policy["input_gaps"].get(symbol, [])})
    reconcile([r for r in history if r.get("status") == "unknown" or
               (r.get("status") == "failed" and not r.get("archive_verified"))], lookup)
    sends = []
    for event in [*new_events, *retryable]:
        key = event["idempotency_key"]
        retry = event.get("retry", False)
        attempt = key + ":retry1" if retry else key
        if any(row.get("attempt_key") == attempt for row in history):
            continue
        if retry:
            prior = next((row for row in history if row.get("attempt_key") == key), None)
            if not (enabled and prior and prior.get("status") == "failed" and prior.get("archive_verified")
                    and prior.get("delivery_id") and prior.get("run_id") == snapshot["selection_run_id"]
                    and timedelta(0) < now - datetime.fromisoformat(prior["at"]) <= timedelta(minutes=30)):
                continue
            event["retry_of"] = prior["delivery_id"]
        item = {"symbol": event["symbol"], "at": snapshot["generated_at"], "kind": "hard_risk_stop",
                "event_key": key, "attempt_key": attempt, "run_id": snapshot["selection_run_id"],
                "status": "unknown" if enabled else "not_attempted", "retry_of": event.get("retry_of"),
                "input_gaps": policy["input_gaps"].get(event["symbol"], [])}
        history.append(item)
        if enabled:
            sends.append((event, item))
    snapshot["notification_history"] = history
    return sends


def notification_history(trade_date, symbol="", event_key=""):
    from jobs.jobs_hub import get_indicator_snapshot
    from jobs.intraday_decision_monitor import SNAPSHOT_KEY
    day = date.fromisoformat(trade_date).isoformat()
    snapshot = get_indicator_snapshot(SNAPSHOT_KEY, day) or {}
    if snapshot.get("trade_date") != day:
        return {"trade_date": day, "status": "missing", "items": []}
    history = snapshot.get("notification_history")
    legacy = history is None
    if legacy:
        history = [dict(e, kind=e.get("trigger_type"), status="unknown") for e in snapshot.get("events", [])]
    items = [dict(row) for row in history if (not symbol or row.get("symbol") == symbol)
             and (not event_key or event_key in (row.get("event_key"), row.get("attempt_key")))]
    reconcile(items)
    return {"trade_date": day, "status": "legacy_snapshot_only" if legacy else "recorded",
            "items": items, "accepted_means": "channel_accepted_not_user_read"}
