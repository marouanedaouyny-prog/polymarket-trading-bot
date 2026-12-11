from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


@dataclass
class TradeItem:
    trade_id: str
    time_str: str
    market: str
    side: str
    size: str
    pnl: float
    trade_type: str
    trail: str
    timestamp: float = 0.0


@dataclass
class BotSnapshot:
    mode: str = "PAPER"
    ws_connected: bool = True
    ws_latency_ms: int = 14
    starting_bankroll: float = 20.0
    total_equity: float = 20.0
    session_pnl: float = 0.0
    peak_pnl: float = 0.0
    max_drawdown_usd: float = 0.0
    drawdown_pct: float = 0.0
    daily_loss_limit: float = 5.0
    daily_loss_remaining: float = 5.0
    kelly_fraction: float = 0.125
    kelly_max: float = 0.250
    wins: int = 0
    losses: int = 0
    open_positions: int = 0
    fetched: int = 0
    vetted: int = 0
    cycle: int = 0
    elapsed_ms: float = 0.0
    agent_tasks: list[str] = field(
        default_factory=lambda: [
            "Orchestrating active markets",
            "Scanning CLOB orderbooks",
            "Monitoring 4-Bucket limits",
            "Standing by for vetted signal",
            "SQLite & ledger sync OK",
        ]
    )
    pnl_curve: list[float] = field(default_factory=list)
    trades: list[TradeItem] = field(default_factory=list)
    live_open_positions: list[TradeItem] = field(default_factory=list)
    scanner_telemetry: str = ""
    bandit_top: list[str] = field(default_factory=list)


