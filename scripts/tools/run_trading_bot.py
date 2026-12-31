#!/usr/bin/env python3
"""
Standalone CLI script to run the V3.0 Core Autonomous Quant Trading Bot (`QuantTradingBot`).
Supports arguments: --db, --bankroll, --cycles, --interval, --limit, --max-stake, --max-open, --min-edge, --reset.
"""
from __future__ import annotations

import argparse
import asyncio
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

# Ensure repo root is on sys.path
REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.trading.quant_bot import QuantTradingBot
from src.utils.logger import logger


async def main_async() -> None:
    parser = argparse.ArgumentParser(description="V3.0 Core Autonomous Quant Trading Bot CLI")
    parser.add_argument("--db", type=str, default="data/shadow/quant_bot.db", help="SQLite database path")
    parser.add_argument("--bankroll", type=float, default=40.0, help="Starting bankroll USD")
    parser.add_argument("--cycles", type=int, default=3, help="Number of cycles to run (0 = use duration)")
    parser.add_argument("--duration-hours", type=float, default=0.0, help="Duration in hours to run continuously (e.g. 24)")
    parser.add_argument("--interval", type=int, default=10, help="Seconds between cycles")
    parser.add_argument("--limit", type=int, default=10, help="Market limit")
    parser.add_argument("--max-stake", type=float, default=5.0, help="Max stake per trade USD")
    parser.add_argument("--max-open", type=int, default=4, help="Max open positions")
    parser.add_argument("--min-edge", type=float, default=0.035, help="Minimum net edge required")
    parser.add_argument("--profile", type=str, default="high_winrate", choices=["high_winrate", "balanced"], help="Trading profile")
    parser.add_argument("--log-file", type=str, default="data/shadow/quant_bot_24h.log", help="Log file path")
    parser.add_argument("--reset", action="store_true", help="Reset SQLite database before starting")

    args = parser.parse_args()

    db_path = Path(args.db)
    if args.reset and db_path.exists():
        db_path.unlink()
        print(f"[*] Reset database at {db_path}")

    # Setup rotating file handler for logging
    log_path = Path(args.log_file)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    from logging.handlers import RotatingFileHandler
    import logging
    file_handler = RotatingFileHandler(str(log_path), maxBytes=5*1024*1024, backupCount=3)
    file_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    file_handler.setLevel(logging.INFO)
    logger.addHandler(file_handler)
    logger.setLevel(logging.INFO)

    bot = QuantTradingBot(
        db_path=str(db_path),
        bankroll_usd=args.bankroll,
        max_open_positions=args.max_open,
        max_stake_usd=args.max_stake,
        min_edge=args.min_edge,
        profile=args.profile,
    )

    print(f"=== V3.0 QUANT TRADING BOT INITIALIZED ({args.profile.upper()}) ===")
    print(f"DB: {args.db} | Bankroll: ${args.bankroll:.2f} | Max Stake: ${args.max_stake:.2f} | Min Edge: {args.min_edge} | Log: {args.log_file}")

    start_wall = time.time()
    duration_sec = args.duration_hours * 3600.0 if args.duration_hours > 0 else 0.0
    cycle = 0
    consecutive_errors = 0
    start_dt = datetime.now(timezone.utc)
    errors_recovered = 0

    try:
        while True:
            now_wall = time.time()
            if duration_sec > 0 and (now_wall - start_wall) >= duration_sec:
                print(f"\n[*] Reached duration deadline of {args.duration_hours} hours. Stopping cleanly.")
                break
            if duration_sec == 0 and cycle >= args.cycles:
                break

            cycle += 1
            elapsed_s = int(now_wall - start_wall)
            elapsed_str = f"{elapsed_s // 3600}h {elapsed_s % 3600 // 60:02d}m {elapsed_s % 60:02d}s"
            print(f"\n--- Running Cycle {cycle} (Elapsed: {elapsed_str}) at {datetime.now(timezone.utc).strftime('%H:%M:%S UTC')} ---")

            try:
                state = await bot.run_cycle(limit=args.limit)
                consecutive_errors = 0  # reset backoff on success
            except Exception as e:
                import traceback
                consecutive_errors += 1
                logger.error(f"Cycle {cycle} exception recovered: {e}")
                logger.error(traceback.format_exc())
                print(f"[!] Cycle {cycle} exception recovered: {e}")
                backoff = min(60, args.interval * (2 ** min(consecutive_errors, 5)))
                print(f"[!] Backing off for {backoff}s due to transient error...")
                await asyncio.sleep(backoff)
                continue

            risk_status = state.get("risk_status", {})
            print(f"Risk Gate Status: {'PASS' if risk_status.get('ok') else 'HALTED'} ({risk_status.get('reason')})")

            ss = state.get("scan_stats", {}) or {}
            top_skips = dict(sorted(ss.get("skip_reasons", {}).items(), key=lambda kv: -kv[1])[:5])
            print(
                f"Scan Stats: markets_fetched={ss.get('markets_fetched', 0)} "
                f"crypto={ss.get('crypto_markets', 0)} event={ss.get('event_markets', 0)} "
                f"books_ok={ss.get('books_ok', 0)} binance={ss.get('binance_assets_ok', 0)} "
                f"TopSkips={top_skips}"
            )
            logger.info(
                f"Cycle {cycle} | Scanned={ss.get('markets_fetched', 0)} "
                f"(crypto={ss.get('crypto_markets', 0)}, event={ss.get('event_markets', 0)}, "
                f"books={ss.get('books_ok', 0)}, binance={ss.get('binance_assets_ok', 0)}) "
                f"| Signals={len(state.get('signals', []))} | Trades={len(state.get('cycle_trades', []))} "
                f"| Equity=${float(state.get('account', {}).get('equity_usd', 0.0)):.2f} | TopSkips={top_skips}"
            )

            acc = state.get("account", {})
            print(f"Account Summary:")
            print(f"  Bankroll (Starting): ${acc.get('starting_bankroll_usd', args.bankroll):.2f}")
            print(f"  Cash USD:            ${acc.get('cash_usd', args.bankroll):.2f}")
            print(f"  Equity USD:          ${acc.get('equity_usd', args.bankroll):.2f}")
            print(f"  Realized PnL:        ${acc.get('realized_pnl_usd', 0.0):.2f}")
            print(f"  Unrealized PnL:      ${acc.get('unrealized_pnl_usd', 0.0):.2f}")
            print(f"  Open Positions:      {len(state.get('open_positions', []))}")
            print(f"  Closed Trades:       {acc.get('total_closed_trades', 0)}")
            print(f"  Win Rate:            {acc.get('win_rate', 0.0)*100.0:.1f}%")

            signals = state.get("signals", [])
            print(f"Quant Signals Evaluated ({len(signals)}):")
            if signals:
                for s in signals[:10]:
                    q_trunc = (s.get("question") or "")[:40]
                    print(f"  [{s.get('strategy')}] {s.get('action')} | ID: {s.get('market_id', '')[:8]}... | Fair%: {s.get('fair_prob', 0):.3f} | Ask: {s.get('price', 0):.3f} | Edge: {s.get('edge', 0):.3f} | {q_trunc}")
            else:
                print("  (No signals met criteria or risk gates halted entries)")

            trades = state.get("cycle_trades", [])
            if trades:
                print(f"Cycle Trades Executed ({len(trades)}):")
                for t in trades:
                    print(f"  ID: {t.get('trade_id')} | Action: {t.get('action')} | Stake: ${t.get('stake'):.2f} @ {t.get('price', 0):.3f}")

            open_positions = state.get("open_positions", [])
            print(f"Open Positions: {len(open_positions)}")
            for p in open_positions:
                print(f"  {p.get('market_id')} | {p.get('question', '')[:40]} | side={p.get('side')} entry=${p.get('entry_price', 0):.3f}")

            recent_trades = state.get("recent_trades", [])
            print(f"Recent Trades ({len(recent_trades)}):")
            for t in recent_trades:
                print(f"  {t.get('trade_id')} | {t.get('action')} | PnL: {t.get('net_pnl_usd', 0.0):+.2f} | Reason: {str(t.get('reason', ''))[:60]}")

            if (duration_sec == 0 and cycle < args.cycles) or duration_sec > 0:
                await asyncio.sleep(args.interval)

    except (KeyboardInterrupt, asyncio.CancelledError):
        print("\n[*] Received shutdown signal. Printing final session summary...")

    # Final Session Summary
    end_wall = time.time()
    runtime_sec = int(end_wall - start_wall)
    runtime_str = f"{runtime_sec // 3600}h {runtime_sec % 3600 // 60:02d}m {runtime_sec % 60:02d}s"
    final_state = bot.engine.get_dashboard_state()
    f_acc = final_state.get("account", {})
    start_br = f_acc.get("starting_bankroll_usd", args.bankroll)
    final_eq = f_acc.get("equity_usd", start_br)
    realized_pnl = f_acc.get("realized_pnl_usd", 0.0)
    win_rate = f_acc.get("win_rate", 0.0) * 100.0
    total_closed = f_acc.get("total_closed_trades", 0)

    print("\n" + "=" * 60)
    print(" V3.0 QUANT TRADING BOT — FINAL SESSION SUMMARY")
    print("=" * 60)
    print(f" Profile:              {args.profile.upper()}")
    print(f" Total Runtime:        {runtime_str}")
    print(f" Cycles Executed:      {cycle}")
    print(f" Errors Recovered:     {errors_recovered}")
    print(f" Starting Bankroll:    ${start_br:.2f}")
    print(f" Ending Equity:        ${final_eq:.2f}")
    print(f" Realized PnL:         ${realized_pnl:+.2f}")
    print(f" Total Closed Trades:  {total_closed}")
    print(f" Win Rate:             {win_rate:.1f}%")
    print("=" * 60)



def main() -> None:
    asyncio.run(main_async())


if __name__ == "__main__":
    main()
