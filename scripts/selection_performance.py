"""Read stored selection cohorts without fetching data or updating outcomes."""
import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import _bootstrap  # noqa: E402,F401


from analysis.selection_review import cached_benchmark_bars, read_performance  # noqa: E402,F401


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
