"""Terminable child-process boundary for mutable scheduled jobs."""

from __future__ import annotations

from contextvars import ContextVar
import multiprocessing
import os
import pickle
import queue
import re
import sys
import time
from typing import Any, Callable


_SECRET_NAME_SUFFIXES = (
    "api_key", "key", "token", "secret", "password", "licence", "license",
)
_CURRENT_OUTCOME: ContextVar[dict | None] = ContextVar("job_outcome", default=None)


def _safe_error_message(exc: BaseException, *, limit: int = 240) -> str:
    """Return a useful bounded reason without leaking credentials or request URLs."""
    message = " ".join(str(exc).split())
    if not message:
        return ""
    for name, value in os.environ.items():
        if (
            value and len(value) >= 4
            and any(name.lower().endswith(suffix) for suffix in _SECRET_NAME_SUFFIXES)
        ):
            message = message.replace(value, "<redacted>")
    message = re.sub(r"https?://\S+", "<url>", message, flags=re.IGNORECASE)
    message = re.sub(
        r"(?i)\b(api[_ -]?key|token|secret|password|licen[cs]e)\s*[=:]\s*\S+",
        lambda match: f"{match.group(1)}=<redacted>",
        message,
    )
    return message[: max(0, int(limit))]


def record_outcome(name: str, status: str, detail: str | None) -> None:
    """Keep this invocation's own log, excluding nested jobs and concurrent attempts."""
    current = _CURRENT_OUTCOME.get()
    if current is not None and current["name"] == name:
        current.update(status=status, error=detail)


def _invoke(name, func, args, kwargs):
    current = {"name": name}
    token = _CURRENT_OUTCOME.set(current)
    try:
        value = func(*args, **kwargs)
    finally:
        _CURRENT_OUTCOME.reset(token)
    # Only the bounded outcome crosses the process boundary, never a business payload.
    source = current if "status" in current else value
    if not isinstance(source, dict) or source.get("status") not in (
        "success", "partial", "degraded", "skipped", "error", "failed", "interrupted", "timeout"
    ):
        return None
    detail = source.get("error")
    return {"status": source["status"],
            "error": _safe_error_message(RuntimeError(detail), limit=4000) if detail else None}


def _child_entry(name: str, func: Callable[..., Any], args: tuple[Any, ...],
                 kwargs: dict[str, Any], cancel_event, result_queue) -> None:
    module = sys.modules.get(getattr(func, "__module__", ""))
    cancel_map = getattr(module, "_TASK_CANCEL_EVENTS", None) if module else None
    waiting_map = getattr(module, "_TASK_WAITING_ON", None) if module else None
    if isinstance(cancel_map, dict):
        cancel_map[name] = cancel_event
    try:
        outcome = _invoke(name, func, args, kwargs)
        result_queue.put({
            "status": "complete",
            "outcome": outcome,
            "waiting_on": (
                str(waiting_map.get(name)) if isinstance(waiting_map, dict)
                and waiting_map.get(name) else None
            ),
        })
    except BaseException as exc:  # child must report a bounded category, not provider text
        result_queue.put({
            "status": "error",
            "error_category": type(exc).__name__[:80],
            "error_message": _safe_error_message(exc),
        })
    finally:
        if isinstance(cancel_map, dict):
            cancel_map.pop(name, None)


def is_spawn_safe(func: Callable[..., Any], args: tuple[Any, ...],
                  kwargs: dict[str, Any]) -> bool:
    if "<locals>" in str(getattr(func, "__qualname__", "")):
        return False
    try:
        pickle.dumps((func, args, kwargs))
        return True
    except Exception:
        return False


def run_isolated_task(name: str, func: Callable[..., Any], args: tuple[Any, ...],
                      kwargs: dict[str, Any], *, timeout_seconds: int,
                      cancel_grace_seconds: int = 15) -> dict[str, Any]:
    """Run one picklable task and guarantee no child survives the returned timeout result."""
    if not is_spawn_safe(func, args, kwargs):
        allow_inline = str(os.getenv("FOLIANT_ALLOW_INLINE_TASKS") or "").lower() in {
            "1", "true", "yes"
        }
        if not allow_inline:
            return {
                "status": "error",
                "error_category": "task_not_spawn_safe",
                "elapsed": 0.0,
                "isolation": "rejected",
            }
        # Tests and explicitly enabled legacy callbacks retain an observable compatibility path.
        started = time.monotonic()
        try:
            outcome = _invoke(name, func, args, kwargs)
            return {"status": "complete", "outcome": outcome, "elapsed": time.monotonic() - started,
                    "isolation": "compatibility-inline"}
        except BaseException as exc:
            return {"status": "error", "error_category": type(exc).__name__[:80],
                    "error_message": _safe_error_message(exc),
                    "elapsed": time.monotonic() - started,
                    "isolation": "compatibility-inline"}

    context = multiprocessing.get_context("spawn")
    cancel_event = context.Event()
    result_queue = context.Queue(maxsize=1)
    process = context.Process(
        target=_child_entry,
        args=(str(name), func, args, kwargs, cancel_event, result_queue),
        name=f"foliant-job-{str(name)[:32]}",
    )
    process.daemon = False
    started = time.monotonic()
    process.start()
    deadline = started + max(0.01, float(timeout_seconds))
    result = None
    # A task can finish and publish its durable result while provider libraries
    # still own non-daemon timeout threads. Waiting for process.join() first turns
    # that harmless cleanup tail into a false task timeout. Observe the result
    # channel while the child is alive; _child_entry publishes only after func()
    # has returned, so it is then safe to terminate leftover background threads.
    while result is None and process.is_alive():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            result = result_queue.get(timeout=min(0.1, remaining))
        except queue.Empty:
            continue

    exceeded_deadline = result is None and process.is_alive()
    if result is not None and process.is_alive():
        process.join(timeout=min(1.0, max(0.01, float(cancel_grace_seconds))))
        if process.is_alive():
            process.terminate()
            process.join(timeout=10)
        if process.is_alive() and hasattr(process, "kill"):
            process.kill()
            process.join(timeout=5)

    if process.is_alive():
        cancel_event.set()
        process.join(timeout=max(0.01, float(cancel_grace_seconds)))
        if process.is_alive():
            process.terminate()
            process.join(timeout=10)
        if process.is_alive() and hasattr(process, "kill"):
            process.kill()
            process.join(timeout=5)
        if process.is_alive():
            result_queue.close()
            return {"status": "timeout", "elapsed": time.monotonic() - started,
                    "terminated": False, "isolation": "spawn"}
    try:
        if result is None:
            result = result_queue.get(timeout=1)
    except queue.Empty:
        result = {
            "status": "error",
            "error_category": "worker_process_exited",
        }
    finally:
        result_queue.close()
    result["elapsed"] = time.monotonic() - started
    result["isolation"] = "spawn"
    result["terminated"] = not process.is_alive()
    if exceeded_deadline:
        result["child_status"] = result.get("status")
        result["status"] = "deadline_exceeded" if result.get("waiting_on") else "timeout"
    return result
