"""
Edge & Fee-Adjusted EV Filter.

Takes a MonteCarloResult and a CLOB orderbook, computes net edge after
spread, estimated slippage, and Polymarket taker fees. A trade signal
fires only if net_edge >= MIN_EDGE_THRESHOLD AND the entire CI clears
the market price.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Optional

from src.monte_carlo.engine import MonteCarloResult
from src.utils.config import config

# Polymarket taker fee: fee = C * rate * p * (1 - p)
# Prefer the canonical schedule when available; inline fallback keeps this
# module importable on branches where protocol/v2.py hasn't landed yet.
try:
    from src.protocol.v2 import TakerFeeSchedule

    def _taker_fee(shares: float, price: float, category: str) -> float:
        return TakerFeeSchedule.taker_fee(shares, price, category)

except ImportError:
    try:
        from src.trading.fees import FeeCalculator  # type: ignore

        def _taker_fee(shares: float, price: float, category: str) -> float:
            return FeeCalculator.taker_fee(shares, price, category)

    except ImportError:
        _CATEGORY_RATES = {
            "crypto": 0.07, "5m": 0.07, "15m": 0.07,
            "sports": 0.05, "economics": 0.05, "culture": 0.05,
            "weather": 0.05, "other": 0.05, "politics": 0.04,
            "finance": 0.04, "mentions": 0.04, "tech": 0.04,
            "geopolitics": 0.00,
        }

        def _taker_fee(shares: float, price: float, category: str) -> float:
            if shares <= 0 or not 0.0 <= price <= 1.0:
                return 0.0
            rate = _CATEGORY_RATES.get(str(category).strip().lower(), 0.05)
            return shares * rate * price * (1 - price)

logger = logging.getLogger(__name__)


@dataclass
class EdgeResult:
    """Result of edge computation against orderbook."""

    side: str  # "YES" or "NO" or "NONE"
    fair_prob: float
    ask_price: float  # best ask for chosen side
    bid_price: float  # best bid for chosen side
    gross_edge: float  # fair_prob - ask  (or 1-fair - bid)
    fee: float  # estimated taker fee per share
    slippage: float  # estimated slippage per share
    net_edge: float  # gross - fee - slippage
    ci_low: float
    ci_high: float
    passes: bool  # all gates pass?
    reason: str  # human-readable explanation
    metadata: dict = field(default_factory=dict)


@dataclass
class OrderBook:
    """Normalized orderbook snapshot (injectable for tests)."""

    best_bid: float = 0.0
    best_ask: float = 0.0
    bid_size: float = 0.0   # shares at best bid
    ask_size: float = 0.0   # shares at best ask
    # For NO side: no_bid = 1 - yes_ask, no_ask = 1 - yes_bid


class EdgeFilter:
    """Computes fee/slippage-adjusted edge against the orderbook."""

    def __init__(self, min_edge: Optional[float] = None) -> None:
        self.min_edge = config.MC_MIN_EDGE if min_edge is None else min_edge

    def compute_edge(
        self,
        mc: MonteCarloResult,
        book: OrderBook,
        category: str = "crypto",
        planned_size: float = 10.0,
    ) -> EdgeResult:
        """
        Compute net edge for both YES and NO, pick the better side.

        YES edge = fair_prob - yes_ask
        NO  edge = (1 - fair_prob) - no_ask   where no_ask = 1 - yes_bid
        """
        fair = mc.fair_prob
        yes_ask = book.best_ask
        yes_bid = book.best_bid

        # Fallbacks: if book empty, use midpoint derived from mc.current_price
        if yes_ask <= 0:
            yes_ask = mc.current_price
        if yes_bid <= 0:
            yes_bid = mc.current_price

        no_ask = max(0.0, 1.0 - yes_bid)

        # --- Fees (per share) ---
        yes_fee = _taker_fee(1.0, yes_ask, category) if yes_ask > 0 else 0.0
        no_fee = _taker_fee(1.0, no_ask, category) if no_ask > 0 else 0.0

        # --- Slippage estimate: spread/2 + depth penalty ---
        spread = yes_ask - yes_bid
        half_spread = spread / 2.0 if spread > 0 else 0.0
        # Depth penalty: if planned_size > available, walk book linearly
        def _slippage(available: float) -> float:
            if available <= 0:
                return half_spread * 2  # thin book penalty
            excess = max(0.0, planned_size - available)
            depth_penalty = 0.01 * (excess / max(available, 1.0))
            return half_spread + min(depth_penalty, 0.05)

        yes_slip = _slippage(book.ask_size)
        no_slip = _slippage(book.bid_size)

        # --- Gross and net edges ---
        yes_gross = fair - yes_ask
        no_gross = (1.0 - fair) - no_ask

        yes_net = yes_gross - yes_fee - yes_slip
        no_net = no_gross - no_fee - no_slip

        # --- Pick best side ---
        if yes_net >= no_net:
            side, gross, net, fee, slip, ask_p, bid_p = (
                "YES", yes_gross, yes_net, yes_fee, yes_slip, yes_ask, yes_bid,
            )
            ci_clears = mc.ci_low > ask_p
        else:
            side, gross, net, fee, slip, ask_p, bid_p = (
                "NO", no_gross, no_net, no_fee, no_slip, no_ask, 1.0 - yes_ask if yes_ask else 0.0,
            )
            # NO fair prob = 1 - fair; its CI is (1-ci_high, 1-ci_low)
            ci_clears = (1.0 - mc.ci_high) > ask_p

        passes_edge = net >= self.min_edge
        passes = passes_edge and ci_clears

        if not passes:
            reasons = []
            if not passes_edge:
                reasons.append(f"net_edge {net:.4f} < min {self.min_edge:.4f}")
            if not ci_clears:
                reasons.append("CI does not clear market price")
            reason = "; ".join(reasons)
            chosen_side = "NONE" if not passes_edge else side
        else:
            reason = f"{side} edge {net:.4f} >= {self.min_edge:.4f}, CI clears {ask_p:.4f}"
            chosen_side = side

        return EdgeResult(
            side=chosen_side,
            fair_prob=fair,
            ask_price=float(ask_p),
            bid_price=float(bid_p),
            gross_edge=float(gross),
            fee=float(fee),
            slippage=float(slip),
            net_edge=float(net),
            ci_low=mc.ci_low,
            ci_high=mc.ci_high,
            passes=bool(passes),
            reason=reason,
            metadata={
                "yes_net": float(yes_net),
                "no_net": float(no_net),
                "yes_gross": float(yes_gross),
                "no_gross": float(no_gross),
                "spread": float(spread),
                "category": category,
                "planned_size": planned_size,
            },
        )
