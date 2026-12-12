from __future__ import annotations

from datetime import datetime
import sqlite3

import pytest

from application.run_repository import RunRepository
from application.services import ApplicationError, PortfolioAccessService, TradeEntryService


class FakePortfolioDB:
    def __init__(self):
        self.holdings = []
        self.trades = []
        self.import_calls = 0
        self.batches = {}

    def get_all_stocks(self):
        return self.holdings

    def get_trades(self, _code=None, _limit=10000, *, from_time=None, until_time=None, filter_created_at=False):
        if from_time is None:
            return self.trades[:_limit]
        field = "created_at" if filter_created_at else "trade_time"
        return [row for row in self.trades if from_time <= row[field] < until_time][:_limit]

    def import_trades(self, rows, update_position=True):
        self.import_calls += 1
        self.trades.extend(dict(row) for row in rows)
        return {
            "imported": len(rows), "failed": 0,
            "positions_updated": len(rows) if update_position else 0,
            "errors": [],
        }

    def stage_trade_import_batch(self, *, batch_id, actor_id, preview_hash,
                                 position_watermark, update_position, rows):
        self.batches.setdefault(batch_id, {
            "batch_id": batch_id, "actor_id": actor_id, "status": "staged",
            "update_position": update_position, "preview_hash": preview_hash,
            "position_watermark": position_watermark, "row_count": len(rows),
            "created_at": "2026-09-01T12:00:00+08:00",
            "confirmed_at": None, "abandoned_at": None,
            "rows": [
                {"row_number": index, "normalized_payload": dict(row)}
                for index, row in enumerate(rows, 1)
            ],
        })

    def get_trade_import_batch(self, batch_id, actor_id=None):
        value = self.batches.get(batch_id)
        if value is None or (actor_id and value["actor_id"] != actor_id):
            return None
        return value

    def list_trade_import_batches(self, actor_id, status=None, limit=100):
        return [
            value for value in self.batches.values()
            if value["actor_id"] == actor_id and (status is None or value["status"] == status)
        ][:limit]

    def mark_trade_import_batch(self, batch_id, status):
        if batch_id in self.batches:
            self.batches[batch_id]["status"] = status

    def abandon_trade_import_batch(self, batch_id, actor_id):
        value = self.get_trade_import_batch(batch_id, actor_id)
        if value is None or value["status"] != "staged":
            return False
        value["status"] = "abandoned"
        return True


@pytest.fixture()
def service(tmp_path):
    database = tmp_path / "trade-actions.db"

    def connect(_name=""):
        conn = sqlite3.connect(database)
        conn.row_factory = sqlite3.Row
        return conn

    db = FakePortfolioDB()
    repository = RunRepository(connect_fn=connect, is_postgres=False)
    return TradeEntryService(repository, portfolio_db=db), db


def _row(price=1500):
    return {
        "code": "600519", "name": "贵州茅台", "trade_type": "买入",
        "quantity": 100, "price": price, "trade_time": "2026-08-21 10:00:00",
        "commission": 5, "tax": 2.5, "note": "example entry",
    }


def test_trade_entry_requires_matching_preview_and_is_idempotent(service) -> None:
    entry, db = service
    preview = entry.preview(rows=[_row()], update_position=True)
    assert preview["status"] == "ready"
    assert preview["rows"][0]["source"] == "web:trade-entry"
    assert preview["rows"][0]["commission"] == 5
    assert preview["rows"][0]["tax"] == 2.5
    assert preview["rows"][0]["note"] == "example entry"

    result = entry.confirm(
        actor_id="shadow-user-example",
        idempotency_key="trade-entry-example-key",
        preview_hash=preview["preview_hash"],
        rows=[_row()],
        update_position=True,
        confirmed=True,
    )
    repeated = entry.confirm(
        actor_id="shadow-user-example",
        idempotency_key="trade-entry-example-key",
        preview_hash=preview["preview_hash"],
        rows=[_row()],
        update_position=True,
        confirmed=True,
    )
    assert result == repeated
    assert result["imported"] == 1
    assert db.import_calls == 1


def test_trade_preview_rejects_invalid_fees(service) -> None:
    entry, db = service
    row = _row()
    row["commission"] = -1
    preview = entry.preview(rows=[row])
    assert preview["status"] == "needs_input"
    assert preview["prepared"] == 0
    assert preview["errors"]
    assert db.import_calls == 0


