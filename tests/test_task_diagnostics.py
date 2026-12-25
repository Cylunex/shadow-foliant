from jobs.task_health import summarize_task_health, task_issues


def task(name, detail, *, at="2026-12-11 22:30:00", status="partial"):
    return {"name": name, "cn": "任务", "enabled": True,
            "last_run": {"status": status, "error": detail, "started_at": at}}


def test_cockpit_collects_related_runs_by_target_without_changing_history():
    tasks = [
        task("mx_daily_analysis", "fund_pnl_partial"),
        task("fund_evening", "fund_nav_refresh=partial fresh=43/53; fund_weekly_review=partial",
             at="2026-12-11T14:00:00Z"),
        task("daily_pnl_snapshot", "stock=10/5 fund=43/53/0"),
        task("fund_nav_backfill", "target=2026-12-11 fresh=45/53 awaiting_disclosure=5 "
             "source_unavailable=1 actions_pending=1 deferred=1", at="2026-12-12T00:40:00Z"),
        task("eod_outcomes", "decision_loop=partial model_waiting_books=80 model_recovered_marks=175 model_oldest_pending=2026-09-23 "
             "model_pending_reason=original_execution_or_mark_facts_missing"),
    ]
    before = summarize_task_health(tasks, recent_limit=1)
    fund, settlement = task_issues(tasks)
    assert fund["day"] == "2026-12-11" and fund["runs"][0]["at"] == "2026-12-12 08:40"
    assert "45/53" in fund["summary"] and "来源未披露 5" in fund["summary"]
    assert all(term in fund["summary"] for term in ("来源不可用 1", "分红拆分待核实 1", "本轮未处理 1"))
    assert "周复盘未完成" in fund["runs"][-1]["summary"]
    assert len(fund["runs"]) == 4 and all(row["status"] == "partial" for row in fund["runs"])
    assert "80 个组合" in settlement["summary"] and "2026-09-23" in settlement["summary"]
    assert "本轮补记 175 条组合日估值" in settlement["summary"]
    assert before == summarize_task_health(tasks, recent_limit=1)
    assert before["failed_count"] == 5 and len(before["failed_recent"]) == 1


def test_cockpit_separates_dates_and_other_causes_and_prioritizes_failures():
    tasks = [
        task("fund_evening", "fresh=43/53", at="2026-12-10T17:00:00Z"),
        task("fund_nav_backfill", "target=2026-12-10 fresh=51/53"),
        task("mx_daily_analysis", "fund_pnl_partial,model_unavailable"),
        task("iwencai_openapi_shadow_afternoon", "verified=4/5", status="degraded"),
        task("fund_nav_refresh", "fresh=1/2 sensitive-example", status="timeout", at="2026-10-01"),
        task("daily_pnl_snapshot", "stock=2/1 fund=1/3/4", at="unknown"),
        {**task("disabled", "sensitive-example"), "enabled": False},
        task("inactive", "", status="skipped"),
    ]
    issues = task_issues(tasks)
    assert len(issues) == 6 and issues[0]["failure"]
    assert issues[0]["runs"][0]["status"] == "timeout"
    assert "sensitive-example" not in str(issues)
    assert {g["day"] for g in issues if g["kind"] == "fund_nav"} == {"2026-12-10", "2026-12-11"}
    assert "4/5" in next(g["summary"] for g in issues if g["kind"] == "verification")


def test_newer_report_without_counts_keeps_latest_actual_measurement():
    tasks = [task("mx_daily_analysis", "fund_pnl_partial"),
             task("fund_evening", "fresh=3/4", at="2026-12-11 22:00")]
    issue, = task_issues(tasks)
    assert "3/4" in issue["summary"] and len(issue["runs"]) == 2


def test_successful_backfill_explains_old_alerts_without_reclassifying_them():
    tasks = [task("daily_pnl_snapshot", "fund=3/4/1"),
             task("fund_nav_backfill", "target=2026-12-11 fresh=4/4", at="2026-12-12 08:40", status="success")]
    issue, = task_issues(tasks)
    assert "已补齐" in issue["title"] and "4 只" in issue["summary"]
    assert issue["runs"][0]["status"] == "partial" and "3/4" in issue["runs"][0]["summary"]
    tasks[1]["last_run"]["error"] = "target=2026-12-10 fresh=4/4"
    assert "待补" in task_issues(tasks)[0]["title"]
