"""
Two deterministic quantitative scanners for Phase 2.

Scanner A — Logical Coherence & Full NegRisk Bundle Scanner:
  * Full YES bundle: sum(asks) + taker_fees < 1.00 - min_net_edge (all legs,
    real depth >= 2.5x clip). Partial sets are strictly forbidden.
  * Full NO bundle: sum(bids) - taker_fees > 1.00 + min_net_edge.
  * Monotonicity pairs: event A implies event B -> buy YES(B) + NO(A) when
    ask(B) + (1 - bid(A)) + fees < 1.00 - min_net_edge.
  * Strike/Date monotonicity ladders: strike K1 < K2 implies
    YES(K1) >= YES(K2); expiration D1 < D2 implies YES(D1) >= YES(D2).
    An inversion (YES(K_i) < YES(K_{i+1})) is an arbitrage: buy YES(K_i),
    sell YES(K_{i+1}) (equiv. buy NO(K_{i+1})).

Scanner B — Logit-space Avellaneda-Stoikov Maker (with anti-pick-off + VPIN):
  * Strict eligibility: volume >= $50k, liquidity >= $5k, price in [0.10, 0.90],
    spread > 0.015, hours_to_close > 48, skip when VPIN > 0.35.
  * x_t = logit(p_t); r_x = x_t - q_t * gamma * sigma^2 * tau; delta_x via
    Avellaneda-Stoikov; map back via sigmoid; cross-quote arbitrage clamps.
  * Anti-pick-off: track fills/minute per market; widen spread 2.0x when
    fill rate > 3 fills/min; pull quotes when VPIN > 0.35.

Scanner C — Split-Merge Complete-Set Maker (Safe Mode):
  * Mint complete sets: 1.00 pUSD -> 1 YES + 1 NO.
  * Post two-sided post_only=True asks: ask_YES + ask_NO > 1.00 + min_spread.
  * MAX_LEAN_SHARES = 3.0: pause the leading side when inventory imbalance
    exceeds 3 shares.
  * Merge paired remainder back to pUSD.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from scipy.special import expit, logit

from src.protocol.v2 import TakerFeeSchedule


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------


@dataclass
@dataclass
class L2Level:
    """A single level of real L2 depth (price + size at that price)."""
    price: float
    depth: float


@dataclass
class L2Book:
    """Real L2 book for one outcome/market."""
    outcome_id: str
    asks: List[L2Level] = field(default_factory=list)
    bids: List[L2Level] = field(default_factory=list)

    @property
    def best_ask(self) -> Optional[float]:
        return self.asks[0].price if self.asks else None

    @property
    def best_bid(self) -> Optional[float]:
        return self.bids[0].price if self.bids else None

    @property
    def best_ask_depth(self) -> float:
        return self.asks[0].depth if self.asks else 0.0

    @property
    def best_bid_depth(self) -> float:
        return self.bids[0].depth if self.bids else 0.0


@dataclass
class ScanResult:
    allowed: bool
    reason: str
    side: str = ""
    legs: List[str] = field(default_factory=list)
    cost: float = 0.0
    fees: float = 0.0
    required_depth: float = 0.0
    vpin: float = 0.0
    toxic: bool = False


@dataclass
class QuoteResult:
    allowed: bool
    reason: str
    yes_bid: float = 0.0
    yes_ask: float = 0.0
    no_bid: float = 0.0
    no_ask: float = 0.0
    reservation_logit: float = 0.0
    spread_logit: float = 0.0
    vpin: float = 0.0
    toxic: bool = False


@dataclass
class SplitMergeQuote:
    """Result of SplitMergeMaker: two-sided post_only asks for YES and NO."""
    allowed: bool
    reason: str
    yes_ask: float = 0.0
    no_ask: float = 0.0
    yes_size: float = 0.0
    no_size: float = 0.0
    total_cost: float = 0.0
    spread_capture: float = 0.0
    inventory_imbalance: float = 0.0
    paused_side: Optional[str] = None  # "yes" or "no" if paused


@dataclass
class StrikeLadderResult:
    """Result of strike/date monotonicity ladder scan."""
    allowed: bool
    reason: str
    legs: List[str] = field(default_factory=list)
    cost: float = 0.0
    fees: float = 0.0
    apy: float = 0.0
    required_depth: float = 0.0


# ---------------------------------------------------------------------------
# Scanner A — NegRisk bundle + monotonicity (existing, preserved)
# ---------------------------------------------------------------------------


class NegRiskBundleScanner:
    """Full-set NegRisk bundle scanner over real L2 depth.

    Never accepts partial sets or thin books. Depth must be >= 2.5x the
    intended clip at every leg touched.
    """

    def __init__(self, min_net_edge: float = 0.01, depth_multiplier: float = 2.5) -> None:
        self.min_net_edge = min_net_edge
        self.depth_multiplier = depth_multiplier

    def _is_complete(self, legs: List[L2Book], side: str) -> bool:
        if not legs:
            return False
        for leg in legs:
            price = leg.best_ask if side == "YES" else leg.best_bid
            depth = leg.best_ask_depth if side == "YES" else leg.best_bid_depth
            if price is None or price <= 0.0 or price >= 1.0:
                return False
            if depth <= 0.0:
                return False
        return True

    def _real_depth_ok(self, legs: List[L2Book], side: str, intended_shares: float) -> bool:
        required = intended_shares * self.depth_multiplier
        for leg in legs:
            depth = leg.best_ask_depth if side == "YES" else leg.best_bid_depth
            if depth < required:
                return False
        return True

    def scan_full_bundle(
        self,
        legs: List[L2Book],
        intended_shares: float,
        category: str = "other",
    ) -> ScanResult:
        """YES bundle when sum(asks)+fees < 1.00 - edge; NO bundle when
        sum(bids)-fees > 1.00 + edge. Partial sets rejected."""
        if not legs or intended_shares <= 0:
            return ScanResult(False, "empty bundle or size")

        yes_result: Optional[ScanResult] = None
        no_result: Optional[ScanResult] = None

        # Full YES bundle.
        if self._is_complete(legs, "YES"):
            if self._real_depth_ok(legs, "YES", intended_shares):
                total_ask = sum(float(l.best_ask) for l in legs)
                fees = sum(
                    TakerFeeSchedule.taker_fee(intended_shares, float(l.best_ask), category)
                    for l in legs
                )
                if total_ask + fees < 1.0 - self.min_net_edge:
                    return ScanResult(
                        True,
                        "full YES bundle, post-fee edge",
                        "YES",
                        [f"{l.outcome_id}:ASK@{l.best_ask}" for l in legs],
                        total_ask,
                        fees,
                        intended_shares * self.depth_multiplier,
                    )
                yes_result = ScanResult(
                    False,
                    f"YES bundle cost {total_ask:.4f} + fees {fees:.4f} >= "
                    f"{1.0 - self.min_net_edge:.4f}",
                    "YES",
                    fees=fees,
                )
            else:
                yes_result = ScanResult(
                    False, "thin book: depth < 2.5x clip on a YES leg", "YES"
                )

        # Full NO bundle.
        if self._is_complete(legs, "NO"):
            if self._real_depth_ok(legs, "NO", intended_shares):
                total_bid = sum(float(l.best_bid) for l in legs)
                fees = sum(
                    TakerFeeSchedule.taker_fee(intended_shares, 1.0 - float(l.best_bid), category)
                    for l in legs
                )
                if total_bid - fees > 1.0 + self.min_net_edge:
                    return ScanResult(
                        True,
                        "full NO bundle, post-fee edge",
                        "NO",
                        [f"{l.outcome_id}:BID@{l.best_bid}" for l in legs],
                        total_bid,
                        fees,
                        intended_shares * self.depth_multiplier,
                    )
                no_result = ScanResult(
                    False,
                    f"NO bundle bid {total_bid:.4f} - fees {fees:.4f} <= "
                    f"{1.0 + self.min_net_edge:.4f}",
                    "NO",
                    fees=fees,
                )
            else:
                no_result = ScanResult(
                    False, "thin book: depth < 2.5x clip on a NO leg", "NO"
                )

        # Neither side is complete -> partial set.
        if yes_result is None and no_result is None:
            return ScanResult(False, "partial set or insufficient real depth")

        # Return the most specific failure (prefer YES if both fail).
        return yes_result or no_result

    def scan_monotonicity(
        self,
        pairs: List[Tuple[str, str]],  # (implies, implied): A implies B
        books: Dict[str, L2Book],
        intended_shares: float,
        category: str = "other",
    ) -> ScanResult:
        """Buy YES(implied) + NO(implies) for a logical implication A -> B.

        Cost = ask(B) + (1 - bid(A)) + fees < 1.00 - min_net_edge.
        """
        required = intended_shares * self.depth_multiplier
        best: Optional[ScanResult] = None
        for implies, implied in pairs:
            yes_leg = books.get(implied)   # YES(B)
            no_leg = books.get(implies)    # NO(A)
            if yes_leg is None or no_leg is None:
                continue
            if (
                yes_leg.best_ask is None
                or no_leg.best_bid is None
                or yes_leg.best_ask_depth < required
                or no_leg.best_bid_depth < required
            ):
                continue
            cost = float(yes_leg.best_ask) + (1.0 - float(no_leg.best_bid))
            fees = TakerFeeSchedule.taker_fee(
                intended_shares, float(yes_leg.best_ask), category
            )
            if cost + fees < 1.0 - self.min_net_edge:
                candidate = ScanResult(
                    True,
                    f"monotonicity {implies}->{implied}",
                    "YES+NO",
                    [f"YES({implied})@{yes_leg.best_ask}", f"NO({implies})@{no_leg.best_bid}"],
                    cost,
                    fees,
                    required,
                )
                if best is None or candidate.cost < best.cost:
                    best = candidate
        return best or ScanResult(
            False, "no ladder with full depth and post-fee edge"
        )

    def scan_strike_date_ladder(
        self,
        legs: List[L2Book],
        strikes: List[float],
        intended_shares: float,
        category: str = "other",
        time_to_expiry_years: float = 1.0,
    ) -> StrikeLadderResult:
        """Detect strike monotonicity ladder inversions.

        For strikes K1 < K2 < ... < Kn, monotonicity requires:
          YES(K1) >= YES(K2) >= ... >= YES(Kn)
        An inversion (YES(K_i) < YES(K_{i+1})) is an arbitrage: buy YES(K_i),
        sell YES(K_{i+1}) (equiv. buy NO(K_{i+1})).

        Ranked by Annualized Percentage Yield (APY).
        """
        if len(legs) < 2 or len(strikes) < 2:
            return StrikeLadderResult(False, "need at least 2 legs and 2 strikes")

        required = intended_shares * self.depth_multiplier
        best: Optional[StrikeLadderResult] = None

        # Sort strikes ascending with their corresponding legs
        paired = sorted(zip(strikes, legs), key=lambda x: x[0])
        sorted_strikes = [p[0] for p in paired]
        sorted_legs = [p[1] for p in paired]

        for i in range(len(sorted_legs) - 1):
            leg_low = sorted_legs[i]      # YES(K_i) - lower strike
            leg_high = sorted_legs[i + 1]  # YES(K_{i+1}) - higher strike

            if (
                leg_low.best_ask is None
                or leg_high.best_bid is None
                or leg_low.best_ask_depth < required
                or leg_high.best_bid_depth < required
            ):
                continue

            # Buy YES(K_i) at ask, sell YES(K_{i+1}) at bid (= buy NO(K_{i+1}) at bid)
            # Cost = ask(K_i) + (1 - bid(K_{i+1}))
            cost = float(leg_low.best_ask) + (1.0 - float(leg_high.best_bid))
            fees = TakerFeeSchedule.taker_fee(
                intended_shares, float(leg_low.best_ask), category
            )
            fees += TakerFeeSchedule.taker_fee(
                intended_shares, float(leg_high.best_bid), category
            )

            if cost + fees >= 1.0:
                continue  # no arbitrage

            # Lock-in profit = 1.0 - cost (one outcome must pay $1.00)
            lock_in = 1.0 - cost - fees
            if lock_in <= 0:
                continue

            # Annualized percentage yield
            apy = (1.0 + lock_in) ** (1.0 / time_to_expiry_years) - 1.0

            candidate = StrikeLadderResult(
                True,
                f"strike ladder inversion {sorted_strikes[i]} < {sorted_strikes[i+1]}",
                [
                    f"YES(K={sorted_strikes[i]})@{leg_low.best_ask}",
                    f"YES(K={sorted_strikes[i+1]})@{leg_high.best_bid}",
                ],
                cost,
                fees,
                apy,
                required,
            )
            if best is None or candidate.apy > best.apy:
                best = candidate

        return best or StrikeLadderResult(
            False, "no strike ladder inversion with post-fee edge"
        )


# ---------------------------------------------------------------------------
# Scanner B — Logit-space Avellaneda-Stoikov Maker (with anti-pick-off + VPIN)
# ---------------------------------------------------------------------------


class AvellanedaStoikovLogitMaker:
    """Inventory-skewed market maker quoting in log-odds space."""

    MIN_VOLUME = 50_000.0
    MIN_LIQUIDITY = 5_000.0
    PRICE_MIN = 0.10
    PRICE_MAX = 0.90
    MIN_SPREAD = 0.015
    MIN_HOURS_TO_CLOSE = 48.0
    VPIN_TOXIC = 0.35
    GTD_TTL_SECONDS = 300
    MIN_TICK_SPREAD = 0.001

    # Anti-pick-off: fill rate threshold and spread multiplier
    FILL_RATE_THRESHOLD = 3.0  # fills per minute
    SPREAD_WIDEN_MULTIPLIER = 2.0

    def __init__(
        self,
        volume_min: float = MIN_VOLUME,
        liquidity_min: float = MIN_LIQUIDITY,
        price_min: float = PRICE_MIN,
        price_max: float = PRICE_MAX,
        min_spread: float = MIN_SPREAD,
        min_hours_to_close: float = MIN_HOURS_TO_CLOSE,
        vpin_toxic: float = VPIN_TOXIC,
    ) -> None:
        self.volume_min = volume_min
        self.liquidity_min = liquidity_min
        self.price_min = price_min
        self.price_max = price_max
        self.min_spread = min_spread
        self.min_hours_to_close = min_hours_to_close
        self.vpin_toxic = vpin_toxic

        # Per-market fill tracking for anti-pick-off
        self._fill_times: Dict[str, List[float]] = {}  # market_id -> list of fill timestamps

    def check_eligibility(
        self,
        volume: float,
        liquidity: float,
        price: float,
        spread: float,
        hours_to_close: float,
        vpin: float,
    ) -> Tuple[bool, str, bool]:
        """Returns (eligible, reason, toxic)."""
        toxic = vpin > self.vpin_toxic
        if toxic:
            return False, f"VPIN {vpin:.3f} > {self.vpin_toxic}", True
        if volume < self.volume_min:
            return False, f"volume {volume:.0f} < ${self.volume_min:,.0f}", False
        if liquidity < self.liquidity_min:
            return False, f"liquidity {liquidity:.0f} < ${self.liquidity_min:,.0f}", False
        if not (self.price_min <= price <= self.price_max):
            return False, f"price {price:.3f} outside [{self.price_min}, {self.price_max}]", False
        if spread <= self.min_spread:
            return False, f"spread {spread:.3f} <= {self.min_spread}", False
        if hours_to_close <= self.min_hours_to_close:
            return False, f"hours_to_close {hours_to_close:.1f} <= {self.min_hours_to_close}", False
        return True, "eligible", False

    def record_fill(self, market_id: str) -> None:
        """Record a fill timestamp for anti-pick-off spread widening."""
        now = time.time()
        self._fill_times.setdefault(market_id, []).append(now)
        # Prune entries older than 1 minute
        self._fill_times[market_id] = [
            t for t in self._fill_times[market_id] if now - t <= 60.0
        ]

    def fill_rate_per_minute(self, market_id: str) -> float:
        """Current fill rate (fills per minute) for a market."""
        now = time.time()
        times = self._fill_times.get(market_id, [])
        # Prune old entries
        recent = [t for t in times if now - t <= 60.0]
        self._fill_times[market_id] = recent
        return len(recent)

    def quote(
        self,
        mid_price: float,
        inventory: float,
        gamma: float,
        sigma: float,
        order_arrival_intensity: float,
        tau_hours: float,
        best_bid: Optional[float] = None,
        best_ask: Optional[float] = None,
        market_id: Optional[str] = None,
        vpin: float = 0.10,
    ) -> QuoteResult:
        """Reservation price r_x = x_t - q*gamma*sigma^2*tau; optimal half-spread
        delta_x; map back via sigmoid; enforce cross-quote clamps and top-of-book
        joins (yes_bid >= best_bid, yes_ask <= best_ask, min 1-tick spread).

        Anti-pick-off: if fill rate > 3/min, widen spread 2.0x.
        VPIN guard: if vpin > 0.35, return not allowed (toxic).
        """
        try:
            if not (self.price_min <= mid_price <= self.price_max):
                return QuoteResult(False, "mid price outside [0.10, 0.90]")
            if gamma <= 0 or sigma <= 0 or order_arrival_intensity <= 0:
                return QuoteResult(False, "invalid quote inputs")
            if tau_hours <= 0:
                return QuoteResult(False, "non-positive time to close")

            # VPIN guard: pull quotes when toxic
            if vpin > self.vpin_toxic:
                return QuoteResult(False, f"VPIN {vpin:.3f} > {self.vpin_toxic} (toxic)")

            # Anti-pick-off: detect fill rate
            fill_rate = 0.0
            if market_id is not None:
                fill_rate = self.fill_rate_per_minute(market_id)
            spread_multiplier = 1.0
            if fill_rate > self.FILL_RATE_THRESHOLD:
                spread_multiplier = self.SPREAD_WIDEN_MULTIPLIER

            x_t = float(logit(mid_price))
            # Inventory-skewed reservation in log-odds.
            r_x = x_t - float(inventory) * gamma * sigma * sigma * tau_hours
            # Avellaneda-Stoikov optimal half-spread in log-odds space.
            base_delta_x = (
                gamma * sigma * sigma * tau_hours
                + (2.0 / gamma) * math.log(1.0 + gamma / order_arrival_intensity)
            )
            # Apply anti-pick-off widening
            delta_x = base_delta_x * spread_multiplier
            if delta_x <= 0:
                return QuoteResult(False, "non-positive spread in log-odds")

            bid_logit = r_x - delta_x / 2.0
            ask_logit = r_x + delta_x / 2.0
            yes_bid = float(expit(bid_logit))
            yes_ask = float(expit(ask_logit))

            # Clamp to top-of-book: join or improve the live bid/ask.
            if best_bid is not None and best_bid > 0:
                yes_bid = max(yes_bid, best_bid)
            if best_ask is not None and best_ask > 0:
                yes_ask = min(yes_ask, best_ask)

            # Enforce minimum 1-tick spread (0.001).
            if yes_ask - yes_bid < self.MIN_TICK_SPREAD:
                # Widen symmetrically around mid.
                mid = (yes_bid + yes_ask) / 2.0
                half = self.MIN_TICK_SPREAD / 2.0
                yes_bid = max(mid - half, 0.001)
                yes_ask = min(mid + half, 0.999)
                if yes_ask - yes_bid < self.MIN_TICK_SPREAD:
                    return QuoteResult(False, "cannot maintain min tick spread")

            if yes_bid >= yes_ask:
                return QuoteResult(False, "crossed quotes")

            # NO side is the complementary contract.
            no_bid = 1.0 - yes_ask
            no_ask = 1.0 - yes_bid

            # Cross-quote arbitrage clamps (hard invariants).
            if yes_bid + no_bid > 1.0 + 1e-12:
                return QuoteResult(False, "YES_bid + NO_bid > 1.00 clamp violated")
            if yes_ask + no_ask < 1.0 - 1e-12:
                return QuoteResult(False, "YES_ask + NO_ask < 1.00 clamp violated")

            return QuoteResult(
                True,
                "quoted",
                yes_bid=yes_bid,
                yes_ask=yes_ask,
                no_bid=no_bid,
                no_ask=no_ask,
                reservation_logit=r_x,
                spread_logit=delta_x,
                vpin=vpin,
                toxic=False,
            )
        except (ValueError, OverflowError, ZeroDivisionError):
            return QuoteResult(False, "quote calculation failed")


# ---------------------------------------------------------------------------
# Scanner C — Split-Merge Complete-Set Maker (Safe Mode)
# ---------------------------------------------------------------------------


class SplitMergeMaker:
    """Split-mint complete-set maker for Safe Mode (Buckets 2+3).

    Mint complete sets: 1.00 pUSD -> 1 YES + 1 NO, then post two-sided
    post_only=True asks with ask_YES + ask_NO > 1.00 + min_spread.
    Enforce MAX_LEAN_SHARES = 3.0 inventory cap per side.
    """

    MAX_LEAN_SHARES = 3.0

    def __init__(
        self,
        min_spread: float = 0.02,
        max_lean_shares: float = MAX_LEAN_SHARES,
    ) -> None:
        self.min_spread = min_spread
        self.max_lean_shares = max_lean_shares
        self._yes_inventory = 0.0
        self._no_inventory = 0.0

    def quote(
        self,
        yes_bid: float,
        yes_ask: float,
        no_bid: float,
        no_ask: float,
        category: str = "other",
    ) -> SplitMergeQuote:
        """Quote two-sided post_only asks for YES and NO.

        We sell YES at yes_ask + spread and NO at no_ask + spread, such that
        yes_ask_exit + no_ask_exit > 1.00 + min_spread (locking in spread).
        Inventory capped at MAX_LEAN_SHARES per side.
        """
        # Inventory check: pause the leading side if imbalanced
        imbalance = self._yes_inventory - self._no_inventory
        paused_side = None
        if imbalance > self.max_lean_shares:
            paused_side = "yes"  # too much YES inventory, pause YES sales
        elif imbalance < -self.max_lean_shares:
            paused_side = "no"  # too much NO inventory, pause NO sales

        # Compute exit prices: we sell YES at ask + spread and NO at ask + spread
        yes_exit_ask = yes_ask + self.min_spread
        no_exit_ask = no_ask + self.min_spread

        # Check spread capture: yes_exit_ask + no_exit_ask > 1.00 + min_spread
        total_exit = yes_exit_ask + no_exit_ask
        if total_exit <= 1.00 + self.min_spread:
            return SplitMergeQuote(
                False,
                f"split-merge spread insufficient: {total_exit:.4f} <= 1.00 + {self.min_spread}",
            )

        # Size: up to MAX_LEAN_SHARES per side, respecting inventory cap
        yes_size = max(0.0, self.max_lean_shares - max(0.0, self._yes_inventory))
        no_size = max(0.0, self.max_lean_shares - max(0.0, self._no_inventory))

        if yes_size <= 0 and no_size <= 0:
            return SplitMergeQuote(
                False,
                "inventory at max lean shares on both sides",
                paused_side=paused_side,
            )

        total_cost = yes_exit_ask * yes_size + no_exit_ask * no_size
        spread_capture = total_exit - 1.00 - self.min_spread

        return SplitMergeQuote(
            True,
            "split-merge quote",
            yes_ask=yes_exit_ask,
            no_ask=no_exit_ask,
            yes_size=yes_size,
            no_size=no_size,
            total_cost=total_cost,
            spread_capture=spread_capture,
            inventory_imbalance=imbalance,
            paused_side=paused_side,
        )

    def update_inventory(self, yes_delta: float, no_delta: float) -> None:
        """Update inventory after fills/merges."""
        self._yes_inventory += yes_delta
        self._no_inventory += no_delta
        # Clamp to reasonable bounds
        self._yes_inventory = max(-self.max_lean_shares, min(self.max_lean_shares, self._yes_inventory))
        self._no_inventory = max(-self.max_lean_shares, min(self.max_lean_shares, self._no_inventory))
