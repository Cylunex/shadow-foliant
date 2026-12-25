"""Read the evidence of one published TOP5 nomination without newer observations."""
import hashlib
import json
import math
from datetime import date

from application.results import payload_hash
from data.reliability_store import ReliabilityStore, canonical_time


class NominationGap(ValueError):
    """A missing or inconsistent archive must never produce a completed review."""


def _require(condition, reason):
    if not condition:
        raise NominationGap(reason)


def _evidence(cur, work):
    symbol, identity = work["symbol"], work["event_id"]
    event = ReliabilityStore.read(cur, "case_event", identity, "research")
    _require(event and event["symbol"] == symbol and event["event_id"] == identity
             and event["review"] == event["severity"] == "routine", "nomination_event_mismatch")
    manifest = event["source_id"]
    cur.execute(
        """SELECT r.run_id,r.selection_date,r.published_at,m.valuation_dataset_ids,m.policy_hash
           FROM selection_input_manifests m JOIN selection_runs r ON r.run_id=m.run_id
           WHERE m.manifest_id=? AND r.publication_status='published' AND r.status='success'""",
        (manifest,))
    run = cur.fetchone()
    _require(run, "nomination_manifest_missing")
    run_id, day, published, datasets, policy = run
    cur.execute(
        """SELECT artifact_type,payload_hash,payload FROM selection_artifacts WHERE run_id=?
           AND artifact_type IN ('decision_capsule','formal_top5','formal_top15')""", (run_id,))
    artifacts = {}
    for name, digest, raw in cur.fetchall():
        _require(hashlib.sha256(raw.encode()).hexdigest() == digest, "nomination_artifact_hash")
        artifacts[name] = json.loads(raw)
    capsule = artifacts["decision_capsule"]
    cid = capsule.pop("capsule_id")
    _require(cid == "dc_" + payload_hash(capsule) and identity == f"nomination:{cid}:{symbol}"
             and capsule["run_id"] == run_id and capsule["manifest_id"] == manifest
             and capsule["policy_hash"] == policy and capsule["selection_date"] == day
             and capsule["published_at"] == event["published_at"] == published,
             "nomination_capsule_mismatch")
    decision = canonical_time(capsule["decision_at"])
    _require(decision <= canonical_time(published), "nomination_time_mismatch")
    for key in ("top5", "top15"):
        rows = artifacts["formal_" + key]
        _require(rows == capsule["opportunity_set"][key]
                 and sum(r["symbol"] == symbol for r in rows) == 1, "nomination_list_mismatch")
    pick = next(r for r in artifacts["formal_top5"] if r["symbol"] == symbol)
    rank, original = pick["rank"], pick["top15_rank"]
    _require(type(rank) is int and 1 <= rank <= 5 and type(original) is int and 1 <= original <= 15
             and artifacts["formal_top5"][rank - 1] == pick
             and artifacts["formal_top15"][original - 1]["symbol"] == symbol
             and pick["run_id"] == run_id and pick["manifest_id"] == manifest
             and pick["selection_date"] == day and math.isfinite(pick["final_score"])
             and isinstance(pick["final_reason"], str) and pick["final_reason"].strip(),
             "nomination_pick_mismatch")

    # A symbol can be nominated repeatedly. Its current case may refer to a later run.
    cur.execute("""SELECT payload FROM research_reliability_records
                   WHERE kind='case' AND owner_id='research' AND object_id=? ORDER BY revision DESC""",
                (symbol,))
    case = next((v for v in map(json.loads, (r[0] for r in cur.fetchall()))
                 if v.get("capsule_id") == cid and v.get("symbol") == symbol
                 and v.get("run_ids", [])[-1:] == [run_id]), None)
    _require(case, "nomination_case_missing")
    ids = json.loads(datasets)
    _require(isinstance(ids, list) and 0 < len(ids) <= 100, "nomination_valuation_datasets")
    cur.execute(
        """SELECT o.dataset_id,o.observation_id,o.retrieved_at,o.payload
           FROM research_valuation_observations o JOIN research_dataset_batches b ON b.dataset_id=o.dataset_id
           WHERE b.capability='valuation' AND b.quality_status='ok'
           AND o.symbol=? AND o.provider_effective_as_of=? AND o.dataset_id IN ("""
        + ",".join("?" for _ in ids) + ")", (symbol, pick["valuation_as_of"], *ids))
    matches = cur.fetchall()
    _require(len(matches) == 1, "nomination_valuation_ambiguous_or_missing")
    dataset, observation, retrieved, raw = matches[0]
    valuation = json.loads(raw)
    _require(valuation["symbol"] == symbol and valuation["trade_date"] == pick["valuation_as_of"]
             and date.fromisoformat(valuation["trade_date"]) <= date.fromisoformat(day)
             and canonical_time(retrieved) <= decision, "nomination_valuation_mismatch")
    return {"case": case, "event": event, "nomination": pick, "valuation": valuation,
            "valuation_source": {"dataset_id": dataset, "observation_id": observation,
                                 "retrieved_at": retrieved}, "decision_at": capsule["decision_at"]}


