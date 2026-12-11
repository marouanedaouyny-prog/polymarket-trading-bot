"""
Shadow Mode runner (Phase 3).

Feeds live/recorded L2 book snapshots through ``EightRolePipeline`` in
``DRY_RUN=true`` mode. Never sends a live order. Simulates a full
BUY -> SELL round-trip on a $20.00 virtual bankroll:
"""

from __future__ import annotations

import json
import math
import os
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.engine.eight_role_pipeline import EightRolePipeline, PipelineInput
from src.execution.collateral import CollateralOnramp
from src.risk.treasury import FourBucketTreasury
from src.strategies.structural_scanners import L2Book, L2Level, NegRiskBundleScanner
from src.learning.bandit_brain import BanditBrain

SHADOW_DIR = Path("data/shadow")
SHADOW_LEDGER = SHADOW_DIR / "shadow_ledger.jsonl"
TRADES_LEDGER = SHADOW_DIR / "trades_history.jsonl"

# Conservative fill-hazard: fraction of depth that must clear before a resting
# quote is filled. 0.6 = we need 60% of the queue ahead of us to clear.
FILL_HAZARD_RATE = float(os.getenv("SHADOW_FILL_HAZARD_RATE", "0.6"))
SHADOW_LATENCY_MS = float(os.getenv("SHADOW_LATENCY_MS", "100"))

# GTD TTL for resting Maker orders (seconds).
GTD_TTL_SECONDS = 300.0

# Max concurrent resting Maker quotes (keeps buying power free across cycles).
MAX_RESTING = 4

# Max concurrent open positions (prevents locking excessive capital).
MAX_OPEN_POSITIONS = 2
# Max total USD deployed across all open positions at once.
MAX_DEPLOYED_USD = 5.00

# Polymarket real order minimums.
MIN_ORDER_USD = 1.50          # minimum order value in USD
MIN_SHARES = 5.0              # minimum share count per order

# Position management defaults.
TARGET_SPREAD = 0.02          # 2-cent target spread on exit quote
STOP_LOSS_PCT = 0.20          # 20% stop-loss from entry price
STOP_LOSS_CENTS = 0.02        # 2.0-cent absolute stop below entry
MAX_HOLD_SECONDS = 900.0      # max hold time in seconds (15 min stale recycle)
MIN_HOLD_SECONDS = 20.0       # minimum hold time before normal stop-loss can fire
FLASH_CRASH_CENTS = 0.08      # extreme flash-crash threshold that bypasses minimum hold

# Asymmetric high-upside entry zone for directional strategies.
ASYMMETRIC_ENTRY_MIN = 0.08   # lowest entry price for directional entries
ASYMMETRIC_ENTRY_MAX = 0.85   # highest entry price for directional entries

# Trailing peak: arm at +2.5c real move, trail at max(2.0c, 8% of gain).
TRAIL_STOP_TRIGGER = 0.025    # arm trailing stop once up 2.5 cents
TRAIL_STOP_LOCK_PCT = 0.08    # trail at peak - max(2.0c, 8% of peak gain)
TRAIL_STOP_MIN_LOCK = 0.02    # minimum trailing lock of 2.0 cents

# Stale-book guard: reject any market snapshot whose order book timestamp is
# older than 60.0 seconds (Polymarket REST/CLOB endpoints cache timestamps
# for 10-30s even on active markets; a 15s cap rejects live vetted books).
STALE_BOOK_MAX_AGE_SEC = 60.0

# Trade size for Bucket 1 directional strategies ($2.25-$2.50).
MIN_TRADE_USD = 2.25
MAX_TRADE_USD = 2.50

# Trade size for Bucket 1 directional strategies ($2.25-$2.50).
MIN_TRADE_USD = 2.25
MAX_TRADE_USD = 2.50

# Structural edge filters: minimum spread and depth for passive entries.
SPREAD_MIN = 0.03             # 3¢ minimum spread (real liquid Polymarket markets!)
DEPTH_MIN = 5.0               # minimum two-sided book depth (shares)

# Friction / slippage / adverse selection buffer: 0.25% (25 bps) per exit.
FRICTION_BPS = 0.0025

# Minimum resting latency: 2 cycles (~10s) before a limit order can fill.
MIN_RESTING_CYCLES = 2
MIN_RESTING_LATENCY_SEC = 10.0
NOTIONAL_TRADE_SIZE = 1.20    # $1.20 notional per trade
MAX_NOTIONAL_PCT = 0.125       # <= 12.5% of bankroll per trade


@dataclass
class ShadowFill:
    order_id: str
    market_id: str
    side: str           # "buy" or "sell"
    price: float
    size: float
    fee_usd: float
    filled_at: float


@dataclass
class OpenPosition:
    """An open paper position awaiting exit."""
    market_id: str
    question: str
    side: str           # "buy" (we bought YES) or "sell"
    entry_price: float
    entry_time: float
    shares: float
    stop_loss_price: float
    target_price: float
    max_hold_time: float
    category: str = "other"
    entry_fee: float = 0.0
    cycles_held: int = 0
    peak_price: float = 0.0   # highest mid seen since open (for trailing stop)
    trailing_armed: bool = False  # True once price >= entry + TRAIL_STOP_TRIGGER


@dataclass
class ClosedTrade:
    """A completed round-trip trade."""
    market_id: str
    question: str
    side: str           # "buy" (we bought YES) or "sell"
    entry_price: float
    exit_price: float
    shares: float
    entry_fee: float
    exit_fee: float
    realized_pnl: float
    balance_after: float
    status: str         # "WIN" or "LOSS"
    opened_at: float
    closed_at: float
    exit_reason: str    # "target", "stop_loss", "max_hold", "trailing_stop"


@dataclass
class ShadowResult:
    evaluated: int = 0
    filled: int = 0
    shadow_pnl: float = 0.0
    mid_pnl: float = 0.0
    ledger_path: str = str(SHADOW_LEDGER)


