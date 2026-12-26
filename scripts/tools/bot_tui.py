#!/usr/bin/env python3
"""
V3.0 Phase 3 — Live Real-Time Terminal UI (TUI) for the Autonomous Quant Trading Bot.
Standalone executable built on rich.live.Live + Layout / Panel / Table.
ASCII-only output so it never crashes with UnicodeEncodeError on cp1252 terminals.
Strictly paper/dry-run: zero real orders, zero clob_adapter.
"""
from __future__ import annotations

import argparse
import asyncio
import sys
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from rich.console import Console
from rich.layout import Layout
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from src.trading.quant_bot import QuantTradingBot

BOT_NAME = "POLYMARKET QUANT BOT"
HEADER_BADGE = "PAPER MODE - ZERO REAL ORDERS"


def _trunc(text: Any, limit: int = 42) -> str:
    s = str(text or "")
    return s[:limit] + "..." if len(s) > limit else s


def _f(value: Any, spec: str = ".3f") -> str:
    try:
        return f"{float(value):{spec}}"
    except (TypeError, ValueError):
        return str(value or "")


def _usd(value: Any, spec: str = "+.2f") -> str:
    return _f(value, spec)


def _pnl_style(value: float) -> str:
    return "green" if value >= 0 else "red"


def build_dashboard_renderable(state: Dict[str, Any], cycle: int, interval: int, last_utc: str) -> Layout:
    """Pure render function: builds a rich Layout dashboard from a state dict.

    Unit-testable without a TTY: render via Console(record=True, width=200).
    """
    acc = state.get("account", {}) or {}
    open_positions: List[dict] = state.get("open_positions", []) or []
    signals: List[dict] = state.get("signals", []) or []
    recent_trades: List[dict] = state.get("recent_trades", []) or []
    risk: Dict[str, Any] = state.get("risk_status", {}) or {}

    # ---- Header Bar ----
    risk_ok = bool(risk.get("ok"))
    badge = Text("PASS", style="bold green") if risk_ok else Text("HALTED", style="bold red")
    reason = str(risk.get("reason", "") or "")
    if not risk_ok and "DRAWDOWN" in reason:
        try:
            starting = float(acc.get("starting_bankroll_usd", 40.0))
            equity = float(acc.get("equity_usd", starting))
            reason += f" [Drawdown {(starting - equity) / starting * 100:.1f}%]"
        except Exception:
            pass
    header_text = Text.assemble(
        (f"{BOT_NAME} [{HEADER_BADGE}]  ", "bold"),
        (f"Cycle {cycle}  ", "bold cyan"),
        (f"Refresh {last_utc}  Interval {interval}s  ", "dim"),
        ("Risk Gate: ", "dim"),
        badge,
        (f" {reason}", "red" if not risk_ok else "green"),
    )
    header = Panel(header_text, padding=(0, 1))

    # ---- Account KPI Strip ----
    kpi = Table( show_header=False, show_edge=False, pad_edge=False, expand=True)
    for _ in range(8):
        kpi.add_column(justify="center")
    realized = float(acc.get("realized_pnl_usd", 0.0) or 0.0)
    unreal = float(acc.get("unrealized_pnl_usd", 0.0) or 0.0)
    wins = int(acc.get("wins", 0) or 0)
    total_closed = int(acc.get("total_closed_trades", 0) or 0)
    kpi.add_row(
        f"[b]Bankroll[/b] ${_f(acc.get('starting_bankroll_usd', 0.0), '.2f')}",
        f"[b]Cash[/b] ${_f(acc.get('cash_usd', 0.0), '.2f')}",
        f"[b]Deployed[/b] ${_f(acc.get('deployed_usd', 0.0), '.2f')}",
        f"[b]Equity[/b] ${_f(acc.get('equity_usd', 0.0), '.2f')}",
        f"[b]Realized[/b] [{_pnl_style(realized)}]{_usd(realized)}[/{_pnl_style(realized)}]",
        f"[b]Unrealized[/b] [{_pnl_style(unreal)}]{_usd(unreal)}[/{_pnl_style(unreal)}]",
        f"[b]Fees[/b] ${_f(acc.get('total_fees_usd', 0.0), '.2f')}",
        f"[b]WinRate[/b] {_f(float(acc.get('win_rate', 0.0) or 0.0) * 100.0, '.1f')}% ({wins}/{total_closed})",
    )
    kpi_panel = Panel(kpi,  padding=(0, 1))

    # ---- Left Panel: Open Positions ----
    pos_table = Table( show_header=True, show_edge=False, pad_edge=False)
    pos_table.add_column("Market ID")
    pos_table.add_column("Question")
    pos_table.add_column("Side")
    pos_table.add_column("Strategy")
    pos_table.add_column("Shares")
    pos_table.add_column("Entry")
    pos_table.add_column("Mark")
    pos_table.add_column("PnL $")
    pos_table.add_column("PnL %")
    for p in open_positions[:10]:
        entry = float(p.get("entry_price", 0.0) or 0.0)
        shares = float(p.get("shares", 0.0) or 0.0)
        mark = float(p.get("mark_price", 0.0) or 0.0)
        upnl = shares * (mark - entry)
        pct = (upnl / entry * 100.0) if entry else 0.0
        side = str(p.get("side", "") or "")
        pos_table.add_row(
            _trunc(p.get("market_id", ""), 14),
            _trunc(p.get("question", ""), 30),
            Text(side, style="bold" + (" green" if side == "YES" else " yellow")),
            _trunc(p.get("strategy_id", "") or p.get("strategy", ""), 12),
            _f(shares, ".2f"),
            _f(entry),
            _f(mark),
            Text(_usd(upnl), style=_pnl_style(upnl)),
            Text(_f(pct, "+.1f") + "%", style=_pnl_style(pct)),
        )
    if not open_positions:
        pos_table.add_row(Text("(no open positions)", style="dim"))
    left_panel = Panel(pos_table, title="[b]Open Positions[/b]", border_style="cyan",  padding=(0, 1))

    # ---- Right Panel: Live Quant Signals (actionable first) ----
    sig_table = Table( show_header=True, show_edge=False, pad_edge=False)
    sig_table.add_column("Strategy")
    sig_table.add_column("Action")
    sig_table.add_column("Fair%")
    sig_table.add_column("Ask")
    sig_table.add_column("Edge%")
    sig_table.add_column("Question")
    sig_table.add_column("Reason")
    actionable = [s for s in signals if s.get("action") in ("BUY_YES", "BUY_NO")]
    holds = [s for s in signals if s.get("action") not in ("BUY_YES", "BUY_NO")]
    for s in (actionable + holds)[:10]:
        action = str(s.get("action", "HOLD") or "HOLD")
        style = "bold green" if action.startswith("BUY") else "dim"
        sig_table.add_row(
            _trunc(s.get("strategy", ""), 12),
            Text(action, style=style),
            _f(float(s.get("fair_prob", 0.0) or 0.0) * 100.0, ".1f"),
            _f(s.get("price", 0.0)),
            _f(float(s.get("edge", 0.0) or 0.0) * 100.0, "+.1f"),
            _trunc(s.get("question", ""), 24),
            _trunc(s.get("reason", ""), 22),
        )
    if not signals:
        sig_table.add_row(Text("(no live signals)", style="dim"))
    right_panel = Panel(sig_table, title="[b]Live Quant Signals[/b]", border_style="magenta",  padding=(0, 1))

    # ---- Bottom Panel: Recent Trade Tape (last 10) ----
    tape_table = Table( show_header=True, show_edge=False, pad_edge=False)
    tape_table.add_column("UTC")
    tape_table.add_column("Action")
    tape_table.add_column("Market / Question")
    tape_table.add_column("Entry -> Exit")
    tape_table.add_column("Shares")
    tape_table.add_column("Fee")
    tape_table.add_column("Net PnL")
    tape_table.add_column("Reason")
    for t in (recent_trades or [])[-10:]:
        ts = str(t.get("ts_utc", "") or "")
        ts_short = ts[11:19] if "T" in ts else ts[:19]
        pnl = float(t.get("net_pnl_usd", 0.0) or 0.0)
        tape_table.add_row(
            ts_short,
            Text(_trunc(t.get("action", ""), 12), style="green" if "WIN" in str(t.get("action", "")) else ("red" if "LOSS" in str(t.get("action", "")) else "")),
            _trunc(f"{t.get('market_id', '')} {t.get('question', '')}", 26),
            f"{_f(t.get('entry_price', 0.0))} -> {_f(t.get('exit_price', 0.0))}",
            _f(t.get("shares", 0.0), ".2f"),
            _f(t.get("fee_usd", 0.0), ".2f"),
            Text(_usd(pnl), style=_pnl_style(pnl)),
            _trunc(t.get("reason", ""), 22),
        )
    if not recent_trades:
        tape_table.add_row(Text("(no trades yet)", style="dim"))
    tape_panel = Panel(tape_table, title="[b]Recent Trade Tape (Last 10)[/b]", border_style="green",  padding=(0, 1))

    # ---- Assemble Layout ----
    layout = Layout()
    layout.split_column(
        Layout(name="header", size=3),
        Layout(name="kpi", size=3),
        Layout(name="main", ratio=2),
        Layout(name="tape", ratio=1),
    )
    layout["main"].split_row(Layout(name="left", ratio=3), Layout(name="right", ratio=2))
    layout["header"].update(header)
    layout["kpi"].update(kpi_panel)
    layout["main"]["left"].update(left_panel)
    layout["main"]["right"].update(right_panel)
    layout["tape"].update(tape_panel)
    return layout


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")


