"""Read selection labels and their frozen memberships for CLI and Web."""
from collections import Counter
from datetime import date, datetime, time, timedelta
import json
from statistics import mean

from analysis.decision_evaluation import METRIC_VERSION, TZ
from analysis.selection_performance import summarize_selection_performance
from analysis.shortlist_attribution import TOP5, TOP15, attribute_shortlist
from application.market_prices import last_closed_day, shanghai_instant


def cached_benchmark_bars():
    """Keep each dated index series separate so both prices come from one snapshot."""
    from data.datahub import index_kline
    import pandas as pd

    snapshots = []
    for period in ("1y", "2y", "3y", "1mo"):
        frame = index_kline("000300", period, cache_only=True)
        if frame.empty or not {"Open", "Close"}.issubset(frame) or not isinstance(frame.index, pd.DatetimeIndex):
            continue
        dates = frame.index.strftime("%Y-%m-%d")
        if dates.has_duplicates:
            continue
        snapshots.append(dict(zip(dates, zip(frame.Open, frame.Close))))
    return snapshots


def _published_runs(cur, start, end, visible_at):
    """Compare actual publication instants, including legacy Shanghai wall times."""
    cur.execute("""SELECT s.selection_date,s.run_id,COALESCE(s.published_at,s.created_at)
        FROM selection_runs s
        WHERE s.status='success' AND s.publication_status='published'
          AND s.selection_date BETWEEN ? AND ?
          AND EXISTS (SELECT 1 FROM selection_input_manifests m WHERE m.run_id=s.run_id)""",
                (start, end))
    latest = {}
    for day, run_id, stamp in cur.fetchall():
        moment = shanghai_instant(stamp)
        if moment is None or moment > visible_at:
            continue
        key = (moment.timestamp(), run_id)
        if day not in latest or key > latest[day]:
            latest[day] = key
    return [run_id for _, run_id in latest.values()]


def read_performance(store, *, start_date, end_date, as_of, horizon_days=1, published_only=False):
    # Validate before opening a database connection.
    window = summarize_selection_performance([], start_date=start_date, end_date=end_date,
                                             as_of=as_of, horizon_days=horizon_days)
    start_date, end_date, as_of = (window[key] for key in ('start_date', 'end_date', 'as_of'))
    conn = store.connect()
    try:
        cur = conn.cursor()
        # Browser reports use one published run per date. Keep CLI support for
        # auditing historical, superseded and incomplete experiments.
        published, bindings = "", []
        if published_only:
            visible_at = min(datetime.now(TZ), datetime.combine(date.fromisoformat(as_of), time.max, TZ))
            through_day = last_closed_day(visible_at).isoformat()
            selected = _published_runs(cur, start_date, end_date, visible_at)
            marks = ",".join("?" for _ in selected) or "NULL"
            published = f"""JOIN selection_runs pub ON pub.run_id=n.selection_run_id
                AND pub.selection_date=r.data_as_of AND pub.run_id IN ({marks})
                AND n.strategy_id IN (?,?)"""
            bindings = [*selected, TOP5, TOP15]
        cur.execute(f"""SELECT n.nomination_id,n.selection_run_id,n.symbol,n.strategy_id,
                   n.strategy_version,n.lane,r.data_as_of AS selection_date,
                   o.horizon_days,o.outcome_status,o.entry_date,o.exit_date,
                   o.return_pct,o.metric_version,o.evaluated_at
            FROM selection_candidate_nominations n
            JOIN selection_strategy_runs r ON r.strategy_run_id=n.strategy_run_id
                AND r.selection_run_id=n.selection_run_id
            {published}
            LEFT JOIN selection_candidate_outcomes o
              ON o.nomination_id=n.nomination_id AND o.horizon_days=?
            WHERE r.data_as_of>=? AND r.data_as_of<=?
            ORDER BY r.data_as_of,n.nomination_id""", (*bindings, horizon_days, start_date, end_date))
        columns = [c[0] for c in cur.description]
        rows = [dict(zip(columns, row)) for row in cur.fetchall()]
        if published_only:
            # Retain the nomination in the denominator even when its label is not visible yet.
            for row in rows:
                evaluated = shanghai_instant(row["evaluated_at"])
                if not evaluated or evaluated > visible_at or (row["exit_date"] or "") > through_day:
                    row["outcome_status"] = None
        run_ids = sorted({r["selection_run_id"] for r in rows})
        kinds = ["formal_top15", "formal_top5"]
        if not published_only:
            kinds.append("top5_shortlist_audit")
        artifacts = {}
        for offset in range(0, len(run_ids), 500):
            batch = run_ids[offset:offset + 500]
            cur.execute(f"""SELECT run_id,artifact_type,payload FROM selection_artifacts
                WHERE run_id IN ({','.join('?' for _ in batch)})
                  AND artifact_type IN ({','.join('?' for _ in kinds)})""", (*batch, *kinds))
            for run_id, kind, payload in cur.fetchall():
                artifacts.setdefault(run_id, {})[kind] = json.loads(payload) if isinstance(payload, str) else payload
    finally:
        conn.close()
    has_matured = any(row["outcome_status"] == "matured" for row in rows)
    result = summarize_selection_performance(rows, start_date=start_date, end_date=end_date,
                                            as_of=as_of, horizon_days=horizon_days,
                                            benchmark_bars=cached_benchmark_bars() if has_matured else [])
    result['shortlist_attribution'] = attribute_shortlist(
        rows, artifacts, start_date=start_date, end_date=end_date, as_of=as_of, horizon_days=horizon_days,
        daily=result['daily'])
    if published_only:
        observed = {r["selection_run_id"] for r in rows}
        result["shortlist_attribution"]["excluded_cohorts"].extend(
            {"selection_run_id": run_id, "reason": "missing_nominations"}
            for run_id in selected if run_id not in observed)
    return result


def published_review(store, *, as_of, days, horizon):
    """Summarize only validated, full 5/15 pairs. Do not expose private run payloads."""
    start = (as_of - timedelta(days=days - 1)).isoformat()
    end = as_of.isoformat()
    result = read_performance(store, start_date=start, end_date=end, as_of=end,
                              horizon_days=horizon, published_only=True)
    analysis = result['shortlist_attribution']
    excluded = Counter(item['reason'] for item in analysis['excluded_cohorts'])
    rows = []
    for cohort in analysis['cohorts']:
        if cohort['metric_version'] != METRIC_VERSION:
            excluded['other_metric_version'] += 1
            continue
        opening, closing = cohort['interval']
        benchmark = cohort['benchmark_return_pct']
        top5 = cohort['top5_return_pct']
        rows.append({
            'date': cohort['selection_date'], 'entry': opening, 'exit': closing,
            'top5': top5, 'top15': cohort['top15_return_pct'], 'gap': cohort['gap_pp'],
            'benchmark': benchmark, 'excess': top5 - benchmark if benchmark is not None else None,
        })
    matched = [r['excess'] for r in rows if r['excess'] is not None]
    return {
        'start': start, 'end': end, 'horizon': horizon,
        'rows': sorted(rows, key=lambda r: r['date'], reverse=True),
        'excluded_count': sum(excluded.values()), 'pending_count': excluded['incomplete_labels'],
        'matched_count': len(matched),
        'mean_gap_pp': mean(r['gap'] for r in rows) if rows else None,
        'mean_excess_pp': mean(matched) if matched else None,
    }