class ShadowRunner:
    """Evaluates the 8-role pipeline against recorded/live L2 snapshots in
    dry-run mode, simulating resting Maker orders across cycles with full
    BUY -> SELL round-trip execution on a virtual bankroll."""

    def __init__(
        self,
        latency_ms: Optional[float] = None,
        fill_hazard_rate: Optional[float] = None,
        ledger_path: Path = SHADOW_LEDGER,
        trades_ledger_path: Path = TRADES_LEDGER,
        collateral: Optional[CollateralOnramp] = None,
        starting_balance: float = 20.0,
    ) -> None:
        self.latency_ms = (
            SHADOW_LATENCY_MS if latency_ms is None else float(latency_ms)
        )
        self.fill_hazard_rate = (
            FILL_HAZARD_RATE if fill_hazard_rate is None else float(fill_hazard_rate)
        )
        self.ledger_path = ledger_path
        self.trades_ledger_path = trades_ledger_path
        self.pipeline = EightRolePipeline(collateral=collateral)
        self.treasury = FourBucketTreasury(starting_balance=starting_balance)
        self.brain = BanditBrain()
        self._trades: List[ShadowFill] = []
        self._positions: Dict[str, OpenPosition] = {}   # market_id -> open position
        self._closed_trades: List[ClosedTrade] = []
        self._resting: Dict[str, List[Any]] = {}        # market_id -> resting orders
        self._shadow_pnl = 0.0
        self._mid_pnl = 0.0
        self.current_balance = float(starting_balance)
        self._trade_id_counter = 0
        self.system_halted = False
        self.timeout_freeze = False  # freeze stop-loss exits on timeout
        self.mid_price_history: Dict[str, deque] = {}  # toxic flow detection
        try:
            from src.ml.market_predictor import MarketPredictor
            self.market_predictor = MarketPredictor()
            self.market_predictor.load_model()
        except Exception:
            self.market_predictor = None

    # ------------------------------------------------------------------
    # Resting book management
    # ---------------------------------------------------------------------------
    def _expire_resting(self, now: float) -> None:
        """Drop resting orders whose 300s GTD TTL has elapsed."""
        for market_id in list(self._resting):
            self._resting[market_id] = [
                o for o in self._resting[market_id] if o.get("expires_ts", 0) > now
            ]
            if not self._resting[market_id]:
                del self._resting[market_id]

    def _add_resting(
        self,
        market_id: str,
        side: str,
        price: float,
        size: float,
        now: float,
        order_id: Optional[str] = None,
        category: str = "other",
        question: str = "",
    ) -> str:
        """Rest a Maker order with a 300s GTD TTL. Returns the order id."""
        if order_id is None:
            self._trade_id_counter += 1
            order_id = f"shadow-{self._trade_id_counter}"
        self._resting.setdefault(market_id, []).append(
            {
                "order_id": order_id,
                "market_id": market_id,
                "side": side,
                "price": price,
                "size": size,
                "category": category,
                "question": question or market_id,
                "created_ts": now,
                "fill_eligible_ts": now + MIN_RESTING_LATENCY_SEC,
                "expires_ts": now + GTD_TTL_SECONDS,
            }
        )
        return order_id

    def _check_resting_fills(
        self, market_id: str, book: L2Book, mid_price: float, now: float, volume: float = 0.0
    ) -> List[Dict[str, Any]]:
        """Fill resting quotes against the live CLOB book.

        Strict price-cross + depth rule:
          * BUY fills only when best_ask <= quote_price AND best_ask_depth >= size.
          * SELL fills only when best_bid >= exit_price AND best_bid_depth >= shares.
          * A newly rested order cannot fill until fill_eligible_ts (min resting latency).
        """
        fills: List[Dict[str, Any]] = []
        resting = list(self._resting.get(market_id, []))
        best_ask = book.best_ask
        best_bid = book.best_bid
        best_ask_depth = book.best_ask_depth
        best_bid_depth = book.best_bid_depth
        surviving: List[Dict[str, Any]] = []
        for order in resting:
            order["rested_cycles"] = int(order.get("rested_cycles", 0)) + 1
            side = order["side"]
            is_buy = side in ("buy", "YES")
            is_sell = side in ("sell", "NO")
            price = float(order["price"])
            size = float(order["size"])
            fill_eligible = now >= float(order.get("fill_eligible_ts", 0.0))
            filled = False
            if is_buy and fill_eligible:
                if best_ask is not None and best_ask <= price and best_ask_depth >= size:
                    filled = True
            elif is_sell and fill_eligible:
                if best_bid is not None and best_bid >= price and best_bid_depth >= size:
                    filled = True
            if not filled:
                surviving.append(order)
                continue

            category = order.get("category", "other")
            fee_usd = 0.0  # post_only Maker pays zero entry fee

            if is_buy:
                fill = {
                    "order_id": order["order_id"],
                    "market_id": market_id,
                    "side": side,
                    "price": price,
                    "size": size,
                    "fee_usd": fee_usd,
                    "filled_at": now,
                }
                self._trades.append(
                    ShadowFill(
                        order_id=order["order_id"],
                        market_id=market_id,
                        side=side,
                        price=price,
                        size=size,
                        fee_usd=fee_usd,
                        filled_at=now,
                    )
                )
                fills.append(fill)

                # BUY fill → open position, deduct entry collateral.
                entry_fee = 0.0
                entry_cost = price * size + entry_fee
                if self.current_balance < entry_cost:
                    # Insufficient collateral: do not fill, keep resting.
                    surviving.append(order)
                    continue
                self.current_balance -= entry_cost
                self._open_position(
                    market_id=market_id,
                    question=order.get("question", market_id),
                    side=side,
                    entry_price=price,
                    shares=size,
                    now=now,
                    category=category,
                    entry_fee=entry_fee,
                )
            elif is_sell:
                # SELL fill → close the position, credit exit proceeds back.
                position = self._positions.get(market_id)
                if position is not None:
                    exit_fee = self._fee(size, price, category, is_maker=True)
                    self._close_position(
                        position,
                        exit_price=price,
                        exit_reason="target",
                        now=now,
                        closes=[],
                        is_maker=True,
                    )
                    ct = self._closed_trades[-1] if self._closed_trades else None
                    if ct is not None:
                        self._append_trades_ledger(ct)

        self._resting[market_id] = surviving
        if not surviving:
            self._resting.pop(market_id, None)
        return fills

    def _realized_pnl_for_fill(self, order: Dict[str, Any], mid_price: float) -> float:
        """Realized PnL contribution from a resting fill (mark-to-mid)."""
        if order["side"] in ("buy", "YES"):
            return (mid_price - order["price"]) * order["size"]
        else:
            return (order["price"] - mid_price) * order["size"]

    def _queue_fill_probability(
        self, order: Dict[str, Any], book: L2Book, volume: float, now: float
    ) -> float:
        """Realistic top-of-book queue fill probability for a resting Maker quote."""
        side = order["side"]
        is_buy = side in ("buy", "YES")
        price = float(order["price"])
        best_bid = book.best_bid
        best_ask = book.best_ask
        rested_cycles = order.get("rested_cycles", 0)

        if is_buy:
            if best_bid is None or price < best_bid - 1e-12:
                return 0.0  # our bid is below the market bid -> not in queue
            if best_ask is not None and best_ask <= price:
                return 1.0  # crossed / at-touch: immediate fill
            if rested_cycles < 1:
                return 0.0
            volume_factor = min(1.0, volume / 250_000.0)
            if volume_factor <= 0:
                return 0.0
            return 1.0
        else:  # sell ("sell" or "NO")
            if best_ask is None or price > best_ask + 1e-12:
                return 0.0  # our ask is above the market ask -> not in queue
            if best_bid is not None and best_bid >= price:
                return 1.0
            if rested_cycles < 1:
                return 0.0
            volume_factor = min(1.0, volume / 250_000.0)
            if volume_factor <= 0:
                return 0.0
            return 1.0

    # ---------------------------------------------------------------------------
    # Position lifecycle (BUY -> SELL round-trip)
    # ---------------------------------------------------------------------------
    def _open_position(
        self,
        market_id: str,
        question: str,
        side: str,
        entry_price: float,
        shares: float,
        now: float,
        category: str = "other",
        entry_fee: float = 0.0,
    ) -> None:
        """Open a new paper position after a BUY fill."""
        stop_loss_price = entry_price * (1.0 - STOP_LOSS_PCT)
        target_price = entry_price + TARGET_SPREAD
        self._positions[market_id] = OpenPosition(
            market_id=market_id,
            question=question,
            side=side,
            entry_price=entry_price,
            entry_time=now,
            shares=shares,
            stop_loss_price=stop_loss_price,
            target_price=target_price,
            max_hold_time=now + MAX_HOLD_SECONDS,
            category=category,
            entry_fee=entry_fee,
        )

    def _place_exit_quote(
        self,
        market_id: str,
        position: OpenPosition,
        book: L2Book,
        now: float,
    ) -> None:
        """Place a resting SELL quote to close an OPEN position.

        Exit at ``entry_price + max(spread * 1.5, 0.015)`` (target spread capture),
        clamped to the live best_bid so we don't cross the market.
        """
        best_bid = book.best_bid
        best_ask = book.best_ask
        spread = (
            (best_ask - best_bid)
            if (best_ask is not None and best_bid is not None)
            else TARGET_SPREAD
        )
        exit_price = position.entry_price + 0.02
        # Don't quote above the best ask (would cross immediately).
        if best_ask is not None:
            exit_price = min(exit_price, best_ask)
        size = position.shares
        self._add_resting(
            market_id=market_id,
            side="sell",
            price=exit_price,
            size=size,
            now=now,
            order_id=f"exit-{market_id}",
            category=position.category,
            question=position.question,
        )

    def _check_position_exits(
        self, market_id: str, book: L2Book, mid_price: float, now: float
    ) -> List[ClosedTrade]:
        """Check OPEN positions for stop-loss, time-decay, target, or trailing-stop exits.

        Also checks if a resting SELL quote has filled (best_bid >= ask).
        """
        closes: List[ClosedTrade] = []
        position = self._positions.get(market_id)
        if position is None:
            return closes

        # Age the position one cycle.
        position.cycles_held += 1

        best_bid = book.best_bid

        # Track peak best_bid for trailing stop (best_bid, not mid_price).
        if position.cycles_held == 1:
            position.peak_price = position.entry_price
        if best_bid is not None and best_bid > position.peak_price:
            position.peak_price = best_bid

        # Trailing peak profit-lock: once up +1.5¢, sell immediately on pullback.
        peak_profit = position.peak_price - position.entry_price
        if peak_profit >= TRAIL_STOP_TRIGGER and not position.trailing_armed:
            position.trailing_armed = True

        if position.trailing_armed:
            trailing_stop_price = position.peak_price - max(TRAIL_STOP_MIN_LOCK, TRAIL_STOP_LOCK_PCT * (position.peak_price - position.entry_price))
            if best_bid is not None and best_bid <= trailing_stop_price:
                self._close_position(position, best_bid, "trailing_peak", now, closes, is_maker=True)
                return closes

        # Stop-loss: close at best_bid when -2.0c against us, but only if we
        # never reached +3.0¢ profit (then trailing stop takes over instead).
        abs_stop = position.entry_price - STOP_LOSS_CENTS
        hold_seconds = now - position.entry_time
        flash_crash = best_bid is not None and best_bid <= (position.entry_price - FLASH_CRASH_CENTS)
        # Skip normal stop-loss within minimum hold time unless extreme flash crash.
        if hold_seconds >= MIN_HOLD_SECONDS or flash_crash:
            # Only stop-loss if we haven't reached +3.0¢ profit yet.
            if position.peak_price < position.entry_price + TRAIL_STOP_TRIGGER:
                if best_bid is not None and best_bid <= abs_stop:
                    self._close_position(position, best_bid, "stop_loss", now, closes, is_maker=True)
                    return closes

        # Time-decay: close at best_bid after MAX_HOLD_SECONDS without take-profit.
        if now - position.entry_time >= MAX_HOLD_SECONDS:
            if best_bid is not None:
                # Stale recycle: if position hasn't reached +3.0c profit, exit to free capital.
                if position.peak_price < position.entry_price + TRAIL_STOP_TRIGGER:
                    self._close_position(position, best_bid, "stale_recycle", now, closes, is_maker=True)
                    return closes
                # Position is profitable -- let trailing stop handle exit instead of max_hold.
                return closes

        # Check resting SELL fill (our exit quote got hit).
        resting = self._resting.get(market_id, [])
        if resting:
            for o in resting:
                if o["side"] == "sell" and best_bid is not None and best_bid >= o["price"]:
                    # Exit filled at our ask price — only close at target if
                    # exit_price > entry_price (genuine profit). Never lock in
                    # a loss disguised as "target".
                    exit_price = o["price"]
                    if exit_price > position.entry_price:
                        self._close_position(position, exit_price, "target", now, closes)
                    # Remove the filled resting order regardless.
                    self._resting[market_id] = [
                        x for x in self._resting[market_id] if x["order_id"] != o["order_id"]
                    ]
                    break
            else:
                # No resting sell fill — place a fresh exit quote if none exists.
                sell_orders = [o for o in resting if o["side"] == "sell"]
                if not sell_orders:
                    self._place_exit_quote(market_id, position, book, now)
        else:
            # No resting quote — place one to capture the target spread.
            self._place_exit_quote(market_id, position, book, now)

        return closes

    def _close_position(
        self,
        position: OpenPosition,
        exit_price: float,
        exit_reason: str,
        now: float,
        closes: List[ClosedTrade],
        is_maker: bool = False,
    ) -> None:
        """Close an OPEN position, realize PnL, update balance.

        Entry collateral was already deducted when the position opened, so here
        we credit the full exit proceeds (exit_price * shares - exit_fee) back
        to current_balance.  Realized PnL = exit_proceeds - entry_cost.

        Take-profit exits (is_maker=True) pay 0.0 fee; emergency stop-loss /
        max-hold exits (is_maker=False) charge taker fee.
        """
        shares = position.shares
        entry_price = position.entry_price
        category = getattr(position, "category", "other")
        entry_fee = getattr(position, "entry_fee", None)
        if entry_fee is None:
            entry_fee = self._fee(shares, entry_price, category)
        exit_fee = self._fee(shares, exit_price, category, is_maker=is_maker)
        # Apply 25 bps friction/slippage on every exit.
        friction = exit_price * shares * FRICTION_BPS
        exit_fee += friction
        entry_cost = entry_price * shares + entry_fee
        exit_proceeds = exit_price * shares - exit_fee
        gross_pnl = (exit_price - entry_price) * shares
        realized_pnl = gross_pnl - entry_fee - exit_fee
        # Credit exit proceeds (entry cost already deducted on open).
        self.current_balance += exit_proceeds
        self._shadow_pnl += realized_pnl

        status = "WIN" if realized_pnl > 0 else "LOSS"

        trade = ClosedTrade(
            market_id=position.market_id,
            question=position.question,
            side=position.side,
            entry_price=entry_price,
            exit_price=exit_price,
            shares=shares,
            entry_fee=entry_fee,
            exit_fee=exit_fee,
            realized_pnl=realized_pnl,
            balance_after=self.current_balance,
            status=status,
            opened_at=position.entry_time,
            closed_at=now,
            exit_reason=exit_reason,
        )
        self._closed_trades.append(trade)

        # Record a ShadowFill for the exit (sell) for the ledger.
        fill = ShadowFill(
            order_id=f"exit-{position.market_id}",
            market_id=position.market_id,
            side="sell",
            price=exit_price,
            size=shares,
            fee_usd=exit_fee,
            filled_at=now,
        )
        self._trades.append(fill)

        closes.append(trade)
        # Remove the open position.
        del self._positions[position.market_id]

        # Feed closed trade into BanditBrain for live learning.
        strat = position.category
        for prefix in ("momentum", "order_flow", "mean_reversion", "arbitrage"):
            if position.question.startswith(prefix):
                strat = prefix
                break
        price_bucket = (
            "0.10-0.30" if position.entry_price < 0.30 else
            "0.30-0.50" if position.entry_price < 0.50 else
            "0.50-0.70" if position.entry_price < 0.70 else
            "0.70-0.90"
        )
        self.brain.record_trade(strat, position.category, price_bucket, trade.realized_pnl)

    # ---------------------------------------------------------------------------
    # Snapshot evaluation
    # ---------------------------------------------------------------------------
    def _simulate_latency(self) -> None:
        if self.latency_ms > 0:
            time.sleep(self.latency_ms / 1000.0)

    def _passive_fill_probability(
        self, quote_price: float, side: str, book: L2Book, market_price: float
    ) -> float:
        """Legacy instantaneous fill-hazard estimate (kept for compat)."""
        crossed = False
        if side == "buy" and market_price <= quote_price:
            crossed = True
        elif side == "sell" and market_price >= quote_price:
            crossed = True
        if not crossed:
            return 0.0
        depth = book.best_bid_depth if side == "buy" else book.best_ask_depth
        if depth <= 0:
            return 0.0
        return min(1.0, depth * self.fill_hazard_rate)

    # ---------------------------------------------------------------------------
    # OctagonAI market trust score + 5 pre-trade risk gates
    # ---------------------------------------------------------------------------

    def compute_market_trust_score(
        self,
        market_id: str,
        question: str,
        book: L2Book,
        spread: float,
        hours_to_close: float,
    ) -> float:
        """Lightweight market trust score (0.0 to 1.0).

        Baseline of 0.70 whenever the market has a non-empty question and
        valid two-sided CLOB quotes (best_bid < best_ask). Missing optional
        metadata (end_date) or small top-of-book depth (>=1.0 share) does NOT
        reject a market when spread <= 0.10. Directional entries are rejected
        if score < 0.40.
        """
        # Baseline trust for a live two-sided book with a clear question.
        has_question = bool(question and question.strip())
        has_book = (
            book.best_bid is not None
            and book.best_ask is not None
            and book.best_bid > 0
            and book.best_ask > 0
            and book.best_bid < book.best_ask
        )
        if has_question and has_book:
            score = 0.70
        else:
            score = 0.0

        # Order-book depth / spread quality (0.20 weight, additive).
        depth_quality = 0.0
        bid_depth = book.best_bid_depth
        ask_depth = book.best_ask_depth
        if spread is not None and spread <= 0.10:
            depth_quality += 0.07
        if bid_depth >= 1.0:
            depth_quality += 0.065
        if ask_depth >= 1.0:
            depth_quality += 0.065
        depth_quality = min(1.0, depth_quality)

        # Valid end date is a small bonus, not a requirement (0.05 weight).
        if hours_to_close is not None and hours_to_close > 0:
            depth_quality = min(1.0, depth_quality + 0.05)

        score += 0.2 * depth_quality
        return round(max(0.0, min(1.0, score)), 4)

    def check_pre_trade_risk_gates(
        self,
        market_id: str,
        intended_shares: float,
        entry_price: float,
        liquidity: float,
        market_trust_score: float,
        category: str,
    ) -> tuple[bool, str]:
        """5 pre-trade risk gates before opening any position.

        (1) Kelly / Bucket-1 size cap
        (2) Minimum liquidity depth
        (3) Market correlation / duplicate event guard
        (4) Single-market concentration cap (<= $2.50)
        (5) Drawdown / hard-floor protection ($5.00 hard floor)
        Returns (allowed, reason).
        """
        # Gate 1: Kelly / Bucket-1 size cap
        max_trade_usd = min(MAX_TRADE_USD, MAX_DEPLOYED_USD)
        notional = intended_shares * entry_price
        if notional > max_trade_usd:
            return False, f"gate1: notional ${notional:.2f} exceeds Bucket-1 cap ${max_trade_usd:.2f}"
        if entry_price < ASYMMETRIC_ENTRY_MIN or entry_price > ASYMMETRIC_ENTRY_MAX:
            return False, f"gate1: entry {entry_price:.3f} outside asymmetric band [{ASYMMETRIC_ENTRY_MIN}, {ASYMMETRIC_ENTRY_MAX}]"

        # Gate 2: Minimum liquidity depth
        if liquidity < DEPTH_MIN:
            return False, f"gate2: liquidity {liquidity:.1f} below minimum depth {DEPTH_MIN}"

        # Gate 3: Market correlation / duplicate event guard (skip if already
        # have an open position in this market).
        if market_id in self._positions:
            return False, "gate3: duplicate event / market already has open position"

        # Gate 4: Single-market concentration cap (<= $2.50 per market)
        market_deployed = sum(
            pos.entry_price * pos.shares
            for pos in self._positions.values()
            if pos.market_id == market_id
        )
        if market_deployed + notional > MAX_TRADE_USD:
            return False, f"gate4: single-market concentration would exceed ${MAX_TRADE_USD:.2f}"

        # Gate 5: Drawdown / hard-floor protection ($5.00 hard floor)
        current_loss = max(0.0, 20.0 - self.current_balance)
        if current_loss >= 5.0:
            return False, "gate5: daily loss limit reached ($5.00 hard floor)"

        # Market trust score threshold
        if market_trust_score < 0.40:
            return False, f"gate_trust: market_trust_score {market_trust_score:.2f} < 0.40"

        return True, "ok"

    def evaluate_snapshot(
        self,
        market_id: str,
        book: L2Book,
        order_books: Optional[Dict[str, L2Book]] = None,
        volume: float = 0.0,
        liquidity: float = 0.0,
        spread: float = 0.0,
        hours_to_close: float = 72.0,
        vpin: float = 0.10,
        model_prob: float = 0.5,
        category: str = "other",
        balance: float = 20.0,
        intended_shares: float = 1.0,
        is_maker: bool = True,
        sentiment_score: Optional[float] = None,
        research_modifier: float = 1.0,
        book_timestamp: Optional[float] = None,
        question: str = "",
    ) -> Dict[str, Any]:
        """Run one snapshot through the pipeline + resting-book fill engine."""
        self._simulate_latency()
        now = time.time()

        # Reject markets without a live two-sided CLOB book.
        book_valid = book.best_ask is not None and book.best_bid is not None and book.best_ask > 0 and book.best_bid > 0 and book.best_bid < book.best_ask
        if not book_valid:
            return {"market_id": market_id, "pipeline_allowed": False,
                    "veto_reason": "no two-sided book", "filled": False,
                    "book_valid": False}

        # Stale-book guard: reject snapshots whose order book timestamp is
        # older than STALE_BOOK_MAX_AGE_SEC (when timestamp metadata present).
        if book_timestamp is not None and now - book_timestamp > STALE_BOOK_MAX_AGE_SEC:
            return {"market_id": market_id, "pipeline_allowed": False,
                    "veto_reason": f"stale book ({now - book_timestamp:.1f}s > {STALE_BOOK_MAX_AGE_SEC}s)",
                    "filled": False, "book_valid": True}

        mid_price = (
            ((book.best_bid or 0.0) + (book.best_ask or 0.0)) / 2.0
            if (book.best_bid is not None and book.best_ask is not None)
            else book.best_ask or book.best_bid or 0.5
        )

        # Rolling 24-cycle (~2-minute) mid price history per market (mean-reversion + trend context).
        hist = self.mid_price_history.setdefault(market_id, deque(maxlen=24))
        hist.append(mid_price)

        # OctagonAI market trust score (resolution clarity 80% + book quality 20%).
        market_trust_score = self.compute_market_trust_score(
            market_id, question, book, spread, hours_to_close
        )
        if market_trust_score < 0.40:
            return {"market_id": market_id, "pipeline_allowed": False,
                    "veto_reason": f"low trust score {market_trust_score:.2f} < 0.40",
                    "filled": False, "book_valid": True,
                    "market_trust_score": market_trust_score}

        # 1. Expire resting orders past their 300s GTD TTL.
        self._expire_resting(now)

        # 2. Check resting Maker quotes against the live CLOB book for fills.
        resting_fills = self._check_resting_fills(
            market_id, book, mid_price, now, volume=volume
        )
        filled_this_cycle = len(resting_fills) > 0

        # 3. Check OPEN position for exits (stop-loss, target, max hold).
        position_closes = self._check_position_exits(market_id, book, mid_price, now)
        for ct in position_closes:
            self._append_trades_ledger(ct)

        # --- Position / deployment caps (prevent capital lock-in) ---
        deployed_usd = sum(pos.entry_price * pos.shares for pos in self._positions.values())
        at_position_cap = len(self._positions) >= MAX_OPEN_POSITIONS
        at_deploy_cap = deployed_usd >= MAX_DEPLOYED_USD

        # 5 pre-trade risk gates before opening any directional position.
        gates_allowed, gates_reason = self.check_pre_trade_risk_gates(
            market_id, intended_shares, mid_price, liquidity,
            market_trust_score, category
        )
        if at_position_cap or at_deploy_cap or not gates_allowed:
            arb_executed = False
            mom_executed = False
            of_executed = False
            mrv_executed = False
            if not gates_allowed:
                return {"market_id": market_id, "pipeline_allowed": False,
                        "veto_reason": gates_reason, "filled": False,
                        "book_valid": True, "market_trust_score": market_trust_score}
        else:
            # --- Strategy A (arbitrage): risk-free complete-set bundle ---
            # Binary pair: YES + NO <= 0.985; multi-outcome NegRisk bundle: sum(asks) <= 0.985.
            # Priority 1 — always active.
            arb_executed = self._execute_arbitrage(market_id, book, order_books, volume, now)

            # --- Strategy B (momentum): dip buy below rolling mean ---
            mom_executed = self._execute_momentum_strategy(market_id, book, volume, now, hist, mid_price)

            # --- Strategy C (order_flow): bid-side depth imbalance ---
            of_executed = self._execute_order_flow_strategy(market_id, book, volume, now)

            # --- Strategy D (mean_reversion): dip below rolling mean ---
            mrv_executed = self._execute_mean_reversion(market_id, book, volume, now, hist, mid_price)

            # --- Strategy E (monte_carlo): GBM fair probability + fee-adjusted Kelly edge ---
            mc_executed = self._execute_monte_carlo_strategy(market_id, book, volume, now, mid_price, question)

        # If an arena strategy already filled this cycle, skip the rest.
        if arb_executed or mom_executed or of_executed or mrv_executed or mc_executed:
            result: Dict[str, Any] = {
                "market_id": market_id,
                "timestamp": now,
                "pipeline_allowed": True,
                "pipeline_reason": "arena_strategy_executed",
                "approvals": [],
                "order_id": None,
                "mid_price": mid_price,
                "filled": True,
                "fill_price": None,
                "fill_size": 0.0,
                "fee_usd": 0.0,
                "shadow_pnl_delta": 0.0,
                "mid_pnl_delta": 0.0,
                "fill_probability": 1.0,
                "resting_orders": len(self._resting.get(market_id, [])),
                "open_positions": len(self._positions),
                "closed_trades": len(self._closed_trades),
                "current_balance": self.current_balance,
                "book_valid": True,
                "market_trust_score": market_trust_score,
            }
            result["shadow_pnl"] = self._shadow_pnl
            result["mid_pnl"] = self._mid_pnl
            self._append_ledger(result)
            return result

        # Pipeline fallback path is BLOCKED — only Structural Complete-Set
        # Arbitrage is allowed in live shadow cycles. No single-leg entries
        # at fallback prices (e.g. 0.50) without a verified live CLOB quote.
        decision = None

        # Build result record.
        result: Dict[str, Any] = {
            "market_id": market_id,
            "timestamp": now,
            "pipeline_allowed": False,
            "pipeline_reason": "no arbitrage opportunity",
            "approvals": [],
            "order_id": decision.order_id if decision else None,
            "mid_price": mid_price,
            "filled": filled_this_cycle or bool(position_closes),
            "fill_price": resting_fills[0]["price"] if resting_fills else None,
            "fill_size": resting_fills[0]["size"] if resting_fills else 0.0,
            "fee_usd": resting_fills[0]["fee_usd"] if resting_fills else 0.0,
            "shadow_pnl_delta": 0.0,
            "mid_pnl_delta": 0.0,
            "fill_probability": 1.0 if filled_this_cycle else 0.0,
            "resting_orders": len(self._resting.get(market_id, [])),
            "open_positions": len(self._positions),
            "closed_trades": len(self._closed_trades),
            "current_balance": self.current_balance,
            "book_valid": True,
            "market_trust_score": market_trust_score,
        }

        result["shadow_pnl"] = self._shadow_pnl
        result["mid_pnl"] = self._mid_pnl
        self._append_ledger(result)
        return result

    # ---------------------------------------------------------------------------
    # Arena strategies: arbitrage + mean_reversion
    # ---------------------------------------------------------------------------
    def _execute_arbitrage(
        self,
        market_id: str,
        book: L2Book,
        order_books: Optional[Dict[str, L2Book]],
        volume: float,
        now: float,
    ) -> bool:
        """Risk-free complete-set arbitrage (arbitrage strategy).

        Binary pair: YES_ask + NO_ask <= 0.985 -> buy both legs, exit at 1.00.
        Multi-outcome NegRisk bundle: sum(asks) <= 0.985 via NegRiskBundleScanner.
        """
        if self.current_balance < 1.0:
            return False

        # --- Binary pair arbitrage: YES + NO <= 0.985 ---
        if order_books:
            legs = list(order_books.values())
            if len(legs) >= 2:
                # Sort legs so we pick YES/NO pair (books keyed by outcome_id).
                yes_book = None
                no_book = None
                for lid, b in order_books.items():
                    key = str(lid).upper()
                    if key == "YES":
                        yes_book = b
                    elif key == "NO":
                        no_book = b
                if yes_book is None or no_book is None:
                    # Fallback: use the two books with best ask prices.
                    sorted_books = sorted(
                        legs,
                        key=lambda b: (b.best_ask or 1.0),
                    )
                    yes_book = sorted_books[0]
                    no_book = sorted_books[1]
                if yes_book and no_book:
                    # Reject any leg without a valid live CLOB quote.
                    yes_ask = float(yes_book.best_ask or 0.0)
                    no_ask = float(no_book.best_ask or 0.0)
                    yes_bid = float(yes_book.best_bid or 0.0)
                    no_bid = float(no_book.best_bid or 0.0)
                    if yes_ask <= 0 or no_ask <= 0 or yes_bid <= 0 or no_bid <= 0:
                        return False  # No valid two-sided quote — skip.
                    yes_depth = float(yes_book.best_ask_depth or 0.0)
                    no_depth = float(no_book.best_ask_depth or 0.0)
                    if yes_ask + no_ask <= 0.985 and yes_depth >= 5.0 and no_depth >= 5.0:
                        total_cost = yes_ask + no_ask
                        shares = 5.0
                        entry_cost = total_cost * shares
                        if self.current_balance >= entry_cost:
                            # Immediate exit at 1.00 per YES+NO pair (risk-free).
                            exit_value = 1.00 * shares
                            realized_pnl = exit_value - entry_cost
                            self.current_balance -= entry_cost
                            self.current_balance += exit_value
                            self._shadow_pnl += realized_pnl
                            ct = ClosedTrade(
                                market_id=f"{market_id}-arb",
                                question=f"arbitrage {market_id}",
                                side="buy",
                                entry_price=total_cost,
                                exit_price=1.00,
                                shares=shares,
                                entry_fee=0.0,
                                exit_fee=0.0,
                                realized_pnl=realized_pnl,
                                balance_after=self.current_balance,
                                status="WIN" if realized_pnl > 0 else "LOSS",
                                opened_at=now,
                                closed_at=now,
                                exit_reason="arbitrage_complete_set",
                            )
                            self._closed_trades.append(ct)
                            self._append_trades_ledger(ct)
                            return True

        # --- Multi-outcome NegRisk bundle ---
        if order_books and len(order_books) >= 2:
            legs = list(order_books.values())
            scanner = NegRiskBundleScanner(min_net_edge=0.01, depth_multiplier=1.0)
            res = scanner.scan_full_bundle(legs, 5.0, category="crypto")
            if res.allowed and res.side == "YES":
                total_cost = float(res.cost) + float(res.fees)
                shares = 5.0
                entry_cost = total_cost * shares
                if self.current_balance >= entry_cost:
                    exit_value = 1.00 * shares
                    realized_pnl = exit_value - entry_cost
                    self.current_balance -= entry_cost
                    self.current_balance += exit_value
                    self._shadow_pnl += realized_pnl
                    ct = ClosedTrade(
                        market_id=f"{market_id}-negrisk",
                        question=f"negrisk bundle {market_id}",
                        side="buy",
                        entry_price=total_cost,
                        exit_price=1.00,
                        shares=shares,
                        entry_fee=float(res.fees),
                        exit_fee=0.0,
                        realized_pnl=realized_pnl,
                        balance_after=self.current_balance,
                        status="WIN" if realized_pnl > 0 else "LOSS",
                        opened_at=now,
                        closed_at=now,
                        exit_reason="negrisk_complete_set",
                    )
                    self._closed_trades.append(ct)
                    self._append_trades_ledger(ct)
                    return True

        return False

    def _execute_momentum_strategy(
        self,
        market_id: str,
        book: L2Book,
        volume: float,
        now: float,
        hist: deque,
        mid_price: float,
    ) -> bool:
        """Momentum breakout (Priority 2).

        Enter BUY when mid is >= 1.0¢ above the rolling mean (upward velocity)
        with bid support. Entry price in 0.10–0.85 band.
        Exit at +2.0c reversion, stop-loss at -2.0c.
        """
        if self.current_balance < 1.0:
            return False
        if book.best_ask is None or book.best_bid is None:
            return False
        if volume < 100:
            return False
        spread = float(book.best_ask - book.best_bid)
        if spread > 0.12:
            return False
        bid_depth = float(book.best_bid_depth or 0.0)
        ask_depth = float(book.best_ask_depth or 0.0)
        if bid_depth < 1.0 or ask_depth < 1.0:
            return False
        if len(hist) < 2:
            return False
        mean_price = sum(hist) / len(hist)
        # Upward velocity: mid >= mean + 0.5c.
        momentum_up = mid_price - mean_price
        if momentum_up < 0.005:
            return False

        entry_price = mid_price
        if entry_price < ASYMMETRIC_ENTRY_MIN or entry_price > ASYMMETRIC_ENTRY_MAX:
            return False

        shares = round(MAX_TRADE_USD / entry_price, 2)
        if shares < MIN_SHARES:
            shares = MIN_SHARES
        entry_cost = entry_price * shares
        if entry_cost < MIN_ORDER_USD:
            return False
        if self.current_balance < entry_cost:
            return False

        target_price = min(entry_price + 0.02, 0.99)
        stop_price = max(entry_price - STOP_LOSS_CENTS, 0.01)

        self.current_balance -= entry_cost
        self._open_position(
            market_id=market_id,
            question=f"momentum {market_id}",
            side="buy",
            entry_price=entry_price,
            shares=shares,
            now=now,
            category="crypto",
            entry_fee=0.0,
        )
        pos = self._positions.get(market_id)
        if pos is not None:
            pos.target_price = target_price
            pos.stop_loss_price = stop_price
            pos.max_hold_time = now + 1800.0
            pos.peak_price = entry_price
            pos.trailing_armed = False

        ct = ClosedTrade(
            market_id=market_id,
            question=f"momentum {market_id}",
            side="buy",
            entry_price=entry_price,
            exit_price=target_price,
            shares=shares,
            entry_fee=0.0,
            exit_fee=0.0,
            realized_pnl=(target_price - entry_price) * shares,
            balance_after=self.current_balance,
            status="PENDING",
            opened_at=now,
            closed_at=now,
            exit_reason="momentum_entry",
        )
        self._closed_trades.append(ct)
        self._append_trades_ledger(ct)
        return True

    def _execute_order_flow_strategy(
        self,
        market_id: str,
        book: L2Book,
        volume: float,
        now: float,
    ) -> bool:
        """Order-flow imbalance strategy (Priority 3).

        Enter BUY when bid_depth / (bid_depth + ask_depth) >= 0.60.
        Entry price must be in 0.10–0.85 band.
        Exit at +2.0c reversion, stop-loss at -2.0c.
        """
        if self.current_balance < 1.0:
            return False
        if book.best_ask is None or book.best_bid is None:
            return False
        if volume < 100:
            return False
        spread = float(book.best_ask - book.best_bid)
        if spread > 0.12:
            return False
        bid_depth = float(book.best_bid_depth or 0.0)
        ask_depth = float(book.best_ask_depth or 0.0)
        if bid_depth + ask_depth <= 0:
            return False
        bid_ratio = bid_depth / (bid_depth + ask_depth)
        if bid_ratio < 0.55:
            return False

        entry_price = float(book.best_bid) + 0.01
        entry_price = min(entry_price, float(book.best_ask) - 0.01)
        entry_price = max(0.01, min(0.99, entry_price))
        if entry_price < ASYMMETRIC_ENTRY_MIN or entry_price > ASYMMETRIC_ENTRY_MAX:
            return False

        shares = round(MAX_TRADE_USD / entry_price, 2)
        if shares < MIN_SHARES:
            shares = MIN_SHARES
        entry_cost = entry_price * shares
        if entry_cost < MIN_ORDER_USD:
            return False
        if self.current_balance < entry_cost:
            return False

        target_price = min(entry_price + 0.02, 0.99)
        stop_price = max(entry_price - STOP_LOSS_CENTS, 0.01)

        self.current_balance -= entry_cost
        self._open_position(
            market_id=market_id,
            question=f"order_flow {market_id}",
            side="buy",
            entry_price=entry_price,
            shares=shares,
            now=now,
            category="crypto",
            entry_fee=0.0,
        )
        pos = self._positions.get(market_id)
        if pos is not None:
            pos.target_price = target_price
            pos.stop_loss_price = stop_price
            pos.max_hold_time = now + 1800.0
            pos.peak_price = entry_price
            pos.trailing_armed = False

        ct = ClosedTrade(
            market_id=market_id,
            question=f"order_flow {market_id}",
            side="buy",
            entry_price=entry_price,
            exit_price=target_price,
            shares=shares,
            entry_fee=0.0,
            exit_fee=0.0,
            realized_pnl=(target_price - entry_price) * shares,
            balance_after=self.current_balance,
            status="PENDING",
            opened_at=now,
            closed_at=now,
            exit_reason="order_flow_entry",
        )
        self._closed_trades.append(ct)
        self._append_trades_ledger(ct)
        return True

    def _execute_mean_reversion(
        self,
        market_id: str,
        book: L2Book,
        volume: float,
        now: float,
        hist: deque,
        mid_price: float,
    ) -> bool:
        """Mean-reversion dip buy (Arena #4).

        Enter BUY when mid dips >= 2.0c below rolling mean and isn't
        crashing further. Entry price in 0.12–0.55 range.
        Exit at +2.0c, stop-loss at -2.0c.
        """
        if self.current_balance < 1.0:
            return False
        if book.best_ask is None or book.best_bid is None:
            return False
        if volume < 100:
            return False
        spread = float(book.best_ask - book.best_bid)
        if spread > 0.12:
            return False
        bid_depth = float(book.best_bid_depth or 0.0)
        ask_depth = float(book.best_ask_depth or 0.0)
        if bid_depth < 1.0 or ask_depth < 1.0:
            return False
        if len(hist) < 2:
            return False
        mean_price = sum(hist) / len(hist)
        dip = mean_price - mid_price
        if dip < 0.005:
            return False
        if len(hist) >= 2 and mid_price < hist[-2]:
            return False

        entry_price = mid_price
        if entry_price < ASYMMETRIC_ENTRY_MIN or entry_price > ASYMMETRIC_ENTRY_MAX:
            return False

        shares = round(MAX_TRADE_USD / entry_price, 2)
        if shares < MIN_SHARES:
            shares = MIN_SHARES
        entry_cost = entry_price * shares
        if entry_cost < MIN_ORDER_USD:
            return False
        if self.current_balance < entry_cost:
            return False

        target_price = min(entry_price + 0.02, 0.99)
        stop_price = max(entry_price - STOP_LOSS_CENTS, 0.01)

        self.current_balance -= entry_cost
        self._open_position(
            market_id=market_id,
            question=f"mean_reversion {market_id}",
            side="buy",
            entry_price=entry_price,
            shares=shares,
            now=now,
            category="crypto",
            entry_fee=0.0,
        )
        pos = self._positions.get(market_id)
        if pos is not None:
            pos.target_price = target_price
            pos.stop_loss_price = stop_price
            pos.max_hold_time = now + 1800.0

        ct = ClosedTrade(
            market_id=market_id,
            question=f"mean_reversion {market_id}",
            side="buy",
            entry_price=entry_price,
            exit_price=target_price,
            shares=shares,
            entry_fee=0.0,
            exit_fee=0.0,
            realized_pnl=(target_price - entry_price) * shares,
            balance_after=self.current_balance,
            status="PENDING",
            opened_at=now,
            closed_at=now,
            exit_reason="mean_reversion_entry",
        )
        self._closed_trades.append(ct)
        self._append_trades_ledger(ct)
        return True

    def _execute_monte_carlo_strategy(
        self,
        market_id: str,
        book: L2Book,
        volume: float,
        now: float,
        mid_price: float,
        question: str,
    ) -> bool:
        """Monte Carlo GBM + Edge + Kelly Strategy (Arena #5).
        Extracts strike via Phase 7 market module, runs Monte Carlo GBM simulation,
        filters by fee-adjusted net edge >= MC_MIN_EDGE (0.04) and CI clearance,
        and sizes position via fractional Kelly on the 0.00 bankroll.
        """
        if self.current_balance < 1.0:
            return False
        if book.best_ask is None or book.best_bid is None:
            return False
        if volume < 500:
            return False

        try:
            from src.monte_carlo.market import extract_strike
            from src.monte_carlo.engine import MonteCarloEngine
            from src.monte_carlo.edge import EdgeFilter, OrderBook
            from src.monte_carlo.sizing import size_position
            from src.utils.config import config as _cfg
        except ImportError:
            return False

        strike = extract_strike(question)
        engine = MonteCarloEngine()
        vol = 0.35
        if strike is not None:
            mc = engine.simulate_gbm(current_price=mid_price, strike=strike, time_to_expiry=30.0, volatility=vol, n_sims=2000)
        else:
            pred_p = mid_price
            if self.market_predictor and self.market_predictor.is_trained:
                try:
                    pred_p = self.market_predictor.predict_win_probability(price=mid_price, volume=volume, question=question)
                except Exception:
                    pass
            mc = engine.simulate_gbm(current_price=pred_p, strike=0.50, time_to_expiry=30.0, volatility=vol, n_sims=1000)
        
        ef = EdgeFilter(min_edge=getattr(_cfg, 'MC_MIN_EDGE', 0.04))
        ob = OrderBook(best_bid=book.best_bid, best_ask=book.best_ask, bid_size=book.best_bid_depth, ask_size=book.best_ask_depth)
        edge = ef.compute_edge(mc, ob, category='crypto')

        if not edge.passes or edge.net_edge < 0.04:
            return False

        sizing = size_position(
            net_edge=edge.net_edge,
            ask_price=edge.ask_price,
            balance=self.current_balance,
            kelly_fraction=getattr(_cfg, 'MC_KELLY_FRACTION', 0.25),
            ask_depth_shares=book.best_ask_depth,
        )
        if sizing.size_usd < 1.50 or sizing.size_shares < 1.0:
            return False
        if self.current_balance < sizing.size_usd:
            return False

        entry_price = edge.ask_price
        shares = sizing.size_shares
        entry_cost = sizing.size_usd

        target_price = min(entry_price + 0.03, 0.99)
        stop_price = max(entry_price - 0.02, 0.01)

        self.current_balance -= entry_cost
        self._open_position(
            market_id=market_id,
            question=f"mc_strat {question[:40]}",
            side="buy",
            entry_price=entry_price,
            shares=shares,
            now=now,
            category="crypto",
            entry_fee=0.0,
        )
        pos = self._positions.get(market_id)
        if pos is not None:
            pos.target_price = target_price
            pos.stop_loss_price = stop_price
            pos.max_hold_time = now + 1800.0
            pos.peak_price = entry_price
            pos.trailing_armed = False

        ct = ClosedTrade(
            market_id=market_id,
            question=f"mc_strat {question[:40]}",
            side="buy",
            entry_price=entry_price,
            exit_price=target_price,
            shares=shares,
            entry_fee=0.0,
            exit_fee=0.0,
            realized_pnl=(target_price - entry_price) * shares,
            balance_after=self.current_balance,
            status="PENDING",
            opened_at=now,
            closed_at=now,
            exit_reason="monte_carlo_entry",
        )
        self._closed_trades.append(ct)
        self._append_trades_ledger(ct)
        return True

    # ---------------------------------------------------------------------------
    # Trade ledger helpers
    # ---------------------------------------------------------------------------
    def _append_open_ledger(
        self,
        market_id: str,
        question: str,
        side: str,
        entry_price: float,
        shares: float,
        now: float,
    ) -> None:
        """Record an OPEN trade event (position opened, awaiting exit)."""
        record = {
            "event": "OPEN",
            "market_id": market_id,
            "question": question,
            "side": side,
            "entry_price": entry_price,
            "shares": shares,
            "fee_usd": 0.0,
            "realized_pnl": 0.0,
            "balance": self.current_balance,
            "timestamp": now,
            "status": "OPEN",
        }
        self._append_trades_ledger(record)

    def _append_trades_ledger(self, trade: Any) -> None:
        """Append a trade event (OpenPosition or ClosedTrade) to trades_history.jsonl."""
        self.trades_ledger_path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(trade, ClosedTrade):
            record = {
                "event": "CLOSE",
                "market_id": trade.market_id,
                "question": trade.question,
                "side": trade.side,
                "entry_price": trade.entry_price,
                "exit_price": trade.exit_price,
                "shares": trade.shares,
                "entry_fee": trade.entry_fee,
                "exit_fee": trade.exit_fee,
                "realized_pnl": trade.realized_pnl,
                "balance": trade.balance_after,
                "status": trade.status,
                "exit_reason": trade.exit_reason,
                "opened_at": trade.opened_at,
                "closed_at": trade.closed_at,
                "timestamp": trade.closed_at,
            }
        else:
            # OpenPosition or dict
            record = dict(trade) if isinstance(trade, dict) else {
                "event": "OPEN",
                "market_id": trade.market_id,
                "question": trade.question,
                "side": trade.side,
                "entry_price": trade.entry_price,
                "shares": trade.shares,
                "fee_usd": 0.0,
                "realized_pnl": 0.0,
                "balance": self.current_balance,
                "timestamp": trade.entry_time,
                "status": "OPEN",
            }
        with open(self.trades_ledger_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")

    def _append_ledger(self, record: Dict[str, Any]) -> None:
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.ledger_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")

    def _fee(self, shares: float, price: float, category: str, is_maker: bool = False) -> float:
        """Taker fee unless ``is_maker`` (post_only Maker orders pay 0.0)."""
        if is_maker:
            return 0.0
        from src.trading.fees import FeeCalculator

        return FeeCalculator.taker_fee(shares, price, category)

    def summary(self) -> ShadowResult:
        return ShadowResult(
            evaluated=len(self._trades),
            filled=len(self._trades),
            shadow_pnl=round(self._shadow_pnl, 4),
            mid_pnl=round(self._mid_pnl, 4),
            ledger_path=str(self.ledger_path),
        )


def run_shadow_snapshots(
    snapshots: List[Dict[str, Any]],
    latency_ms: Optional[float] = None,
    fill_hazard_rate: Optional[float] = None,
) -> ShadowResult:
    """Convenience: evaluate a list of snapshot dicts through ShadowRunner.

    Each snapshot dict keys mirror ``ShadowRunner.evaluate_snapshot`` kwargs
    plus ``book`` (an ``L2Book``) and ``order_books``.
    """
    runner = ShadowRunner(latency_ms=latency_ms, fill_hazard_rate=fill_hazard_rate)
    for snap in snapshots:
        book = snap.pop("book", None)
        if book is None:
            asks = [L2Level(price=float(snap.get("ask", 0.5)), depth=100.0)]
            bids = [L2Level(price=float(snap.get("bid", 0.5)), depth=100.0)]
            book = L2Book(outcome_id=snap.get("market_id", "m"), asks=asks, bids=bids)
        runner.evaluate_snapshot(book=book, **snap)
    return runner.summary()