class ReadOnlyBotAdapter:
    """Reads SQLite (data/trading.db) and shadow JSONL logs without schema changes."""

    def __init__(self, root: Path | None = None, demo: bool = False) -> None:
        self.root = root or Path.cwd()
        self.demo = demo
        self.db_path = self.root / "data" / "trading.db"
        self.ledger_path = self.root / "data" / "shadow" / "shadow_ledger.jsonl"
        self.trades_path = self.root / "data" / "shadow" / "trades_history.jsonl"
        self.brain_path = self.root / "data" / "shadow" / "brain_state.json"

    def load_snapshot(self) -> BotSnapshot:
        if self.demo:
            return self._demo_snapshot()

        snap = BotSnapshot()
        self._read_sqlite_trades(snap)
        self._read_shadow_ledger(snap)
        self._read_trades_history(snap)
        self._read_brain_state(snap)
        self._compute_risk_metrics(snap)
        return snap

    def _read_jsonl(self, path: Path, limit: int = 200) -> list[dict[str, Any]]:
        if not path.exists():
            return []
        rows: list[dict[str, Any]] = []
        try:
            with path.open("r", encoding="utf-8-sig", errors="replace") as f:
                lines = f.readlines()[-limit:]
            for line in lines:
                s = line.strip()
                if not s:
                    continue
                try:
                    obj = json.loads(s)
                    if isinstance(obj, dict):
                        rows.append(obj)
                except json.JSONDecodeError:
                    continue
        except OSError:
            return []
        return rows

    def _read_sqlite_trades(self, snap: BotSnapshot) -> None:
        if not self.db_path.exists():
            return
        try:
            conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, timeout=0.2)
            cur = conn.cursor()
            cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
            tables = {r[0] for r in cur.fetchall()}
            if "trades" in tables:
                cur.execute("SELECT * FROM trades ORDER BY rowid DESC LIMIT 30")
                cols = [d[0] for d in cur.description]
                for row in cur.fetchall():
                    rec = dict(zip(cols, row))
                    pnl = float(rec.get("realized_pnl") or rec.get("pnl") or 0.0)
                    ts = float(rec.get("timestamp") or 0.0)
                    t_str = (
                        datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%H:%M:%S")
                        if ts > 0
                        else "--:--:--"
                    )
                    t_type = "win" if pnl > 0 else ("loss" if pnl < 0 else "hedge")
                    snap.trades.append(
                        TradeItem(
                            trade_id=str(rec.get("id") or rec.get("market_id") or "?"),
                            time_str=t_str,
                            market=str(rec.get("question") or rec.get("market_id") or "POLY-MKT"),
                            side=f"{rec.get('side', 'YES')} @ {float(rec.get('entry_price') or 0.0):.2f}",
                            size=f"{float(rec.get('shares') or 0.0):.1f} sh",
                            pnl=pnl,
                            trade_type=t_type,
                            trail="LEAD -> RESEARCH -> RISK -> TRADER -> MONITOR (SQLite)",
                            timestamp=ts,
                        )
                    )
            conn.close()
        except sqlite3.Error:
            return

    def _read_shadow_ledger(self, snap: BotSnapshot) -> None:
        rows = self._read_jsonl(self.ledger_path, limit=150)
        for rec in rows:
            if rec.get("event") == "CYCLE_SNAPSHOT" or "stats" in rec:
                stats = rec.get("stats") or {}
                snap.cycle = int(stats.get("cycle") or rec.get("cycle") or snap.cycle)
                snap.elapsed_ms = float(stats.get("elapsed_ms") or rec.get("elapsed_ms") or snap.elapsed_ms)
                snap.fetched = int(stats.get("fetched") or 0)
                snap.vetted = int(stats.get("vetted") or 0)
                snap.open_positions = int(stats.get("open_positions") or rec.get("open_positions") or 0)
                eq = rec.get("total_equity") or rec.get("current_balance")
                if eq is not None and float(eq) > 0:
                    snap.total_equity = float(eq)
                else:
                    snap.total_equity = snap.starting_bankroll
                snap.session_pnl = snap.total_equity - snap.starting_bankroll
                snap.pnl_curve.append(snap.session_pnl)
                # Capture the latest scanner telemetry for the trade tape.
                snap.scanner_telemetry = (
                    f"[SCANNER] Cycle #{snap.cycle} · "
                    f"Fetched {snap.fetched} · "
                    f"Vetted {snap.vetted} · "
                    f"Filled {stats.get('filled', 0)}"
                )

    def _read_trades_history(self, snap: BotSnapshot) -> None:
        rows = self._read_jsonl(self.trades_path, limit=120)
        cycle_rows = self._read_jsonl(self.ledger_path, limit=8)
        cycle_rows = [
            r for r in cycle_rows if r.get("event") == "CYCLE_SNAPSHOT"
        ]

        parsed: list[TradeItem] = []
        open_by_market: dict[str, TradeItem] = {}
        wins, losses = 0, 0
        cum_pnl = 0.0
        curve: list[float] = []
        for idx, rec in enumerate(rows, start=1):
            ev = str(rec.get("event", "")).upper()
            pnl = float(rec.get("realized_pnl") or 0.0)
            ts = float(rec.get("timestamp") or 0.0)
            t_str = (
                datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%H:%M:%S")
                if ts > 0
                else "--:--:--"
            )
            market = str(rec.get("question") or rec.get("market_id") or "MKT")
            entry_px = float(rec.get("entry_price") or 0.0)
            shares = float(rec.get("shares") or 0.0)
            strat = rec.get("strategy") or "arbitrage"
            reason = rec.get("exit_reason") or ev

            item = TradeItem(
                trade_id=str(rec.get("market_id") or idx),
                time_str=t_str,
                market=market,
                side=f"{rec.get('side', 'YES')} @ {entry_px:.3f}",
                size=f"{shares:.1f} sh",
                pnl=pnl,
                trade_type="hedge",
                trail=f"LEAD -> RESEARCH ({strat}) -> RISK (4-Bucket) -> TRADER ({reason})",
                timestamp=ts,
            )

            if ev == "OPEN":
                open_by_market[market] = item
                snap.live_open_positions.append(item)
            elif ev == "CLOSE":
                # Remove the matching open position if present.
                open_by_market.pop(market, None)
                snap.live_open_positions = [
                    p for p in snap.live_open_positions if p.market != market
                ]
                if pnl > 0:
                    wins += 1
                    t_type = "win"
                elif pnl < 0:
                    losses += 1
                    t_type = "loss"
                else:
                    t_type = "hedge"
                item.trade_type = t_type
                cum_pnl += pnl
                curve.append(cum_pnl)
                parsed.append(item)

        # Prepend open positions at the top of the trade tape with [OPEN] tag.
        for pos in list(reversed(snap.live_open_positions)):
            pos_trade = TradeItem(
                trade_id=pos.trade_id,
                time_str=pos.time_str,
                market=pos.market,
                side=pos.side + "  [OPEN]",
                size=pos.size,
                pnl=0.0,  # live unrealized PnL (price not tracked in ledger)
                trade_type="open",
                trail=pos.trail + "  [live unrealized]",
                timestamp=pos.timestamp,
            )
            parsed.insert(0, pos_trade)

        if parsed:
            snap.trades = list(reversed(parsed[-30:]))
            snap.wins = wins
            snap.losses = losses
            if curve:
                snap.pnl_curve = curve
                snap.session_pnl = curve[-1]
                snap.total_equity = max(snap.starting_bankroll + snap.session_pnl, snap.starting_bankroll)
            else:
                snap.total_equity = snap.starting_bankroll

        # Always append live scanner heartbeat rows so TRADE TAPE streams live
        # cycle activity even when trades_history.jsonl has 0 rows.
        latest = cycle_rows[-1] if cycle_rows else None
        if latest:
            stats = latest.get("stats") or {}
            eq = latest.get("total_equity") or latest.get("current_balance") or snap.starting_bankroll
            ts = float(latest.get("timestamp") or 0.0)
            t_str = (
                datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%H:%M:%S")
                if ts > 0
                else "--:--:--"
            )
            snap.trades.append(
                TradeItem(
                    trade_id="scanner",
                    time_str=t_str,
                    market="LIVE SCANNER",
                    side=f"Cycle #{snap.cycle}",
                    size=f"Cash ${float(eq):,.2f}",
                    pnl=float(snap.session_pnl),
                    trade_type="scanner",
                    trail=(
                        f"[SCANNER] Cycle #{snap.cycle} · "
                        f"Fetched {snap.fetched} · Vetted {snap.vetted} · "
                        f"Filled {stats.get('filled', 0)} · Open {snap.open_positions} · "
                        f"Equity ${float(eq):,.2f}"
                    ),
                    timestamp=snap.elapsed_ms,
                )
            )

        snap.agent_tasks = [
            f"Orchestrating {snap.fetched} markets",
            f"Scoring {snap.vetted} CLOB books",
            f"Kelly {snap.kelly_fraction:.3f} | DD {snap.drawdown_pct:.1f}%",
            f"Open {snap.open_positions} | {snap.wins}W/{snap.losses}L",
            (
                "ENGINE STARTING..."
                if snap.cycle == 0
                else f"Cycle #{snap.cycle} | Vetted {snap.vetted} | Open {snap.open_positions}"
            ),
        ]

    def _read_brain_state(self, snap: BotSnapshot) -> None:
        if not self.brain_path.exists():
            return
        try:
            data = json.loads(self.brain_path.read_text(encoding="utf-8-sig"))
            if isinstance(data, dict) and data:
                scored = []
                for k, v in data.items():
                    if isinstance(v, dict):
                        a = float(v.get("alpha", 1.0))
                        b = float(v.get("beta", 1.0))
                        scored.append((a / (a + b), k))
                scored.sort(reverse=True)
                snap.bandit_top = [f"{name} ({score:.2f})" for score, name in scored[:3]]
        except (OSError, json.JSONDecodeError):
            return

    def _compute_risk_metrics(self, snap: BotSnapshot) -> None:
        if snap.pnl_curve:
            running_peak = 0.0
            max_dd = 0.0
            for val in snap.pnl_curve:
                running_peak = max(running_peak, val)
                max_dd = max(max_dd, running_peak - val)
            snap.peak_pnl = running_peak
            snap.max_drawdown_usd = max_dd
        current_loss = max(0.0, snap.starting_bankroll - snap.total_equity)
        snap.daily_loss_remaining = max(0.0, snap.daily_loss_limit - current_loss)
        snap.drawdown_pct = min(100.0, (current_loss / snap.daily_loss_limit) * 100.0)

    def _demo_snapshot(self) -> BotSnapshot:
        return BotSnapshot(
            mode="PAPER",
            ws_connected=True,
            ws_latency_ms=14,
            starting_bankroll=1000.0,
            total_equity=3847.50,
            session_pnl=2847.50,
            peak_pnl=3190.00,
            max_drawdown_usd=640.00,
            drawdown_pct=32.0,
            daily_loss_limit=2000.0,
            daily_loss_remaining=1360.0,
            kelly_fraction=0.184,
            kelly_max=0.250,
            wins=4,
            losses=1,
            open_positions=2,
            fetched=100,
            vetted=24,
            cycle=42,
            elapsed_ms=412.0,
            agent_tasks=[
                "Orchestrating 4 active",
                "Scoring 14 CLOB spreads",
                "Kelly 0.184 | DD 32.0%",
                "Filled YES @ 0.64 (400)",
                "SQLite sync 100ms | OK",
            ],
            pnl_curve=[120.0, 480.0, 310.0, 950.0, 1420.0, 1180.0, 2100.0, 2847.5],
            trades=[
                TradeItem("4092", "08:36:12", "US-FED-RATE-HOLD-DEC", "YES @ 0.64", "400 USDC", 142.80, "win", "LEAD -> RESEARCH (+4.2% edge) -> RISK (Kelly 0.184) -> TRADER (Filled)"),
                TradeItem("4091", "08:34:48", "BTC-105K-EOY-2026", "NO @ 0.41", "250 USDC", -58.40, "loss", "LEAD -> RESEARCH (momentum fade) -> RISK (DD 32%) -> TRADER (Stopped)"),
                TradeItem("4090", "08:31:05", "ETH-ETF-INFLOW-WK49", "YES @ 0.72", "300 USDC", 0.00, "hedge", "LEAD -> RISK (delta hedge) -> TRADER (Passive limit)"),
                TradeItem("4089", "08:28:19", "UK-CPI-BELOW-2.5", "YES @ 0.53", "500 USDC", 215.00, "win", "LEAD -> RESEARCH (macro surprise) -> RISK (Kelly 0.19) -> TRADER (Filled)"),
            ],
        )
