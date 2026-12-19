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
    starting_bankroll: float = 40.0
    total_equity: float = 40.0
    session_pnl: float = 0.0
    peak_pnl: float = 0.0
    max_drawdown_usd: float = 0.0
    drawdown_pct: float = 0.0
    daily_loss_limit: float = 10.0
    daily_loss_remaining: float = 10.0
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
    shared_portfolio_view: dict[str, Any] = field(
        default_factory=lambda: {
            "total_equity": 40.0,
            "available_capital": 10.0,
            "protected_reserve": 30.0,
            "deployed_capital": 0.0,
            "open_position_count": 0,
            "max_open_positions": 1,
            "realized_pnl": 0.0,
            "unrealized_pnl": 0.0,
            "todays_pnl": 0.0,
            "feed_health": "OPTIMAL",
            "risk_alerts": [],
        }
    )
    tournament_strategies_view: list[dict[str, Any]] = field(
        default_factory=lambda: [
            {
                "strategy_id": "momentum",
                "label": "momentum [COUNTERFACTUAL — DO NOT SUM]",
                "status": "active",
                "roi_pct": 0.0,
                "realized_pnl": 0.0,
                "ev_per_trade": 0.0,
                "fees_and_slippage": 0.0,
                "fill_rate": 1.0,
                "recent_signals": [],
                "rejected_opportunities": [],
            }
        ]
    )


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

    def _fmt_time(self, ts: float) -> str:
        if ts > 0:
            try:
                return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%H:%M:%S")
            except (OverflowError, OSError, ValueError):
                return "--:--:--"
        return "--:--:--"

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
                    t_type = "win" if pnl > 0 else ("loss" if pnl < 0 else "hedge")
                    snap.trades.append(
                        TradeItem(
                            trade_id=str(rec.get("id") or rec.get("market_id") or "?"),
                            time_str=self._fmt_time(ts),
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
                if rec.get("starting_bankroll") is not None:
                    snap.starting_bankroll = float(rec["starting_bankroll"])
                stats = rec.get("stats") or {}
                snap.cycle = int(stats.get("cycle") or rec.get("cycle") or snap.cycle)
                snap.elapsed_ms = float(stats.get("elapsed_ms") or rec.get("elapsed_ms") or snap.elapsed_ms)
                snap.fetched = int(stats.get("fetched") or 0)
                snap.vetted = int(stats.get("vetted") or 0)
                snap.open_positions = int(stats.get("open_positions") or rec.get("open_positions") or 0)
                eq = rec.get("total_equity")
                if eq is None:
                    eq = rec.get("current_balance")
                if eq is not None:
                    snap.total_equity = float(eq)
                    snap.session_pnl = snap.total_equity - snap.starting_bankroll
                    snap.pnl_curve.append(snap.session_pnl)
                snap.scanner_telemetry = (
                    f"[SCANNER] Cycle #{snap.cycle} | "
                    f"Fetched {snap.fetched} | "
                    f"Vetted {snap.vetted} | "
                    f"Filled {stats.get('filled', 0)}"
                )

    def _read_trades_history(self, snap: BotSnapshot) -> None:
        rows = self._read_jsonl(self.trades_path, limit=200)
        cycle_rows = [
            r for r in self._read_jsonl(self.ledger_path, limit=10)
            if r.get("event") == "CYCLE_SNAPSHOT"
        ]
        latest = cycle_rows[-1] if cycle_rows else None
        live_active = latest.get("active_position") if isinstance(latest, dict) else None

        open_by_key: dict[str, dict[str, Any]] = {}
        closed_items: list[TradeItem] = []
        wins, losses = 0, 0
        cum_pnl = 0.0
        closed_curve: list[float] = []

        for idx, rec in enumerate(rows, start=1):
            ev = str(rec.get("event", "")).upper()
            status = str(rec.get("status", "")).upper()
            ts = float(rec.get("timestamp") or 0.0)
            key = str(rec.get("order_id") or rec.get("market_id") or idx)
            market_raw = str(rec.get("question") or rec.get("market_id") or "MKT")
            side_label = str(rec.get("side") or "YES").upper()
            entry_px = float(rec.get("entry_price") or rec.get("entry_ask") or 0.0)
            shares = float(rec.get("shares") or 0.0)
            stake = float(rec.get("stake") or (entry_px * shares))

            is_open = ev in ("OPEN", "TRADE_OPENED") or (not ev and status == "OPEN")
            is_close = ev in ("CLOSE", "TRADE_CLOSED") or status in ("WIN", "LOSS")

            if is_open and not is_close:
                open_by_key[key] = rec
            elif is_close:
                open_by_key.pop(key, None)
                # Also pop any open entry for the same market_id if order_id wasn't present
                mid = str(rec.get("market_id") or "")
                if mid:
                    for k in [k for k, v in open_by_key.items() if str(v.get("market_id") or "") == mid]:
                        open_by_key.pop(k, None)

                raw_pnl = rec.get("realized_pnl")
                if raw_pnl is None:
                    raw_pnl = rec.get("pnl")
                pnl = float(raw_pnl or 0.0)
                exit_px = float(rec.get("exit_price") or rec.get("current_price") or entry_px)
                reason = str(rec.get("exit_reason") or status or "CLOSED")

                if pnl > 0 or status == "WIN":
                    wins += 1
                    t_type = "win"
                    tag = "[WIN]"
                elif pnl < 0 or status == "LOSS":
                    losses += 1
                    t_type = "loss"
                    tag = "[LOSS]"
                else:
                    t_type = "hedge"
                    tag = "[EVEN]"

                cum_pnl += pnl
                closed_curve.append(cum_pnl)
                closed_items.append(
                    TradeItem(
                        trade_id=key,
                        time_str=self._fmt_time(ts),
                        market=f"{tag} {market_raw}",
                        side=f"{side_label} {entry_px:.2f}->{exit_px:.2f}",
                        size=f"${stake:.2f}",
                        pnl=pnl,
                        trade_type=t_type,
                        trail=(
                            f"CLOSED ({reason}) | {side_label} {market_raw} | "
                            f"Ask {entry_px:.3f} -> Bid {exit_px:.3f} | "
                            f"Stake ${stake:.2f} ({shares:.2f} sh) | Realized {pnl:+.4f}"
                        ),
                        timestamp=ts,
                    )
                )

        # Build live pinned items (prefer live mark-to-market from latest CYCLE_SNAPSHOT)
        live_list = latest.get("open_positions_list") if isinstance(latest, dict) else None
        pinned_records: list[dict[str, Any]] = []
        if isinstance(live_list, list) and live_list:
            pinned_records.extend([x for x in live_list if isinstance(x, dict)])
        elif isinstance(live_active, dict) and live_active:
            pinned_records.append(live_active)
        elif open_by_key:
            pinned_records.extend(open_by_key.values())

        pinned_items: list[TradeItem] = []
        snap.live_open_positions = []
        for pos in pinned_records:
            ts = float(pos.get("timestamp") or 0.0)
            market_raw = str(pos.get("question") or pos.get("market_id") or "MKT")
            side_label = str(pos.get("side") or "YES").upper()
            asset_tag = str(pos.get("asset") or "CRYPTO").upper()
            entry_px = float(pos.get("entry_price") or pos.get("entry_ask") or 0.0)
            # Executable exit valuation: mark long unrealized P&L to Bid price (not midpoint) with safe fallback
            live_px = float(pos.get("current_price") or pos.get("live_bid") or pos.get("best_bid") or entry_px)
            shares = float(pos.get("shares") or 0.0)
            stake = float(pos.get("stake") or (entry_px * shares))
            un_pnl = float(pos.get("unrealized_pnl") if pos.get("unrealized_pnl") is not None else (pos.get("pnl") or 0.0))
            pct_val = pos.get("pct_change")
            if pct_val is None:
                pct_val = (((live_px - entry_px) / entry_px) * 100.0) if entry_px > 0 else 0.0
            pct_f = float(pct_val)
            rel_str = str(pos.get("price_rel") or ("ABOVE" if live_px > entry_px else ("BELOW" if live_px < entry_px else "AT")))
            tok = str(pos.get("token_id") or "")[:8]

            item = TradeItem(
                trade_id=str(pos.get("order_id") or pos.get("market_id") or "OPEN"),
                time_str=self._fmt_time(ts),
                market=f"[PINNED {asset_tag}/{side_label}] {market_raw}",
                side=f"{entry_px:.2f}->{live_px:.2f} {pct_f:+.1f}% {rel_str}",
                size=f"${stake:.2f}",
                pnl=un_pnl,
                trade_type="loss" if un_pnl < -1e-6 else ("win" if un_pnl > 1e-6 else "open"),
                trail=(
                    f"[PINNED LIVE] [{asset_tag}/{side_label}] {market_raw} | "
                    f"Ask {entry_px:.3f} -> Bid {live_px:.3f} ({pct_f:+.2f}% {rel_str}) | "
                    f"Stake ${stake:.2f} ({shares:.2f} sh) | Live P&L {un_pnl:+.4f} | tok={tok}"
                ),
                timestamp=ts,
            )
            snap.live_open_positions.append(item)
            pinned_items.append(item)

        snap.wins = wins
        snap.losses = losses

        # Order: PINNED open positions at VERY TOP, then newest closed trades
        tape: list[TradeItem] = list(pinned_items) + list(reversed(closed_items[-25:]))

        # Append live scanner heartbeat at bottom
        if latest:
            stats = latest.get("stats") or {}
            cash_val = latest.get("cash")
            if cash_val is None:
                cash_val = latest.get("current_balance")
            if cash_val is None:
                cash_val = snap.total_equity
            eq_val = latest.get("total_equity") or cash_val
            ts = float(latest.get("timestamp") or 0.0)
            tape.append(
                TradeItem(
                    trade_id="scanner",
                    time_str=self._fmt_time(ts),
                    market="LIVE SCANNER",
                    side=f"Cycle #{snap.cycle}",
                    size=f"Cash ${float(cash_val):,.2f}",
                    pnl=float(snap.session_pnl),
                    trade_type="scanner",
                    trail=(
                        f"[SCANNER] Cycle #{snap.cycle} | "
                        f"Fetched {snap.fetched} | Vetted {snap.vetted} | "
                        f"Open {snap.open_positions} | Cash ${float(cash_val):,.2f} | Equity ${float(eq_val):,.2f}"
                    ),
                    timestamp=snap.elapsed_ms,
                )
            )

        if tape:
            snap.trades = tape

        if not snap.pnl_curve and closed_curve:
            snap.pnl_curve = closed_curve
            snap.session_pnl = closed_curve[-1]
            snap.total_equity = snap.starting_bankroll + snap.session_pnl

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
            starting_bankroll=40.0,
            total_equity=42.85,
            session_pnl=2.85,
            peak_pnl=3.19,
            max_drawdown_usd=0.64,
            drawdown_pct=6.4,
            daily_loss_limit=10.0,
            daily_loss_remaining=9.36,
            kelly_fraction=0.184,
            kelly_max=0.250,
            wins=4,
            losses=1,
            open_positions=1,
            fetched=100,
            vetted=20,
            cycle=42,
            elapsed_ms=412.0,
            agent_tasks=[
                "Orchestrating 100 markets",
                "Scoring 20 CLOB spreads",
                "Kelly 0.184 | DD 6.4%",
                "Open 1 | 4W/1L",
                "Cycle #42 | Vetted 20 | Open 1",
            ],
            pnl_curve=[0.12, 0.48, 0.31, 0.95, 1.42, 1.18, 2.10, 2.85],
            trades=[
                TradeItem("4092", "08:36:12", "[PINNED] US-FED-RATE-HOLD-DEC", "YES 0.64->0.65", "$3.00", 0.05, "open", "[PINNED LIVE] YES @ 0.64 -> 0.65"),
                TradeItem("4091", "08:34:48", "[WIN] BTC-105K-EOY-2026", "NO 0.41->0.44", "$3.00", 0.22, "win", "CLOSED (TAKE_PROFIT)"),
                TradeItem("4090", "08:31:05", "[LOSS] ETH-ETF-INFLOW-WK49", "YES 0.72->0.70", "$3.00", -0.08, "loss", "CLOSED (STOP_LOSS)"),
                TradeItem("4089", "08:29:10", "[WIN] SOL-BREAKOUT-250", "YES 0.50->0.58", "$3.00", 0.24, "win", "CLOSED (TAKE_PROFIT)"),
            ],
        )