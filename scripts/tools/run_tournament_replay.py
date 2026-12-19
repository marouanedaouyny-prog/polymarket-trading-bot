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
from src.trading.reporting import TournamentReplayRunner


def main() -> None:
    parser = argparse.ArgumentParser(description="Run End-to-End Tournament Replay & Export Reports")
    parser.add_argument("--db", type=str, default="data/shadow/replay.db", help="Path to ReplayStore SQLite DB")
    parser.add_argument("--output-dir", type=str, default="data/results", help="Directory for exported reports")
    args = parser.parse_args()

    db_path = Path(args.db)
    if not db_path.exists():
        print(f"Replay database not found at {db_path}. Initializing empty or seeding default observations.")
        db_path.parent.mkdir(parents=True, exist_ok=True)

    store = ReplayStore(db_path=str(db_path))
    if store.count() == 0:
        print("Replay store is empty. Seeding sample observation for CLI demonstration...")
        store.persist_observation(
            observation_ts="2026-12-19T12:00:00",
            market_id="mkt-cli-demo",
            domain="crypto_updown",
            category="crypto",
            resolution_criteria="Will BTC reach 100k?",
            resolution_rules_verified=True,
            resolved_outcome=1,
            resolved_ts="2026-12-19T13:00:00",
            full_orderbook_depth={"bids": [{"price": 0.48, "size": 100}], "asks": [{"price": 0.52, "size": 100}]},
            trades=[{"price": 0.52, "size": 10}],
            volume=50000.0,
            liquidity=10000.0,
        )

    runner = TournamentReplayRunner(replay_store=store, output_dir=args.output_dir)
    report = runner.run_replay()
    print("Tournament Replay Completed Successfully!")
    print(f"Reports exported to: {args.output_dir}/")
    print(f"Processed {report.get('sample_size_observations', 0)} observations.")


if __name__ == "__main__":
    main()
