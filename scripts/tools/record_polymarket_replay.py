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

from src.data.replay_store import ReplayStore


GAMMA_BASE_URL = "https://gamma-api.polymarket.com"
CLOB_BASE_URL = "https://clob.polymarket.com"


async def fetch_gamma_markets(session: aiohttp.ClientSession, limit: int) -> List[Dict[str, Any]]:
    """Fetch active markets from Polymarket Gamma API."""
    try:
        async with session.get(
            f"{GAMMA_BASE_URL}/markets",
            params={"limit": limit},
            timeout=aiohttp.ClientTimeout(total=30),
        ) as response:
            if response.status == 200:
                data = await response.json()
                if isinstance(data, list):
                    return data
                if isinstance(data, dict):
                    markets = data.get("markets")
                    if isinstance(markets, list):
                        return markets
            return []
    except (aiohttp.ClientError, asyncio.TimeoutError, Exception) as e:
        print(f"Gamma API error: {e}", file=sys.stderr)
        return []


async def fetch_gamma_orderbook(session: aiohttp.ClientSession, market_id: str) -> Dict[str, Any]:
    """Fetch orderbook from Polymarket Gamma endpoint."""
    try:
        async with session.get(
            f"{GAMMA_BASE_URL}/markets/{market_id}/book",
            timeout=aiohttp.ClientTimeout(total=10),
        ) as response:
            if response.status == 200:
                return await response.json()
            return {}
    except (aiohttp.ClientError, asyncio.TimeoutError, Exception) as e:
        print(f"Gamma orderbook error for {market_id}: {e}", file=sys.stderr)
        return {}


async def fetch_clob_orderbook(session: aiohttp.ClientSession, market_id: str) -> Dict[str, Any]:
    """Fetch orderbook from Polymarket CLOB endpoint."""
    try:
        async with session.get(
            f"{CLOB_BASE_URL}/markets/{market_id}/orderbook",
            timeout=aiohttp.ClientTimeout(total=10),
        ) as response:
            if response.status == 200:
                return await response.json()
            return {}
    except (aiohttp.ClientError, asyncio.TimeoutError, Exception) as e:
        print(f"CLOB orderbook error for {market_id}: {e}", file=sys.stderr)
        return {}


async def fetch_market_trades(session: aiohttp.ClientSession, market_id: str, limit: int) -> List[Dict[str, Any]]:
    """Fetch recent trades for a market from Gamma API."""
    try:
        async with session.get(
            f"{GAMMA_BASE_URL}/markets/{market_id}/trades",
            params={"limit": limit},
            timeout=aiohttp.ClientTimeout(total=10),
        ) as response:
            if response.status == 200:
                data = await response.json()
                if isinstance(data, list):
                    return data
                if isinstance(data, dict):
                    trades = data.get("trades")
                    if isinstance(trades, list):
                        return trades
            return []
    except (aiohttp.ClientError, asyncio.TimeoutError, Exception) as e:
        print(f"Gamma trades error for {market_id}: {e}", file=sys.stderr)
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


async def run_record_polymarket_replay(
    db_path: str,
    cycles: int,
    interval: float,
    limit: int,
    include_resolved: bool,
) -> None:
    """
    Main loop: fetch active markets from Gamma + CLOB, persist to ReplayStore.

    - Uses ONLY public read-only endpoints (no private keys, no clob_adapter)
    - Persists active markets + real L2 bids/asks depth + resolved outcomes
    - Fails gracefully on network errors without crashing or fabricating prices
    """
    store = ReplayStore(db_path=db_path)
    print(f"RecordPolymarketReplay starting: db={db_path}, cycles={cycles}, interval={interval}s, limit={limit}, include_resolved={include_resolved}")

    async with aiohttp.ClientSession() as session:
        for cycle in range(1, cycles + 1):
            print(f"\n=== Cycle {cycle}/{cycles} ===")

            markets = await fetch_gamma_markets(session, limit=limit)
            print(f"Fetched {len(markets)} markets from Gamma API")

            for market in markets:
                market_id = market.get("id", "")
                if not market_id:
                    continue

                question = market.get("question", "")
                resolution_criteria = market.get("resolution_criteria", "")
                yes_no_vector = market.get("yes_no_vector", [])

                gamma_orderbook = await fetch_gamma_orderbook(session, market_id)
                clob_orderbook = await fetch_clob_orderbook(session, market_id)

                if clob_orderbook and "bids" in clob_orderbook and "asks" in clob_orderbook:
                    full_orderbook_depth = clob_orderbook
                elif gamma_orderbook and "bids" in gamma_orderbook and "asks" in gamma_orderbook:
                    full_orderbook_depth = gamma_orderbook
                else:
                    print(f"  SKIP {market_id}: no orderbook data available")
                    continue

                bids = full_orderbook_depth.get("bids", [])
                asks = full_orderbook_depth.get("asks", [])

                if not bids or not asks:
                    print(f"  SKIP {market_id}: empty bids or asks")
                    continue

                best_bid = float(bids[0]["price"]) if bids else 0.0
                best_ask = float(asks[0]["price"]) if asks else 1.0
                liquidity = best_bid + best_ask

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

                trades = await fetch_market_trades(session, market_id, limit=min(20, limit))

                q_lower = question.lower()
                if any(kw in q_lower for kw in ["up or down", "dip to", "above", "below", "btc", "eth", "sol"]):
                    domain = "crypto_updown"
                    category = "crypto"
                else:
                    domain = "event_yesno"
                    category = "politics"

                created_ts = market.get("created_ts")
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
                        full_orderbook_depth=full_orderbook_depth,
                        trades=trades,
                        volume=liquidity,
                        liquidity=liquidity,
                    )
                    print(f"  PERSIST {market_id}: domain={domain}, resolved={resolved_outcome}")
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
    args = parser.parse_args()

    try:
        asyncio.run(run_record_polymarket_replay(
            db_path=args.db,
            cycles=args.cycles,
            interval=args.interval,
            limit=args.limit,
            include_resolved=args.include_resolved,
        ))
    except KeyboardInterrupt:
        print("\nRecorder interrupted by user", file=sys.stderr)
    except Exception as e:
        print(f"Fatal error: {e}", file=sys.stderr)
        import traceback
        traceback.print_exc()


if __name__ == "__main__":
    main()