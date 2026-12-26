#!/usr/bin/env python3
"""
Standalone read-only CLI script to inspect current account KPIs, strategy breakdown, open positions,
and recent closed trades for the V3.0 Quant Trading Bot SQLite DB.
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

def main() -> None:
    parser = argparse.ArgumentParser(description="V3.0 Quant Bot Read-Only Status & 24h Report")
    parser.add_argument("--db", type=str, default="data/shadow/quant_bot.db", help="SQLite database path")
    args = parser.parse_args()

    db_path = Path(args.db)
    if not db_path.exists():
        print(f"[!] Database not found at {db_path}")
        sys.exit(1)

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row

    print("=" * 60)
    print(f" POLYMARKET QUANT BOT 24H REPORT — DB: {db_path}")
    print("=" * 60)

    # 1. Account KPIs
    acc = conn.execute("SELECT * FROM sim_account WHERE id = 1").fetchone()
    if acc:
        acc_d = dict(acc)
        print("\n--- ACCOUNT KPIS ---")
        print(f"Starting Bankroll: ${acc_d.get('starting_bankroll_usd', 0.0):.2f}")
        print(f"Cash USD:          ${acc_d.get('cash_usd', 0.0):.2f}")
        print(f"Realized PnL:      ${acc_d.get('realized_pnl_usd', 0.0):.2f}")
        print(f"Total Fees:        ${acc_d.get('total_fees_usd', 0.0):.2f}")

    # 2. Closed Trades & Win Rate / Profit Factor
    trades = conn.execute("SELECT * FROM sim_trades ORDER BY ts_utc DESC").fetchall()
    closed = [dict(t) for t in trades if t["action"] in ("SELL_EXIT", "SETTLE_WIN", "SETTLE_LOSS")]
    wins = [t for t in closed if float(t["net_pnl_usd"]) > 0.0]
    losses = [t for t in closed if float(t["net_pnl_usd"]) <= 0.0]
    total_closed = len(closed)
    win_rate = (len(wins) / total_closed * 100.0) if total_closed > 0 else 0.0
    gross_profit = sum(float(t["net_pnl_usd"]) for t in wins)
    gross_loss = abs(sum(float(t["net_pnl_usd"]) for t in losses))
    profit_factor = (gross_profit / gross_loss) if gross_loss > 0 else (999.0 if gross_profit > 0 else 0.0)

    print("\n--- PERFORMANCE METRICS ---")
    print(f"Total Closed Trades: {total_closed}")
    print(f"Wins / Losses:       {len(wins)} / {len(losses)}")
    print(f"Win Rate:            {win_rate:.1f}%")
    print(f"Profit Factor:       {profit_factor:.2f}")

    # 3. Strategy Breakdown
    strat_stats = {}
    for t in closed:
        s_id = t["strategy_id"] or "unknown"
        st = strat_stats.setdefault(s_id, {"count": 0, "pnl": 0.0, "wins": 0})
        st["count"] += 1
        st["pnl"] += float(t["net_pnl_usd"])
        if float(t["net_pnl_usd"]) > 0:
            st["wins"] += 1

    print("\n--- BREAKDOWN BY STRATEGY ---")
    if strat_stats:
        for s_id, st in strat_stats.items():
            wr = (st["wins"] / st["count"] * 100.0) if st["count"] > 0 else 0.0
            print(f"  [Strategy: {s_id}] Trades: {st['count']} | WinRate: {wr:.1f}% | Net PnL: ${st['pnl']:+.2f}")
    else:
        print("  (No closed trades by strategy yet)")

    # 4. Open Positions
    open_pos = conn.execute("SELECT * FROM sim_positions WHERE status = 'OPEN'").fetchall()
    print(f"\n--- OPEN POSITIONS ({len(open_pos)}) ---")
    if open_pos:
        for p in open_pos:
            print(f"  [{p['market_id'][:10]}...] {p['question'][:45]} | side={p['side']} entry=${p['entry_price']:.3f} shares={p['shares']:.2f}")
    else:
        print("  (No open positions)")

    # 5. Last 15 Closed Trades
    print(f"\n--- LAST 15 CLOSED TRADES ---")
    if closed:
        for t in closed[:15]:
            ts = t["ts_utc"][:19] if t["ts_utc"] else ""
            print(f"  {ts} | {t['action']} | {t['question'][:35]} | PnL: ${float(t['net_pnl_usd']):+.2f} | Reason: {t['reason']}")
    else:
        print("  (No closed trades)")

    print("=" * 60)
    conn.close()

if __name__ == "__main__":
    main()
