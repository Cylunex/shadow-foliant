"""Record a mobile disposition against the same fund ledger used by Web receipts."""

import json
from decimal import Decimal

from fund import fund_ledger as ledger
from fund.fund_contracts import fingerprint, now, plan_currency


class OccurrenceConflict(ValueError):
    pass


class OccurrenceMissing(ValueError):
    pass


def actions_for(item, today):
    if not item.get("execution_date") or item["execution_date"] > today:
        return []
    try:
        plan_currency(item.get("currency"))
    except ValueError:
        return ["skip"] if item["status"] == "pending" else []
    if item["status"] == "pending":
        return ["confirm", "skip"]
    if item["status"] == "partial":
        return ["confirm"]
    return []


def _load(cur, kind, key):
    cur.execute("SELECT payload FROM fund_workspace WHERE kind=? AND item_key=?", (kind, key))
    row = cur.fetchone()
    return json.loads(row[0]) if row else None


def resolve(occurrence_id, *, action, revision, trade, source_scope, request_key):
    command = fingerprint({"id": occurrence_id, "action": action, "revision": revision, "trade": trade})
    key = fingerprint({"scope": source_scope, "request_key": request_key})
    receipt_kind = "mobile_occurrence_receipt"
    with ledger.transaction(True) as cur:
        receipt = _load(cur, receipt_kind, key)
        if receipt:
            if receipt["command"] != command:
                raise OccurrenceConflict("这次提交已用于另一项操作，请刷新后重试。")
            return receipt["result"]
        item = _load(cur, "occurrence", occurrence_id)
        if item is None:
            raise OccurrenceMissing("这期定投不存在。")
        if revision != fingerprint(item) or action not in actions_for(item, now()[:10]):
            raise OccurrenceConflict("这期定投已变化，请刷新后核对。")

        if action == "skip":
            item.update(status="cancelled", updated_at=now())
            ledger._save(cur, "occurrence", occurrence_id, item)
        else:
            row = {
                **trade, "currency": plan_currency(item.get("currency")), "code": item["code"], "name": item.get("name"),
                "account": item.get("account"), "channel": item.get("channel"),
                "txn_type": "定投", "occurrence_id": occurrence_id, "source": "mobile_receipt",
            }
            committed = ledger.commit_in_transaction(cur, [row])
            if not committed["imported"]:
                raise OccurrenceConflict("这笔回执已入账，请刷新后核对已确认金额。")
            item = _load(cur, "occurrence", occurrence_id)

        result = {
            "occurrence_id": occurrence_id, "status": item["status"],
            "confirmed_amount": str(Decimal(str(item.get("confirmed_amount", 0))).quantize(Decimal(".01"))),
        }
        ledger._save(cur, receipt_kind, key, {"command": command, "result": result})
        return result
