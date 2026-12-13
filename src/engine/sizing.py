"""Quarter-Kelly sizing with hard survival caps."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from src.protocol.v2 import TakerFeeSchedule

KELLY_FRACTION = 0.25
MAX_POSITION_PCT = 0.08
MIN_CONTRACT_PRICE = 0.10
SHORT_CRYPTO_WINDOWS = {"5m", "15m"}


@dataclass
class SizeResult:
    allowed: bool
    reason: str
    shares: float = 0.0
    notional: float = 0.0
    kelly_fraction: float = 0.0
    applied_fraction: float = 0.0


def size_position(
    balance: float,
    model_prob: float,
    price: float,
    category: str = "other",
    duration: str = "",
    maker: bool = False,
    max_position_pct: float = MAX_POSITION_PCT,
) -> SizeResult:
    """Size with quarter Kelly, capped at 8% of bankroll.

    Bans contracts below $0.10 and 5m/15m crypto taker arbitrage.
    """
    try:
        balance = float(balance)
        model_prob = float(model_prob)
        price = float(price)
    except (TypeError, ValueError):
        return SizeResult(False, "invalid numeric input")

    if balance <= 0 or price <= 0 or price >= 1:
        return SizeResult(False, "invalid balance or price")
    if price < MIN_CONTRACT_PRICE:
        return SizeResult(False, f"price {price:.3f} < ${MIN_CONTRACT_PRICE:.2f} floor")
    if str(duration).strip().lower() in SHORT_CRYPTO_WINDOWS and not maker:
        return SizeResult(False, "5m/15m crypto taker arbitrage banned")
    if model_prob <= price:
        return SizeResult(False, "no positive edge")

    odds = (1.0 - price) / price
    kelly = (odds * model_prob - (1.0 - model_prob)) / odds
    quarter = kelly * KELLY_FRACTION
    if quarter <= 0:
        return SizeResult(False, "non-positive Kelly fraction")

    applied = min(quarter, max_position_pct)
    notional = balance * applied
    shares = notional / price
    return SizeResult(
        True,
        "sized",
        shares=float(shares),
        notional=float(Decimal(str(notional))),
        kelly_fraction=float(quarter),
        applied_fraction=float(applied),
    )


def net_edge(model_prob: float, price: float, category: str, maker: bool, shares: float) -> float:
    """Post-fee edge per share, used by VET before sizing."""
    fee = 0.0 if maker else TakerFeeSchedule.taker_fee(shares, price, category)
    return (model_prob - price) - (fee / shares if shares > 0 else fee)
