"""Task health is separate from optional features and historical run evidence."""
from __future__ import annotations

from datetime import datetime
import json
import re
from zoneinfo import ZoneInfo

SHANGHAI = ZoneInfo("Asia/Shanghai")
FAILED_STATES = {"error", "failed", "timeout", "interrupted", "degraded", "partial"}

_MODEL_NUMBERS = ("requested", "observed", "settled", "waiting_books")


def format_eod_models(result: dict) -> str:
    recovered = result.get("recovered_original_sessions") or {}
    metrics = {
        "requested": result.get("requested_count"),
        "observed": result.get("execution_fact_count"),
        "settled": sum((result.get("settled") or {}).values()) + sum(
            sum(day.get("cohorts_settled", {}).values()) for day in recovered.values()),
        "waiting_books": result.get("waiting_books"),
        "oldest_pending": result.get("oldest_pending_date"),
        "pending_reason": result.get("pending_reason"),
    }
    books = result.get("model_books") or {}
    blockers = {book: books[book]["blocker"] for book in ("top5", "source:formal")
                if books.get(book, {}).get("blocker")}
    if blockers:
        metrics["book_blockers"] = json.dumps(blockers, separators=(",", ":"))
    if result.get("formal_nav"):
        metrics["formal_nav"] = json.dumps(result["formal_nav"], separators=(",", ":"))
    return " ".join([f"decision_loop={result.get('status', 'missing')}",
                     *[f"model_{key}={value}" for key, value in metrics.items() if value is not None]])


def eod_model_metrics(detail: str) -> dict:
    result = {}
    status = re.search(r"\bdecision_loop=([a-zA-Z0-9_-]+)", detail)
    if status:
        result["decision_loop_status"] = status.group(1)[:40]
    elif "decision_loop_err=" in detail:
        result["decision_loop_status"] = "error"
    for name in _MODEL_NUMBERS:
        match = re.search(rf"\bmodel_{name}=(\d+)", detail)
        if match:
            result[f"model_{name}"] = int(match.group(1))
    for name, pattern in (("oldest_pending", r"\d{4}-\d{2}-\d{2}"),
                          ("pending_reason", r"[a-z0-9_]+")):
        match = re.search(rf"\bmodel_{name}=({pattern})", detail)
        if match:
            result[f"model_{name}"] = match.group(1)[:80]
    for key in ("model_book_blockers", "model_formal_nav"):
        item = re.search(rf"\b{key}=(\S+)", detail)
        if item:
            try:
                result[key] = json.loads(item.group(1))
            except ValueError:
                pass
    return result


def scheduled_outcome(run: dict) -> dict:
    if run.get("job_name") == "daily_pnl_snapshot":
        # Older runs logged success whenever a row was saved, even for partial NAVs.
        match = re.search(r"\bfund=(\d+)/(\d+)/", run.get("error") or "")
        if match:
            fresh, total = map(int, match.groups())
            status = "partial" if run["status"] == "success" and fresh < total else run["status"]
            return {**run, "status": status, "metrics": {
                "fund_fresh_count": fresh, "fund_total_count": total,
                "fund_pending_count": max(0, total - fresh)}}
        return run
    if run.get("job_name") != "eod_outcomes":
        return run
    detail = run.get("error") or ""
    metrics = eod_model_metrics(detail)
    status = run["status"]
    if status == "success" and (
        metrics.get("decision_loop_status", "complete") not in {"complete", "success"}
        or any(marker in detail for marker in ("rec_err=", "signal_err=", "external_err="))
    ):
        status = "partial"
    return {**run, "status": status, "metrics": metrics}


def run_timestamp(run: dict | None) -> float:
    if not run:
        return float("-inf")
    value = run.get("finished_at") or run.get("started_at") or run.get("requested_at")
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=SHANGHAI)
        return parsed.timestamp()
    except (ValueError, OverflowError, OSError):
        return float("-inf")


def scheduled_for_catalog(name: str, scheduled: dict, enabled: set[str]) -> dict | None:
    """Resolve shared scheduler entries without changing the underlying run history."""
    direct = scheduled.get(name)
    if name == "daily_equity_exit_retry":
        # Both slots call task_daily_equity_exit and share one delivery identity.
        main = scheduled.get("daily_equity_exit")
        if run_timestamp(main) > run_timestamp(direct):
            return {**main, "reported_by": ["daily_equity_exit"]}
    if name != "fund_premarket":
        return direct

    children = [key for key in ("fund_dca_reminder", "fund_valuation_signal") if key in enabled]
    runs = [scheduled.get(key) for key in children]
    if not runs or any(run_timestamp(r) <= run_timestamp(direct) for r in runs):
        return direct
    times = [run_timestamp(run) for run in runs]
    if (max(times) - min(times) > 900
            or len({datetime.fromtimestamp(t, SHANGHAI).date() for t in times}) != 1):
        return direct
    # Only a later complete set can supersede the wrapper's own exception.
    failure = next((r for r in runs if r["status"] in FAILED_STATES), None)
    latest = max(runs, key=run_timestamp)
    status = failure["status"] if failure else (
        "success" if all(r["status"] in {"success", "skipped"} for r in runs)
        and any(r["status"] == "success" for r in runs) else latest["status"])
    return {**latest, "job_name": name, "reported_by": children, "status": status,
            "error": failure.get("error") if failure else None}


def effective_task_run(task: dict) -> dict | None:
    manual, scheduled = task.get("manual_run"), task.get("last_run")
    if manual and manual.get("status") in {"queued", "running"}:
        return manual
    if manual and run_timestamp(manual) > run_timestamp(scheduled):
        return manual
    return scheduled or manual


def summarize_task_health(tasks: list[dict], *, recent_limit: int = 5) -> dict:
    failed, disabled_core, paused = [], [], []
    for task in tasks:
        if not task.get("enabled"):
            paused.append(task["name"])
            if task.get("core"):
                disabled_core.append(task["name"])
            # Keep old failures in the catalog, not in current service health.
            continue
        last = effective_task_run(task)
        if last and last.get("status") in FAILED_STATES:
            failed.append({"name": task["name"], "status": last["status"],
                           "error": last.get("error"),
                           "at": last.get("finished_at") or last.get("started_at")})
    failed.sort(key=lambda row: run_timestamp({"finished_at": row["at"]}), reverse=True)
    return {"total": len(tasks), "failed_recent": failed[:recent_limit],
            "failed_count": len(failed), "disabled_core": disabled_core,
            "paused": paused,
            "running_manual": [task["manual_run"] for task in tasks
                               if (task.get("manual_run") or {}).get("status")
                               in {"queued", "running"}]}
