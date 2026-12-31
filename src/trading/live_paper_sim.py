#!/usr/bin/env python3
"""
V3.0 Phase 1 ? Production Live Real-Time Paper Simulation Engine (LivePaperSimEngine).
Strictly Paper/Dry-Run ONLY. Zero clob_adapter imports, zero private keys, zero real orders.

Strict Real-Money Accounting Invariants:
  - BUY:    entry_cost = shares * fill_price + entry_fee; cash -= entry_cost; total_fees += entry_fee
  - EXIT:   proceeds = max(0, shares * exit_price - exit_fee); net_pnl = proceeds - entry_cost
            cash += proceeds; realized_pnl += net_pnl; total_fees += exit_fee
  - OPEN:   mark_value = shares * mark_price; unrealized_pnl = mark_value - entry_cost
  - EQUITY: equity_usd == cash_usd + sum(open mark_value)
            == starting_bankroll_usd + realized_pnl_usd + unrealized_pnl_usd
"""
from __future__ import annotations

import json
import sqlite3
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import aiohttp

from src.execution.execution import PaperExecutionEngine
from src.trading.fees import FeeCalculator
from src.trading.strategies import Action, MarketSnapshot, MomentumStrategy
from src.utils.logger import logger

GAMMA_BASE_URL = "https://gamma-api.polymarket.com"
CLOB_BASE_URL = "https://clob.polymarket.com"

DEFAULT_BANKROLL_USD = 40.0
DEFAULT_MAX_OPEN_POSITIONS = 4
DEFAULT_MAX_STAKE_PER_TRADE_USD = 5.0
DEFAULT_TAKE_PROFIT_PCT = 0.20
DEFAULT_STOP_LOSS_PCT = 0.15
DEFAULT_REENTRY_COOLDOWN_SEC = 300
CLOSED_ACTIONS = ("SELL_EXIT", "SETTLE_WIN", "SETTLE_LOSS")