@pytest.mark.parametrize("action", [TradeEntryService.review_create_action, TradeEntryService.action])
def test_trade_writer_needs_a_new_claim_if_the_other_writer_released_it(service, monkeypatch, action):
    entry, db = service
    actor_id = "synthetic-actor"
    key = "synthetic-trade-key"
    real_claim = entry.repository.claim_write

    def lose_claim(actor, operation, idem_key, payload):
        if operation == action:
            # The conflicting writer released the row between the insert and readback.
            return False, None
        return real_claim(actor, operation, idem_key, payload)

    monkeypatch.setattr(entry.repository, "claim_write", lose_claim)
    with pytest.raises(ApplicationError) as in_progress:
        staged = entry.create_review(actor_id=actor_id, fields={"trades": [_row()]}, idempotency_key=key)
        entry.commit_review(staged["review_id"], actor_id=actor_id, idempotency_key=key)
    assert in_progress.value.code == "write_in_progress"
    assert db.import_calls == 0
    if action == entry.review_create_action:
        assert not db.batches
    else:
        assert db.batches[staged["review_id"]]["status"] == "staged"
    monkeypatch.setattr(entry.repository, "claim_write", real_claim)
    staged = entry.create_review(actor_id=actor_id, fields={"trades": [_row()]}, idempotency_key=key)
    assert entry.commit_review(staged["review_id"], actor_id=actor_id, idempotency_key=key)["state"] == "approved"
    assert db.import_calls == 1


def test_trade_entry_rejects_unconfirmed_mismatch_and_key_reuse(service) -> None:
    entry, db = service
    preview = entry.preview(rows=[_row()])
    with pytest.raises(ApplicationError) as unconfirmed:
        entry.confirm(
            actor_id="shadow-user-example", idempotency_key="trade-entry-example-key",
            preview_hash=preview["preview_hash"], rows=[_row()], confirmed=False,
        )
    assert unconfirmed.value.code == "confirmation_required"
    with pytest.raises(ApplicationError) as mismatch:
        entry.confirm(
            actor_id="shadow-user-example", idempotency_key="trade-entry-example-key",
            preview_hash="wrong-preview", rows=[_row()], confirmed=True,
        )
    assert mismatch.value.code == "preview_mismatch"

    entry.confirm(
        actor_id="shadow-user-example", idempotency_key="trade-entry-example-key",
        preview_hash=preview["preview_hash"], rows=[_row()], confirmed=True,
    )
    changed = entry.preview(rows=[_row(price=1600)])
    with pytest.raises(ApplicationError) as conflict:
        entry.confirm(
            actor_id="shadow-user-example", idempotency_key="trade-entry-example-key",
            preview_hash=changed["preview_hash"], rows=[_row(price=1600)], confirmed=True,
        )
    assert conflict.value.status_code == 409
    assert db.import_calls == 1


def test_trade_entry_preview_binds_position_watermark_and_effects(service) -> None:
    entry, db = service
    db.holdings = [{
        "code": "600519", "name": "贵州茅台", "quantity": 100, "cost_price": 1400,
    }]
    row = _row()
    row["trade_type"] = "卖出"
    preview = entry.preview(rows=[row], actor_id="shadow-user-example")
    assert preview["status"] == "ready"
    assert preview["batch_id"].startswith("tb_")
    assert len(preview["position_watermark"]) == 64
    assert preview["effects"][0]["position_before"] == 100
    assert preview["effects"][0]["position_after"] == 0


def test_nexus_trade_review_stages_commits_and_replays(service) -> None:
    entry, db = service
    fields = {"tradesJson": __import__("json").dumps([_row()]), "updatePosition": "true"}
    created = entry.create_review(
        actor_id="nexus-agent", fields=fields,
        idempotency_key="nexus-review-create-0001", trace_id="trace-1",
    )
    repeated_create = entry.create_review(
        actor_id="nexus-agent", fields=fields,
        idempotency_key="nexus-review-create-0001",
    )
    assert created["protocol"] == "shadow.review.v1"
    assert created["state"] == "pending"
    assert repeated_create["review_id"] == created["review_id"]
    assert repeated_create["replayed"] is True

    with pytest.raises(ApplicationError) as conflict:
        entry.create_review(
            actor_id="nexus-agent",
            fields={"trades": [_row(price=1600)]},
            idempotency_key="nexus-review-create-0001",
        )
    assert conflict.value.status_code == 409

    committed = entry.commit_review(
        created["review_id"], actor_id="nexus-agent",
        idempotency_key="nexus-trade-import-0001",
    )
    replayed_commit = entry.commit_review(
        created["review_id"], actor_id="nexus-agent",
        idempotency_key="nexus-trade-import-0001",
    )
    assert committed["state"] == "approved"
    assert committed["receipt"].startswith("shadow://foliant/trade-imports/")
    assert replayed_commit["replayed"] is True
    assert db.import_calls == 1


def test_portfolio_access_distinguishes_import_and_trade_dates() -> None:
    db = FakePortfolioDB()
    db.trades = [{
        **_row(), "created_at": datetime.fromisoformat("2026-09-01T09:48:14+08:00"),
        "trade_time": datetime.fromisoformat("2026-08-28T10:38:28+08:00"),
    }]
    access = PortfolioAccessService(portfolio_db=db)
    imported = access.trades(import_date="2026-09-01")
    executed = access.trades(trade_date="2026-09-01")
    assert imported["data"]["count"] == 1
    assert executed["data"]["count"] == 0
