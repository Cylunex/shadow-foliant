"""Read-only weekly comparison of public, frozen research batches."""
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
import json
from math import isfinite
from statistics import mean

from application.market_prices import SHANGHAI, last_closed_day, shanghai_instant
from application.sql_time import instant_sql
from application.weekly_paper_pair import KIND, evaluate_pair

FORMAL = "formal_local_fusion_top15"
BLIND = "losna_blind"
HORIZON = 5


def _decode(value):
    return json.loads(value) if isinstance(value, str) else value


def _prices(symbols, labels, signal_day, earliest, cutoff, now, *, paper_id=None):
    """All members need one stored observation of the same vintage and interval."""
    values, bases = [], set()
    for symbol in symbols:
        rows = labels.get(symbol, [])
        if paper_id:
            rows = [r for r in rows if r["evidence"].get("research_id") == paper_id]
        if len(rows) != 1:
            continue
        r = rows[0]
        evaluated = shanghai_instant(r["evaluated_at"])
        if (not evaluated or evaluated > now or r["state"] != "matured" or not r["metric"]
                or type(r["value"]) not in (float, int)
                or not isfinite(r["value"]) or not r["entry"] or not r["exit"]
                or r["entry"] < earliest or not signal_day < r["entry"] <= r["exit"] <= cutoff):
            continue
        values.append(r["value"])
        bases.add((r["entry"], r["exit"], r["metric"]))
    comparable = len(values) == len(symbols) and len(bases) == 1
    return {"total": len(symbols), "matured": len(values),
            "mean_pct": round(mean(values), 4) if comparable else None,
            "basis": next(iter(bases)) if comparable else None}


def _batch(run_id, day, capsule, records, labels, preparation, sessions, now):
    received = [r for r in records if r["status"] == "received"]
    row = {"run_id": run_id, "date": day, "packets": len(records),
           "preparation": preparation, "reviews": [], "difference_pp": None}
    if not capsule:
        return {**row, "state": "missing_capsule"}
    if not records:
        return {**row, "state": "missing_input" if preparation in ("data_missing", "data_unavailable") else "no_packet"}
    if len(received) > 1 or not received and len(records) > 1:
        return {**row, "state": "multiple_versions"}
    record = (received or records)[0]
    packet = record["packet"]
    pool = {str(r["symbol"]) for r in packet["candidates"]}
    facts = {r["evidence_id"]: r["fact"] for r in packet["evidence"]}
    scope = next((v for v in facts.values() if "prefilter" in v and "manifest_id" in v), {})
    formal = [str(r["symbol"]) for r in capsule.get("opportunity_set", {}).get("top15", [])]
    control = list(dict.fromkeys(s for s in formal if s in pool))
    row.update(pool_count=len(pool), formal_total=len(formal), control_symbols=control,
               manifest_id=scope.get("manifest_id"), packet_id=record["object_id"],
               producer_version=packet.get("schema_version", "losna-research-v1"))
    if not scope.get("manifest_id") or scope["manifest_id"] != capsule.get("manifest_id"):
        return {**row, "state": "manifest_mismatch"}
    if not received:
        deadline = shanghai_instant(packet.get("deadline"))
        return {**row, "state": "expired" if deadline and deadline <= now else record["status"]}
    locked = shanghai_instant(record.get("received_at"))
    if locked and locked > now:
        return {**row, "state": "pending"}
    seen = []
    for review in record["result"]["reviews"]:
        symbol = review["symbol"]
        seen.append(symbol)
        row["reviews"].append({"symbol": symbol, "in_formal": symbol in control,
            "reason": review["reason"], "counterevidence": review["counterevidence"],
            "evidence": [{"id": ref, "fact": facts[ref]} for ref in dict.fromkeys(review["evidence_refs"]) if ref in facts]})
    row["next_check"] = record["result"]["next_check"]
    if not seen:
        return {**row, "state": "abstained"}
    # Receipt time matters when an old capsule is queued after its entry open.
    opened = shanghai_instant(capsule.get("earliest_execution_at"))
    if not opened or not locked or locked >= opened or capsule.get("recording_mode") != "contemporaneous":
        return {**row, "state": "late_or_backfilled"}
    last_closed = last_closed_day(now)
    blind = _prices(seen, labels[BLIND], day, opened.date().isoformat(), last_closed.isoformat(), now, paper_id=record["object_id"])
    official = _prices(control, labels[FORMAL], day, opened.date().isoformat(), last_closed.isoformat(), now)
    row.update(blind=blind, formal=official)
    if not control:
        return {**row, "state": "empty_control"}
    if blind["basis"] and blind["basis"] == official["basis"]:
        return {**row, "state": "paired", "difference_pp": round(blind["mean_pct"] - official["mean_pct"], 4)}
    if blind["basis"] and official["basis"]:
        return {**row, "state": "different_basis"}
    elapsed = sum(day < d <= last_closed.isoformat() for d in sessions)
    return {**row, "state": "awaiting_window" if elapsed < HORIZON else "awaiting_labels"}


