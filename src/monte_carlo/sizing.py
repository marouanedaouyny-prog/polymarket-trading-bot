"""
Position Sizing — Fractional Kelly with hard risk caps.

Fractional Kelly: f* = k * net_edge / market_odds
where market_odds = ask_price / (1 - ask_price) for a binary market
(approx edge ratio), and k defaults to 0.25 (quarter-Kelly).

Caps applied in order:
  1. Max per-market exposure: config.MAX_POSITION_PCT * balance
  2. Available balance (pUSD buying power)
  3. Orderbook liquidity at target price * LIQUIDITY_BUFFER (0.3)

Returns size in shares and USD, plus which cap bound the result.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from src.utils.config import config

logger = logging.getLogger(__name__)

# Fraction of best-ask depth we allow ourselves to take (avoid walking book)
LIQUIDITY_BUFFER = 0.3


@dataclass
class SizeResult:
    """Result of position sizing."""

    size_shares: float
    size_usd: float
    kelly_fraction: float  # f* before caps (fraction of balance)
    capped_by: str  # "", "max_position_pct", "balance", "liquidity", "min_bet"
    raw_kelly_usd: float
    balance: float
    ask_price: float


def fractional_kelly(
    net_edge: float,
    ask_price: float,
    kelly_fraction: float = 0.25,
) -> float:
    """
    Fractional Kelly stake as a fraction of balance.

    For a binary contract bought at price p with true prob q:
        edge = q - p
        Kelly f* = edge / (1 - p)   [derived from log-growth maximization]

    Returns 0 if net_edge <= 0 or ask_price is degenerate.
    """
    if net_edge <= 0 or ask_price <= 0 or ask_price >= 1.0:
        return 0.0
    f_full = net_edge / (1.0 - ask_price)
    return max(0.0, kelly_fraction * f_full)


def size_position(
    net_edge: float,
    ask_price: float,
    balance: float,
    kelly_fraction: float = 0.25,
    ask_depth_shares: float = 0.0,
    max_position_pct: float | None = None,
    min_bet: float | None = None,
) -> SizeResult:
    """
    Compute a capped position size.

    Parameters
    ----------
    net_edge : float
        Fee/slippage-adjusted edge from EdgeFilter.
    ask_price : float
        Best ask for the chosen side.
    balance : float
        Current available balance (pUSD) in USD.
    kelly_fraction : float
        Fractional Kelly multiplier (default 0.25).
    ask_depth_shares : float
        Shares available at the target ask price (from orderbook).
    max_position_pct : float, optional
        Cap as fraction of balance. Defaults to config.MAX_POSITION_PCT.
    min_bet : float, optional
        Minimum trade size in USD. Defaults to config.MIN_BET.

    Returns
    -------
    SizeResult
        size_shares, size_usd, and which cap bound the result.
    """
    f_kelly = fractional_kelly(net_edge, ask_price, kelly_fraction)
    raw_usd = f_kelly * balance

    cap_pct = config.MAX_POSITION_PCT if max_position_pct is None else max_position_pct
    min_bet_usd = config.MIN_BET if min_bet is None else min_bet

    capped_by = ""
    size_usd = raw_usd

    # Cap 1: max per-market exposure
    max_usd = cap_pct * balance
    if size_usd > max_usd:
        size_usd = max_usd
        capped_by = "max_position_pct"

    # Cap 2: balance (never spend more than we have)
    if size_usd > balance:
        size_usd = balance
        capped_by = "balance"

    # Cap 3: liquidity — don't take more than 30% of best-ask depth
    if ask_depth_shares > 0 and ask_price > 0:
        liq_usd = LIQUIDITY_BUFFER * ask_depth_shares * ask_price
        if size_usd > liq_usd:
            size_usd = liq_usd
            capped_by = "liquidity"

    # Floor: below minimum bet → no trade
    if size_usd < min_bet_usd:
        return SizeResult(
            size_shares=0.0,
            size_usd=0.0,
            kelly_fraction=f_kelly,
            capped_by="min_bet",
            raw_kelly_usd=raw_usd,
            balance=balance,
            ask_price=ask_price,
        )

    size_shares = size_usd / ask_price if ask_price > 0 else 0.0

    return SizeResult(
        size_shares=float(size_shares),
        size_usd=float(size_usd),
        kelly_fraction=f_kelly,
        capped_by=capped_by,
        raw_kelly_usd=float(raw_usd),
        balance=float(balance),
        ask_price=float(ask_price),
    )
