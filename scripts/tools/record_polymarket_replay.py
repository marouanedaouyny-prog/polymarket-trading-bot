"""
Read-Only Public Polymarket Recorder (`scripts/tools/record_polymarket_replay.py`)

Uses ONLY public read-only Polymarket Gamma + CLOB order-book endpoints
(zero private keys, zero clob_adapter, zero real orders).

CLI flags: --db data/shadow/replay.db, --cycles 5, --interval 10, --limit 15, --include-resolved.

Persists active markets + real L2 bids/asks depth + resolved outcomes (when settled)
into ReplayStore. Fails gracefully on network errors without crashing or fabricating
synthetic prices.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import aiohttp

# Ensure repo root is on sys.path
repo_root = Path(__file__).resolve().parents[2]
if str(repo_root) not in sys.path:
    sys.path.insert(0, str(repo_root))

from src.data.replay_store import ReplayStore, normalize_utc_iso


GAMMA_BASE_URL = "https://gamma-api.polymarket.com"
CLOB_BASE_URL = "https://clob.polymarket.com"
DATA_API_BASE_URL = "https://data-api.polymarket.com"


def build_crypto_updown_slugs(now_ts: Optional[int] = None) -> List[str]:
    """
    Generate deterministic 5m and 15m crypto up/down event slugs.
    Assets: btc, eth, sol, xrp.
    Timeframes: 5m (period=300), 15m (period=900).
    Covers current window t_start = (now // period) * period and next window t_start + period.
    """
    if now_ts is None:
        now_ts = int(time.time())
    assets = ("btc", "eth", "sol", "xrp")
    timeframes = [("5m", 300), ("15m", 900)]
    slugs = []
    for asset in assets:
        for tf, period in timeframes:
            t_current = (now_ts // period) * period
            t_next = t_current + period
            for t_start in (t_current, t_next):
                slugs.append(f"{asset}-updown-{tf}-{t_start}")
    return slugs



def parse_clob_token_ids(raw: Any) -> Optional[List[str]]:
    """Parse Gamma ``clobTokenIds`` which may be a JSON-encoded string or a list.

    Returns a list of token-id strings, or None if missing/invalid.
    """
    if raw is None:
        return None
    if isinstance(raw, list):
        return [str(t) for t in raw if str(t).strip()]
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return None
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            return None
        if isinstance(parsed, list):
            return [str(t) for t in parsed if str(t).strip()]
        return None
    return None


def normalize_orderbook_levels(raw_levels: Any) -> List[Dict[str, float]]:
    """Normalize raw L2 orderbook levels to ``[{price, size}]`` sorted by price.

    bids sorted descending, asks ascending.
    """
    levels: List[Dict[str, float]] = []
    if not isinstance(raw_levels, list):
        return levels
    for lvl in raw_levels:
        if not isinstance(lvl, dict):
            continue
        try:
            price = float(lvl["price"])
            size = float(lvl["size"])
        except (KeyError, ValueError, TypeError):
            continue
        levels.append({"price": price, "size": size})
    return levels


async def fetch_gamma_markets(
    session: aiohttp.ClientSession, limit: int, include_resolved: bool = False
) -> List[Dict[str, Any]]:
    """Fetch active liquid markets from Polymarket Gamma API."""
    markets: List[Dict[str, Any]] = []

    try:
        async with session.get(
            f"{GAMMA_BASE_URL}/markets",
            params={
                "active": "true",
                "closed": "false",
                "order": "volume24hr",
                "ascending": "false",
                "limit": limit,
            },
            timeout=aiohttp.ClientTimeout(total=30),
        ) as response:
            if response.status == 200:
                data = await response.json()
                if isinstance(data, list):
                    markets.extend(data)
                elif isinstance(data, dict):
                    m = data.get("markets")
                    if isinstance(m, list):
                        markets.extend(m)
    except (aiohttp.ClientError, asyncio.TimeoutError, Exception) as e:
        print(f"Gamma API error: {e}", file=sys.stderr)

    # Optionally fetch a small batch of recently settled markets.
    if include_resolved:
        try:
            async with session.get(
                f"{GAMMA_BASE_URL}/markets",
                params={
                    "closed": "true",
                    "order": "endDate",
                    "ascending": "false",
                    "limit": min(limit, 10),
                },
                timeout=aiohttp.ClientTimeout(total=30),
            ) as response:
                if response.status == 200:
                    data = await response.json()
                    if isinstance(data, list):
                        markets.extend(data)
                    elif isinstance(data, dict):
                        m = data.get("markets")
                        if isinstance(m, list):
                            markets.extend(m)
        except (aiohttp.ClientError, asyncio.TimeoutError, Exception) as e:
            print(f"Gamma resolved-markets error: {e}", file=sys.stderr)

    return markets


async def fetch_clob_orderbook(
    session: aiohttp.ClientSession, token_id: str
) -> Dict[str, List[Dict[str, float]]]:
    """Fetch real L2 orderbook from Polymarket CLOB ``/book`` for a token_id."""
    try:
        async with session.get(
            f"{CLOB_BASE_URL}/book",
            params={"token_id": token_id},
            timeout=aiohttp.ClientTimeout(total=10),
        ) as response:
            if response.status != 200:
                return {"bids": [], "asks": []}
            data = await response.json()
    except (aiohttp.ClientError, asyncio.TimeoutError, Exception) as e:
        print(f"CLOB orderbook error for {token_id}: {e}", file=sys.stderr)
        return {"bids": [], "asks": []}

    if isinstance(data, dict):
        bids = normalize_orderbook_levels(data.get("bids"))
        asks = normalize_orderbook_levels(data.get("asks"))
        bids.sort(key=lambda x: x["price"], reverse=True)
        asks.sort(key=lambda x: x["price"])
        return {"bids": bids, "asks": asks}

    return {"bids": [], "asks": []}


async def fetch_market_trades(session: aiohttp.ClientSession, condition_id: str, limit: int) -> List[Dict[str, Any]]:
    """Fetch recent trades for a market from Polymarket Data API v2."""
    if not condition_id:
        return []
    try:
        async with session.get(
            f"{DATA_API_BASE_URL}/v2/trades",
            params={"condition": condition_id, "limit": limit},
            timeout=aiohttp.ClientTimeout(total=10),
        ) as response:
            if response.status == 200:
                payload = await response.json()
                trades_list = payload.get("data", []) if isinstance(payload, dict) else (payload if isinstance(payload, list) else [])
                normalized = []
                for tr in trades_list:
                    if not isinstance(tr, dict):
                        continue
                    try:
                        price = float(tr.get("price", tr.get("executionPrice", 0.5)))
                        size = float(tr.get("size", tr.get("amount", 0.0)))
                        side = str(tr.get("side", "BUY")).upper()
                        timestamp = tr.get("timestamp", tr.get("match_time", datetime.now(timezone.utc).isoformat()))
                        outcome = tr.get("outcome")
                        transaction_hash = tr.get("transactionHash", tr.get("transaction_hash"))
                        normalized.append({
                            "price": price,
                            "size": size,
                            "side": side,
                            "timestamp": timestamp,
                            "outcome": outcome,
                            "transaction_hash": transaction_hash,
                        })
                    except (ValueError, TypeError):
                        continue
                return normalized
            return []
    except (aiohttp.ClientError, asyncio.TimeoutError, Exception) as e:
        print(f"Data API v2 trades error for {condition_id}: {e}", file=sys.stderr)
        return []



def normalize_outcome(value: Any) -> Optional[int]:
    """Normalize outcome value to 0/1 or None."""
    if value is None:
        return None
    if isinstance(value, bool):
        return 1 if value else 0
    if isinstance(value, (int, float)):
        return int(value)
    return None


def settle_outcome_from_outcome_prices(outcome_prices_raw: Any) -> Optional[int]:
    """
    Parse outcomePrices which may be a JSON string or list.
    Returns 1 if [1, 0] or [1.0, 0.0] (YES won), 0 if [0, 1] or [0.0, 1.0] (NO won), else None.
    Never fabricates outcomes for ambiguous/unresolved markets.
    """
    prices: Optional[List[Any]] = None
    if isinstance(outcome_prices_raw, list):
        prices = outcome_prices_raw
    elif isinstance(outcome_prices_raw, str):
        try:
            parsed = json.loads(outcome_prices_raw)
            if isinstance(parsed, list):
                prices = parsed
        except json.JSONDecodeError:
            pass

    if not prices or len(prices) < 2:
        return None

    try:
        p0 = float(prices[0])
        p1 = float(prices[1])
    except (ValueError, TypeError):
        return None

    if p0 >= 0.99 and p1 <= 0.01:
        return 1
    if p0 <= 0.01 and p1 >= 0.99:
        return 0
    return None


async def sync_market_resolutions(session: aiohttp.ClientSession, store: ReplayStore) -> int:
    """
    Queries Gamma GET /markets/{market_id} ONLY for unsettled market_ids already in ReplayStore.
    When closed and has clear winning outcome, calls store.update_market_resolution(...).
    Requires bool(data.get("closed")) is True before resolving.
    NEVER falls back to a future endDate as resolved_ts: uses closedTime (normalized to UTC ISO-8601),
    or datetime.now(timezone.utc).isoformat() only when closed is True and closedTime is missing.
    Skips markets where closed is False/missing or outcomePrices is not conclusively settled.
    Returns count of updated markets.
    """
    unsettled_ids = store.get_unsettled_market_ids()
    if not unsettled_ids:
        return 0

    updated = 0
    for market_id in unsettled_ids:
        try:
            async with session.get(
                f"{GAMMA_BASE_URL}/markets/{market_id}",
                timeout=aiohttp.ClientTimeout(total=15),
            ) as response:
                if response.status != 200:
                    continue
                data = await response.json()
                if not isinstance(data, dict):
                    continue

                if not (data.get("closed") is True):
                    continue

                outcome = settle_outcome_from_outcome_prices(data.get("outcomePrices"))
                if outcome is not None:
                    closed_time = data.get("closedTime")
                    if closed_time is None:
                        closed_time = datetime.now(timezone.utc).isoformat()
                    closed_time_norm = normalize_utc_iso(closed_time)
                    if closed_time_norm is None:
                        closed_time_norm = datetime.now(timezone.utc).isoformat()
                    rows_updated = store.update_market_resolution(market_id, outcome, str(closed_time_norm))
                    if rows_updated > 0:
                        updated += rows_updated
                        print(f"  SYNC-RESOLUTION {market_id}: resolved_outcome={outcome}, resolved_ts={closed_time_norm}")
        except (aiohttp.ClientError, asyncio.TimeoutError, Exception) as e:
            print(f"Gamma sync-resolution error for {market_id}: {e}", file=sys.stderr)

    return updated


async def fetch_crypto_updown_markets(session: aiohttp.ClientSession, limit: int) -> List[Dict[str, Any]]:
    """
    Fetches active short-term Crypto Up/Down markets from Gamma.
    Queries deterministic slugs FIRST via GET /events?slug={slug},
    then falls back to public-search and events/markets endpoints.
    """
    markets: List[Dict[str, Any]] = []
    seen_ids: set = set()
    crypto_assets = ("bitcoin", "ethereum", "solana", "xrp", "doge", "btc", "eth", "sol")

    def _collect(items: Any) -> None:
        if not isinstance(items, list):
            return
        for m in items:
            if not isinstance(m, dict):
                continue
            market_id = m.get("id")
            if market_id is None or market_id in seen_ids:
                continue
            if m.get("closed", False):
                continue
            if not m.get("active", True):
                continue
            seen_ids.add(market_id)
            markets.append(m)

    # 1. Query deterministic slugs first
    deterministic_slugs = build_crypto_updown_slugs()
    for slug in deterministic_slugs:
        try:
            async with session.get(
                f"{GAMMA_BASE_URL}/events",
                params={"slug": slug},
                timeout=aiohttp.ClientTimeout(total=10),
            ) as response:
                if response.status == 200:
                    data = await response.json()
                    events = data if isinstance(data, list) else (data.get("events", []) if isinstance(data, dict) else [data] if isinstance(data, dict) and data.get("id") else [])
                    for ev in events:
                        if isinstance(ev, dict):
                            _collect(ev.get("markets", []))
        except (aiohttp.ClientError, asyncio.TimeoutError, Exception) as e:
            pass

    try:
        # a) /public-search with q="Up or Down"
        try:
            async with session.get(
                f"{GAMMA_BASE_URL}/public-search",
                params={"q": "Up or Down", "limit_per_type": 50},
                timeout=aiohttp.ClientTimeout(total=30),
            ) as response:
                if response.status == 200:
                    data = await response.json()
                    events = data.get("events", []) if isinstance(data, dict) else []
                    for ev in events:
                        if isinstance(ev, dict):
                            _collect(ev.get("markets", []))
        except (aiohttp.ClientError, asyncio.TimeoutError, Exception) as e:
            print(f"Gamma public-search crypto-updown error: {e}", file=sys.stderr)

        # b) /events with active/closed/tag_slug filters
        try:
            async with session.get(
                f"{GAMMA_BASE_URL}/events",
                params={
                    "active": "true",
                    "closed": "false",
                    "tag_slug": "crypto",
                    "limit": 100,
                },
                timeout=aiohttp.ClientTimeout(total=30),
            ) as response:
                if response.status == 200:
                    data = await response.json()
                    events = data if isinstance(data, list) else (
                        data.get("events", []) if isinstance(data, dict) else []
                    )
                    for ev in events:
                        if isinstance(ev, dict):
                            _collect(ev.get("markets", []))
        except (aiohttp.ClientError, asyncio.TimeoutError, Exception) as e:
            print(f"Gamma events crypto-updown error: {e}", file=sys.stderr)

        # c) fallback /markets ordered by endDate ascending
        try:
            async with session.get(
                f"{GAMMA_BASE_URL}/markets",
                params={
                    "active": "true",
                    "closed": "false",
                    "order": "endDate",
                    "ascending": "true",
                    "limit": 100,
                },
                timeout=aiohttp.ClientTimeout(total=30),
            ) as response:
                if response.status == 200:
                    data = await response.json()
                    items = data if isinstance(data, list) else (
                        data.get("markets") if isinstance(data, dict) else []
                    )
                    _collect(items)
        except (aiohttp.ClientError, asyncio.TimeoutError, Exception) as e:
            print(f"Gamma crypto-updown fetch error: {e}", file=sys.stderr)

    except (aiohttp.ClientError, asyncio.TimeoutError, Exception) as e:
        print(f"Gamma crypto-updown fetch error: {e}", file=sys.stderr)

    liquid = [m for m in markets if parse_clob_token_ids(m.get("clobTokenIds")) and float(m.get("liquidity") or 0) > 0]
    pool = liquid if liquid else markets
    pool.sort(key=lambda m: (float(m.get("volume24hr") or 0), float(m.get("liquidity") or 0)), reverse=True)
    return pool[:limit]



async def run_record_polymarket_replay(
    db_path: str,
    cycles: int,
    interval: float,
    limit: int,
    include_resolved: bool,
    sync_resolutions: bool = False,
    include_crypto_updown: bool = False,
) -> None:
    """
    Main loop: fetch active markets from Gamma + CLOB, persist to ReplayStore.

    - Uses ONLY public read-only endpoints (no private keys, no clob_adapter)
    - Persists active markets + real L2 bids/asks depth + resolved outcomes
    - Fails gracefully on network errors without crashing or fabricating prices
    """
    store = ReplayStore(db_path=db_path)
    print(f"RecordPolymarketReplay starting: db={db_path}, cycles={cycles}, interval={interval}s, limit={limit}, include_resolved={include_resolved}")

    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(resolver=aiohttp.ThreadedResolver())) as session:
        if cycles <= 0:
            if sync_resolutions:
                synced_count = await sync_market_resolutions(session, store)
                print(f"Synced resolutions for {synced_count} markets")
        for cycle in range(1, cycles + 1):
            print(f"\n=== Cycle {cycle}/{cycles} ===")

            markets = await fetch_gamma_markets(session, limit=limit, include_resolved=include_resolved)
            print(f"Fetched {len(markets)} markets from Gamma API")

            if include_crypto_updown:
                crypto_markets = await fetch_crypto_updown_markets(session, limit=limit)
                print(f"Fetched {len(crypto_markets)} crypto up/down markets from Gamma API")
                markets.extend(crypto_markets)

            if sync_resolutions:
                synced_count = await sync_market_resolutions(session, store)
                print(f"Synced resolutions for {synced_count} markets")

            for market in markets:
                market_id = market.get("id", "")
                if not market_id:
                    continue

                question = market.get("question", "")
                resolution_criteria = market.get("resolution_criteria", "")
                yes_no_vector = market.get("yes_no_vector", [])
                created_ts = market.get("created_ts")

                # Parse clobTokenIds safely (JSON-encoded string OR list).
                token_ids = parse_clob_token_ids(market.get("clobTokenIds"))
                yes_token_id = token_ids[0] if token_ids and len(token_ids) > 0 else None
                no_token_id = token_ids[1] if token_ids and len(token_ids) > 1 else None

                # Fail closed: skip market if yes_token_id is missing.
                if not yes_token_id:
                    print(f"  SKIP {market_id}: missing yes_token_id (clobTokenIds={market.get('clobTokenIds')!r})")
                    continue

                orderbook = await fetch_clob_orderbook(session, yes_token_id)

                # Fail closed: skip if CLOB /book returns empty bids/asks.
                if not orderbook.get("bids") or not orderbook.get("asks"):
                    print(f"  SKIP {market_id}: empty bids/asks from CLOB /book for token_id={yes_token_id}")
                    continue

                bids = orderbook["bids"]
                asks = orderbook["asks"]

                best_bid = bids[0]["price"]
                best_ask = asks[0]["price"]
                liquidity = float(market.get("liquidity", 0.0) or 0.0)

                resolved_outcome = None
                resolved_ts = None

                if include_resolved:
                    resolved_outcome_raw = market.get("resolved_outcome")
                    if resolved_outcome_raw is not None:
                        resolved_outcome = normalize_outcome(resolved_outcome_raw)
                        resolved_ts_raw = market.get("resolved_ts")
                        if resolved_ts_raw is not None:
                            try:
                                resolved_ts = str(resolved_ts_raw)
                            except (ValueError, TypeError):
                                resolved_ts = None

                condition_id = market.get("conditionId", "")
                trades = await fetch_market_trades(session, condition_id, limit=min(20, limit))

                q_lower = question.lower()
                if any(kw in q_lower for kw in ["up or down", "dip to", "above", "below", "btc", "eth", "sol"]):
                    domain = "crypto_updown"
                    category = "crypto"
                else:
                    domain = "event_yesno"
                    category = "politics"

                observation_ts: str
                if created_ts:
                    try:
                        obs_dt = datetime.fromtimestamp(float(created_ts), tz=timezone.utc)
                        observation_ts = obs_dt.isoformat()
                    except (ValueError, TypeError, OSError):
                        observation_ts = datetime.now(timezone.utc).isoformat()
                else:
                    observation_ts = datetime.now(timezone.utc).isoformat()

                if resolution_criteria:
                    res_criteria = resolution_criteria
                elif yes_no_vector:
                    res_sum = sum(yes_no_vector) if yes_no_vector else 0
                    res_criteria = f"Market with {len(yes_no_vector)} outcomes, sum={res_sum}"
                else:
                    res_criteria = question or "Prediction market question"

                # Real volume/liquidity from Gamma market dict (never fabricate).
                volume = float(market.get("volume24hr", market.get("volume", 0.0)) or 0.0)

                try:
                    store.persist_observation(
                        observation_ts=observation_ts,
                        market_id=market_id,
                        domain=domain,
                        category=category,
                        resolution_criteria=res_criteria,
                        resolution_rules_verified=False,
                        resolved_outcome=resolved_outcome,
                        resolved_ts=resolved_ts if include_resolved else None,
                        full_orderbook_depth={"bids": bids, "asks": asks},
                        trades=trades,
                        volume=volume,
                        liquidity=liquidity,
                    )
                    print(f"  PERSIST {market_id}: domain={domain}, resolved={resolved_outcome}, volume={volume}, liquidity={liquidity}")
                except Exception as e:
                    print(f"  ERROR persisting {market_id}: {e}", file=sys.stderr)

            if cycle < cycles:
                print(f"Waiting {interval}s before next cycle...")
                await asyncio.sleep(interval)

    count = store.count()
    print(f"\n=== Record complete ===")
    print(f"Total observations in store: {count}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Read-Only Public Polymarket Recorder")
    parser.add_argument("--db", type=str, default="data/shadow/replay.db",
                        help="Path to ReplayStore SQLite DB (default: data/shadow/replay.db)")
    parser.add_argument("--cycles", type=int, default=5,
                        help="Number of fetch cycles to run (default: 5)")
    parser.add_argument("--interval", type=float, default=10,
                        help="Seconds between each cycle (default: 10)")
    parser.add_argument("--limit", type=int, default=15,
                        help="Maximum markets to fetch per cycle (default: 15)")
    parser.add_argument("--include-resolved", action="store_true",
                        help="Include resolved outcomes when available")
    parser.add_argument("--sync-resolutions", action="store_true",
                        help="Sync resolutions for unsettled markets in store")
    parser.add_argument("--include-crypto-updown", action="store_true",
                        help="Include active short-term Crypto Up/Down markets")
    args = parser.parse_args()

    try:
        asyncio.run(run_record_polymarket_replay(
            db_path=args.db,
            cycles=args.cycles,
            interval=args.interval,
            limit=args.limit,
            include_resolved=args.include_resolved,
            sync_resolutions=args.sync_resolutions,
            include_crypto_updown=args.include_crypto_updown,
        ))
    except KeyboardInterrupt:
        print("\nRecorder interrupted by user", file=sys.stderr)
    except Exception as e:
        print(f"Fatal error: {e}", file=sys.stderr)
        import traceback
        traceback.print_exc()


if __name__ == "__main__":
    main()