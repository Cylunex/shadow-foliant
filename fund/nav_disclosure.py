"""Classify dated NAV gaps independently of P&L eligibility and job outcomes."""
from collections import Counter
from datetime import date, timedelta

LABELS = {
    "overseas_pending": "境外正常待披露",
    "target_date_absent_at_source": "来源未披露",
    "nav_overdue": "净值披露超期",
    "nav_anomaly": "净值数据异常",
    "calendar_unknown": "交易日历待核",
    "source_unavailable": "来源不可用",
    "actions_pending": "分红拆分待核实",
    "deferred": "本轮未处理",
}
FIELDS = {key: "awaiting_disclosure" if key == "target_date_absent_at_source" else key for key in LABELS}


def recent_sessions(store, as_of):
    """Walk only continuous two-source calendar evidence, never guess from weekdays."""
    current = date.fromisoformat(as_of)
    opened = []
    for _ in range(25):
        day = current.isoformat()
        state = store.calendar_consensus(day, inclusive=True)
        if not state.get("ready"):
            break
        if state.get("latest_confirmed_open_date") == day:
            opened.append(day)
            if len(opened) == 4:
                break
        current -= timedelta(days=1)
    return opened


def absence(code, profile, latest, target, as_of, sessions):
    """Operational grace periods in mainland sessions, not promised publication times."""
    if not latest or latest >= target:
        return "nav_anomaly"
    kind = str((profile or {}).get("ftype") or "").upper()
    if code == "968103":
        limit = 1  # HSBC BC RMB: prior mainland opening day's NAV.
    elif "QDII" in kind or "海外" in kind or (profile or {}).get("category") == "qdii":
        limit = 2
    else:
        limit = 0
    if target not in sessions:
        return "nav_overdue" if sessions and target < sessions[-1] and len(sessions) == 4 else "calendar_unknown"
    # Check the *oldest* missing day. A new target must not reset an earlier deadline.
    missing = [day for day in sessions if day > latest]
    if len(missing) == len(sessions) and len(sessions) < 4:
        return "calendar_unknown"
    if len(missing) > limit + 1 or (limit and len(missing) == limit + 1 and as_of > sessions[0]):
        return "nav_overdue"
    return "overseas_pending" if limit else "target_date_absent_at_source"


def diagnostics(gaps, deferred=()):
    counts = Counter(gaps.values())
    counts["deferred"] += len(deferred)
    order = ("target_date_absent_at_source", "source_unavailable", "actions_pending")
    return {FIELDS[key]: counts[key] for key in dict.fromkeys((*order, *LABELS))}


def describe(counts):
    return " · ".join(f"{label} {counts[FIELDS[key]]} 只" for key, label in LABELS.items()
                      if counts.get(FIELDS[key]))


def gap_reason(code, profile, latest, target, today, sessions, diagnostic):
    source_gap = (diagnostic.get("source_gaps") or {}).get(code)
    if source_gap in {"source_unavailable", "nav_anomaly"}:
        return source_gap
    if code in (diagnostic.get("deferred_codes") or []):
        return "deferred"
    return absence(code, profile, latest, target, today, sessions)


def progress(overview):
    """Annotate holdings at read time, including aging of the last successful fetch."""
    from data.research_store import ResearchStore
    from fund.fund_ledger import saved_item

    today = overview["as_of"]
    store = ResearchStore(ensure_schema=False)
    sessions = recent_sessions(store, today)
    if not sessions:
        return None
    target = sessions[0]
    holdings = overview["holdings"]
    covered = sum(target <= (row.get("nav_date") or "") <= today for row in holdings)
    result = {"target": target, "closed": target != today, "covered": covered,
              "pending": len(holdings) - covered}
    if not any(row.get("code") for row in holdings):
        return result
    last = saved_item("nav_backfill_diagnostics", target) or {}
    gaps = {}
    for row in holdings:
        code = row["code"]
        latest = row.get("nav_date")
        if (last.get("source_gaps") or {}).get(code) == "nav_anomaly":
            reason = "nav_anomaly"
        elif latest and target <= latest <= today:
            if row.get("actions_status") not in {"partial", "unknown", "error"}:
                continue
            reason = "actions_pending"
        else:
            reason = gap_reason(code, row.get("profile"), latest, target, today, sessions, last)
        row["nav_status"] = gaps[code] = reason
        row["nav_note"] = LABELS[reason]
        if row.get("state") == "pending_disclosure":
            if reason == "nav_overdue":
                row["state"] = "stale"
            elif reason in {"nav_anomaly", "source_unavailable"}:
                row["state"] = "error"
    result["counts"] = diagnostics(gaps)
    result["summary"] = describe(result["counts"])
    return result


def snapshot_disclosure(day, fresh, total):
    """A diagnostic outage must not lose the nightly digest."""
    from fund.fund_ledger import saved_item
    import logging

    try:
        last = saved_item("nav_backfill_diagnostics", day) or {}
        if (last.get("target"), last.get("fresh"), last.get("total")) == (day, fresh, total):
            counts = last.get("counts") or {}
            return describe(counts), " ".join(f"{key}={counts[key]}" for key in FIELDS.values() if key in counts)
    except Exception as exc:
        logging.getLogger(__name__).warning("Fund disclosure summary unavailable: %s", type(exc).__name__)
    return "", ""