async def run_tui(args: argparse.Namespace) -> None:
    db_path = Path(args.db)
    if args.reset and db_path.exists():
        db_path.unlink()
        print(f"[*] Reset database at {db_path}")

    bot = QuantTradingBot(
        db_path=str(db_path),
        bankroll_usd=args.bankroll,
        max_open_positions=args.max_open,
        max_stake_usd=args.max_stake,
        min_edge=args.min_edge,
    )

    from rich.live import Live

    cycle = 0
    infinite = args.cycles <= 0
    with Live(console=Console(), refresh_per_second=4, screen=True) as live:
        live.update(build_dashboard_renderable(bot.engine.get_dashboard_state(), 0, args.interval, utc_now_iso()))
        while infinite or cycle < args.cycles:
            try:
                state = await bot.run_cycle(limit=args.limit)
            except KeyboardInterrupt:
                raise
            except Exception:
                traceback.print_exc()
                await asyncio.sleep(args.interval)
                continue
            cycle += 1
            live.update(build_dashboard_renderable(state, cycle, args.interval, utc_now_iso()))
            if not infinite and cycle >= args.cycles:
                break
            await asyncio.sleep(args.interval)


def main() -> None:
    parser = argparse.ArgumentParser(description="V3.0 Quant Bot Live Terminal UI (paper mode)")
    parser.add_argument("--db", type=str, default="data/shadow/quant_bot.db")
    parser.add_argument("--bankroll", type=float, default=40.0)
    parser.add_argument("--interval", type=int, default=8)
    parser.add_argument("--limit", type=int, default=10)
    parser.add_argument("--max-stake", type=float, default=5.0)
    parser.add_argument("--max-open", type=int, default=4)
    parser.add_argument("--min-edge", type=float, default=0.035)
    parser.add_argument("--cycles", type=int, default=0, help="0 = infinite live loop until Ctrl+C")
    parser.add_argument("--reset", action="store_true")
    args = parser.parse_args()
    try:
        asyncio.run(run_tui(args))
    except KeyboardInterrupt:
        pass
    print("=== QUANT BOT TUI SHUTDOWN COMPLETE ===")


if __name__ == "__main__":
    main()
