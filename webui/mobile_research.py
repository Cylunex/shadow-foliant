"""Mobile read models for published research. No account previews, private theses or trade execution."""
from webui.decision_loop_routes import compact_dashboard


def _pick(row, columns):
    return {key: row[key] for key in columns.split() if key in row}


def settlement_view(dashboard):
    compact = compact_dashboard(dashboard)
    result = _pick(compact, "capsule experiments model_books")
    result["model_orders"] = [_pick(order, "baseline state count") for order in compact.get("model_orders") or []]
    for book, source in zip(result["model_books"], dashboard.get("model_books") or [], strict=True):
        if book.get("blocker"):
            book["blocker"] = _pick(book["blocker"], "stage trade_date missing")
        book["pending_targets"] = _pick(book.get("pending_targets") or {}, "due not_due calendar_unresolved")
        # A return between verified endpoints can coexist with gaps inside the month.
        book["period_performance"].update(_pick(
            source.get("period_performance") or {},
            "status through_date first_unverified_date expected_sessions verified_sessions",
        ))
    return result


# Only the published numeric and classification fields displayed for blind nominations.
_FACT_COLUMNS = ("symbol industry close above_ma60 range_pos_60 volume_5_vs_60 amount_5_vs_60 state "
                 "roe net_profit_growth_pct debt_ratio cash_quality ret_60 ma60_slope persistence_60 pe_ttm pb "
                 "average_amount_20 volume_20_vs_60 amount_20_vs_60 max_drawdown_60 volatility_60 "
                 "eligible_count sample_count complete_count prefilter")


def _review_view(review):
    return {**_pick(review, "symbol in_formal reason counterevidence"),
            "evidence": [{"id": item["id"], "fact": _pick(item["fact"], _FACT_COLUMNS)}
                         for item in review.get("evidence") or []]}


def _paper_view(pair):
    result = _pick(pair, "entry_date recorded_at initial_cash status missing_symbols difference_pp")
    for arm in ("blind", "formal"):
        if pair.get(arm):
            fills = pair[arm]["fills"]
            result[arm] = {**_pick(pair[arm], "fees return_pct"), "total": len(fills),
                           "filled": sum(fill["status"] in ("filled", "partially_filled") for fill in fills)}
    return result


def weekly_view(report):
    result = _pick(report, "start end as_of horizon_days")
    result["summary"] = _pick(report["summary"], "nominated outside_formal with_source price_pairs net_pairs")
    if report.get("formal_model"):
        result["formal_model"] = _pick(report["formal_model"], "trade_date status net_return_pct fees_paid")
    batches = []
    for batch in report["batches"]:
        row = _pick(batch, "date run_id packets pool_count control_symbols difference_pp state next_check")
        row["reviews"] = [_review_view(review) for review in batch["reviews"]]
        for arm in ("blind", "formal"):
            if batch.get(arm):
                row[arm] = _pick(batch[arm], "matured total mean_pct basis")
        if batch.get("paper_pair"):
            row["paper_pair"] = _paper_view(batch["paper_pair"])
        batches.append(row)
    result["batches"] = batches
    return result
