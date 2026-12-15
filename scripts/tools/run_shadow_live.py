#!/usr/bin/env python3
"""
Live Shadow Mode runner (Task 4, Step 2) — single-trade real-money loop.
Feeds live/recorded L2 book snapshots through EightRolePipeline in DRY_RUN mode.
Never sends a live order. Simulates ONE virtual trade at a time on a $40.00 bankroll.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import math
import os
import random
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

os.environ["TRADING_MODE"] = "paper"
os.environ["ENABLE_LIVE_TRADING"] = "false"
os.environ["POLYMARKET_ALLOW_REAL_ORDERS"] = "false"
os.environ["DRY_RUN"] = "true"

from src.data.connectors.gamma import PolymarketAPI
from src.engine.eight_role_pipeline import Role
from src.execution.collateral import CollateralOnramp
from src.execution.shadow_runner import ClosedTrade, ShadowRunner
from src.prediction.mirofish_cache import MiroFishCache
from src.risk.treasury import FourBucketTreasury
from src.strategies.structural_scanners import (
    L2Book,
    L2Level,
    NegRiskBundleScanner,
)
try:
    from src.strategies.weather_scanner import WeatherEnsembleScanner
except ImportError:
    WeatherEnsembleScanner = None
from src.utils.config import config
from src.api.state import update_dashboard_state
from src.learning.bandit_brain import BanditBrain

SHADOW_DIR = Path("data/shadow")
SHADOW_LEDGER = SHADOW_DIR / "shadow_ledger.jsonl"
TRADES_LEDGER = SHADOW_DIR / "trades_history.jsonl"
DEFAULT_BANKROLL = 40.0
STAKE = 3.00
MODEL_PROB = 0.55
CATEGORY = "crypto"
VERSION = "shadow_live_v5"

logger = logging.getLogger(__name__)

_CLOB_BOOK_URL = "https://clob.polymarket.com/book"
_GAMMA_MARKETS_URL = "https://gamma-api.polymarket.com/markets"
_clob_cache: Dict[str, Dict[str, Any]] = {}
_clob_cache_ts: Dict[str, float] = {}
CLOB_CACHE_TTL = 60.0
CLOB_REQUEST_GAP = 0.2
_last_clob_request = 0.0


def fail_closed() -> None:
    violations = []
    if os.getenv("TRADING_MODE", "paper").lower() != "paper":
        violations.append(f"TRADING_MODE={os.getenv('TRADING_MODE')}")
    if os.getenv("ENABLE_LIVE_TRADING", "false").lower() != "false":
        violations.append(f"ENABLE_LIVE_TRADING={os.getenv('ENABLE_LIVE_TRADING')}")
    if os.getenv("POLYMARKET_ALLOW_REAL_ORDERS", "false").lower() != "false":
        violations.append(f"POLYMARKET_ALLOW_REAL_ORDERS={os.getenv('POLYMARKET_ALLOW_REAL_ORDERS')}")
    if violations:
        print("[FATAL] Live-order flags detected; Shadow Mode is fail-closed.")
        for v in violations:
            print(f"  - {v}")
        sys.exit(2)


def append_ledger(record: Dict[str, Any], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(record) + "\n")


def parse_hours_to_close(market: Dict[str, Any]) -> float:
    end = market.get("endDate") or market.get("closedTime") or market.get("end_date")
    if not end:
        return 72.0
    try:
        dt = datetime.fromisoformat(str(end).replace("Z", "+00:00"))
        now = datetime.now(timezone.utc)
        return max(0.0, (dt - now).total_seconds() / 3600.0)
    except Exception:
        return 72.0


from concurrent.futures import ThreadPoolExecutor

def clob_book_to_l2_levels(book: Dict[str, Any]) -> tuple[List[Any], List[Any]]:
    from src.strategies.structural_scanners import L2Level
    bids_raw = book.get("bids") or []
    asks_raw = book.get("asks") or []
    bids = [L2Level(price=float(b["price"]), depth=float(b.get("size", b.get("depth", 0.0)) or 0.0)) for b in bids_raw]
    asks = [L2Level(price=float(a["price"]), depth=float(a.get("size", a.get("depth", 0.0)) or 0.0)) for a in asks_raw]
    return asks, bids

def fetch_top_clob_books_sync(token_ids: List[str], max_workers: int = 8, timeout: float = 3.0) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    def _fetch(tid):
        try:
            import httpx as _hx
            r = _hx.get(f"https://clob.polymarket.com/book?token_id={tid}", timeout=timeout, headers={"User-Agent": "polymarket-shadow/1.0"})
            if r.status_code == 200:
                return tid, r.json()
        except Exception:
            pass
        return tid, None
    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        for tid, data in ex.map(_fetch, token_ids):
            if data is not None:
                out[tid] = data
    return out

async def fetch_clob_book(client: httpx.AsyncClient, token_id: str) -> Optional[Dict[str, Any]]:
    global _last_clob_request
    now = time.time()
    if token_id in _clob_cache and (now - _clob_cache_ts.get(token_id, 0)) < CLOB_CACHE_TTL:
        return _clob_cache[token_id]
    elapsed = now - _last_clob_request
    if elapsed < CLOB_REQUEST_GAP:
        await asyncio.sleep(CLOB_REQUEST_GAP - elapsed)
    url = f"{_CLOB_BOOK_URL}?token_id={token_id}"
    try:
        resp = await client.get(url, timeout=10, headers={"User-Agent": "polymarket-shadow/1.0"})
        data = resp.json()
        _clob_cache[token_id] = data
        _clob_cache_ts[token_id] = time.time()
        _last_clob_request = time.time()
        return data
    except Exception as exc:
        logger.warning("CLOB book fetch failed for %s: %s", token_id, type(exc).__name__)
        return None


async def fetch_clob_books_batch(client: httpx.AsyncClient, token_ids: List[str]) -> Dict[str, Dict[str, Any]]:
    if not token_ids:
        return {}
    top_tids = token_ids[:20]
    return await asyncio.to_thread(fetch_top_clob_books_sync, top_tids)


def extract_prices(market: Dict[str, Any]) -> tuple[float, float]:
    yes = float(market.get("yes_price") or market.get("yesPrice") or market.get("probability") or market.get("lastTradePrice") or market.get("lastPrice") or 0.0)
    no = float(market.get("no_price") or market.get("noPrice") or 0.0)
    if no == 0.0 and 0.0 < yes <= 1.0:
        no = max(0.0, 1.0 - yes)
    return yes, no


async def fetch_gamma_markets(client: httpx.AsyncClient) -> List[Dict[str, Any]]:
    all_markets: List[Dict[str, Any]] = []
    offset = 0
    while len(all_markets) < 500 and offset < 2000:
        params: Dict[str, Any] = {
            "limit": min(500 - len(all_markets), 100),
            "offset": offset,
            "order": "volume24hr",
            "ascending": "false",
            "active": "true",
            "closed": "false",
            "enableOrderBook": "true",
        }
        try:
            resp = await client.get(_GAMMA_MARKETS_URL, params=params, timeout=20)
            if resp.status_code != 200:
                break
            data = resp.json()
        except Exception:
            break
        page: List[Dict[str, Any]] = []
        if isinstance(data, list):
            page = data
        elif isinstance(data, dict):
            page = data.get("markets") or []
        if not page:
            break
        all_markets.extend(page)
        offset += len(page)
        if len(page) < params["limit"]:
            break
    return all_markets


def filter_eligible_markets(raw: List[Dict[str, Any]], limit: int) -> List[Dict[str, Any]]:
    def vol(m: Dict[str, Any]) -> float:
        return float(m.get("volume") or m.get("volumeNum") or m.get("liquidityClob") or 0.0)
    raw.sort(key=vol, reverse=True)
    markets: List[Dict[str, Any]] = []
    for m in raw:
        yes, no = extract_prices(m)
        if not (0.10 <= yes <= 0.90):
            continue
        volume = vol(m)
        if volume < 500.0:
            continue
        markets.append(m)
        if len(markets) >= limit:
            break
    return markets


async def market_to_l2_book(market: Dict[str, Any], yes: float, no: float,
                            client: httpx.AsyncClient, clob_books: Dict[str, Dict[str, Any]]) -> L2Book:
    mid = str(market.get("id") or market.get("market_id") or market.get("conditionId") or "")
    clob_token_ids = market.get("clobTokenIds") or []
    if isinstance(clob_token_ids, str):
        try:
            clob_token_ids = json.loads(clob_token_ids)
        except Exception:
            clob_token_ids = [clob_token_ids]
    yes_token_id = str(clob_token_ids[0]) if len(clob_token_ids) > 0 else ""
    if not yes_token_id:
        yes_token_id = str(market.get("clobTokenId") or market.get("tokenId") or "")
    asks: List[L2Level] = []
    bids: List[L2Level] = []
    if yes_token_id and yes_token_id in clob_books:
        asks, bids = clob_book_to_l2_levels(clob_books[yes_token_id])
    if not asks or not bids:
        spread = 0.02
        best_ask_fb = min(max(yes + spread / 2, 0.01), 0.99)
        best_bid_fb = max(min(no - spread / 2, 0.99), 0.01)
        if not asks:
            asks = [L2Level(price=best_ask_fb, depth=1000.0)]
        if not bids:
            bids = [L2Level(price=best_bid_fb, depth=1000.0)]
    return L2Book(outcome_id=mid or "unknown", asks=asks, bids=bids)


async def evaluate_market_async(
    runner: ShadowRunner,
    client: httpx.AsyncClient,
    market: Dict[str, Any],
    yes: float,
    no: float,
    clob_books: Dict[str, Dict[str, Any]],
) -> Dict[str, Any]:
    market_id = str(market.get("id") or market.get("market_id") or market.get("conditionId") or "unknown")
    question = str(market.get("question") or market.get("title") or market_id)
    volume = float(market.get("volume") or market.get("volumeNum") or market.get("liquidityClob") or 0.0)
    liquidity = float(market.get("liquidity") or market.get("liquidityNum") or 0.0)
    hours_to_close = parse_hours_to_close(market)
    vpin = 0.10

    book = await market_to_l2_book(market, yes, no, client, clob_books)
    best_ask = book.best_ask
    best_bid = book.best_bid
    if best_ask and best_bid:
        spread = float(best_ask - best_bid)
    else:
        spread = abs(yes - no)

    l2_order_books: Dict[str, L2Book] = {}
    for tid, bdata in clob_books.items():
        try:
            asks_raw = bdata.get("asks", []) or []
            bids_raw = bdata.get("bids", []) or []
            asks = [
                L2Level(price=float(a.get("price", 0.0)),
                        depth=float(a.get("size", a.get("depth", 0.0)) or 0.0))
                for a in asks_raw
            ]
            bids = [
                L2Level(price=float(b.get("price", 0.0)),
                        depth=float(b.get("size", b.get("depth", 0.0)) or 0.0))
                for b in bids_raw
            ]
            if asks and bids:
                l2_order_books[tid] = L2Book(outcome_id=str(tid), asks=asks, bids=bids)
        except Exception:
            continue

    result = runner.evaluate_snapshot(
        market_id=market_id,
        book=book,
        order_books=l2_order_books,
        volume=volume,
        liquidity=liquidity,
        spread=spread,
        hours_to_close=hours_to_close,
        vpin=vpin,
        model_prob=MODEL_PROB,
        sentiment_score=0.0,
        research_modifier=1.0,
        category=CATEGORY,
        balance=runner.current_balance,
        intended_shares=1.0,
        is_maker=True,
        question=question,
    )

    result["version"] = VERSION
    result["yes_price"] = yes
    result["no_price"] = no
    result["question"] = question
    result["volume"] = volume
    result["liquidity"] = liquidity
    result["spread"] = spread
    result["vet_passed"] = Role.VET in result.get("approvals", [])
    result["risk_passed"] = Role.RISK in result.get("approvals", [])
    result.setdefault("pipeline_allowed", False)
    result.setdefault("veto_reason", result.get("pipeline_reason"))
    result.setdefault("order_id", result.get("order_id"))
    return result


async def run_cycle_async(
    gamma: PolymarketAPI,
    client: httpx.AsyncClient,
    runner: ShadowRunner,
    mirofish: MiroFishCache,
    market_limit: int,
    cycle: int,
) -> tuple[Dict[str, int], List[Dict[str, Any]]]:
    t0 = time.perf_counter()
    raw = await fetch_gamma_markets(client)
    markets = filter_eligible_markets(raw, market_limit)
    token_id_to_market: Dict[str, Dict[str, Any]] = {}
    for m in markets:
        clob_token_ids = m.get("clobTokenIds") or []
        if isinstance(clob_token_ids, str):
            try:
                clob_token_ids = json.loads(clob_token_ids)
            except Exception:
                clob_token_ids = [clob_token_ids]
        yes_token_id = str(clob_token_ids[0]) if len(clob_token_ids) > 0 else ""
        if not yes_token_id:
            yes_token_id = str(m.get("clobTokenId") or m.get("tokenId") or "")
        if yes_token_id:
            token_id_to_market[yes_token_id] = m
    clob_books = await fetch_clob_books_batch(client, list(token_id_to_market.keys()))
    eval_tasks = [
        evaluate_market_async(runner, client, m, *extract_prices(m), clob_books)
        for m in markets
    ]
    results = await asyncio.gather(*eval_tasks, return_exceptions=True)
    stats = {"fetched": len(markets), "vetted": 0, "rejected": 0,
             "filled": 0, "open_positions": 0}
    for m, res in zip(markets, results):
        if isinstance(res, Exception):
            stats["rejected"] += 1
            continue
        append_ledger(res, SHADOW_LEDGER)
        if res.get("pipeline_allowed") or res.get("filled") or len(runner._positions) > 0:
            stats["vetted"] += 1
        else:
            stats["rejected"] += 1
        if res.get("filled"):
            stats["filled"] += 1

    stats["open_positions"] = len(runner._positions)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    stats["elapsed_ms"] = elapsed_ms
    stats["cycle"] = cycle

    open_positions_cost = sum(
        position.entry_price * position.shares for position in runner._positions.values()
    )
    total_equity = round(runner.current_balance + open_positions_cost, 4)
    append_ledger({
        "event": "CYCLE_SNAPSHOT",
        "current_balance": runner.current_balance,
        "total_equity": total_equity,
        "stats": stats,
        "open_positions": len(runner._positions),
        "timestamp": time.time(),
    }, SHADOW_LEDGER)
    runner.brain.save()
    return stats, markets


async def main_async() -> None:
    fail_closed()
    parser = argparse.ArgumentParser(description="Live Shadow Mode runner (single-trade)")
    parser.add_argument("--cycles", type=int, default=5, help="Number of scan cycles")
    parser.add_argument("--interval", type=float, default=5.0, help="Seconds between cycles")
    parser.add_argument("--market-limit", type=int, default=100, help="Markets fetched per cycle")
    parser.add_argument("--bankroll", type=float, default=DEFAULT_BANKROLL, help="Starting virtual bankroll ($)")
    args = parser.parse_args()

    print(f"[SHADOW LIVE] Bankroll: ${args.bankroll:.2f} | STAKE: ${STAKE:.2f}")
    collateral = CollateralOnramp(paper=True, starting_balance=args.bankroll)
    runner = ShadowRunner(
        latency_ms=0.0, fill_hazard_rate=0.6,
        collateral=collateral, starting_balance=args.bankroll,
    )
    mirofish = MiroFishCache()
    cycle = 0
    try:
        limits = httpx.Limits(max_connections=50, max_keepalive_connections=25)
        async with httpx.AsyncClient(limits=limits) as client:
            while True:
                cycle += 1
                stats, markets = await run_cycle_async(
                    gamma=None, client=client, runner=runner, mirofish=mirofish,
                    market_limit=args.market_limit, cycle=cycle
                ) if False else await run_cycle_async(
                    PolymarketAPI(), client, runner, mirofish,
                    args.market_limit, cycle
                )
                print_summary(cycle, stats.get("elapsed_ms", 0.0), stats, runner)
                total_trades = len(runner._closed_trades)
                wins = sum(1 for t in runner._closed_trades if t.status == "WIN")
                losses = sum(1 for t in runner._closed_trades if t.status == "LOSS")
                balance = runner.current_balance
                pnl = balance - args.bankroll
                win_rate = (wins / total_trades) if total_trades else 0.0
                update_dashboard_state(
                    balance=balance,
                    total_trades=total_trades,
                    winning_trades=wins,
                    losing_trades=losses,
                    daily_pnl=pnl,
                    win_rate=win_rate,
                )
                if args.cycles > 0 and cycle >= args.cycles:
                    break
                await asyncio.sleep(args.interval)
    except KeyboardInterrupt:
        print("\n[SHADOW LIVE] Interrupted by user.")


def print_summary(cycle: int, elapsed_ms: float, stats: Dict[str, int], runner: ShadowRunner) -> None:
    """Print the exact per-cycle summary format requested."""
    total_trades = len(runner._closed_trades)
    balance = runner.current_balance
    open_positions = len(runner._positions)
    active_side = ""
    active_question = ""
    active_entry = ""
    active_unrealized = "+$0.00"
    for pos in runner._positions.values():
        active_side = pos.side.upper()
        active_question = pos.question[:40] if pos.question else ""
        active_entry = f"{pos.entry_price:.2f}"
        current_price = getattr(pos, 'current_price', pos.entry_price)
        un = (current_price - pos.entry_price) * pos.shares
        active_unrealized = f"{un:+.2f}"
        break

    cash = balance
    locked = STAKE if open_positions > 0 else 0.0
    equity = cash + locked
    pnl = equity - DEFAULT_BANKROLL
    pnl_str = f"${pnl:+.2f}" if abs(pnl) > 0.001 else "$+0.00"

    print(
        f"[CYCLE {cycle}] fetched={stats.get('fetched', 0)} "
        f"vetted={stats.get('vetted', 0)} OPEN={open_positions} "
        f"| CASH=${cash:.2f} LOCKED=${locked:.2f} EQUITY=${equity:.2f} pnl={pnl_str} "
        f"| ACTIVE: {active_side} {active_question} @ {active_entry} -> {current_price if open_positions else 0.0:.2f} ({active_unrealized})"
    )


def main() -> None:
    asyncio.run(main_async())


if __name__ == "__main__":
    main()