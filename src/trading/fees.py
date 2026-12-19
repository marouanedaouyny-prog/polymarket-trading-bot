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
    """Exact 2026 per-category taker/maker fee calculator.

    Optional per-market fee metadata may be supplied (fee_rate_bps / rate /
    exponent from market metadata). Verified market metadata takes precedence
    over category defaults; base_fee is never blindly applied.
    """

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
    def rate_for(cls, category: str, market_metadata: dict = None) -> float:
        """Return the taker fee rate for a category.

        If market_metadata provides verified per-market fee info, use it;
        otherwise fall back to category defaults.
        """
        if market_metadata is not None:
            return cls._market_rate_for(market_metadata, category)
        return _Schedule.rate_for(category)

    @classmethod
    def _market_rate_for(cls, market_metadata: dict, category: str) -> float:
        """Resolve rate from verified market metadata, never base_fee."""
        if not isinstance(market_metadata, dict):
            return _Schedule.rate_for(category)
        if "fee_rate_bps" in market_metadata:
            try:
                return float(Decimal(str(market_metadata["fee_rate_bps"])) / Decimal("10000.0"))
            except (TypeError, ValueError, InvalidOperation):
                pass
        for key in ("fee_rate", "rate"):
            val = market_metadata.get(key)
            if val is not None:
                try:
                    return float(val)
                except (TypeError, ValueError):
                    continue
        # base_fee does not override the rate. Safe fallback: category default.
        return _Schedule.rate_for(category)

    @classmethod
    def taker_fee(cls, shares: float, price: float, category: str, market_metadata: dict = None) -> float:
        """Exact taker fee: shares * fee_rate * (price * (1 - price)) ** exponent.

        If market_metadata carries verified per-market fee info, it takes
        precedence over the category default.
        """
        rate = cls.rate_for(category, market_metadata)
        if shares <= 0 or not 0.0 <= price <= 1.0:
            raise ValueError("shares must be positive and price in [0, 1]")
        exponent = 1
        if isinstance(market_metadata, dict) and "exponent" in market_metadata:
            try:
                exponent = int(market_metadata["exponent"])
            except (TypeError, ValueError):
                pass
        return float(
            Decimal(str(shares))
            * Decimal(str(rate))
            * (Decimal(str(price)) * Decimal(str(1 - price))) ** exponent
        )

    @classmethod
    def maker_fee(cls, shares: float, price: float, category: str, market_metadata: dict = None) -> float:
        """Maker (post_only) orders always pay zero fee."""
        return 0.0

    @classmethod
    def fee(cls, shares: float, price: float, category: str, is_maker: bool, market_metadata: dict = None) -> float:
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
        return cls.taker_fee(float(shares_d), float(price_d), category, market_metadata)
