"""Immutable dated execution facts and fair bounded acquisition work."""
from collections import defaultdict
from dataclasses import dataclass
import json
from datetime import datetime
from zoneinfo import ZoneInfo

from analysis.decision_evaluation import missing_execution_fields
from application.model_portfolios import FORMAL_BOOKS, _visible_fact, dated_price, market_time, target_execution_at
from application.results import payload_hash
from data.reliability_store import ReliabilityStore, utcnow


MAX_RECOVERY_SESSIONS = 10


def _usable_execution(fact, symbol, day):
    return (not missing_execution_fields(fact, day) and dated_price(fact, day, "close")
            and (not fact.get("suspended") or dated_price(fact, day, "previous_close"))
            and _visible_fact(fact, symbol, day, datetime.now(ZoneInfo("Asia/Shanghai"))))


@dataclass(frozen=True)
class _BookSession:
    day: str
    held: frozenset[str]
    rebalance: bool


class SettlementEvidence:
    def __init__(self, store):
        self.repo = ReliabilityStore(store)

    def request(self, symbols, day, *, held=()):
        for symbol in set(symbols):
            self.repo.enqueue("execution", f"{day}:{symbol}", {"symbol": symbol, "trade_date": day},
                              priority=0 if symbol in held else 1)

    def record(self, symbol, day, fact):
        return self.record_many({(symbol, day): fact})[(symbol, day)]

    def record_many(self, records, *, historical=False):
        from data.corporate_actions import coverage_complete
        result = {}
        if not records:
            return result
        with self.repo.transaction() as cur:
            for (symbol, day), fact in records.items():
                if fact.get("trade_date") != day or fact.get("adjustment") != "raw" or not fact.get("provider"):
                    raise ValueError("invalid_execution_fact")
                fact = {**fact, "corporate_actions_complete": coverage_complete(fact.get("corporate_coverage"),
                    symbol=symbol, day=day, events=fact.get("corporate_actions") or [])}
                identity = f"{day}:{symbol}"
                old = self.repo.read(cur, "execution_fact", identity, "research")
                content = {**fact, "symbol": symbol, "fact_hash": payload_hash(fact)}
                if old and (old.get("fact_hash") == content["fact_hash"] or
                            historical and not missing_execution_fields(old, day) and dated_price(old, day, "close")
                            and (not old.get("suspended") or dated_price(old, day, "previous_close"))):
                    result[(symbol, day)] = old
                else:
                    result[(symbol, day)] = self.repo.append(cur, "execution_fact", identity, "research", content, old)
                if historical and _usable_execution(result[(symbol, day)], symbol, day):
                    execution_id = payload_hash({"kind": "execution", "key": identity})
                    cur.execute("UPDATE research_reliability_work SET state='complete' WHERE work_id=? AND state='pending'",
                                (execution_id,))
        return result

    def facts(self, symbols, day):
        records = self.repo.get_many("execution_fact", (f"{day}:{symbol}" for symbol in symbols))
        return {(key[11:], day): value for key, value in records.items()}

    def recover_execution_queue(self, through_day, *, acquire):
        """Use spare history budget for one dated queue batch, without replaying any book."""
        conn = self.repo.store.connect()
        try:
            cur = conn.cursor()
            day_field = ("CAST(w.payload AS jsonb)->>'trade_date'" if self.repo.store._is_postgres
                         else "json_extract(w.payload,'$.trade_date')")
            cur.execute("SELECT w.work_id,w.kind,w.attempts,w.payload FROM research_reliability_work w "
                        f"JOIN research_trade_calendar c ON c.trade_date=({day_field}) "
                        "WHERE w.state='pending' AND w.kind IN ('execution','historical_execution') "
                        "AND c.trade_date<? AND w.available_at<=? ORDER BY w.updated_at,w.work_id LIMIT 500",
                        (through_day, utcnow()))
            rows = cur.fetchall()
        finally:
            conn.close()
        sessions = defaultdict(dict)
        batches = []
        for identity, kind, attempts, raw in rows:
            item = json.loads(raw)
            day = item["trade_date"]
            if kind == "execution":
                sessions[day][item["symbol"]] = identity
            else:
                missing = set(item.get("last_outcome", {}).get("missing", {}))
                if missing:
                    batches.append(({**item, "work_id": identity, "attempt": attempts}, missing))
        # A past failed batch can already be covered by several later requests.
        # Preserve its original outcome and never infer completion from age.
        complete = []
        for row, keys in batches[:5]:
            day = row["trade_date"]
            facts = self.facts(keys, day)
            missing = {s for s in keys if not _usable_execution(facts.get((s, day)), s, day)}
            if missing and row["attempt"] < 3:
                # A failed rebalance may include holdings with no separate
                # live execution ticket. Keep those symbols in the retry.
                for symbol in missing:
                    sessions[day].setdefault(symbol, row["work_id"])
            if not missing:
                complete.append((row, {"source": "archived_original_sessions", "verified_count": len(keys),
                                       "previous_outcome": row["last_outcome"], "missing": {}}, True))
        self.repo.record_work_outcomes(complete)
        if not sessions:
            return {"reconciled_batches": len(complete), "requested": 0}
        day = next(iter(sessions))
        symbols = set(sessions[day])
        prior = self.facts(symbols, day)
        covered = {s for s in symbols if _usable_execution(prior.get((s, day)), s, day)}
        if covered:
            self.record_many({(s, day): prior[(s, day)] for s in covered}, historical=True)
        wanted = symbols - covered
        if wanted:
            # Give other days a turn if a source stays unavailable. Do not
            # reset attempts or change the provider's retry deadline.
            with self.repo.transaction() as cur:
                ids = sorted({sessions[day][symbol] for symbol in wanted})
                placeholders = ",".join("?" for _ in ids)
                cur.execute("UPDATE research_reliability_work SET updated_at=? WHERE state='pending' "
                            f"AND work_id IN ({placeholders})", (utcnow(), *ids))
            acquire(day, wanted)
        return {"trade_date": day, "requested": len(wanted), "already_observed": len(covered),
                "reconciled_batches": len(complete)}

    def pending_sessions(self, through_day, *, baseline=None):
        """Resolve the required original session from each frozen forward intent."""
        conn = self.repo.store.connect()
        try:
            cur = conn.cursor()
            cur.execute("SELECT trade_date FROM research_trade_calendar ORDER BY trade_date")
            calendar = [str(row[0]) for row in cur.fetchall()]
            if baseline:
                cur.execute("SELECT NULL,payload FROM research_model_targets WHERE state='pending' AND baseline=?",
                            (baseline,))
            else:
                cur.execute("SELECT symbol,payload FROM research_model_orders WHERE state='pending' "
                            "UNION ALL SELECT NULL,payload FROM research_model_targets WHERE state='pending'")
            sessions = defaultdict(set)
            unresolved = 0
            for symbol, raw in cur.fetchall():
                item = json.loads(raw)
                if item.get("recording_mode") != "contemporaneous":
                    continue
                execution = target_execution_at(item, calendar)
                if not execution:
                    unresolved += 1
                    continue
                day = market_time(execution).date().isoformat()
                if day <= through_day:
                    sessions[day].update([symbol] if symbol else item["weights"])
            return dict(sessions), unresolved
        finally:
            conn.close()

    def paired_initial_state(self, ledger, *, old_policy, new_policy, at):
        from copy import deepcopy
        if old_policy == new_policy:
            raise ValueError("paired_policies_must_differ")
        initial = deepcopy(ledger)
        identity = payload_hash({"initial": initial, "policies": [old_policy, new_policy], "at": at})
        return self.repo.once("policy_pair", identity, {"at": at, "initial_state_hash": payload_hash(initial),
            "arms": {"hold": deepcopy(initial), "incumbent": deepcopy(initial), "proposed": deepcopy(initial)},
            "policies": {"incumbent": old_policy, "proposed": new_policy}, "status": "registered"})

    def _recovery_plan(self, through_day, selected=None):
        """Each book can consume only its next missing day, with that day's holdings."""
        if selected is not None and not selected:
            return {}
        conn = self.repo.store.connect()
        try:
            cur = conn.cursor()
            cur.execute("SELECT trade_date FROM research_trade_calendar WHERE trade_date<=? ORDER BY trade_date", (through_day,))
            calendar = [str(row[0]) for row in cur.fetchall()]
            params = tuple(selected or ())
            scope = "baseline IN (" + ",".join("?" for _ in params) + ")"
            cur.execute("SELECT baseline,payload FROM research_model_targets WHERE state='pending'"
                        + (" AND " + scope if params else ""), params)
            earliest = {}
            for baseline, raw in cur.fetchall():
                target = json.loads(raw)
                if target.get("recording_mode") != "contemporaneous":
                    continue
                execution = target_execution_at(target, calendar)
                if execution:
                    day = market_time(execution).date().isoformat()
                    earliest[baseline] = min(earliest.get(baseline, through_day), day)
            cur.execute("SELECT baseline,payload FROM research_model_portfolios"
                        + (" WHERE " + scope if params else ""), params)
            candidates = {}
            for baseline, raw in cur.fetchall():
                ledger = json.loads(raw)
                marks = ledger["marks"]
                if baseline.startswith("policyarm:") and len(marks) >= 120:
                    continue
                next_day = earliest.get(baseline, through_day)
                blocker = ledger.get("settlement_blocker") or {}
                if blocker.get("stage") == "close_valuation":
                    next_day = min(next_day, blocker["trade_date"])
                if marks:
                    last_day = marks[-1]["trade_date"]
                    next_day = min(next_day, next((date for date in calendar if date > last_day), through_day))
                if next_day < through_day:
                    held = {s for s, position in ledger["positions"].items() if position["quantity"]}
                    held.update(r["symbol"] for r in ledger.get("receivables", {}).values()
                                if r["state"] == "receivable")
                    candidates[baseline] = _BookSession(next_day, frozenset(held), earliest.get(baseline) == next_day)
            return candidates
        finally:
            conn.close()

    def recover(self, portfolios, *, through_day, cohorts=None, sessions=None, acquire=None, baseline=None):
        """Advance each book in trading-day order with bounded historical acquisition."""
        if sessions is None:
            sessions, _ = self.pending_sessions(through_day, baseline=baseline)
        result = {}
        historical = {day for day in sessions if day < through_day}
        examined = set()
        plan = self._recovery_plan(through_day, [baseline] if baseline else None)
        # Prioritize formal books, then a due cohort before unrelated research backlogs.
        cohort_examined = False
        for _ in range(MAX_RECOVERY_SESSIONS):
            remaining = {item.day for item in plan.values()} - examined
            formal = {item.day for book, item in plan.items() if book in FORMAL_BOOKS}
            cohort_days = historical - examined if cohorts is not None and not baseline else set()
            # After priority work, let the oldest books catch up and merge
            # with later ones before fetching that session's whole-market data.
            candidates = formal & remaining or (cohort_days if not cohort_examined else set()) or remaining
            if not candidates and not baseline:
                candidates = historical - examined
            if not candidates:
                break
            day = min(candidates)
            examined.add(day)
            cohort_examined |= day in cohort_days
            due = {book: item for book, item in plan.items() if item.day == day}
            held = {s for item in due.values() for s in item.held}
            # Independent cohorts also need execution facts. Mark-only positions
            # do not need an opening quote just because another book trades today.
            executions = set(sessions.get(day, ()))
            executions.update(s for item in due.values() if item.rebalance for s in item.held)
            symbols = executions | held
            facts = self.facts(symbols, day)
            if acquire:
                wanted = {s for s in symbols if not dated_price(facts.get((s, day)), day, "close") or
                          (s in executions and missing_execution_fields(facts[(s, day)], day)) or
                          (s in held and facts[(s, day)].get("suspended")
                           and not dated_price(facts[(s, day)], day, "previous_close"))}
                if wanted:
                    facts.update(acquire(day, wanted))
            if not facts and not due:
                continue
            now = day + "T16:30:00+08:00"
            result[day] = {}
            if due:
                # Include facts acquired for this session, never ones observed after this replay.
                recorded_at = datetime.now(ZoneInfo("Asia/Shanghai")).isoformat()
                result[day] = portfolios.advance(facts, now=now, recorded_at=recorded_at,
                                                 baselines=sorted(due))
                # Only these ledgers could have moved. Re-read their positions
                # after fills before requesting the next session.
                for book in due:
                    plan.pop(book)
                plan.update(self._recovery_plan(through_day, due))
            if cohorts is not None:
                result[day]["cohorts_settled"] = cohorts.settle_models(facts, now=now)
        return result
