"""
Gamma market parsing for Monte Carlo — strike extraction + L2 book fetch.

Polymarket crypto threshold markets encode the strike in the question
text, e.g. "Will the price of Bitcoin be above $58,000 on February 23?".
There is no structured strike field in the Gamma API, so we parse it
with a regex over the question. Returns None (→ strategy holds) when
no parseable threshold is found — never guess a strike.

The L2 book comes from the CLOB REST endpoint:
    GET https://clob.polymarket.com/book?token_id=<YES token>
Bids/asks arrive as [{"price": "...", "size": "..."}, ...] in arbitrary
order, so best bid = max(bid prices), best ask = min(ask prices).
"""

from __future__ import annotations

import json
import logging
import re
from typing import Optional

import requests

from src.monte_carlo.edge import OrderBook

logger = logging.getLogger(__name__)

GAMMA_API = "https://gamma-api.polymarket.com"
CLOB_API = "https://clob.polymarket.com"
_HEADERS = {"User-Agent": "PolymarketMonteCarlo/1.0"}

# "above $58,000" / "above $23,456.78" / "reach $70,000" / "over 100k"
_STRIKE_PATTERNS = [
    re.compile(r"(?:above|over|reach|exceed(?:s)?|at least|>=?)\s*\$?\s*([\d,]+(?:\.\d+)?)\s*(k|K|m|M)?\b", re.IGNORECASE),
    re.compile(r"\$\s*([\d,]+(?:\.\d+)?)\s*(k|K|m|M)?\b"),
]


def extract_strike(question: str) -> Optional[float]:
    """
    Parse the price threshold from a market question.

    Handles: "$58,000", "23,456.78", "100k", "1.5m".
    Returns None when no threshold is found (caller must HOLD).
    """
    if not question:
        return None
    for pat in _STRIKE_PATTERNS:
        m = pat.search(question)
        if m:
            raw, suffix = m.group(1), (m.group(2) or "").lower()
            try:
                value = float(raw.replace(",", ""))
            except ValueError:
                continue
            if suffix == "k":
                value *= 1_000
            elif suffix == "m":
                value *= 1_000_000
            if value > 0:
                return value
    return None


def yes_token_id(market: dict) -> Optional[str]:
    """Extract the YES-side CLOB token id from a Gamma market dict."""
    tids = market.get("clobTokenIds")
    if isinstance(tids, str):
        try:
            tids = json.loads(tids)
        except (ValueError, TypeError):
            return None
    if isinstance(tids, list) and tids:
        return str(tids[0])
    return None


def fetch_orderbook(token_id: str, timeout: float = 10.0) -> Optional[OrderBook]:
    """
    Fetch the real L2 book for a YES token from the CLOB API.

    Returns None on any failure (non-200, empty book, network error) —
    the strategy must HOLD rather than trade on a stale/proxied book.
    """
    try:
        resp = requests.get(
            f"{CLOB_API}/book",
            params={"token_id": token_id},
            timeout=timeout,
            headers=_HEADERS,
        )
        if resp.status_code != 200:
            logger.debug("CLOB /book %s → HTTP %s", token_id[:12], resp.status_code)
            return None
        book = resp.json()
    except Exception as e:
        logger.debug("CLOB /book fetch failed: %s", e)
        return None

    bids = book.get("bids") or []
    asks = book.get("asks") or []
    if not bids or not asks:
        return None

    try:
        best_bid_level = max(bids, key=lambda x: float(x["price"]))
        best_ask_level = min(asks, key=lambda x: float(x["price"]))
        return OrderBook(
            best_bid=float(best_bid_level["price"]),
            best_ask=float(best_ask_level["price"]),
            bid_size=float(best_bid_level.get("size", 0)),
            ask_size=float(best_ask_level.get("size", 0)),
        )
    except (KeyError, ValueError, TypeError) as e:
        logger.debug("CLOB /book parse failed: %s", e)
        return None


def fetch_active_markets(limit: int = 100, offset: int = 0) -> list[dict]:
    """Fetch active, unclosed markets from Gamma (for live simulation runs)."""
    try:
        resp = requests.get(
            f"{GAMMA_API}/markets",
            params={"active": "true", "closed": "false", "limit": limit, "offset": offset},
            timeout=20,
            headers=_HEADERS,
        )
        if resp.status_code != 200:
            return []
        data = resp.json()
        return data if isinstance(data, list) else data.get("markets", [])
    except Exception as e:
        logger.debug("Gamma fetch failed: %s", e)
        return []