def nomination_draft(cur, work, now):
    """A local comparison draft. Neither an investment conclusion nor a human acknowledgement."""
    try:
        evidence = _evidence(cur, work)
    except NominationGap:
        raise
    except (ValueError, TypeError, KeyError, IndexError, AttributeError) as exc:
        raise NominationGap("nomination_archive_invalid") from exc
    pick = evidence["nomination"]
    valuation = evidence["valuation"]
    missing = [label for key, label in (("pe_ttm", "滚动市盈率"), ("pb", "市净率"))
               if valuation.get(key) is None]
    missing.extend(evidence["case"].get("questions") or ["入选依据仍需独立核实"])
    summary = (f"{pick['selection_date']} 原榜 TOP15 第 {pick['top15_rank']} 名，"
               f"TOP5 第 {pick['rank']} 名，得分 {pick['final_score']}。"
               f"入选依据：{pick['final_reason'][:110]}。"
               f"已核对 {valuation['trade_date']} 估值和当期档案，研究结论待核实。")
    return {"symbol": work["symbol"], "event_id": work["event_id"], "created_at": now,
            "status": "draft", "review_method": "frozen_nomination_v1", "model_calls": 0,
            "tool_calls": 4, "verified_conclusion": False, "summary": summary, "missing": missing,
            "evidence": evidence, "evidence_hash": payload_hash(evidence)}


def complete_nomination(cur, identity, now):
    """Caller holds the reliability transaction. Do not take a claimed or urgent job."""
    cur.execute("""SELECT payload FROM research_reliability_work WHERE kind='case_review'
                   AND work_id=? AND state='pending' AND attempts=0 AND priority=2 AND available_at<=?""",
                (identity, canonical_time(now)))
    row = cur.fetchone()
    if not row or ReliabilityStore.read(cur, "case_investigation", identity, "research"):
        return None
    work = json.loads(row[0])
    expected = payload_hash({"kind": "case_review", "key": f"{work['symbol']}:{work['event_id']}"})
    _require(identity == expected, "nomination_work_mismatch")
    draft = nomination_draft(cur, work, now)
    result = ReliabilityStore.append(cur, "case_investigation", identity, "research", draft)
    cur.execute("""UPDATE research_reliability_work SET state='complete',attempts=1,updated_at=?
                   WHERE work_id=? AND state='pending' AND attempts=0""", (canonical_time(now), identity))
    return result


def review_cached_nominations(repo, now, limit=10):
    """Spend no model quota. Leave unsupported entries for the normal review path."""
    if type(limit) is not int or not 0 <= limit <= 10:
        raise ValueError("invalid_archive_budget")
    field = "CAST(payload AS jsonb)->>'event_id'" if repo.store._is_postgres else "json_extract(payload,'$.event_id')"
    with repo.transaction() as cur:
        cur.execute(f"""SELECT work_id FROM research_reliability_work
                        WHERE kind='case_review' AND state='pending' AND attempts=0 AND priority=2
                        AND available_at<=? AND {field} LIKE ?
                        ORDER BY updated_at,work_id LIMIT ?""", (canonical_time(now), "nomination:%", limit))
        identities = [row[0] for row in cur.fetchall()]
    reviewed = 0
    gaps = {}
    for identity in identities:
        try:
            with repo.transaction() as cur:
                if complete_nomination(cur, identity, now):
                    reviewed += 1
        except NominationGap as exc:
            gaps[str(exc)] = gaps.get(str(exc), 0) + 1
    return reviewed, gaps
