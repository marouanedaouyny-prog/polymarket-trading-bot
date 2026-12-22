"""
Unified End-to-End Shadow Pipeline CLI (`scripts/tools/run_shadow_pipeline.py`)

Runs the complete project workflow in order:
1. Optional trace import
2. Optional live public recording & resolution sync (unless --skip-record)
3. Tournament Replay & Out-of-Sample Evaluation (System A & System B)
4. Out-of-Sample Edge Verdict (Fail-Closed)
5. Prints summary & exports reports.

Strictly adheres to safety rules: live trading disabled, zero clob_adapter imports.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

# Ensure repo root is on sys.path
repo_root = Path(__file__).resolve().parents[2]
if str(repo_root) not in sys.path:
    sys.path.insert(0, str(repo_root))

from src.data.replay_store import ReplayStore
from src.data.trace_importer import import_traces
from src.data.historical_importer import import_history_files
from src.trading.fair_value_feed import load_external_fair_probs
import sys as _sys
from pathlib import Path as _Path
_this_dir = str(_Path(__file__).resolve().parent)
_repo_root = str(_Path(__file__).resolve().parent.parent.parent)
for _d in (_this_dir, _repo_root):
    if _d not in _sys.path:
        _sys.path.insert(0, _d)
try:
    from scripts.tools.record_polymarket_replay import run_record_polymarket_replay
except ModuleNotFoundError:
    from record_polymarket_replay import run_record_polymarket_replay
from src.trading.reporting import TournamentReplayRunner, evaluate_oos_verdict


async def async_main() -> None:
    parser = argparse.ArgumentParser(description="Run Unified End-to-End Shadow Pipeline & OOS Evaluation")
    parser.add_argument("--db", type=str, default="data/shadow/live_shadow.db", help="Path to ReplayStore SQLite DB")
    parser.add_argument("--output-dir", type=str, default="data/results/live_shadow", help="Directory for exported reports")
    parser.add_argument("--cycles", type=int, default=5, help="Number of recording cycles")
    parser.add_argument("--interval", type=float, default=15.0, help="Interval between recording cycles in seconds")
    parser.add_argument("--limit", type=int, default=15, help="Market limit per fetch")
    parser.add_argument("--include-crypto-updown", action="store_true", help="Include crypto up/down markets")
    parser.add_argument("--sync-resolutions", action="store_true", help="Sync resolved market outcomes")
    parser.add_argument("--import-traces", nargs="+", metavar="JSONL_FILE", help="Import JSONL trace files before running replay")
    parser.add_argument("--import-history", nargs="+", metavar="HISTORY_FILE", help="Import historical settled files (.csv, .jsonl, .parquet) before running replay")
    parser.add_argument("--fair-prob-file", type=str, default=None, help="Path to external JSON file mapping market_id -> fair_probability")
    parser.add_argument("--skip-record", action="store_true", help="Skip public recording; run replay and verdict only on existing DB")
    parser.add_argument("--stress-slippage-bps", type=float, default=0.0, help="Additional adverse slippage in basis points for stress testing (e.g., 5.0 for +5bps)")
    args = parser.parse_args()

    db_path = Path(args.db)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    store = ReplayStore(db_path=str(db_path))

    print("=== Step 1: Optional Trace & History Import ===")
    if args.import_traces:
        results = import_traces(*args.import_traces, store=store)
        total_imported = sum(r["imported"] for r in results.values())
        total_skipped = sum(r["skipped"] for r in results.values())
        print(f"Trace import completed: imported={total_imported}, skipped={total_skipped}")
    if args.import_history:
        hist_results = import_history_files(args.import_history, store=store)
        total_hist_imported = sum(r.get("imported", 0) for r in hist_results.values())
        total_hist_skipped = sum(r.get("skipped", 0) for r in hist_results.values())
        print(f"History import completed: imported={total_hist_imported}, skipped={total_hist_skipped}")
    if not args.import_traces and not args.import_history:
        print("No trace or history files specified for import.")

    print("\n=== Step 2: Public Market Recording & Resolution Sync ===")
    if args.skip_record:
        print("Skipping public recording (--skip-record specified).")
    else:
        await run_record_polymarket_replay(
            db_path=str(db_path),
            cycles=args.cycles,
            interval=args.interval,
            limit=args.limit,
            include_resolved=False,
            sync_resolutions=args.sync_resolutions,
            include_crypto_updown=args.include_crypto_updown,
        )

    print("\n=== Step 3: Tournament Replay & Out-of-Sample Evaluation ===")
    fair_probs = load_external_fair_probs(args.fair_prob_file)
    runner = TournamentReplayRunner(replay_store=store, output_dir=args.output_dir, fair_probs=fair_probs)
    report = runner.run_replay(extra_slippage_bps=args.stress_slippage_bps)

    print("\n=== Step 4: Out-of-Sample Edge Verdict (Fail-Closed) ===")
    verdict = evaluate_oos_verdict(report, min_settled_trades=30)

    print("\n=== Pipeline Summary ===")
    print(f"Observations processed: {report.get('sample_size_observations', 0)}")
    print(f"System B Shared Portfolio Status: {verdict['evaluations']['shared_portfolio']['status']} (PnL: ${verdict['evaluations']['shared_portfolio']['net_realized_pnl']:+.2f})")
    print(f"Live Trading Enabled: False (Fail-Closed)")
    print(f"Reports exported to: {args.output_dir}/")
    print("Files: tournament_report.json, tournament_summary.csv, tournament_report.md")


def main() -> None:
    asyncio.run(async_main())


if __name__ == "__main__":
    main()