def build_crypto_updown_slugs(now_ts: Optional[int] = None) -> List[str]:
    """Generate deterministic active 5m and 15m crypto up/down event slugs."""
    if now_ts is None:
        now_ts = int(time.time())
    slugs: List[str] = []
    for asset in ("btc", "eth", "sol", "xrp"):
        for tf, period in (("15m", 900), ("5m", 300)):
            t_cur = (now_ts // period) * period
            slugs.append(f"{asset}-updown-{tf}-{t_cur}")
    return slugs


def parse_clob_token_ids(raw: Any) -> Optional[List[str]]:
    """Parse Gamma clobTokenIds (JSON string or list)."""
    if raw is None:
        return None
    if isinstance(raw, list):
        out = [str(t).strip() for t in raw if str(t).strip()]
        return out or None
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return None
        try:
            parsed = json.loads(s)
            if isinstance(parsed, list):
                out = [str(t).strip() for t in parsed if str(t).strip()]
                return out or None
        except json.JSONDecodeError:
            return None
    return None


def settle_outcome_from_outcome_prices(raw: Any) -> Optional[int]:
    """Return 1 (YES won), 0 (NO won), or None if inconclusive."""
    vals = raw
    if isinstance(raw, str):
        try:
            vals = json.loads(raw)
        except json.JSONDecodeError:
            return None
    if not isinstance(vals, list) or len(vals) < 2:
        return None
    try:
        p0, p1 = float(vals[0]), float(vals[1])
    except (TypeError, ValueError):
        return None
    if p0 >= 0.99 and p1 <= 0.01:
        return 1
    if p1 >= 0.99 and p0 <= 0.01:
        return 0
    return None


def normalize_orderbook_levels(raw_levels: Any) -> List[Dict[str, float]]:
    """Normalize raw L2 levels to [{price, size}] filtering invalid values."""
    levels: List[Dict[str, float]] = []
    if not isinstance(raw_levels, list):
        return levels
    for lvl in raw_levels:
        if not isinstance(lvl, dict):
            continue
        try:
            price = float(lvl["price"])
            size = float(lvl["size"])
        except (KeyError, ValueError, TypeError):
            continue
        if 0.0 < price < 1.0 and size > 0.0:
            levels.append({"price": price, "size": size})
    return levels


def flip_orderbook_for_no(yes_book: Dict[str, List[Dict[str, float]]]) -> Dict[str, List[Dict[str, float]]]:
    """Derive exact NO token L2 orderbook from real YES token L2 orderbook."""
    yes_bids = yes_book.get("bids", [])
    yes_asks = yes_book.get("asks", [])
    no_asks = [
        {"price": round(max(0.0001, min(0.9999, 1.0 - b["price"])), 4), "size": b["size"]}
        for b in yes_bids
    ]
    no_bids = [
        {"price": round(max(0.0001, min(0.9999, 1.0 - a["price"])), 4), "size": a["size"]}
        for a in yes_asks
    ]
    no_bids.sort(key=lambda x: x["price"], reverse=True)
    no_asks.sort(key=lambda x: x["price"])
    return {"bids": no_bids, "asks": no_asks}


def _fee_category(domain: str) -> str:
    return "crypto" if domain == "crypto_updown" else "politics"


async def fetch_live_market_candidates(limit: int = 10, db_path: str = "data/shadow/live_paper_sim.db") -> List[Dict[str, Any]]:
    """Helper to fetch active market candidates for AI analysis."""
    sim = LivePaperSimEngine(db_path=db_path)
    connector = aiohttp.TCPConnector(resolver=aiohttp.ThreadedResolver())
    async with aiohttp.ClientSession(connector=connector) as session:
        return await sim._fetch_active_markets(session, limit=limit)


class LivePaperSimEngine:
    """Real-time persistent SQLite paper trading simulator for Polymarket."""

    def __init__(
        self,
        db_path: str = "data/shadow/live_paper_sim.db",
        starting_bankroll_usd: float = DEFAULT_BANKROLL_USD,
        protected_reserve_usd: float = 0.0,
        max_open_positions: int = DEFAULT_MAX_OPEN_POSITIONS,
        max_stake_per_trade_usd: float = DEFAULT_MAX_STAKE_PER_TRADE_USD,
        take_profit_pct: float = DEFAULT_TAKE_PROFIT_PCT,
        stop_loss_pct: float = DEFAULT_STOP_LOSS_PCT,
        reentry_cooldown_sec: int = DEFAULT_REENTRY_COOLDOWN_SEC,
    ) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.max_open_positions = int(max_open_positions)
        self.max_stake_per_trade_usd = float(max_stake_per_trade_usd)
        self.take_profit_pct = float(take_profit_pct)
        self.stop_loss_pct = float(stop_loss_pct)
        self.reentry_cooldown_sec = int(reentry_cooldown_sec)

        self.execution_engine = PaperExecutionEngine()
        self.momentum_strategy = MomentumStrategy()
        self.price_history: Dict[str, List[float]] = {}
        self.volume_history: Dict[str, List[float]] = {}
        self.closed_market_timestamps: Dict[str, float] = {}
        self.cycle_errors: List[str] = []

        self.account: Dict[str, Any] = {}
        self.open_positions: Dict[str, Dict[str, Any]] = {}

        self._init_db(starting_bankroll_usd, protected_reserve_usd)
        self._load_state_from_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    def _init_db(self, starting_bankroll_usd: float, protected_reserve_usd: float) -> None:
        conn = self._connect()
        c = conn.cursor()
        c.execute(
            """
            CREATE TABLE IF NOT EXISTS sim_account (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                starting_bankroll_usd REAL NOT NULL,
                cash_usd REAL NOT NULL,
                protected_reserve_usd REAL NOT NULL,
                realized_pnl_usd REAL NOT NULL,
                total_fees_usd REAL NOT NULL,
                updated_ts TEXT NOT NULL
            )
            """
        )
        c.execute(
            """
            CREATE TABLE IF NOT EXISTS sim_positions (
                market_id TEXT PRIMARY KEY,
                question TEXT NOT NULL,
                domain TEXT NOT NULL,
                side TEXT NOT NULL,
                strategy_id TEXT NOT NULL,
                shares REAL NOT NULL,
                entry_price REAL NOT NULL,
                entry_fee_usd REAL NOT NULL,
                entry_cost_usd REAL NOT NULL,
                entry_ts TEXT NOT NULL,
                mark_price REAL NOT NULL,
                unrealized_pnl_usd REAL NOT NULL,
                status TEXT NOT NULL
            )
            """
        )
        c.execute(
            """
            CREATE TABLE IF NOT EXISTS sim_trades (
                trade_id TEXT PRIMARY KEY,
                market_id TEXT NOT NULL,
                question TEXT NOT NULL,
                strategy_id TEXT NOT NULL,
                action TEXT NOT NULL,
                shares REAL NOT NULL,
                entry_price REAL NOT NULL,
                exit_price REAL NOT NULL,
                gross_usd REAL NOT NULL,
                fee_usd REAL NOT NULL,
                slippage_usd REAL NOT NULL,
                net_pnl_usd REAL NOT NULL,
                balance_after_usd REAL NOT NULL,
                reason TEXT,
                ts_utc TEXT NOT NULL
            )
            """
        )
        # Auto-migrate legacy schema if sim_market_snapshots.ai_fair_prob was NOT NULL
        cols = c.execute("PRAGMA table_info(sim_market_snapshots)").fetchall()
        if any(col[1] == "ai_fair_prob" and col[3] == 1 for col in cols):
            c.execute("DROP TABLE sim_market_snapshots")
        c.execute(
            """
            CREATE TABLE IF NOT EXISTS sim_market_snapshots (
                market_id TEXT PRIMARY KEY,
                question TEXT NOT NULL,
                domain TEXT NOT NULL,
                best_bid REAL NOT NULL,
                best_ask REAL NOT NULL,
                mid_price REAL NOT NULL,
                spread REAL NOT NULL,
                volume REAL NOT NULL,
                liquidity REAL NOT NULL,
                ai_fair_prob REAL,
                ai_action TEXT,
                ai_summary TEXT,
                updated_ts TEXT NOT NULL
            )
            """
        )
        c.execute(
            """
            CREATE TABLE IF NOT EXISTS sim_ai_analyses (
                market_id TEXT PRIMARY KEY,
                question TEXT,
                backend TEXT,
                model TEXT,
                market_mid REAL,
                fair_probability REAL,
                edge REAL,
                confidence REAL,
                action TEXT,
                summary TEXT,
                swarm_json TEXT,
                analyzed_ts REAL
            )
            """
        )
        # Ensure initial sim_account row exists
        row = c.execute("SELECT id FROM sim_account WHERE id = 1").fetchone()
        if row is None:
            now_iso = datetime.now(timezone.utc).isoformat()
            c.execute(
                """
                INSERT INTO sim_account
                (id, starting_bankroll_usd, cash_usd, protected_reserve_usd, realized_pnl_usd, total_fees_usd, updated_ts)
                VALUES (1, ?, ?, ?, 0.0, 0.0, ?)
                """,
                (float(starting_bankroll_usd), float(starting_bankroll_usd), float(protected_reserve_usd), now_iso),
            )
        conn.commit()
        conn.close()

    def _load_state_from_db(self) -> None:
        conn = self._connect()
        acc = conn.execute("SELECT * FROM sim_account WHERE id = 1").fetchone()
        self.account = dict(acc) if acc else {
            "id": 1,
            "starting_bankroll_usd": DEFAULT_BANKROLL_USD,
            "cash_usd": DEFAULT_BANKROLL_USD,
            "protected_reserve_usd": 0.0,
            "realized_pnl_usd": 0.0,
            "total_fees_usd": 0.0,
            "updated_ts": datetime.now(timezone.utc).isoformat(),
        }
        self.open_positions = {}
        rows = conn.execute("SELECT * FROM sim_positions WHERE status = 'OPEN'").fetchall()
        for r in rows:
            d = dict(r)
            self.open_positions[d["market_id"]] = d

        # Restore recent cooldown timestamps from closed trades
        closed_rows = conn.execute(
            "SELECT market_id, ts_utc FROM sim_trades WHERE action IN ('SELL_EXIT', 'SETTLE_WIN', 'SETTLE_LOSS')"
        ).fetchall()
        for r in closed_rows:
            try:
                ep = datetime.fromisoformat(r["ts_utc"]).timestamp()
                prev = self.closed_market_timestamps.get(r["market_id"], 0.0)
                if ep > prev:
                    self.closed_market_timestamps[r["market_id"]] = ep
            except Exception:
                pass
        conn.close()

    def reset(self, bankroll_usd: Optional[float] = None, protected_reserve_usd: float = 0.0) -> None:
        """Reset all simulator tables cleanly to a fresh bankroll."""
        bankroll = float(bankroll_usd if bankroll_usd is not None else self.account.get("starting_bankroll_usd", DEFAULT_BANKROLL_USD))
        now_iso = datetime.now(timezone.utc).isoformat()
        conn = self._connect()
        c = conn.cursor()
        c.execute("DROP TABLE IF EXISTS sim_positions")
        c.execute("DROP TABLE IF EXISTS sim_trades")
        c.execute("DROP TABLE IF EXISTS sim_market_snapshots")
        c.execute("DROP TABLE IF EXISTS sim_account")
        conn.commit()
        conn.close()
        self._init_db(bankroll, protected_reserve_usd)
        conn = self._connect()
        c = conn.cursor()
        c.execute("DELETE FROM sim_account")
        c.execute(
            """
            INSERT INTO sim_account
            (id, starting_bankroll_usd, cash_usd, protected_reserve_usd, realized_pnl_usd, total_fees_usd, updated_ts)
            VALUES (1, ?, ?, ?, 0.0, 0.0, ?)
            """,
            (bankroll, bankroll, float(protected_reserve_usd), now_iso),
        )
        conn.commit()
        conn.close()
        self.price_history.clear()
        self.volume_history.clear()
        self.closed_market_timestamps.clear()
        self.cycle_errors.clear()
        self._load_state_from_db()

    def _persist_account(self, conn: sqlite3.Connection) -> None:
        self.account["updated_ts"] = datetime.now(timezone.utc).isoformat()
        conn.execute(
            """
            UPDATE sim_account
            SET starting_bankroll_usd = ?, cash_usd = ?, protected_reserve_usd = ?,
                realized_pnl_usd = ?, total_fees_usd = ?, updated_ts = ?
            WHERE id = 1
            """,
            (
                self.account["starting_bankroll_usd"],
                self.account["cash_usd"],
                self.account["protected_reserve_usd"],
                self.account["realized_pnl_usd"],
                self.account["total_fees_usd"],
                self.account["updated_ts"],
            ),
        )

    def _persist_position(self, conn: sqlite3.Connection, pos: Dict[str, Any]) -> None:
        conn.execute(
            """
            INSERT OR REPLACE INTO sim_positions
            (market_id, question, domain, side, strategy_id, shares, entry_price,
             entry_fee_usd, entry_cost_usd, entry_ts, mark_price, unrealized_pnl_usd, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                pos["market_id"],
                pos["question"],
                pos["domain"],
                pos["side"],
                pos["strategy_id"],
                pos["shares"],
                pos["entry_price"],
                pos["entry_fee_usd"],
                pos["entry_cost_usd"],
                pos["entry_ts"],
                pos["mark_price"],
                pos["unrealized_pnl_usd"],
                pos["status"],
            ),
        )

    def _insert_trade(self, conn: sqlite3.Connection, trade: Dict[str, Any]) -> None:
        conn.execute(
            """
            INSERT INTO sim_trades
            (trade_id, market_id, question, strategy_id, action, shares, entry_price,
             exit_price, gross_usd, fee_usd, slippage_usd, net_pnl_usd, balance_after_usd, reason, ts_utc)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                trade["trade_id"],
                trade["market_id"],
                trade["question"],
                trade["strategy_id"],
                trade["action"],
                trade["shares"],
                trade["entry_price"],
                trade["exit_price"],
                trade["gross_usd"],
                trade["fee_usd"],
                trade["slippage_usd"],
                trade["net_pnl_usd"],
                trade["balance_after_usd"],
                trade["reason"],
                trade["ts_utc"],
            ),
        )

    def _save_market_snapshot(
        self,
        market_id: str,
        question: str,
        domain: str,
        best_bid: float,
        best_ask: float,
        volume: float,
        liquidity: float,
        ai_fair_prob: Optional[float] = None,
        ai_action: str = "HOLD",
        ai_summary: str = "",
    ) -> None:
        mid_price = round((best_bid + best_ask) / 2.0, 4)
        spread = round(best_ask - best_bid, 4)
        now_iso = datetime.now(timezone.utc).isoformat()
        conn = self._connect()
        conn.execute(
            """
            INSERT OR REPLACE INTO sim_market_snapshots
            (market_id, question, domain, best_bid, best_ask, mid_price, spread,
             volume, liquidity, ai_fair_prob, ai_action, ai_summary, updated_ts)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                market_id,
                question,
                domain,
                float(best_bid),
                float(best_ask),
                mid_price,
                spread,
                float(volume),
                float(liquidity),
                None if ai_fair_prob is None else float(ai_fair_prob),
                str(ai_action or "HOLD"),
                str(ai_summary or ""),
                now_iso,
            ),
        )
        conn.commit()
        conn.close()

    def _in_cooldown(self, market_id: str, now_ts: Optional[float] = None) -> bool:
        if self.reentry_cooldown_sec <= 0:
            return False
        last_close = self.closed_market_timestamps.get(market_id)
        if last_close is None:
            return False
        now = time.time() if now_ts is None else now_ts
        return (now - last_close) < self.reentry_cooldown_sec

    def open_position(
        self,
        market_id: str,
        question: str,
        domain: str,
        side: str,
        orderbook: Dict[str, List[Dict[str, float]]],
        strategy_id: str = "manual",
        stake_usd: Optional[float] = None,
        reason: str = "signal_entry",
        volume: float = 0.0,
    ) -> Optional[Dict[str, Any]]:
        """Execute a real L2 paper entry (YES or NO) with exact fee & cash accounting."""
        side_norm = "NO" if str(side).upper() in ("NO", "SELL", "BUY_NO") else "YES"
        if market_id in self.open_positions:
            return None
        if len(self.open_positions) >= self.max_open_positions:
            return None
        if self._in_cooldown(market_id):
            return None

        yes_bids = sorted(normalize_orderbook_levels(orderbook.get("bids")), key=lambda x: x["price"], reverse=True)
        yes_asks = sorted(normalize_orderbook_levels(orderbook.get("asks")), key=lambda x: x["price"])
        if not yes_bids or not yes_asks:
            return None

        clean_yes_book = {"bids": yes_bids, "asks": yes_asks}
        exec_book = clean_yes_book if side_norm == "YES" else flip_orderbook_for_no(clean_yes_book)
        if not exec_book["bids"] or not exec_book["asks"]:
            return None

        entry_ask = exec_book["asks"][0]["price"]
        exit_bid = exec_book["bids"][0]["price"]
        spread = entry_ask - exit_bid

        # Guard against dead/penny/wide junk markets
        if entry_ask < 0.05 or entry_ask > 0.95 or spread > 0.08:
            return None

        deployable_cash = self.account["cash_usd"] - self.account["protected_reserve_usd"]
        target_stake = min(
            float(stake_usd if stake_usd is not None else self.max_stake_per_trade_usd),
            self.max_stake_per_trade_usd,
            deployable_cash,
        )
        if target_stake <= 0.25:
            return None

        cat = _fee_category(domain)
        # Estimate shares so gross + taker fee fits strictly within target_stake
        unit_fee = FeeCalculator.fee(1.0, entry_ask, cat, is_maker=False)
        est_shares = target_stake / max(entry_ask + unit_fee, 1e-6)
        est_shares = round(est_shares, 4)
        if est_shares <= 0.0:
            return None

        res = self.execution_engine.execute_order(
            order_id=f"sim_{market_id}_{uuid.uuid4().hex[:8]}",
            market_id=market_id,
            side="buy",
            shares=est_shares,
            limit_price=entry_ask,
            orderbook=exec_book,
            category=cat,
            is_maker=False,
            order_type="limit",
            observed_trade_volume=volume,
            strategy_id=strategy_id,
        )
        if res.get("fill_status") not in ("filled", "partial"):
            return None

        filled_shares = float(res["shares"])
        fill_price = float(res["entry_price"])
        entry_fee = float(res["entry_fee"])
        slippage = float(res.get("entry_slippage", 0.0))
        entry_cost = filled_shares * fill_price + entry_fee

        if entry_cost > deployable_cash + 1e-9 or entry_cost > self.max_stake_per_trade_usd + 0.05:
            return None

        now_iso = datetime.now(timezone.utc).isoformat()
        # Mark-to-market at live executable bid so equity reflects real liquidation value
        mark_price = exit_bid
        unrealized_pnl = filled_shares * mark_price - entry_cost

        self.account["cash_usd"] -= entry_cost
        self.account["total_fees_usd"] += entry_fee

        pos = {
            "market_id": market_id,
            "question": question or market_id,
            "domain": domain,
            "side": side_norm,
            "strategy_id": strategy_id,
            "shares": filled_shares,
            "entry_price": fill_price,
            "entry_fee_usd": entry_fee,
            "entry_cost_usd": entry_cost,
            "entry_ts": now_iso,
            "mark_price": mark_price,
            "unrealized_pnl_usd": unrealized_pnl,
            "status": "OPEN",
        }
        self.open_positions[market_id] = pos

        trade = {
            "trade_id": f"tr_{uuid.uuid4().hex[:12]}",
            "market_id": market_id,
            "question": question or market_id,
            "strategy_id": strategy_id,
            "action": "BUY_YES" if side_norm == "YES" else "BUY_NO",
            "shares": filled_shares,
            "entry_price": fill_price,
            "exit_price": fill_price,
            "gross_usd": filled_shares * fill_price,
            "fee_usd": entry_fee,
            "slippage_usd": slippage,
            "net_pnl_usd": 0.0,
            "balance_after_usd": self.account["cash_usd"],
            "reason": reason,
            "ts_utc": now_iso,
        }

        conn = self._connect()
        self._persist_position(conn, pos)
        self._persist_account(conn)
        self._insert_trade(conn, trade)
        conn.commit()
        conn.close()
        return trade

    def mark_and_check_exits(
        self,
        market_id: str,
        orderbook: Dict[str, List[Dict[str, float]]],
    ) -> Optional[Dict[str, Any]]:
        """Update mark-to-market using live exitable bid and trigger TP/SL early SELL_EXIT."""
        pos = self.open_positions.get(market_id)
        if not pos or pos["status"] != "OPEN":
            return None

        yes_bids = sorted(normalize_orderbook_levels(orderbook.get("bids")), key=lambda x: x["price"], reverse=True)
        yes_asks = sorted(normalize_orderbook_levels(orderbook.get("asks")), key=lambda x: x["price"])
        if not yes_bids or not yes_asks:
            return None

        # Exitable bid for YES is best YES bid; for NO is (1 - best YES ask)
        exit_bid = yes_bids[0]["price"] if pos["side"] == "YES" else round(max(0.0001, 1.0 - yes_asks[0]["price"]), 4)
        pos["mark_price"] = exit_bid
        pos["unrealized_pnl_usd"] = pos["shares"] * exit_bid - pos["entry_cost_usd"]

        tp_target = pos["entry_price"] * (1.0 + self.take_profit_pct)
        sl_target = pos["entry_price"] * (1.0 - self.stop_loss_pct)

        if exit_bid >= tp_target:
            return self.close_position(market_id, exit_price=exit_bid, action="SELL_EXIT", reason="take_profit")
        if exit_bid <= sl_target:
            return self.close_position(market_id, exit_price=exit_bid, action="SELL_EXIT", reason="stop_loss")

        conn = self._connect()
        self._persist_position(conn, pos)
        conn.commit()
        conn.close()
        return None

    def close_position(
        self,
        market_id: str,
        exit_price: float,
        action: str = "SELL_EXIT",
        reason: str = "manual_exit",
    ) -> Optional[Dict[str, Any]]:
        """Close an open position (SELL_EXIT, SETTLE_WIN, or SETTLE_LOSS) with exact PnL math."""
        pos = self.open_positions.pop(market_id, None)
        if not pos:
            return None

        shares = float(pos["shares"])
        entry_price = float(pos["entry_price"])
        entry_cost = float(pos["entry_cost_usd"])
        cat = _fee_category(pos["domain"])
        is_settlement = action in ("SETTLE_WIN", "SETTLE_LOSS")
        exit_fee = 0.0 if is_settlement else FeeCalculator.fee(shares, float(exit_price), cat, is_maker=False)

        gross_usd = shares * float(exit_price)
        proceeds = max(0.0, gross_usd - exit_fee)
        net_pnl = proceeds - entry_cost

        self.account["cash_usd"] += proceeds
        self.account["realized_pnl_usd"] += net_pnl
        self.account["total_fees_usd"] += exit_fee

        now_ts = time.time()
        now_iso = datetime.now(timezone.utc).isoformat()
        self.closed_market_timestamps[market_id] = now_ts

        trade = {
            "trade_id": f"tr_{uuid.uuid4().hex[:12]}",
            "market_id": market_id,
            "question": pos["question"],
            "strategy_id": pos["strategy_id"],
            "action": action,
            "shares": shares,
            "entry_price": entry_price,
            "exit_price": float(exit_price),
            "gross_usd": gross_usd,
            "fee_usd": exit_fee,
            "slippage_usd": 0.0,
            "net_pnl_usd": net_pnl,
            "balance_after_usd": self.account["cash_usd"],
            "reason": reason,
            "ts_utc": now_iso,
        }

        conn = self._connect()
        conn.execute("DELETE FROM sim_positions WHERE market_id = ?", (market_id,))
        self._persist_account(conn)
        self._insert_trade(conn, trade)
        conn.commit()
        conn.close()
        return trade

    def settle_position(self, market_id: str, outcome: int) -> Optional[Dict[str, Any]]:
        """Settle an open position on confirmed binary outcome (1=YES won, 0=NO won)."""
        pos = self.open_positions.get(market_id)
        if not pos:
            return None
        won = (outcome == 1) if pos["side"] == "YES" else (outcome == 0)
        exit_price = 1.0 if won else 0.0
        action = "SETTLE_WIN" if won else "SETTLE_LOSS"
        reason = f"gamma_resolution_outcome_{outcome}"
        return self.close_position(market_id, exit_price=exit_price, action=action, reason=reason)

    def get_dashboard_state(self) -> Dict[str, Any]:
        """Return complete, UI-ready dashboard snapshot with strict verified accounting."""
        conn = self._connect()

        open_positions = [dict(p) for p in self.open_positions.values()]
        deployed_usd = sum(float(p["entry_cost_usd"]) for p in open_positions)
        open_mark_value = sum(float(p["shares"]) * float(p["mark_price"]) for p in open_positions)
        unrealized_pnl_usd = open_mark_value - deployed_usd
        equity_usd = float(self.account["cash_usd"]) + open_mark_value

        closed_rows = conn.execute(
            "SELECT net_pnl_usd FROM sim_trades WHERE action IN ('SELL_EXIT', 'SETTLE_WIN', 'SETTLE_LOSS')"
        ).fetchall()
        wins = sum(1 for r in closed_rows if float(r["net_pnl_usd"]) > 0.0)
        losses = sum(1 for r in closed_rows if float(r["net_pnl_usd"]) <= 0.0)
        total_closed = wins + losses
        win_rate = (wins / total_closed) if total_closed > 0 else 0.0

        trade_rows = conn.execute(
            "SELECT * FROM sim_trades ORDER BY rowid DESC LIMIT 20"
        ).fetchall()
        recent_trades = [dict(r) for r in reversed(trade_rows)]

        snap_rows = conn.execute(
            "SELECT * FROM sim_market_snapshots ORDER BY volume DESC"
        ).fetchall()
        tracked_markets = [dict(r) for r in snap_rows]

        ai_analyses = []
        try:
            ai_rows = conn.execute("SELECT * FROM sim_ai_analyses ORDER BY analyzed_ts DESC").fetchall()
            ai_analyses = [dict(r) for r in ai_rows]
        except Exception:
            pass
        conn.close()

        account_summary = dict(self.account)
        account_summary.update({
            "deployed_usd": round(deployed_usd, 6),
            "open_mark_value_usd": round(open_mark_value, 6),
            "unrealized_pnl_usd": round(unrealized_pnl_usd, 6),
            "equity_usd": round(equity_usd, 6),
            "wins": wins,
            "losses": losses,
            "total_closed_trades": total_closed,
            "win_rate": round(win_rate, 6),
        })

        return {
            "account": account_summary,
            "open_positions": open_positions,
            "recent_trades": recent_trades,
            "tracked_markets": tracked_markets,
            "ai_analyses": ai_analyses,
            "cycle_errors": list(self.cycle_errors),
        }

    async def _fetch_active_markets(self, session: aiohttp.ClientSession, limit: int) -> List[Dict[str, Any]]:
        """Fetch real active Polymarket event markets + active 15m crypto Up/Down markets. Fail-closed (zero fake markets)."""
        raw_markets: List[Dict[str, Any]] = []
        seen_ids = set()

        try:
            async with session.get(
                f"{GAMMA_BASE_URL}/markets",
                params={
                    "active": "true",
                    "closed": "false",
                    "order": "volume24hr",
                    "ascending": "false",
                    "limit": str(limit),
                },
                timeout=aiohttp.ClientTimeout(total=15),
            ) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    items = data if isinstance(data, list) else data.get("markets", [])
                    for m in items:
                        if isinstance(m, dict):
                            mid = str(m.get("id", ""))
                            if mid and mid not in seen_ids:
                                seen_ids.add(mid)
                                raw_markets.append(m)
        except Exception as e:
            msg = f"Gamma active markets fetch error: {e}"
            logger.warning(msg)
            self.cycle_errors.append(msg)

        for slug in build_crypto_updown_slugs():
            try:
                async with session.get(
                    f"{GAMMA_BASE_URL}/events",
                    params={"slug": slug},
                    timeout=aiohttp.ClientTimeout(total=8),
                ) as resp:
                    if resp.status != 200:
                        continue
                    ev_data = await resp.json()
                    ev_list = ev_data if isinstance(ev_data, list) else [ev_data]
                    for ev in ev_list:
                        if not isinstance(ev, dict):
                            continue
                        for m in ev.get("markets") or []:
                            if isinstance(m, dict) and m.get("active") and not m.get("closed"):
                                mid = str(m.get("id", ""))
                                if mid and mid not in seen_ids:
                                    seen_ids.add(mid)
                                    m = dict(m)
                                    m["domain"] = "crypto_updown"
                                    raw_markets.append(m)
            except Exception as e:
                logger.warning(f"Crypto slug {slug} fetch warning: {e}")

        # Targeted query: active markets closing within next 48 hours
        now_ts = int(time.time())
        now_iso = datetime.fromtimestamp(now_ts, tz=timezone.utc).isoformat().replace("+00:00", "")
        try:
            async with session.get(
                f"{GAMMA_BASE_URL}/markets",
                params={
                    "active": "true",
                    "closed": "false",
                    "order": "volume24hr",
                    "ascending": "false",
                    "end_date_min": now_iso,
                    "end_date_max": datetime.fromtimestamp(now_ts + 86400 * 2, tz=timezone.utc).isoformat().replace("+00:00", ""),
                    "limit": str(max(limit, 50)),
                },
                timeout=aiohttp.ClientTimeout(total=15),
            ) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    items = data if isinstance(data, list) else data.get("markets", [])
                    for m in items:
                        if isinstance(m, dict):
                            mid = str(m.get("id", ""))
                            if mid and mid not in seen_ids:
                                seen_ids.add(mid)
                                raw_markets.append(m)
        except Exception as e:
            logger.warning(f"48h targeted market fetch error: {e}")

        norm: List[Dict[str, Any]] = []
        for m in raw_markets:
            mid = str(m.get("id", ""))
            tokens = parse_clob_token_ids(m.get("clobTokenIds"))
            if not mid or not tokens or len(tokens) < 2:
                continue
            slug_s = str(m.get("slug") or "").lower()
            dom = m.get("domain") or ("crypto_updown" if "updown" in slug_s else "event_yesno")
            norm.append({
                "id": mid,
                "question": str(m.get("question") or m.get("title") or mid),
                "domain": dom,
                "volume24hr": float(m.get("volume24hr") or m.get("volumeNum") or m.get("volume") or 0.0),
                "liquidity": float(m.get("liquidityNum") or m.get("liquidity") or 0.0),
                "clobTokenIds": tokens,
                "endDateIso": m.get("endDateIso"),
                "endDate": m.get("endDate"),
                "end_date_iso": m.get("endDateIso") or m.get("endDate"),
                "end_date_raw": str(m.get("endDateIso") or m.get("endDate") or ""),
            })
        return norm

    async def _fetch_orderbook(self, session: aiohttp.ClientSession, token_id: str) -> Dict[str, List[Dict[str, float]]]:
        """Fetch real CLOB /book orderbook. Fail-closed: returns empty bids/asks on failure."""
        try:
            async with session.get(
                f"{CLOB_BASE_URL}/book",
                params={"token_id": token_id},
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    if isinstance(data, dict):
                        bids = sorted(normalize_orderbook_levels(data.get("bids")), key=lambda x: x["price"], reverse=True)
                        asks = sorted(normalize_orderbook_levels(data.get("asks")), key=lambda x: x["price"])
                        return {"bids": bids, "asks": asks}
        except Exception as e:
            msg = f"CLOB orderbook fetch error for {token_id}: {e}"
            logger.warning(msg)
            self.cycle_errors.append(msg)
        return {"bids": [], "asks": []}

    async def _check_open_position_resolutions(self, session: aiohttp.ClientSession) -> None:
        """Query Gamma for any open position that has closed & resolved, and settle it."""
        for market_id in list(self.open_positions.keys()):
            try:
                async with session.get(
                    f"{GAMMA_BASE_URL}/markets/{market_id}",
                    timeout=aiohttp.ClientTimeout(total=10),
                ) as resp:
                    if resp.status != 200:
                        continue
                    m = await resp.json()
                    if isinstance(m, dict) and bool(m.get("closed")):
                        outcome = settle_outcome_from_outcome_prices(m.get("outcomePrices"))
                        if outcome is not None:
                            self.settle_position(market_id, outcome)
            except Exception as e:
                logger.warning(f"Resolution check warning for {market_id}: {e}")

    def _evaluate_ai_decision(
        self,
        market_id: str,
        domain: str,
        best_bid: float,
        best_ask: float,
        ai_dec: Dict[str, Any],
    ) -> Optional[str]:
        """Return 'YES', 'NO', or None using net EV after taker fee + 3% safety margin."""
        fair_prob = ai_dec.get("fair_probability", ai_dec.get("fair_prob", ai_dec.get("ai_fair_prob")))
        explicit_action = str(ai_dec.get("action") or ai_dec.get("ai_action") or "").upper()
        if explicit_action == "HOLD":
            return None
        if fair_prob is None:
            return None
        fp = float(fair_prob)
        cat = _fee_category(domain)
        min_edge = float(ai_dec.get("min_edge", 0.03))

        fee_yes = FeeCalculator.fee(1.0, best_ask, cat, is_maker=False)
        edge_yes = fp - (best_ask + fee_yes)
        no_ask = round(max(0.0001, 1.0 - best_bid), 4)
        fee_no = FeeCalculator.fee(1.0, no_ask, cat, is_maker=False)
        edge_no = (1.0 - fp) - (no_ask + fee_no)

        if edge_yes >= min_edge and explicit_action in ("", "BUY", "BUY_YES", "YES"):
            return "YES"
        if edge_no >= min_edge and explicit_action in ("", "SELL", "BUY_NO", "NO"):
            return "NO"
        return None

    async def run_cycle(
        self,
        limit: int = 10,
        ai_decisions: Optional[Dict[str, Dict[str, Any]]] = None,
        brain: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """Run one live simulation cycle: resolve -> poll markets/L2 -> mark/TP/SL -> AI/strategy entries."""
        self.cycle_errors = []
        connector = aiohttp.TCPConnector(resolver=aiohttp.ThreadedResolver())
        async with aiohttp.ClientSession(connector=connector) as session:
            # 1. Settle any resolved open positions first
            await self._check_open_position_resolutions(session)

            # 2. Fetch real live markets (fail-closed: empty if offline)
            markets = await self._fetch_active_markets(session, limit=limit)
            ai_map = ai_decisions if isinstance(ai_decisions, dict) else {}
            if brain is not None and not ai_map and markets:
                try:
                    ai_map = await brain.analyze_markets(markets, max_markets=len(markets))
                except Exception as e:
                    logger.warning(f"Brain analyze_markets error in run_cycle: {e}")

            if ai_map:
                try:
                    conn = self._connect()
                    for m_id, dec in ai_map.items():
                        conn.execute("""
                            INSERT OR REPLACE INTO sim_ai_analyses
                            (market_id, question, backend, model, market_mid, fair_probability, edge, confidence, action, summary, swarm_json, analyzed_ts)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """, (
                            m_id,
                            dec.get("question", ""),
                            dec.get("backend", "ai"),
                            dec.get("model", "swarm"),
                            dec.get("market_mid", 0.5),
                            dec.get("fair_probability"),
                            dec.get("edge"),
                            dec.get("confidence"),
                            dec.get("action"),
                            dec.get("summary"),
                            json.dumps(dec.get("agents", [])),
                            dec.get("analyzed_ts", datetime.now(timezone.utc).isoformat())
                        ))
                    conn.commit()
                    conn.close()
                except Exception as e:
                    logger.warning(f"Failed to persist ai_map to sim_ai_analyses: {e}")

            for m in markets:
                market_id = m["id"]
                question = m["question"]
                domain = m["domain"]
                yes_token = m["clobTokenIds"][0]

                orderbook = await self._fetch_orderbook(session, yes_token)
                if not orderbook["bids"] or not orderbook["asks"]:
                    continue

                best_bid = orderbook["bids"][0]["price"]
                best_ask = orderbook["asks"][0]["price"]
                mid_price = (best_bid + best_ask) / 2.0
                vol = float(m.get("volume24hr", 0.0))
                liq = float(m.get("liquidity", 0.0))

                # Track causal price/volume history for MomentumStrategy
                self.price_history.setdefault(market_id, []).append(mid_price)
                self.price_history[market_id] = self.price_history[market_id][-60:]
                self.volume_history.setdefault(market_id, []).append(vol)
                self.volume_history[market_id] = self.volume_history[market_id][-60:]

                # Extract optional Phase 2 AI decision (NEVER fake 0.50 / buy!)
                ai_dec = ai_map.get(market_id)
                ai_fair_prob = None
                ai_action = "HOLD"
                ai_summary = ""
                if isinstance(ai_dec, dict):
                    raw_fp = ai_dec.get("fair_probability", ai_dec.get("fair_prob", ai_dec.get("ai_fair_prob")))
                    ai_fair_prob = float(raw_fp) if raw_fp is not None else None
                    ai_action = str(ai_dec.get("action") or ai_dec.get("ai_action") or "HOLD").upper()
                    ai_summary = str(ai_dec.get("summary") or ai_dec.get("ai_summary") or ai_dec.get("reasoning") or "")

                self._save_market_snapshot(
                    market_id=market_id,
                    question=question,
                    domain=domain,
                    best_bid=best_bid,
                    best_ask=best_ask,
                    volume=vol,
                    liquidity=liq,
                    ai_fair_prob=ai_fair_prob,
                    ai_action=ai_action,
                    ai_summary=ai_summary,
                )

                # 3. If position already open on this market, mark-to-market & check TP/SL
                if market_id in self.open_positions:
                    self.mark_and_check_exits(market_id, orderbook)
                    continue

                # 4. Evaluate entry signal: Phase 2 AI decision first, else MomentumStrategy
                chosen_side: Optional[str] = None
                chosen_strategy = ""
                chosen_reason = ""

                if isinstance(ai_dec, dict):
                    chosen_side = self._evaluate_ai_decision(market_id, domain, best_bid, best_ask, ai_dec)
                    if chosen_side:
                        chosen_strategy = str(ai_dec.get("strategy_id") or "llm_mirofish")
                        chosen_reason = ai_summary[:120] or f"ai_edge_fair_{ai_fair_prob:.2f}"

                if chosen_side is None and len(self.price_history[market_id]) >= 26:
                    snap = MarketSnapshot(
                        market_id=market_id,
                        question=question,
                        prices=self.price_history[market_id],
                        volumes=self.volume_history[market_id],
                        current_price=mid_price,
                        days_left=1.0,
                        metadata={"domain": domain, "orderbook": orderbook},
                    )
                    sig = self.momentum_strategy.generate_signal(snap)
                    if sig.is_tradeable and sig.action in (Action.BUY, Action.SELL):
                        chosen_side = "YES" if sig.action == Action.BUY else "NO"
                        chosen_strategy = "momentum"
                        chosen_reason = sig.reason

                if chosen_side:
                    self.open_position(
                        market_id=market_id,
                        question=question,
                        domain=domain,
                        side=chosen_side,
                        orderbook=orderbook,
                        strategy_id=chosen_strategy,
                        reason=chosen_reason,
                        volume=vol,
                    )

        return self.get_dashboard_state()
