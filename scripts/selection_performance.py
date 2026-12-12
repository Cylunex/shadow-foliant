"""Read stored selection cohorts without fetching data or updating outcomes."""
import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import _bootstrap  # noqa: E402,F401


def cached_benchmark_bars():
    """Keep each dated index series separate so both prices come from one snapshot."""
    from data.datahub import index_kline
    import pandas as pd

    snapshots = []
    for period in ("1y", "3y", "1mo"):
        frame = index_kline("000300", period, cache_only=True)
        if frame.empty or not {"Open", "Close"}.issubset(frame) or not isinstance(frame.index, pd.DatetimeIndex):
            continue
        dates = frame.index.strftime("%Y-%m-%d")
        if dates.has_duplicates:
            continue
        snapshots.append(dict(zip(dates, zip(frame.Open, frame.Close))))
    return snapshots


def read_performance(store, *, start_date, end_date, as_of, horizon_days=1):
    from analysis.selection_performance import summarize_selection_performance
    # Validate before opening a database connection.
    window = summarize_selection_performance([], start_date=start_date, end_date=end_date,
                                             as_of=as_of, horizon_days=horizon_days)
    start_date, end_date, as_of = (window[key] for key in ('start_date', 'end_date', 'as_of'))
    conn = store.connect()
    try:
        cur = conn.cursor()
        cur.execute("""SELECT n.nomination_id,n.selection_run_id,n.symbol,n.strategy_id,
                   n.strategy_version,n.lane,r.data_as_of AS selection_date,
                   o.horizon_days,o.outcome_status,o.entry_date,o.exit_date,
                   o.return_pct,o.metric_version
            FROM selection_candidate_nominations n
            JOIN selection_strategy_runs r ON r.strategy_run_id=n.strategy_run_id
            LEFT JOIN selection_candidate_outcomes o
              ON o.nomination_id=n.nomination_id AND o.horizon_days=?
            WHERE r.data_as_of>=? AND r.data_as_of<=?
            ORDER BY r.data_as_of,n.nomination_id""", (horizon_days, start_date, end_date))
        columns = [c[0] for c in cur.description]
        rows = [dict(zip(columns, row)) for row in cur.fetchall()]
        cur.execute("""SELECT a.run_id,a.artifact_type,a.payload FROM selection_artifacts a
            JOIN selection_runs r ON CAST(r.run_id AS TEXT)=a.run_id
            WHERE r.selection_date>=? AND r.selection_date<=?
              AND a.artifact_type IN ('formal_top15','formal_top5','top5_shortlist_audit')""",
                    (start_date, end_date))
        artifacts = {}
        for run_id, kind, payload in cur.fetchall():
            artifacts.setdefault(str(run_id), {})[kind] = json.loads(payload) if isinstance(payload, str) else payload
    finally:
        conn.close()
    result = summarize_selection_performance(rows, start_date=start_date, end_date=end_date,
                                            as_of=as_of, horizon_days=horizon_days,
                                            benchmark_bars=cached_benchmark_bars() if rows else [])
    from analysis.shortlist_attribution import attribute_shortlist
    result['shortlist_attribution'] = attribute_shortlist(
        rows, artifacts, start_date=start_date, end_date=end_date, as_of=as_of, horizon_days=horizon_days)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--start', required=True)
    parser.add_argument('--end', required=True)
    parser.add_argument('--as-of', required=True, help='Inclusive outcome exit-date cutoff')
    parser.add_argument('--horizon', type=int, default=1)
    args = parser.parse_args()
    from data.research_store import ResearchStore
    result = read_performance(ResearchStore(ensure_schema=False), start_date=args.start,
                             end_date=args.end, as_of=args.as_of, horizon_days=args.horizon)
    # _bootstrap decorates print() with log timestamps; exports must remain JSON.
    sys.stdout.write(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) + '\n')


if __name__ == '__main__':
    main()
