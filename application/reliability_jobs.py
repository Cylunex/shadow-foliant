"""Bounded consumers on existing jobs; optional research never blocks selection."""
from datetime import datetime, timedelta
import json
from data.reliability_store import ReliabilityStore


def _record_date_positions(store, sessions, events):
    """Link frozen simulation positions only, without inferring net entitlements."""
    from collections import defaultdict
    from application.results import payload_hash

    wanted = defaultdict(set)
    for (symbol, day), items in events.items():
        if symbol in sessions.get(day, ()):
            for item in items:
                if item.get("record_date") and item["record_date"] < day:
                    wanted[item["record_date"]].add(symbol)
    matches = defaultdict(list)
    if not wanted:
        return matches
    conn = store.connect()
    try:
        cur = conn.cursor()
        cur.execute("SELECT baseline,payload FROM research_model_portfolios ORDER BY baseline")
        for book, raw in cur.fetchall():
            for mark in json.loads(raw)["marks"]:
                day = mark["trade_date"]
                for symbol in wanted.get(day, ()):
                    position = mark.get("positions", {}).get(symbol) or {}
                    qty = position.get("quantity")
                    if type(qty) is int and qty > 0:
                        matches[symbol, day].append({"baseline": book, "quantity": qty,
                            "position_hash": payload_hash(position), "data_class": mark.get("data_class")})
    finally:
        conn.close()
    return matches


def archive_distributions(store, sessions, snapshot, *, observed_at):
    """Keep partial discoveries separate from receipts used to release NAV gates."""
    from data.corporate_actions import distribution_evidence

    repo = ReliabilityStore(store)
    positions = _record_date_positions(store, sessions, snapshot[1])
    written = found = checked = 0
    for day, symbols in sorted(sessions.items()):
        with repo.transaction() as cur:
            for symbol in sorted(set(symbols)):
                key = f"{day}:{symbol}"
                item = distribution_evidence(symbol, day, snapshot, observed_at=observed_at)
                for event in item["events"]:
                    evidence = positions.get((symbol, event["record_date"]))
                    if evidence:
                        item.setdefault("record_date_positions", {})[event["event_id"]] = evidence
                old = repo.read(cur, "corporate_discovery", key, "research")
                checked += 1
                found += len(item["events"])
                if old and (not set(old["scope"]).issubset(item["scope"])
                            or (old["scope"] == item["scope"] and old["events"] == item["events"]
                                and old.get("record_date_positions") == item.get("record_date_positions"))):
                    continue
                repo.append(cur, "corporate_discovery", key, "research", item, old)
                written += 1
    return {"status": "partial", "checked": checked, "events": found, "written": written,
            "scope": [k for k, v in snapshot[0].items() if v["pagination_complete"]],
            "corporate_actions_complete": False}


def refresh_corporate_evidence(store, symbols, *, day, now):
    import os
    from data.corporate_actions import fetch_dividends
    repo = ReliabilityStore(store)
    if not os.getenv("TUSHARE_TOKEN", "").strip():
        from data.corporate_actions import distribution_snapshot
        if not symbols:
            return {"status": "skipped", "queried": 0}
        snapshot = distribution_snapshot(day, day)
        if not any(v["pagination_complete"] for v in snapshot[0].values()):
            return {"status": "unavailable", "reason": "action_reports_unavailable", "queried": 2}
        from zoneinfo import ZoneInfo
        observed = datetime.now(ZoneInfo("Asia/Shanghai")).isoformat()
        return archive_distributions(store, {day: symbols}, snapshot, observed_at=observed)
    for symbol in symbols:
        repo.enqueue("corporate_actions", f"{day}:{symbol}", {"symbol": symbol, "day": day}, priority=1)
    rows = repo.claim("corporate_actions", limit=3, now=now)
    for row in rows:
        symbol = row["symbol"]
        start = (datetime.fromisoformat(row["day"]) - timedelta(days=30)).date().isoformat()
        try:
            evidence = fetch_dividends(symbol, start=start, end=row["day"], observed_at=now)
            if evidence.get("status") not in {"SUCCESS", "EMPTY"}:
                raise ValueError("corporate_provider_unavailable")
            repo.once("corporate_coverage", f"{row['day']}:{symbol}", evidence)
            for event in evidence.get("events", []):
                from application.research_cases import ResearchCases
                ResearchCases(store).event(symbol, {**event, "source_id": "tushare:dividend",
                    "published_at": now, "severity": "unknown", "title": "权益事件需要核实登记日持仓与税额"})
            repo.finish(row["work_id"])
        except Exception as exc:
            repo.once("corporate_failure", f"{row['work_id']}:{row['attempt']}",
                      {"symbol": symbol, "error_category": type(exc).__name__, "status": "FAILED"})
    return {"queried": len(rows), "queue": repo.work_status("corporate_actions"), "scope": "dividend_discovery_only"}


def refresh_reliability(store, *, now, replay_limit=2):
    from data.acquisition_evidence import flush
    from application.model_invocations import flush as flush_models
    from application.research_cases import ResearchCases
    cases = ResearchCases(store)
    conn = store.connect()
    try:
        cur = conn.cursor()
        cutoff = (datetime.fromisoformat(now) - timedelta(days=2)).isoformat()
        cur.execute("SELECT event_id,symbol,title,effective_at,source_origin,materiality,confirmation_status "
                    "FROM research_event_records WHERE effective_at>=? AND effective_at<=? ORDER BY effective_at DESC LIMIT 100",
                    (cutoff, now))
        events = cur.fetchall()
    finally:
        conn.close()
    for identity, symbol, title, published, source, materiality, confirmation in events:
        if cases.repo.get("case", str(symbol)):
            cases.event(str(symbol), {"event_id": "event:" + str(identity), "source_id": source or "event_registry",
                "published_at": str(published), "title": title or "新事件待复核",
                "severity": "major" if float(materiality or 0) >= .7 else "unknown" if confirmation != "confirmed" else "routine"})
    for impact in cases.repo.list("revision_impact", limit=100):
        if cases.repo.get("case", impact["symbol"]):
                    cases.event(impact["symbol"], {"event_id": "revision:" + payload_hash(impact),
                "source_id": impact["new_dataset_id"], "published_at": now,
                "severity": "unknown", "title": "已引用财务数据出现修订，需要复核旧结论",
                "changed_fields": impact["changed_fields"]})
    from application.revision_replay import process_revision_impacts
    reviews = cases.review(now=now)
    return {"acquisition": flush(store), "model_invocations": flush_models(store),
            "revision_replays": process_revision_impacts(
                store, now=now, limit=replay_limit,
            ),
            "case_reviews": reviews,
            "prediction_calibration": cases.settle_due(owner="portfolio-primary", now=now)}
