#!/usr/bin/env python3
"""
CLI runner for V3.0 Live Real-Time Paper Simulation Engine.
Strictly paper/dry-run. Zero real orders.
"""
from __future__ import annotations

import argparse
import asyncio
import sys
import time
import traceback
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.trading.live_paper_sim import LivePaperSimEngine


def main() -> None:
    parser = argparse.ArgumentParser(description="Live Polymarket Paper Trading Simulator CLI")
    parser.add_argument("--db", type=str, default="data/shadow/live_paper_sim.db")
    parser.add_argument("--bankroll", type=float, default=40.0)
    parser.add_argument("--cycles", type=int, default=3)
    parser.add_argument("--interval", type=int, default=10)
    parser.add_argument("--limit", type=int, default=10)
    parser.add_argument("--max-stake", type=float, default=5.0)
    parser.add_argument("--max-open", type=int, default=4)
    parser.add_argument("--reset", action="store_true")
    args = parser.parse_args()

    engine = LivePaperSimEngine(
        db_path=args.db,
        starting_bankroll_usd=args.bankroll,
        max_open_positions=args.max_open,
        max_stake_per_trade_usd=args.max_stake,
    )
    if args.reset:
        engine.reset(bankroll_usd=args.bankroll)

    for cycle in range(1, args.cycles + 1):
        print(f"=== Cycle {cycle}/{args.cycles} [PAPER LIVE SIM] ===")
        try:
            dashboard = asyncio.run(engine.run_cycle(limit=args.limit))
        except Exception as e:
            print(f"Cycle {cycle} error: {e}")
            traceback.print_exc()
            continue

        acc = dashboard["account"]
        open_positions = dashboard["open_positions"]
        recent_trades = dashboard["recent_trades"]
        tracked = dashboard["tracked_markets"]
        errors = dashboard.get("cycle_errors", [])

        if errors:
            for err in errors[:3]:
                print(f"  [WARN] {err}")

        print("Account Summary:")
        print(f"  Bankroll:       ${acc['starting_bankroll_usd']:,.2f}")
        print(f"  Cash:           ${acc['cash_usd']:,.2f}")
        print(f"  Deployed:       ${acc['deployed_usd']:,.2f}")
        print(f"  Equity:         ${acc['equity_usd']:,.2f}")
        print(f"  Realized PnL:   ${acc['realized_pnl_usd']:+,.2f}")
        print(f"  Unrealized PnL: ${acc['unrealized_pnl_usd']:+,.2f}")
        print(f"  Total Fees:     ${acc['total_fees_usd']:,.2f}")
        print(f"  Win Rate:       {acc['win_rate'] * 100:.1f}% ({acc['wins']}/{acc['total_closed_trades']} closed)")

        print("Open Positions:")
        if open_positions:
            for p in open_positions:
                q = str(p.get("question") or "")[:45]
                print(
                    f"  {p['market_id']:10s} | {q:45s} | {p['side']:3s} | "
                    f"sh={p['shares']:6.2f} entry={p['entry_price']:.4f} mark={p['mark_price']:.4f} "
                    f"pnl=${p['unrealized_pnl_usd']:+.2f}"
                )
        else:
            print("  (none)")

        print("Recent Trades:")
        if recent_trades:
            for t in recent_trades[-10:]:
                q = str(t.get("question") or "")[:40]
                print(
                    f"  {t['action']:11s} | {t['market_id']:10s} | {q:40s} | "
                    f"in={t['entry_price']:.4f} out={t['exit_price']:.4f} sh={t['shares']:5.2f} "
                    f"fee=${t['fee_usd']:.2f} pnl=${t['net_pnl_usd']:+.2f}"
                )
        else:
            print("  (none)")

        print(f"Tracked Live Markets ({len(tracked)}):")
        if tracked:
            print(f"  {'ID':10s} | {'Question':44s} | {'Domain':13s} | {'Bid':>6s} | {'Ask':>6s} | {'Mid':>6s} | {'AI%':>5s} | {'Act'}")
            for m in tracked[:12]:
                q = str(m.get("question") or "")[:44]
                ai_p = f"{m['ai_fair_prob']*100:4.0f}%" if m.get("ai_fair_prob") is not None else "    -"
                print(
                    f"  {m['market_id']:10s} | {q:44s} | {m['domain']:13s} | "
                    f"{m['best_bid']:6.3f} | {m['best_ask']:6.3f} | {m['mid_price']:6.3f} | "
                    f"{ai_p:>5s} | {m.get('ai_action') or 'HOLD'}"
                )
        else:
            print("  (none)")
        print()

        if cycle < args.cycles:
            time.sleep(args.interval)


if __name__ == "__main__":
    main()
