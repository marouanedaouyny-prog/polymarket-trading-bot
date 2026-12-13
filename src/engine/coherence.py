"""Logical coherence / full NegRisk bundle scanner over real L2 depth."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Dict, List, Optional

from src.protocol.v2 import TakerFeeSchedule


@dataclass
class BundleLeg:
    outcome_id: str
    best_ask: Optional[float] = None
    ask_depth: float = 0.0
    best_bid: Optional[float] = None
    bid_depth: float = 0.0


@dataclass
class MonotonicPair:
    """If ``implies`` resolves YES then ``implied`` must also resolve YES."""

    implies: str
    implied: str


@dataclass
class CoherenceResult:
    allowed: bool
    reason: str
    side: str = ""
    gross: float = 0.0
    fees: float = 0.0
    required_depth: float = 0.0


class CoherenceScanner:
    """Never accepts a partial set or an order book without real depth."""

    def __init__(self, depth_multiplier: float = 2.0) -> None:
        self.depth_multiplier = depth_multiplier

    @staticmethod
    def _complete(legs: List[BundleLeg], side: str) -> bool:
        for leg in legs:
            price = leg.best_ask if side == "YES" else leg.best_bid
            depth = leg.ask_depth if side == "YES" else leg.bid_depth
            if price is None or price <= 0 or price >= 1 or depth <= 0:
                return False
        return bool(legs)

    def scan_bundle(
        self,
        legs: List[BundleLeg],
        intended_shares: float,
        category: str = "other",
    ) -> CoherenceResult:
        if not legs or intended_shares <= 0:
            return CoherenceResult(False, "empty bundle or size")

        required = intended_shares * self.depth_multiplier
        # Full YES set: every ask price + fees must be < 1.00.
        if self._complete(legs, "YES"):
            total_ask = sum(float(leg.best_ask or 0) for leg in legs)
            fees = sum(
                TakerFeeSchedule.taker_fee(intended_shares, float(leg.best_ask or 0), category)
                for leg in legs
            )
            if all(leg.ask_depth >= required for leg in legs):
                if total_ask + fees < 1.0:
                    return CoherenceResult(
                        True, "full YES bundle", "YES", total_ask, fees, required
                    )
                return CoherenceResult(False, "YES bundle cost >= 1.00 after fees", "YES", total_ask, fees)

        # Full NO set: every bid price must sum > 1.00.
        if self._complete(legs, "NO"):
            total_bid = sum(float(leg.best_bid or 0) for leg in legs)
            fees = sum(
                TakerFeeSchedule.taker_fee(intended_shares, 1 - float(leg.best_bid or 0), category)
                for leg in legs
            )
            if all(leg.bid_depth >= required for leg in legs):
                if total_bid > 1.0:
                    return CoherenceResult(
                        True, "full NO bundle", "NO", total_bid, fees, required
                    )
                return CoherenceResult(False, "NO bundle bid sum <= 1.00", "NO", total_bid, fees)

        return CoherenceResult(False, "partial set or insufficient real depth")

    def scan_ladder(
        self,
        pairs: List[MonotonicPair],
        books: Dict[str, BundleLeg],
        intended_shares: float,
        category: str = "other",
    ) -> CoherenceResult:
        """Buy YES(implied) + NO(implies) for a logical implication."""
        required = intended_shares * self.depth_multiplier
        best: Optional[CoherenceResult] = None
        for pair in pairs:
            yes_leg = books.get(pair.implied)
            no_leg = books.get(pair.implies)
            if yes_leg is None or no_leg is None:
                continue
            if (
                yes_leg.best_ask is None
                or no_leg.best_bid is None
                or yes_leg.ask_depth < required
                or no_leg.bid_depth < required
            ):
                continue
            cost = float(yes_leg.best_ask) + (1.0 - float(no_leg.best_bid))
            fees = TakerFeeSchedule.taker_fee(intended_shares, float(yes_leg.best_ask), category)
            if cost + fees < 1.0:
                candidate = CoherenceResult(
                    True,
                    f"ladder {pair.implies}->{pair.implied}",
                    "YES+NO",
                    cost,
                    fees,
                    required,
                )
                if best is None or candidate.gross < best.gross:
                    best = candidate
        return best or CoherenceResult(False, "no ladder with full depth and post-fee edge")
