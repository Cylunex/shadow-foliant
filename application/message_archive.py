"""Encrypted logical-message and per-channel delivery archive.

Only the protected service decrypts bodies. A transport acceptance is not proof
that the recipient's client displayed the message.
"""

from __future__ import annotations

from collections.abc import Generator
from contextlib import closing
from datetime import date, datetime, time, timedelta, timezone
import hashlib
import os
from pathlib import Path
import re
import stat
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

from cryptography.fernet import Fernet

from application.sql_time import instant_sql


ARCHIVE_VERSION = "message-archive-v1"
DEFAULT_KEY_FILE = Path("/data/project/shadow-foliant-ops/secrets/message-archive.key")
SAFE_CODE = re.compile(r"^[a-zA-Z0-9._:-]{1,160}$")
SAFE_IDEMPOTENCY_KEY = re.compile(r"^[a-zA-Z0-9._:+-]{1,160}$")
CHANNELS = {"qq", "email", "dingtalk", "feishu", "wechat_work",
            "telegram", "discord", "slack", "webhook"}
STATUSES = {"accepted", "failed", "unknown"}
SHANGHAI = ZoneInfo("Asia/Shanghai")


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _key_from_file() -> bytes:
    path = Path(os.getenv("FOLIANT_MESSAGE_ARCHIVE_KEY_FILE") or DEFAULT_KEY_FILE)
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_mode & 0o077:
            raise ValueError("message_archive_key_permissions_invalid")
        key = os.read(descriptor, 256).strip()
    finally:
        os.close(descriptor)
    if len(key) != 44:
        raise ValueError("message_archive_key_invalid")
    return key


