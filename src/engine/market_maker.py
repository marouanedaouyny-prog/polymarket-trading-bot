"""Logit-space Avellaneda–Stoikov maker with VPIN and eligibility filters."""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from decimal import Decimal
from typing import List, Optional

from scipy.special import expit, logit

from src.protocol.v2 import OrderType

MIN_VOLUME = 50_000.0
MIN_LIQUIDITY = 5_000.0
PRICE_MIN = 0.08
PRICE_MAX = 0.92
MIN_SPREAD_PCT = 1.5
MIN_HOURS_TO_RESOLUTION = 48.0
VPIN_TOXIC_THRESHOLD = 0.35
GTD_BUFFER_SECONDS = 90


@dataclass
class Eligibility:
    volume: float
    liquidity: float
    price: float
    spread: float
    hours_to_resolution: float

    def reasons(self) -> List[str]:
        bad: List[str] = []
        if self.volume < MIN_VOLUME:
            bad.append("volume")
        if self.liquidity < MIN_LIQUIDITY:
            bad.append("liquidity")
        if not (PRICE_MIN <= self.price <= PRICE_MAX):
            bad.append("price_band")
        if self.spread <= MIN_SPREAD_PCT:
            bad.append("spread")
        if self.hours_to_resolution <= MIN_HOURS_TO_RESOLUTION:
            bad.append("resolution_horizon")
        return bad


class VPINFilter:
    """Volume-synchronized probability of informed trading."""

    def __init__(self, threshold: float = VPIN_TOXIC_THRESHOLD) -> None:
        self.threshold = threshold

    @staticmethod
    def compute(buckets: List[tuple[float, float]]) -> float:
        """buckets: list of ``(buy_volume, sell_volume)`` pairs."""
        if not buckets:
            return 0.0
        total = sum(buy + sell for buy, sell in buckets)
        if total <= 0:
            return 0.0
        imbalance = sum(abs(buy - sell) for buy, sell in buckets)
        return float(imbalance / total)

    def is_toxic(self, buckets: List[tuple[float, float]]) -> bool:
        return self.compute(buckets) > self.threshold


@dataclass
class MarketMakerQuote:
    eligible: bool
    reason: str
    yes_bid: float = 0.0
    yes_ask: float = 0.0
    no_bid: float = 0.0
    no_ask: float = 0.0
    order_type: OrderType = OrderType.GTD
    post_only: bool = True
    expiration: Optional[int] = None
    reservation_logit: float = 0.0
    spread_logit: float = 0.0
    vpin: float = 0.0


def quote_market(
    eligibility: Eligibility,
    mid_price: float,
    inventory: float,
    gamma: float,
    sigma: float,
    order_arrival_intensity: float,
    flow_buckets: Optional[List[tuple[float, float]]] = None,
    now: Optional[float] = None,
) -> MarketMakerQuote:
    """Reservation price and spread in log-odds, mapped back with sigmoid."""
    bad = eligibility.reasons()
    if bad:
        return MarketMakerQuote(False, "ineligible: " + ",".join(bad))
    vpin = VPINFilter.compute(flow_buckets or [])
    if vpin > VPIN_TOXIC_THRESHOLD:
        return MarketMakerQuote(False, f"VPIN {vpin:.3f} > {VPIN_TOXIC_THRESHOLD}", vpin=vpin)
    if not (PRICE_MIN <= mid_price <= PRICE_MAX) or gamma <= 0 or sigma <= 0 or order_arrival_intensity <= 0:
        return MarketMakerQuote(False, "invalid quote inputs", vpin=vpin)

    try:
        mid_logit = float(logit(mid_price))
        reservation_logit = mid_logit - float(inventory) * gamma * sigma * sigma
        # Avellaneda–Stoikov optimal half-spread in logit space.
        spread_logit = gamma * sigma * sigma + (2.0 / gamma) * math.log(
            1.0 + gamma / order_arrival_intensity
        )
        if spread_logit <= 0:
            return MarketMakerQuote(False, "non-positive spread", vpin=vpin)
        bid_logit = reservation_logit - spread_logit / 2.0
        ask_logit = reservation_logit + spread_logit / 2.0
        yes_bid = float(expit(bid_logit))
        yes_ask = float(expit(ask_logit))
        if yes_bid >= yes_ask:
            return MarketMakerQuote(False, "crossed quotes", vpin=vpin)
        # NO side is the complementary contract.
        no_bid = float(Decimal("1") - Decimal(str(yes_ask)))
        no_ask = float(Decimal("1") - Decimal(str(yes_bid)))
        # Cross-quote arbitrage clamps (hard invariants).
        if yes_bid + no_bid > 1.0 + 1e-12 or yes_ask + no_ask < 1.0 - 1e-12:
            return MarketMakerQuote(False, "cross-quote arbitrage clamp violated", vpin=vpin)
        expiry = int((now if now is not None else time.time()) + GTD_BUFFER_SECONDS)
        return MarketMakerQuote(
            True,
            "quoted",
            yes_bid=yes_bid,
            yes_ask=yes_ask,
            no_bid=no_bid,
            no_ask=no_ask,
            expiration=expiry,
            reservation_logit=float(reservation_logit),
            spread_logit=float(spread_logit),
            vpin=vpin,
        )
    except (ValueError, OverflowError, ZeroDivisionError):
        return MarketMakerQuote(False, "quote calculation failed", vpin=vpin)
