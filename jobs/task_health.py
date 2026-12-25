"""Task health is separate from optional features and historical run evidence."""
from __future__ import annotations

from datetime import datetime
import json
import re
from zoneinfo import ZoneInfo

from fund.nav_disclosure import FIELDS, describe

SHANGHAI = ZoneInfo("Asia/Shanghai")
FAILED_STATES = {"error", "failed", "timeout", "interrupted", "degraded", "partial"}

_MODEL_NUMBERS = ("requested", "observed", "settled", "waiting_books", "recovered_marks")


def format_eod_models(result: dict) -> str:
    recovered = result.get("recovered_original_sessions") or {}
    metrics = {
        "requested": result.get("requested_count"),
        "observed": result.get("execution_fact_count"),
        "settled": sum((result.get("settled") or {}).values()) + sum(
            sum(day.get("cohorts_settled", {}).values()) for day in recovered.values()),
        "recovered_marks": sum(
            1 for day, session in recovered.items() for book, mark in session.items()
            if book != "cohorts_settled" and mark.get("trade_date") == day
            and mark.get("status") in ("verified", "indicative")
        ),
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
    if run.get("status") == "success" and (run.get("error") or "").lower().startswith("degraded "):
        run = {**run, "status": "degraded"}
    if run.get("status") == "error" and (run.get("error") or "").startswith("execution_timeout:"):
        run = {**run, "status": "timeout"}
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


def _disclosure_counts(detail):
    return {key: int(m[1]) for key in FIELDS.values()
            if (m := re.search(rf"\b{key}=(\d+)\b", detail))}


def _waiting_only(name, detail):
    if name not in {"fund_nav_refresh", "fund_nav_backfill", "daily_pnl_snapshot", "fund_evening"}:
        return False
    coverage = re.search(r"\b(?:fresh|fund)=(\d+)/(\d+)\b", detail)
    counts = _disclosure_counts(detail)
    waiting = counts.pop("overseas_pending", 0)
    if not coverage or not waiting or int(coverage[2]) - int(coverage[1]) != waiting or any(counts.values()):
        return False
    return not re.search(r"notification_failed|fund_(?!nav_refresh=)\w+=(?:partial|degraded|error|timeout)", detail)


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
            if last["status"] == "partial" and _waiting_only(task["name"], last.get("error") or ""):
                continue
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


def _local_time(run):
    ts = run_timestamp(run)
    return datetime.fromtimestamp(ts, SHANGHAI).strftime("%Y-%m-%d %H:%M") if ts != float("-inf") else ""


def _nav_summary(name, detail, day):
    """Only combine known partial outcomes for the same valuation day."""
    if name == "mx_daily_analysis" and detail == "fund_pnl_partial":
        return day, "基金收益尚未齐全", False
    if name not in {"daily_pnl_snapshot", "fund_evening", "fund_nav_refresh", "fund_nav_backfill"}:
        return None
    if name == "fund_nav_backfill":
        target = re.search(r"\btarget=(\d{4}-\d{2}-\d{2})\b", detail)
        if not target:
            return None
        day = target[1]
    key = "fund" if name == "daily_pnl_snapshot" else "fresh"
    coverage = re.search(rf"\b{key}=(\d+)/(\d+)\b", detail)
    if not coverage or int(coverage[1]) >= int(coverage[2]):
        return None
    facts = [f"收益已计入 {coverage[1]}/{coverage[2]} 只"]
    disclosure = describe(_disclosure_counts(detail))
    if disclosure:
        facts.append(disclosure)
    if name == "fund_evening":
        for step, label in (("fund_weekly_review", "周复盘"), ("fund_target_check", "目标检查")):
            if re.search(rf"\b{step}=(partial|degraded)\b", detail):
                facts.append(f"{label}未完成")
    return day, " · ".join(facts), True


def task_issues(tasks):
    """Summarize the full current catalog for the dashboard without exposing raw logs."""
    groups = {}
    completed = {}
    reported = set()
    ordered = sorted((t for t in tasks if t.get("enabled")),
                     key=lambda t: run_timestamp(effective_task_run(t)), reverse=True)
    for task in ordered:
        run = effective_task_run(task) or {}
        status = run.get("status")
        name = task["name"]
        detail = str(run.get("error") or "").strip()
        if name == "fund_nav_backfill" and status == "success":
            match = re.search(r"\btarget=(\d{4}-\d{2}-\d{2}) fresh=(\d+)/(\d+)\b", detail)
            if match and match[2] == match[3] and int(match[2]):
                completed[match[1]] = (run_timestamp(run), match[2])
        if status not in FAILED_STATES:
            continue
        at = _local_time(run)
        day = _local_time({"started_at": run.get("started_at")})[:10] or at[:10]
        cn = task.get("cn") or name
        kind, title, summary = "task", cn, "请在系统设置中查看运行记录"
        nav = _nav_summary(name, detail, day) if status == "partial" else None
        if nav and nav[0]:
            day, summary, measured = nav
            kind, title = "fund_nav", "基金净值待补"
        elif name == "eod_outcomes" and status == "partial":
            metrics = eod_model_metrics(detail)
            waiting = metrics.get("model_waiting_books")
            if waiting and metrics.get("model_pending_reason") == "original_execution_or_mark_facts_missing":
                kind, title = "settlement", "模型组合待结算"
                summary = f"{waiting} 个组合仍待补齐原交易日成交或估值数据"
                if metrics.get("model_recovered_marks"):
                    summary += f" · 本轮补记 {metrics['model_recovered_marks']} 条组合日估值"
                if metrics.get("model_oldest_pending"):
                    summary += f" · 最早待处理日 {metrics['model_oldest_pending']}"
        elif name.startswith("iwencai_openapi_shadow") and status in {"partial", "degraded"}:
            verified = re.search(r"\bverified=(\d+)/(\d+)\b", detail)
            if verified:
                kind, summary = "verification", f"问财已核验 {verified[1]}/{verified[2]} 项"
        key = f"fund_nav:{day}" if kind == "fund_nav" else name
        issue = groups.setdefault(key, {
            "key": key, "kind": kind, "day": day, "title": title, "summary": summary,
            "failure": status not in {"partial", "degraded"}, "runs": [],
        })
        # Prefer the newest measured coverage to a downstream report without a count.
        if kind == "fund_nav":
            if not issue["runs"] and day in completed and completed[day][0] > run_timestamp(run):
                issue["title"] = "基金净值已补齐"
                issue["summary"] = f"已补齐 {completed[day][1]} 只 · 以下为补录前的运行记录"
                reported.add(day)
            elif measured and day not in reported:
                issue["summary"] = summary
                if _waiting_only(name, detail):
                    issue["title"] = "境外基金正常待披露"
                reported.add(day)
        issue["runs"].append({"name": name, "cn": cn, "at": at, "status": status, "summary": summary})
    return sorted(groups.values(), key=lambda issue: not issue["failure"])
