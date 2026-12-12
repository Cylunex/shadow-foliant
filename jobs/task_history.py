"""Shared business-day and completion rules for scheduled and manual dependencies."""
from datetime import datetime, timedelta

from application.sql_time import instant_sql
from jobs.task_health import SHANGHAI, scheduled_outcome


def today_bounds() -> tuple[str, str]:
    start = datetime.now(SHANGHAI).replace(hour=0, minute=0, second=0, microsecond=0)
    return start.isoformat(), (start + timedelta(days=1)).isoformat()


def scheduled_today(cur, name: str, *, postgres: bool, prefer_success: bool) -> dict | None:
    """A successful run still satisfies today's dependencies after a failed retry."""
    started = "started_at" if postgres else instant_sql("started_at", postgres=False)
    bound = instant_sql("?", postgres=postgres)
    limit = "" if prefer_success else "LIMIT 1"
    cur.execute(f"""
        SELECT started_at, finished_at, status, error FROM job_runs
        WHERE job_name = ? AND {started} >= {bound} AND {started} < {bound}
        ORDER BY {started} DESC, id DESC {limit}
    """, (name, *today_bounds()))
    latest = None
    for start, finish, status, error in cur:
        outcome = scheduled_outcome({
            "job_name": name, "started_at": start, "finished_at": finish,
            "status": status, "error": error,
        })
        if dependency_satisfied(outcome):
            return outcome
        if latest is None:
            latest = outcome
    return latest


def dependency_satisfied(run: dict | None) -> bool:
    return bool(run and run["status"] == "success" and run["finished_at"])