def _matching_target(batch, target, capsule, now):
    """A repeated packet or changed manifest must not inherit another pair's net return."""
    if not target or not capsule or not batch.get("blind") or not batch.get("control_symbols"):
        return False
    recorded = shanghai_instant(target.get("recorded_at"))
    opening = shanghai_instant(capsule.get("earliest_execution_at"))
    published = shanghai_instant(capsule.get("published_at"))
    return (recorded is not None and opening is not None and published is not None
            and published <= recorded < opening and recorded <= now
            and target.get("run_id") == batch["run_id"]
            and shanghai_instant(target.get("entry_at")) == opening
            and target.get("packet_id") == batch.get("packet_id")
            and target.get("capsule_id") == capsule.get("capsule_id")
            and target.get("manifest_id") == batch.get("manifest_id") == capsule.get("manifest_id")
            and target.get("blind") == sorted(r["symbol"] for r in batch["reviews"])
            and target.get("formal") == sorted(batch["control_symbols"]))


def weekly_contribution(store, *, week_of=None, now=None):
    now = shanghai_instant(now) if now is not None else datetime.now(SHANGHAI)
    if now is None:
        raise ValueError("invalid_report_time")
    chosen = date.fromisoformat(week_of) if week_of else now.date()
    start = chosen - timedelta(days=chosen.weekday())
    if start > now.date():
        raise ValueError("future_week")
    end = min(start + timedelta(days=6), now.date())
    closed = last_closed_day(now)
    conn = store.connect()
    try:
        cur = conn.cursor()
        cur.execute("""SELECT r.run_id,r.selection_date,a.payload,COALESCE(r.published_at,r.created_at)
            FROM selection_runs r
            LEFT JOIN selection_artifacts a ON a.run_id=CAST(r.run_id AS TEXT) AND a.artifact_type='decision_capsule'
            WHERE r.status='success' AND r.publication_status='published' AND r.selection_date BETWEEN ? AND ?
            ORDER BY r.selection_date,r.run_id""", (start.isoformat(), end.isoformat()))
        runs = {str(r): (str(d), _decode(c)) for r, d, c, stamp in cur.fetchall()
                if (published := shanghai_instant(stamp)) and published <= now}
        batches = []
        if runs:
            args = tuple(runs)
            slots = ",".join("?" for _ in args)
            packet_run = ("CAST(r.payload AS jsonb)->'packet'->>'run_id'" if store._is_postgres
                          else "CAST(json_extract(r.payload,'$.packet.run_id') AS TEXT)")
            cur.execute(f"""SELECT r.payload FROM research_reliability_records r
                WHERE r.kind='losna_research' AND r.owner_id='research' AND {packet_run} IN ({slots})
                AND NOT EXISTS (SELECT 1 FROM research_reliability_records n WHERE n.kind=r.kind AND
                    n.owner_id=r.owner_id AND n.object_id=r.object_id AND n.revision>r.revision)""", args)
            packets = defaultdict(list)
            for raw, in cur.fetchall():
                record = _decode(raw)
                created = shanghai_instant(record["packet"].get("created_at"))
                if record["packet"]["purpose"] == "independent_discovery" and (not created or created <= now):
                    packets[str(record["packet"]["run_id"])].append(record)
            cur.execute(f"""SELECT object_id,payload FROM research_reliability_records
                WHERE owner_id='research' AND kind='losna_preparation' AND object_id IN ({slots})
                ORDER BY revision""", args)
            prepared = {r: _decode(p).get("discovery_status") for r, p in cur.fetchall()}
            cur.execute(f"""SELECT n.selection_run_id,n.strategy_id,n.symbol,n.evidence,o.outcome_status,
                o.entry_date,o.exit_date,o.return_pct,o.metric_version,o.evaluated_at FROM selection_candidate_nominations n
                LEFT JOIN selection_candidate_outcomes o ON o.nomination_id=n.nomination_id AND o.horizon_days=?
                WHERE n.selection_run_id IN ({slots}) AND n.strategy_id IN (?,?) AND n.eligibility='eligible'""",
                        (HORIZON, *args, BLIND, FORMAL))
            labels = defaultdict(lambda: defaultdict(lambda: defaultdict(list)))
            for r, strategy, symbol, evidence, state, entry, exit_day, value, metric, evaluated_at in cur.fetchall():
                labels[str(r)][strategy][symbol].append(dict(evidence=_decode(evidence), state=state,
                    entry=entry, exit=exit_day, value=value, metric=metric, evaluated_at=evaluated_at))
            cur.execute("SELECT trade_date FROM research_trade_calendar WHERE trade_date>? AND trade_date<=? ORDER BY trade_date LIMIT 16",
                        (start.isoformat(), now.date().isoformat()))
            sessions = [str(r[0]) for r in cur.fetchall()]
            for run, (day, capsule) in runs.items():
                batches.append(_batch(run, day, capsule, packets[run], labels[run], prepared.get(run), sessions, now))
            cur.execute(f"""SELECT object_id,payload FROM research_reliability_records WHERE owner_id='research'
                AND kind=? AND object_id IN ({slots}) AND revision=1""", (KIND, *args))
            frozen = {r: _decode(p) for r, p in cur.fetchall()}
            targets = {}
            for batch in batches:
                run = batch["run_id"]
                target = frozen.get(run)
                if _matching_target(batch, target, runs[run][1], now):
                    targets[run] = target
            fact_keys = sorted({t["entry_at"][:10] + ":" + s for t in targets.values()
                                if t["entry_at"][:10] <= closed.isoformat() for s in t["blind"] + t["formal"]})
            facts = {}
            if fact_keys:
                placeholders = ",".join("?" for _ in fact_keys)
                stamp = instant_sql("r.created_at", postgres=store._is_postgres)
                newer = instant_sql("n.created_at", postgres=store._is_postgres)
                as_of = instant_sql("?", postgres=store._is_postgres)
                cur.execute(f"""SELECT r.object_id,r.payload FROM research_reliability_records r
                    WHERE r.owner_id='research' AND r.kind='execution_fact' AND {stamp}<={as_of} AND r.object_id IN ({placeholders})
                    AND NOT EXISTS (SELECT 1 FROM research_reliability_records n WHERE n.owner_id=r.owner_id
                        AND n.kind=r.kind AND n.object_id=r.object_id AND n.revision>r.revision AND {newer}<={as_of})""",
                            (now.isoformat(), *fact_keys, now.isoformat()))
                facts = {key: _decode(raw) for key, raw in cur.fetchall()}
            for batch in batches:
                target = targets.get(batch["run_id"])
                if target:
                    prefix = target["entry_at"][:10] + ":"
                    batch["paper_pair"] = evaluate_pair(target, {k[len(prefix):]: v for k, v in facts.items() if k.startswith(prefix)}, now)
        # Whole-account marks are context only. Never impute a paired net advantage.
        cur.execute("SELECT payload,updated_at FROM research_model_portfolios WHERE baseline='source:formal'")
        book = cur.fetchone()
        updated = shanghai_instant(book[1]) if book else None
        available = updated and updated <= now
        ledger = _decode(book[0]) if available else {}
        through_day = min(end, closed).isoformat()
        history = [m for m in ledger.get("marks", []) if m["trade_date"] <= through_day]
        marks = [m for m in history if start.isoformat() <= m["trade_date"]]
        mark = max(marks, key=lambda m: m["trade_date"]) if marks else None
        blocker = ledger.get("settlement_blocker")
        if mark and (len(history) < 2 or mark.get("status") != "verified" or
                     (blocker and blocker["trade_date"] <= through_day)):
            mark = {**mark, "net_return_pct": None}
    finally:
        conn.close()
    reviews = [r for b in batches for r in b["reviews"]]
    summary = {"nominated": len(reviews), "outside_formal": sum(not r["in_formal"] for r in reviews),
               "with_source": sum(bool(r["evidence"]) for r in reviews),
               "price_pairs": sum(b["difference_pp"] is not None for b in batches),
               "net_pairs": sum((b.get("paper_pair") or {}).get("status") == "marked" for b in batches)}
    return {"summary": summary, "start": start.isoformat(), "end": end.isoformat(), "as_of": now.isoformat(timespec="seconds"),
            "horizon_days": HORIZON, "batches": batches, "counts": dict(Counter(b["state"] for b in batches)),
            "formal_model": {k: mark.get(k) for k in ("trade_date","status","net_return_pct","fees_paid")} if mark else None}
