"""
Tournament Replay CLI script (`scripts/tools/run_tournament_replay.py`)
Runs end-to-end replay over ReplayStore observations and exports reports to data/results/
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

# Ensure repo root is on sys.path
repo_root = Path(__file__).resolve().parents[2]
if str(repo_root) not in sys.path:
    sys.path.insert(0, str(repo_root))

from src.data.replay_store import ReplayStore
from src.data.trace_importer import import_traces
from src.trading.reporting import TournamentReplayRunner


def main() -> None:
    parser = argparse.ArgumentParser(description="Run End-to-End Tournament Replay & Export Reports")
    parser.add_argument("--db", type=str, default="data/shadow/replay.db", help="Path to ReplayStore SQLite DB")
    parser.add_argument("--output-dir", type=str, default="data/results", help="Directory for exported reports")
    parser.add_argument("--import-traces", nargs="+", metavar="JSONL_FILE",
                        help="Import one or more JSONL trace files into --db before running replay")
    args = parser.parse_args()

    db_path = Path(args.db)
    if not db_path.exists():
        print(f"Replay database not found at {db_path}. Initializing empty or seeding default observations.")
        db_path.parent.mkdir(parents=True, exist_ok=True)

    store = ReplayStore(db_path=str(db_path))

    # Import traces before running replay if requested
    if args.import_traces:
        results = import_traces(*args.import_traces, store=store)
        total_imported = sum(r["imported"] for r in results.values())
        total_skipped = sum(r["skipped"] for r in results.values())
        print(f"Trace import: imported={total_imported}, skipped={total_skipped}")
        for path, result in results.items():
            print(f"  {path}: imported={result['imported']}, skipped={result['skipped']}")
        if total_imported == 0:
            print("Warning: no traces imported. Replay may be empty.")

    runner = TournamentReplayRunner(replay_store=store, output_dir=args.output_dir)
    report = runner.run_replay()
    print("Tournament Replay Completed Successfully!")
    print(f"Reports exported to: {args.output_dir}/")
    print(f"Processed {report.get('sample_size_observations', 0)} observations.")


if __name__ == "__main__":
    main()
