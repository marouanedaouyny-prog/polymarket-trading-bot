"""
Exact 2026 Polymarket per-category fee calculator.

Taker fee formula (2026 published schedule):

    fee = shares * fee_rate * price * (1 - price)

Category fee rates:
    crypto        -> 0.07
    sports        -> 0.05
    economics     -> 0.05
    culture       -> 0.05
    weather       -> 0.05
    other         -> 0.05
    politics      -> 0.04
    finance       -> 0.04
    tech          -> 0.04
    geopolitics   -> 0.00

Maker (post_only) orders always pay 0.0 fee.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation

from src.protocol.v2 import TakerFeeSchedule as _Schedule


class FeeCalculator:
    """Exact 2026 per-category taker/maker fee calculator."""

    CATEGORY_RATES = {
        "crypto": 0.07,
        "sports": 0.05,
        "economics": 0.05,
        "culture": 0.05,
        "weather": 0.05,
        "other": 0.05,
        "politics": 0.04,
        "finance": 0.04,
        "tech": 0.04,
        "geopolitics": 0.00,
    }

    @classmethod
    def rate_for(cls, category: str) -> float:
        """Return the taker fee rate for a category (default: other -> 0.05)."""
        return _Schedule.rate_for(category)

    @classmethod
    def taker_fee(cls, shares: float, price: float, category: str) -> float:
        """Exact taker fee: shares * fee_rate * price * (1 - price)."""
        return _Schedule.taker_fee(shares, price, category)

    @classmethod
    def maker_fee(cls, shares: float, price: float, category: str) -> float:
        """Maker (post_only) orders always pay zero fee."""
        return _Schedule.maker_fee(shares, price, category)

    @classmethod
    def fee(cls, shares: float, price: float, category: str, is_maker: bool) -> float:
        """Return the applicable fee: 0.0 for makers, else the exact taker fee."""
        if is_maker:
            return 0.0
        try:
            shares_d = Decimal(str(shares))
            price_d = Decimal(str(price))
        except (InvalidOperation, ValueError, TypeError):
            return 0.0
        if shares_d <= 0 or not 0.0 <= float(price_d) <= 1.0:
            return 0.0
        return cls.taker_fee(float(shares_d), float(price_d), category)