class MessageArchiveService:
    def __init__(self, store: Any = None, key: bytes | None = None,
                 clock: Any = None):
        if store is None:
            from data.research_store import ResearchStore
            store = ResearchStore(ensure_schema=False)
        self.store = store
        self.cipher = Fernet(key or _key_from_file())
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def _encrypt(self, value: str) -> str:
        return self.cipher.encrypt(value.encode("utf-8")).decode("ascii")

    def _decrypt(self, value: str) -> str:
        return self.cipher.decrypt(value.encode("ascii")).decode("utf-8")

    def _refresh_status(self, cur: Any, message_id: str) -> None:
        if self.store._is_postgres:
            # Concurrent receipts lock different delivery rows. Serialize only the
            # parent rollup, then use a fresh statement snapshot after the wait.
            cur.execute("SELECT message_id FROM notification_messages WHERE message_id=? "
                        "FOR NO KEY UPDATE", (message_id,))
        cur.execute("""UPDATE notification_messages SET status=CASE
            WHEN NOT EXISTS(SELECT 1 FROM notification_deliveries d
                            WHERE d.message_id=notification_messages.message_id
                              AND d.status<>'accepted') THEN 'accepted'
            WHEN EXISTS(SELECT 1 FROM notification_deliveries d
                        WHERE d.message_id=notification_messages.message_id
                          AND d.status='accepted') THEN 'partial'
            WHEN EXISTS(SELECT 1 FROM notification_deliveries d
                        WHERE d.message_id=notification_messages.message_id
                          AND d.status IN ('sending','unknown')) THEN 'unknown'
            WHEN EXISTS(SELECT 1 FROM notification_deliveries d
                        WHERE d.message_id=notification_messages.message_id
                          AND d.status='pending') THEN 'prepared'
            ELSE 'failed' END WHERE message_id=?""", (message_id,))

    def prepare(self, *, message_id: str, source: str, source_run_id: str | None,
                category: str, title: str, original_body: str,
                channel: str, final_body: str, idempotency_key: str | None = None,
                business_as_of: str | None = None, sensitivity: str = "private",
                planned_at: str | None = None, fallback_from: str | None = None,
                retry_of: str | None = None, target_label: str | None = None) -> dict[str, Any]:
        if not re.fullmatch(r"[0-9a-f]{32}", message_id or ""):
            raise ValueError("message_archive_id_invalid")
        if channel not in CHANNELS or sensitivity not in {"private", "sensitive"}:
            raise ValueError("message_archive_metadata_invalid")
        if target_label is not None and target_label not in CHANNELS:
            raise ValueError("message_archive_metadata_invalid")
        if not source or len(source) > 200 or not category or len(category) > 60:
            raise ValueError("message_archive_metadata_invalid")
        if idempotency_key and (len(idempotency_key) > 160
                                or not SAFE_IDEMPOTENCY_KEY.fullmatch(idempotency_key)):
            raise ValueError("message_archive_idempotency_invalid")
        if any(len(value.encode("utf-8")) > 16 * 1024 * 1024
               for value in (title, original_body, final_body)):
            raise ValueError("message_archive_body_too_large")
        original_hash, final_hash = _digest(original_body), _digest(final_body)
        now = self.clock().isoformat(timespec="seconds")
        conn = self.store.connect()
        try:
            cur = conn.cursor()
            if idempotency_key and idempotency_key.startswith("critical-stop:") and (
                    retry_of or idempotency_key.endswith(":retry1")):
                if not retry_of or not idempotency_key.endswith(":retry1") or channel != "qq":
                    raise ValueError("message_archive_idempotency_conflict")
                cur.execute("""SELECT d.status FROM notification_deliveries d JOIN notification_messages m
                               ON d.message_id=m.message_id WHERE d.delivery_id=? AND m.idempotency_key=?
                               AND m.source=? AND d.channel=? AND m.category=?""",
                            (retry_of, idempotency_key.removesuffix(":retry1"), source, channel, category))
                prior = cur.fetchone()
                if not prior or prior[0] != "failed":
                    raise ValueError("message_archive_idempotency_conflict")
            cur.execute("""INSERT INTO notification_messages
                (message_id,source,source_run_id,category,title_cipher,original_cipher,
                 original_sha256,generated_at,business_as_of,idempotency_key,
                 sensitivity,version,status)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING""",
                (message_id, source, source_run_id, category, self._encrypt(title),
                 self._encrypt(original_body), original_hash, now, business_as_of,
                 idempotency_key, sensitivity, ARCHIVE_VERSION, "prepared"))
            if idempotency_key:
                cur.execute("""SELECT message_id,original_sha256,category,title_cipher,source
                               FROM notification_messages WHERE idempotency_key=?""",
                            (idempotency_key,))
            else:
                cur.execute("""SELECT message_id,original_sha256,category,title_cipher,source
                               FROM notification_messages WHERE message_id=?""",
                            (message_id,))
            row = cur.fetchone()
            if (not row or row[1] != original_hash or row[2] != category
                    or self._decrypt(row[3]) != title or row[4] != source):
                raise ValueError("message_archive_idempotency_conflict")
            actual_message_id = str(row[0])
            if idempotency_key and idempotency_key.startswith(("critical-stop:", "market-risk:")):
                cur.execute("""SELECT delivery_id,status,attempted_at,acknowledged_at
                               FROM notification_deliveries
                               WHERE message_id=? AND channel<>?
                               ORDER BY channel LIMIT 1""",
                            (actual_message_id, channel))
                other_channel = cur.fetchone()
                if other_channel:
                    reason = "critical_cross_channel_duplicate"
                    cur.execute("""UPDATE notification_deliveries
                                   SET suppressed_count=suppressed_count+1,
                                       last_suppressed_at=?,suppression_reason=?
                                   WHERE delivery_id=?""",
                                (now, reason, other_channel[0]))
                    conn.commit()
                    return {"message_id": actual_message_id,
                            "delivery_id": str(other_channel[0]),
                            "status": str(other_channel[1]),
                            "should_send": False,
                            "suppression_reason": reason,
                            "attempted_at": other_channel[2],
                            "acknowledged_at": other_channel[3]}
            delivery_id = uuid4().hex
            cur.execute("""INSERT INTO notification_deliveries
                (delivery_id,message_id,channel,target_label,final_body_cipher,
                 final_sha256,planned_at,status,version,fallback_from,retry_of)
                VALUES (?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(message_id,channel) DO NOTHING""",
                (delivery_id, actual_message_id, channel, target_label or channel,
                 self._encrypt(final_body), final_hash, planned_at, "pending",
                 ARCHIVE_VERSION, fallback_from, retry_of))
            cur.execute("""SELECT delivery_id,final_sha256,status,attempted_at,
                                  acknowledged_at
                           FROM notification_deliveries
                           WHERE message_id=? AND channel=?""",
                        (actual_message_id, channel))
            delivery = cur.fetchone()
            if not delivery or delivery[1] != final_hash:
                raise ValueError("message_archive_delivery_conflict")
            should_send = str(delivery[2]) == "pending" and delivery[3] is None
            suppression_reason = (None if should_send else
                                  "prior_accepted" if delivery[2] == "accepted" else
                                  "attempt_outcome_unknown" if delivery[2] in {"sending", "unknown"} else
                                  "prior_failed" if delivery[2] == "failed" else
                                  "prior_attempt")
            if not should_send:
                cur.execute("""UPDATE notification_deliveries
                               SET suppressed_count=suppressed_count+1,
                                   last_suppressed_at=?,suppression_reason=?
                               WHERE delivery_id=?""",
                            (now, suppression_reason, delivery[0]))
            self._refresh_status(cur, actual_message_id)
            conn.commit()
            status = str(delivery[2])
            return {"message_id": actual_message_id,
                    "delivery_id": str(delivery[0]), "status": status,
                    "should_send": should_send,
                    "suppression_reason": suppression_reason,
                    "attempted_at": delivery[3], "acknowledged_at": delivery[4]}
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def start(self, delivery_id: str) -> bool:
        conn = self.store.connect()
        try:
            cur = conn.cursor()
            cur.execute("""UPDATE notification_deliveries
                           SET status='sending',attempted_at=?
                           WHERE delivery_id=? AND status='pending' AND attempted_at IS NULL
                           RETURNING message_id""",
                        (self.clock().isoformat(timespec="seconds"), delivery_id))
            row = cur.fetchone()
            if row:
                self._refresh_status(cur, row[0])
            conn.commit()
            return row is not None
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def finish(self, delivery_id: str, *, status: str,
               http_status: int | None = None, provider_code: str | None = None,
               error_code: str | None = None, gateway_request_id: str | None = None) -> bool:
        if status not in STATUSES:
            raise ValueError("message_archive_status_invalid")
        if http_status is not None and not 100 <= http_status <= 599:
            raise ValueError("message_archive_http_status_invalid")
        if any(value and not SAFE_CODE.fullmatch(value)
               for value in (provider_code, error_code, gateway_request_id)):
            raise ValueError("message_archive_result_invalid")
        conn = self.store.connect()
        try:
            cur = conn.cursor()
            cur.execute("""UPDATE notification_deliveries
                           SET status=?,acknowledged_at=?,http_status=?,
                               provider_code=?,error_code=?,gateway_request_id=?
                           WHERE delivery_id=? AND status='sending' RETURNING message_id""",
                        (status, self.clock().isoformat(timespec="seconds")
                         if status != "unknown" else None,
                         http_status, provider_code, error_code, gateway_request_id, delivery_id))
            row = cur.fetchone()
            if row:
                self._refresh_status(cur, row[0])
            conn.commit()
            return row is not None
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def list_messages(self, *, from_date: str | None = None,
                      to_date: str | None = None, offset: int = 0,
                      limit: int = 20, include_title: bool = False) -> list[dict[str, Any]]:
        return self.list_page(from_date=from_date, to_date=to_date, offset=offset,
                              limit=limit, include_title=include_title)[0]

    def list_page(self, *, from_date: str | None = None,
                  to_date: str | None = None, offset: int = 0,
                  limit: int = 20, include_title: bool = False) -> tuple[list[dict[str, Any]], bool]:
        """One ordered read supplies both the rendered rows and the next-page flag."""
        offset, limit = max(0, int(offset)), max(1, min(int(limit), 50))
        try:
            lower = date.fromisoformat(from_date or "0001-01-01")
            upper = date.fromisoformat(to_date or "9999-12-31")
            if ((from_date and lower.isoformat() != from_date)
                    or (to_date and upper.isoformat() != to_date) or lower > upper):
                raise ValueError
        except ValueError:
            raise ValueError("message_archive_date_invalid")

        instant = instant_sql("generated_at", postgres=self.store._is_postgres)
        parameter = instant_sql("?", postgres=self.store._is_postgres)
        filters, bounds = [], []
        if lower != date.min:
            filters.append(f"{instant}>={parameter}")
            bounds.append(datetime.combine(lower, time.min, SHANGHAI).isoformat())
        if upper != date.max:
            filters.append(f"{instant}<{parameter}")
            bounds.append(datetime.combine(upper + timedelta(days=1), time.min, SHANGHAI).isoformat())
        where = 'WHERE ' + ' AND '.join(filters) if filters else ''
        title_column = ",title_cipher" if include_title else ""
        conn = self.store.connect()
        try:
            cur = conn.cursor()
            cur.execute(f"""SELECT message_id,source,source_run_id,category,
                                  original_sha256,generated_at,business_as_of,
                                  idempotency_key,sensitivity,version,status{title_column}
                           FROM notification_messages
                           {where}
                           ORDER BY {instant} DESC NULLS LAST,message_id DESC LIMIT ? OFFSET ?""",
                        (*bounds, limit + 1, offset))
            fields = ("message_id", "source", "source_run_id", "category",
                      "original_sha256", "generated_at", "business_as_of",
                      "idempotency_key", "sensitivity", "version", "status")
            rows = cur.fetchall()
            return ([dict(zip(fields, row), **({"title": self._decrypt(row[-1])} if include_title else {}))
                     for row in rows[:limit]], len(rows) > limit)
        finally:
            conn.close()

    def detail(self, message_id: str) -> dict[str, Any] | None:
        if not re.fullmatch(r"[0-9a-f]{32}", message_id or ""):
            raise ValueError("message_archive_id_invalid")
        with closing(self.iter_details([message_id])) as rows:
            return next(rows, None)

    def iter_details(self, message_ids: list[str]) -> Generator[dict[str, Any], None, None]:
        """Keep parent and delivery statuses in one snapshot, in bounded page-order batches."""
        if not message_ids:
            return
        with closing(self.store.connect()) as conn:
            cur = conn.cursor()
            cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
                        if self.store._is_postgres else "BEGIN")
            for offset in range(0, len(message_ids), 10):
                batch = message_ids[offset:offset + 10]
                records = self._detail_batch(cur, batch)
                for message_id in batch:
                    if message_id in records:
                        yield records[message_id]

    def _detail_batch(self, cur: Any, batch: list[str]) -> dict[str, dict[str, Any]]:
        placeholders = ",".join("?" for _ in batch)
        cur.execute(f"""SELECT message_id,source,source_run_id,category,title_cipher,
                               original_cipher,original_sha256,generated_at,
                               business_as_of,idempotency_key,sensitivity,version,status
                        FROM notification_messages WHERE message_id IN ({placeholders})""", batch)
        records = {}
        for row in cur.fetchall():
            records[row[0]] = {
                "message_id": row[0], "source": row[1], "source_run_id": row[2],
                "category": row[3], "title": self._decrypt(row[4]),
                "original_body": self._decrypt(row[5]), "original_sha256": row[6],
                "generated_at": row[7], "business_as_of": row[8], "idempotency_key": row[9],
                "sensitivity": row[10], "version": row[11], "status": row[12], "deliveries": [],
            }
        if not records:
            return {}
        cur.execute(f"""SELECT delivery_id,channel,target_label,final_body_cipher,
                               final_sha256,planned_at,attempted_at,acknowledged_at,
                               status,http_status,provider_code,error_code,
                               retry_of,fallback_from,version,suppressed_count,
                               last_suppressed_at,suppression_reason,gateway_request_id,message_id
                        FROM notification_deliveries WHERE message_id IN ({placeholders})
                        ORDER BY message_id,channel""", batch)
        for item in cur.fetchall():
            records[item[-1]]["deliveries"].append({
                "delivery_id": item[0], "channel": item[1],
                "target_label": item[2], "final_body": self._decrypt(item[3]),
                "final_sha256": item[4], "planned_at": item[5],
                "attempted_at": item[6], "acknowledged_at": item[7],
                "status": item[8], "http_status": item[9],
                "provider_code": item[10], "error_code": item[11],
                "retry_of": item[12], "fallback_from": item[13],
                "version": item[14], "suppressed_count": item[15],
                "last_suppressed_at": item[16],
                "suppression_reason": item[17], "gateway_request_id": item[18],
            })
        return records
