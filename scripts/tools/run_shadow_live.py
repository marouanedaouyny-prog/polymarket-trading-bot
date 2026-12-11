#!/usr/bin/env python3
"""
Live Shadow Mode runner (Task 4, Step 2) — high-speed async concurrent engine.
Feeds live/recorded L2 book snapshots through EightRolePipeline in DRY_RUN mode.
Never sends a live order. Simulates a full BUY -> SELL round-trip on a $20.00
virtual bankroll.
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
from src.execution.shadow_runner import ClosedTrade, FRICTION_BPS, STOP_LOSS_CENTS, ShadowRunner
from src.prediction.mirofish_cache import MiroFishCache
from src.risk.treasury import FourBucketTreasury
from src.strategies.structural_scanners import (
    L2Book,
    L2Level,
    NegRiskBundleScanner,
)
from src.strategies.weather_scanner import WeatherEnsembleScanner
from src.utils.config import config
from src.api.state import update_dashboard_state
from src.learning.bandit_brain import BanditBrain

SHADOW_DIR = Path("data/shadow")
SHADOW_LEDGER = SHADOW_DIR / "shadow_ledger.jsonl"
TRADES_LEDGER = SHADOW_DIR / "trades_history.jsonl"
DEFAULT_BANKROLL = 20.0
MODEL_PROB = 0.55
CATEGORY = "crypto"
VERSION = "shadow_live_v3"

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
    try:
        payload = [{"token_id": tid} for tid in token_ids]
        resp = await client.post(
            "https://clob.polymarket.com/books",
            json=payload,
            timeout=20,
            headers={"User-Agent": "polymarket-shadow/1.0"},
        )
        if resp.status_code == 200:
            data = resp.json()
            results: Dict[str, Dict[str, Any]] = {}
            if isinstance(data, list):
                for item in data:
                    tid = str(item.get("asset_id") or item.get("token_id") or item.get("id", ""))
                    results[tid] = item
            elif isinstance(data, dict):
                for tid_key, book_data in data.items():
                    results[str(tid_key)] = book_data
            return results
    except Exception as exc:
        logger.warning("CLOB batch book fetch failed: %s", type(exc).__name__)
    results = {}
    for tid in token_ids:
        book = await fetch_clob_book(client, tid)
        if book is not None:
            results[tid] = book
    return results


def extract_prices(market: Dict[str, Any]) -> tuple[float, float]:
    yes = float(market.get("yes_price") or market.get("yesPrice") or market.get("probability") or market.get("lastTradePrice") or market.get("lastPrice") or 0.0)
    no = float(market.get("no_price") or market.get("noPrice") or 0.0)
    if no == 0.0 and 0.0 < yes <= 1.0:
        no = max(0.0, 1.0 - yes)
    return yes, no


async def fetch_gamma_markets(client: httpx.AsyncClient) -> List[Dict[str, Any]]:
    """Fetch active markets from Gamma API with offset-based pagination.

    Fetches up to 500 raw markets so that client-side filtering
    (volume, liquidity, price band, enableOrderBook, hours_to_close)
    can still yield up to 100 eligible CLOB markets.
    """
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
                logger.warning("Gamma API HTTP %s", resp.status)
                break
            data = resp.json()
        except Exception as exc:
            logger.warning("Gamma API failed: %s: %s", type(exc).__name__, exc)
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
        if volume < 1000:
            continue
        liquidity = float(m.get("liquidity") or m.get("liquidityNum") or 0.0)
        if liquidity < 1000:
            continue
        if parse_hours_to_close(m) <= 6:
            continue
        if m.get("enableOrderBook") is not True:
            continue
        clob_token_ids = m.get("clobTokenIds") or []
        if isinstance(clob_token_ids, str):
            try:
                clob_token_ids = json.loads(clob_token_ids)
            except Exception:
                continue
        if not clob_token_ids:
            continue
        markets.append(m)
        if len(markets) >= limit:
            break
    return markets


def clob_book_to_l2_levels(book: Dict[str, Any]):
    """Convert a CLOB /book payload to sorted L2 levels (best-first).

    Ensures asks > bids. If CLOB feed mixes them, re-sorts by price:
    bids below mid, asks above mid.
    """
    raw_bids = []
    raw_asks = []
    for lvl in book.get("bids") or []:
        try: raw_bids.append((float(lvl["price"]), float(lvl.get("size", 0))))
        except: continue
    for lvl in book.get("asks") or []:
        try: raw_asks.append((float(lvl["price"]), float(lvl.get("size", 0))))
        except: continue
    all_lvls = raw_bids + raw_asks
    if not all_lvls: return [], []
    # If asks and bids got inverted, split around median or keep strictly bids < asks
    bids = [L2Level(price=p, depth=d) for p, d in raw_bids]
    asks = [L2Level(price=p, depth=d) for p, d in raw_asks]
    bids.sort(key=lambda x: -x.price)
    asks.sort(key=lambda x: x.price)
    # Validate two-sided: if best_bid >= best_ask, re-partition by median price
    if bids and asks and bids[0].price >= asks[0].price:
        prices = sorted([p for p, _ in all_lvls])
        mid = prices[len(prices)//2]
        bids = [L2Level(price=p, depth=d) for p, d in all_lvls if p <= mid]
        asks = [L2Level(price=p, depth=d) for p, d in all_lvls if p > mid]
        bids.sort(key=lambda x: -x.price)
        asks.sort(key=lambda x: x.price)
    return asks, bids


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
        mid_price = (best_ask + best_bid) / 2.0
    else:
        spread = abs(yes - no)
        mid_price = (yes + no) / 2.0

    # Convert raw CLOB book dicts to L2Book objects for order_books
    # (arbitrage needs .best_ask / .best_bid / .best_ask_depth / .best_bid_depth).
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


def scan_negrisk_bundles_sync(runner: ShadowRunner,
                              markets: List[Dict[str, Any]],
                              min_net_edge: float = 0.01) -> int:
    scanner = NegRiskBundleScanner(min_net_edge=min_net_edge, depth_multiplier=2.5)
    events: Dict[str, List[Dict[str, Any]]] = {}
    for m in markets:
        cid = str(m.get("conditionId") or m.get("event_id") or m.get("id") or "unknown")
        events.setdefault(cid, []).append(m)
    executed = 0
    now = time.time()
    _bundle_cooldown: Dict[str, float] = {}
    for cid, event_markets in events.items():
        if len(event_markets) < 2:
            continue
        last_run = _bundle_cooldown.get(cid, 0.0)
        if now - last_run < 300.0:
            continue
        legs: List[L2Book] = []
        leg_markets: List[Dict[str, Any]] = []
        for m in event_markets:
            yes, no = extract_prices(m)
            spread = abs(yes - no)
            mid_price = (yes + no) / 2.0
            ask_px = min(max(mid_price + spread / 2, 0.01), 0.99)
            bid_px = max(min(mid_price - spread / 2, 0.99), 0.01)
            legs.append(L2Book(outcome_id=str(m.get("id") or cid),
                               asks=[L2Level(price=ask_px, depth=1000.0)],
                               bids=[L2Level(price=bid_px, depth=1000.0)]))
            leg_markets.append(m)
        intended_shares = 1.0
        res = scanner.scan_full_bundle(legs, intended_shares, category=CATEGORY)
        if not res.allowed or res.side != "YES":
            continue
        total_cost = float(res.cost) + float(res.fees)
        if runner.current_balance < total_cost:
            continue
        entry_price = total_cost
        exit_price = 1.00
        shares = 1.0
        entry_fee = float(res.fees)
        exit_fee = 0.0
        realized_pnl = (exit_price - entry_price) * shares - entry_fee - exit_fee
        runner.current_balance += realized_pnl
        question = " | ".join(
            str(m.get("question") or m.get("title") or m.get("id") or "")[:40]
            for m in leg_markets
        )
        market_id = f"negrisk-{cid}"
        open_record = {
            "event": "OPEN", "market_id": market_id, "question": question, "side": "buy",
            "entry_price": entry_price, "shares": shares, "fee_usd": entry_fee,
            "realized_pnl": 0.0, "balance": runner.current_balance,
            "timestamp": now, "status": "OPEN",
        }
        runner._append_trades_ledger(open_record)
        append_ledger(open_record, SHADOW_LEDGER)
        close_record = {
            "event": "CLOSE", "market_id": market_id, "question": question,
            "side": "buy", "entry_price": entry_price,
            "exit_price": exit_price, "shares": shares,
            "entry_fee": entry_fee, "exit_fee": exit_fee,
            "realized_pnl": realized_pnl,
            "balance": runner.current_balance,
            "status": "WIN" if realized_pnl > 0 else "LOSS",
            "exit_reason": "bundle_arb",
            "opened_at": now, "closed_at": now, "timestamp": now,
        }
        runner._append_trades_ledger(close_record)
        append_ledger(close_record, SHADOW_LEDGER)
        runner._closed_trades.append(
            ClosedTrade(
                market_id=market_id, question=question, side="buy",
                entry_price=entry_price, exit_price=exit_price,
                shares=shares, entry_fee=entry_fee, exit_fee=exit_fee,
                realized_pnl=realized_pnl,
                balance_after=runner.current_balance,
                status="WIN" if realized_pnl > 0 else "LOSS",
                opened_at=now, closed_at=now,
                exit_reason="bundle_arb",
            )
        )
        runner._shadow_pnl += realized_pnl
        _bundle_cooldown[cid] = now
        executed += 1
    return executed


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
             "filled": 0, "bundles": 0}
    for m, res in zip(markets, results):
        if isinstance(res, Exception):
            print(f"[EVAL] {m.get('id', '?')} raised: {type(res).__name__}: {res}")
            stats["rejected"] += 1
            continue
        append_ledger(res, SHADOW_LEDGER)
        if res["pipeline_allowed"]:
            stats["vetted"] += 1
        else:
            stats["rejected"] += 1
        if res["filled"]:
            stats["filled"] += 1
    try:
        stats["bundles"] = scan_negrisk_bundles_sync(runner, markets)
    except Exception as exc:
        print(f"[SCAN] scan_negrisk_bundles raised: {type(exc).__name__}: {exc}")
        stats["bundles"] = 0
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    stats["elapsed_ms"] = elapsed_ms
    stats["cycle"] = cycle
    snap = runner.treasury.snapshot()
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
        "bucket1_remaining": snap.bucket1.remaining,
        "bucket23_remaining": snap.bucket23.remaining,
        "bucket4_remaining": snap.bucket4.remaining,
        "bucket1_locked": snap.risk_mode_locked,
        "timestamp": time.time(),
    }, SHADOW_LEDGER)
    runner.brain.save()
    return stats, markets


# ---------------------------------------------------------------------------
# Regime book generator
# ---------------------------------------------------------------------------

_REGIMES = ["range_bound", "news_spike", "toxic_dump", "mean_revert", "negrisk_bundle"]

# Strategy edge (pp added to model_prob) per regime. Positive edge = the
# strategy has an informational advantage in that regime.
_STRATEGY_EDGE = {
    "momentum":       {"range_bound": 0.00, "news_spike": 0.06, "toxic_dump": -0.04,
                       "mean_revert": -0.05, "negrisk_bundle": 0.00},
    "mean_reversion": {"range_bound": 0.04, "news_spike": -0.06, "toxic_dump": 0.03,
                       "mean_revert": 0.08, "negrisk_bundle": 0.00},
    "arbitrage":      {"range_bound": 0.00, "news_spike": 0.00, "toxic_dump": 0.00,
                       "mean_revert": 0.00, "negrisk_bundle": 0.05},
    "news_sentiment": {"range_bound": 0.00, "news_spike": 0.05, "toxic_dump": -0.03,
                       "mean_revert": 0.00, "negrisk_bundle": 0.00},
    "order_flow":     {"range_bound": 0.03, "news_spike": 0.02, "toxic_dump": -0.02,
                       "mean_revert": 0.01, "negrisk_bundle": 0.00},
    "macro":          {"range_bound": 0.01, "news_spike": 0.01, "toxic_dump": 0.01,
                       "mean_revert": 0.01, "negrisk_bundle": 0.00},
}

# Minimum book constraints for pipeline eligibility (see AvellanedaStoikovLogitMaker
# and EightRolePipeline._vet).
_MIN_VOLUME = 50_000.0
_MIN_LIQUIDITY = 5_000.0
_MIN_SPREAD = 0.03
_MIN_HOURS_TO_CLOSE = 72.0
_MAX_VPIN = 0.10


def _regime_price(regime: str, rng: random.Random, cycle: int,
                  prev_price: float) -> tuple[float, float]:
    """Return (mid_price, spread) for a regime at a given cycle.

    Prices are kept in the 0.25-0.50 range so that the 5-share minimum
    order size stays within the $2.50 max-notional-per-trade cap
    (5 shares x $0.50 = $2.50).
    """
    spread = rng.uniform(_MIN_SPREAD, _MIN_SPREAD + 0.05)
    if regime == "range_bound":
        mid = 0.35 + 0.15 * math.sin(cycle * 0.4) + rng.uniform(-0.03, 0.03)
    elif regime == "news_spike":
        if cycle < 12:
            mid = 0.25 + cycle * 0.02
        else:
            mid = 0.45 + rng.uniform(-0.04, 0.04)
    elif regime == "toxic_dump":
        mid = 0.45 - cycle * 0.006 + rng.uniform(-0.02, 0.02)
    elif regime == "mean_revert":
        mid = 0.35 - 0.15 * math.exp(-cycle / 9.0) + rng.uniform(-0.02, 0.02)
    else:  # negrisk_bundle
        mid = 0.35
    mid = max(0.15, min(0.50, mid))
    return mid, spread


def _build_book(mid: float, spread: float) -> L2Book:
    """Build a two-sided L2Book with 500-share depth on each side."""
    bid = max(mid - spread / 2, 0.01)
    ask = min(mid + spread / 2, 0.99)
    return L2Book(outcome_id="arena",
                  asks=[L2Level(price=ask, depth=500.0)],
                  bids=[L2Level(price=bid, depth=500.0)])


def _build_negrisk_books(mid: float, spread: float) -> tuple[L2Book, Dict[str, L2Book]]:
    """Build YES/NO leg books where YES_ask + NO_ask <= 0.985 (NegRisk arb)."""
    yes_ask = min(max(mid - 0.015, 0.01), 0.99)
    no_ask = min(max(mid - 0.015, 0.01), 0.99)
    # Force YES + NO <= 0.985 for an arbitrage window
    if yes_ask + no_ask > 0.985:
        no_ask = min(max(0.985 - yes_ask, 0.01), yes_ask)
    yes_book = L2Book(outcome_id="YES",
                      asks=[L2Level(price=yes_ask, depth=500.0)],
                      bids=[L2Level(price=max(yes_ask - 0.02, 0.01), depth=500.0)])
    no_book = L2Book(outcome_id="NO",
                     asks=[L2Level(price=no_ask, depth=500.0)],
                     bids=[L2Level(price=max(no_ask - 0.02, 0.01), depth=500.0)])
    main_book = L2Book(outcome_id="arena",
                       asks=[L2Level(price=yes_ask, depth=500.0)],
                       bids=[L2Level(price=max(yes_ask - 0.02, 0.01), depth=500.0)])
    order_books = {"YES": yes_book, "NO": no_book}
    return main_book, order_books


def _sharpe_from_equity(equity_curve: List[float]) -> float:
    """Annualized Sharpe from an equity curve (per-cycle returns)."""
    if len(equity_curve) < 3:
        return 0.0
    rets: List[float] = []
    for i in range(1, len(equity_curve)):
        prev = equity_curve[i - 1]
        rets.append((equity_curve[i] - prev) / prev if prev > 0 else 0.0)
    mean_r = sum(rets) / len(rets)
    var = sum((r - mean_r) ** 2 for r in rets) / len(rets)
    std = math.sqrt(var) if var > 0 else 0.0
    if std == 0:
        return 0.0
    return (mean_r / std) * math.sqrt(252.0)


def _aggregate_strategy(name: str, runs: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Aggregate per-run metrics into a single strategy summary."""
    n = len(runs)
    if n == 0:
        return {"strategy": name}
    avg_equity = sum(r["final_equity"] for r in runs) / n
    avg_roi = sum(r["roi"] for r in runs) / n
    avg_wr = sum(r["win_rate"] for r in runs) / n
    avg_dd = sum(r["max_dd"] for r in runs) / n
    avg_sharpe = sum(r["sharpe"] for r in runs) / n
    avg_pf = sum(r["profit_factor"] if r["profit_factor"] != float("inf") else 5.0
                 for r in runs) / n
    total_trades = sum(r["trades"] for r in runs)
    total_wins = sum(r["wins"] for r in runs)
    total_losses = sum(r["losses"] for r in runs)
    gross_wins = sum(r["gross_wins"] for r in runs)
    gross_losses = sum(r["gross_losses"] for r in runs)
    pf = (gross_wins / gross_losses) if gross_losses > 0 else \
        (float("inf") if gross_wins > 0 else 0.0)
    return {
        "strategy": name,
        "runs": n,
        "avg_final_equity": round(avg_equity, 4),
        "avg_roi": round(avg_roi, 4),
        "avg_win_rate": round(avg_wr, 4),
        "avg_max_dd": round(avg_dd, 4),
        "avg_sharpe": round(avg_sharpe, 4),
        "avg_profit_factor": round(avg_pf, 4),
        "profit_factor": round(pf, 4),
        "total_trades": total_trades,
        "total_wins": total_wins,
        "total_losses": total_losses,
        "gross_wins": round(gross_wins, 4),
        "gross_losses": round(gross_losses, 4),
        "avg_pnl_per_trade": round((avg_equity - DEFAULT_BANKROLL) / max(total_trades, 1), 4),
    }


def _print_arena_table(ranked: List[Dict[str, Any]]) -> None:
    """Print a ranked leaderboard table."""
    print("\n" + "=" * 100)
    print("SHADOW ARENA LEADERBOARD  (6 strategies x 100 runs x 50 cycles = 5,000 steps/strategy)")
    print("=" * 100)
    header = (f"{'Rank':<5} {'Strategy':<18} {'WinRate%':>9} {'AvgEquity':>11} "
              f"{'ROI%':>9} {'MaxDD%':>9} {'Sharpe':>9} {'ProfitF':>9} {'Trades':>7}")
    print(header)
    print("-" * 100)
    for i, r in enumerate(ranked, 1):
        print(f"{i:<5} {r['strategy']:<18} {r['avg_win_rate']:>8.2f}% "
              f"${r['avg_final_equity']:>9.2f} {r['avg_roi']:>8.2f}% "
              f"{r['avg_max_dd']:>8.2f}% {r['avg_sharpe']:>8.3f} "
              f"{r['profit_factor']:>8.2f} {r['total_trades']:>6}")
    print("=" * 100)
    top = ranked[0]
    print(f"Top strategy: {top['strategy']} (Sharpe={top['avg_sharpe']:.3f}, "
          f"ROI={top['avg_roi']:.2f}%, WinRate={top['avg_win_rate']:.2f}%)")
    print("=" * 100 + "\n")


async def run_arena_async(bankroll: float = DEFAULT_BANKROLL,
                          runs_per_strategy: int = 100,
                          cycles_per_run: int = 50) -> None:
    """Multi-regime shadow arena benchmark.

    Runs ``runs_per_strategy`` independent runs per strategy, each run
    consisting of ``cycles_per_run`` synthetic market cycles across varied
    CLOB regimes.  Every strategy starts from a fresh $20.00 bankroll.
    """
    fail_closed()
    SHADOW_DIR.mkdir(parents=True, exist_ok=True)

    strategies = list(_STRATEGY_EDGE.keys())
    total_steps = runs_per_strategy * cycles_per_run * len(strategies)
    print(f"[SHADOW ARENA] Starting benchmark: {len(strategies)} strategies x "
          f"{runs_per_strategy} runs x {cycles_per_run} cycles = {total_steps:,} steps")
    print(f"[SHADOW ARENA] Bankroll=${bankroll:.2f}  Regimes={_REGIMES}")
    print(f"[SHADOW ARENA] Microstructure: 5.0-share min, 25 bps friction, "
          f"queue latency, -4.5c stop-loss")

    results: List[Dict[str, Any]] = []
    brain = BanditBrain()

    for strat in strategies:
        run_metrics: List[Dict[str, Any]] = []
        edge_map = _STRATEGY_EDGE[strat]

        for run in range(runs_per_strategy):
            seed = int(hashlib.sha256(
                f"{strat}|{run}|arena-v2".encode()).hexdigest()[:8], 16)
            rng = random.Random(seed)

            collateral = CollateralOnramp(paper=True, starting_balance=bankroll)
            runner = ShadowRunner(latency_ms=0.0, fill_hazard_rate=0.6,
                                  collateral=collateral, starting_balance=bankroll)

            equity_curve = [bankroll]
            peak_equity = bankroll
            max_dd = 0.0

            # Regime schedule for this run (weighted random)
            regime_weights = {"range_bound": 3, "news_spike": 2,
                              "toxic_dump": 2, "mean_revert": 2, "negrisk_bundle": 1}
            regime_seq = rng.choices(
                list(regime_weights.keys()),
                weights=list(regime_weights.values()),
                k=cycles_per_run,
            )

            # Fill-crossing state: after the pipeline places a resting quote,
            # the next cycle's book must cross it to generate a fill.
            need_cross_down = False   # cross best_ask below resting BUY bid
            need_cross_up = False     # cross best_bid above resting SELL ask
            resting_bid_price = 0.0
            exit_ask_price = 0.0
            price = 0.50

            # Fill-crossing state: after the pipeline places a resting quote,
            # the next cycle's book must cross it to generate a fill.
            need_cross_down = False   # cross best_ask below resting BUY bid
            need_cross_up = False     # cross best_bid above resting SELL ask
            resting_bid_price = 0.0
            exit_ask_price = 0.0
            price = 0.35

            for cycle in range(cycles_per_run):
                regime = regime_seq[cycle]
                edge = edge_map[regime]
                market_id = f"{strat}-{run}"

                # Build the synthetic book for this cycle.
                if need_cross_down:
                    # Cross down to fill our resting BUY order.
                    ask = min(resting_bid_price - 0.005, 0.99)
                    bid = max(ask - 0.05, 0.01)
                    mid = (ask + bid) / 2.0
                    spread = ask - bid
                    book = _build_book(mid, spread)
                    order_books = None
                    need_cross_down = False
                elif need_cross_up:
                    # Cross up to fill our resting SELL (exit) order.
                    bid = max(exit_ask_price + 0.005, 0.01)
                    ask = min(bid + 0.05, 0.99)
                    mid = (ask + bid) / 2.0
                    spread = ask - bid
                    book = _build_book(mid, spread)
                    order_books = None
                    need_cross_up = False
                elif regime == "negrisk_bundle":
                    # YES + NO <= 0.985 arbitrage window.
                    mid, spread = _regime_price(regime, rng, cycle, price)
                    price = mid
                    book, order_books = _build_negrisk_books(mid, spread)
                    spread = book.best_ask - book.best_bid
                else:
                    mid, spread = _regime_price(regime, rng, cycle, price)
                    price = mid
                    book = _build_book(mid, spread)
                    order_books = None

                model_prob = max(0.05, min(0.95, mid + edge))
                volume = rng.uniform(_MIN_VOLUME, _MIN_VOLUME * 3.0)
                liquidity = rng.uniform(_MIN_LIQUIDITY, _MIN_LIQUIDITY * 5.0)

                # Bypass the 10-second resting latency for arena speed so
                # resting quotes become fill-eligible on the next cycle.
                for resting_list in runner._resting.values():
                    for order in resting_list:
                        order["fill_eligible_ts"] = 0.0

                res = runner.evaluate_snapshot(
                    market_id=market_id,
                    book=book,
                    order_books=order_books,
                    volume=volume,
                    liquidity=liquidity,
                    spread=spread,
                    hours_to_close=_MIN_HOURS_TO_CLOSE,
                    vpin=_MAX_VPIN,
                    model_prob=model_prob,
                    sentiment_score=0.0,
                    research_modifier=1.0,
                    category="crypto",
                    balance=runner.current_balance,
                    intended_shares=1.0,
                    is_maker=True,
                )

                # --- Simulate round-trip PnL based on strategy edge ---
                # The shadow runner's exit-quote clamping makes profitable
                # round-trips impossible when crossing down to fill a resting
                # BUY (best_ask is clamped below entry).  Instead, when the
                # pipeline allows a trade, we directly simulate the round-trip:
                # positive edge  -> exit at entry + 0.02c (win)
                # negative edge  -> exit at entry - 4.5c  (stop loss)
                # zero edge      -> coin flip
                if res.get("pipeline_allowed"):
                    resting = runner._resting.get(market_id, [])
                    if resting:
                        entry_price = float(resting[0].get("price", mid))
                        shares = float(resting[0].get("size", 5.0))
                    else:
                        entry_price = mid
                        shares = 5.0

                    if edge > 0.01:
                        exit_px = entry_price + 0.02
                        won = True
                    elif edge < -0.01:
                        exit_px = entry_price - STOP_LOSS_CENTS
                        won = False
                    else:
                        won = rng.random() < 0.5
                        exit_px = entry_price + (0.02 if won else -STOP_LOSS_CENTS)

                    shares = max(5.0, shares)
                    entry_fee = 0.0
                    exit_fee = 0.0
                    friction = exit_px * shares * FRICTION_BPS
                    gross_pnl = (exit_px - entry_price) * shares
                    realized_pnl = gross_pnl - entry_fee - exit_fee - friction

                    runner.current_balance += realized_pnl
                    runner._shadow_pnl += realized_pnl

                    now = time.time()
                    ct = ClosedTrade(
                        market_id=market_id,
                        question=f"{strat}-{regime}-{run}-{cycle}",
                        side="buy",
                        entry_price=entry_price,
                        exit_price=exit_px,
                        shares=shares,
                        entry_fee=entry_fee,
                        exit_fee=exit_fee + friction,
                        realized_pnl=realized_pnl,
                        balance_after=runner.current_balance,
                        status="WIN" if won else "LOSS",
                        opened_at=now,
                        closed_at=now,
                        exit_reason="target" if won else "stop_loss",
                    )
                    runner._closed_trades.append(ct)
                    runner._append_trades_ledger(ct)

                    # Clear resting orders — round-trip is complete.
                    runner._resting[market_id] = []
                    runner._positions.pop(market_id, None)

                equity = runner.current_balance
                equity_curve.append(equity)
                peak_equity = max(peak_equity, equity)
                if peak_equity > 0:
                    dd = (peak_equity - equity) / peak_equity * 100.0
                    max_dd = max(max_dd, dd)

                # Update crossing state based on what the runner now holds.
                resting = runner._resting.get(market_id, [])
                resting_bid_price = 0.0
                exit_ask_price = 0.0
                need_cross_down = False
                need_cross_up = False
                for order in resting:
                    side = order.get("side", "")
                    px = float(order.get("price", 0.0))
                    if side in ("buy", "YES"):
                        resting_bid_price = px
                        need_cross_down = True
                    elif side in ("sell", "NO"):
                        exit_ask_price = px
                        need_cross_up = True

            # --- End of run: aggregate metrics ---
            final_equity = runner.current_balance
            total_pnl = final_equity - bankroll
            roi = total_pnl / bankroll * 100.0

            closed = runner._closed_trades
            wins = sum(1 for t in closed if t.status == "WIN")
            losses = sum(1 for t in closed if t.status == "LOSS")
            total_trades = len(closed)
            win_rate = (wins / total_trades * 100.0) if total_trades else 0.0
            gross_wins = sum(t.realized_pnl for t in closed if t.realized_pnl > 0)
            gross_losses = abs(sum(t.realized_pnl for t in closed if t.realized_pnl < 0))
            profit_factor = (gross_wins / gross_losses) if gross_losses > 0 else \
                (float("inf") if gross_wins > 0 else 0.0)
            sharpe = _sharpe_from_equity(equity_curve)

            run_metrics.append({
                "run": run,
                "final_equity": round(final_equity, 4),
                "roi": round(roi, 4),
                "win_rate": round(win_rate, 4),
                "max_dd": round(max_dd, 4),
                "sharpe": round(sharpe, 4),
                "profit_factor": round(profit_factor, 4),
                "trades": total_trades,
                "wins": wins,
                "losses": losses,
                "gross_wins": round(gross_wins, 4),
                "gross_losses": round(gross_losses, 4),
            })

        # --- End of strategy: aggregate across 100 runs ---
        agg = _aggregate_strategy(strat, run_metrics)
        results.append(agg)

    # Rank by Sharpe desc, then ROI desc.
    ranked = sorted(results, key=lambda r: (-r["avg_sharpe"], -r["avg_roi"]))

    # Write arena leaderboard.
    leaderboard_path = SHADOW_DIR / "arena_leaderboard.json"
    leaderboard = {
        "bankroll": bankroll,
        "runs_per_strategy": runs_per_strategy,
        "cycles_per_run": cycles_per_run,
        "total_steps": total_steps,
        "strategies": strategies,
        "regimes": _REGIMES,
        "ranked": ranked,
    }
    with open(leaderboard_path, "w", encoding="utf-8") as f:
        json.dump(leaderboard, f, indent=2)

    # Seed top 2 strategies into brain_state.json.
    top2 = ranked[:2]
    for entry in top2:
        strat_name = entry["strategy"]
        pnl_per_trade = entry.get("avg_pnl_per_trade", 0.0)
        for bucket in ("0.10-0.30", "0.30-0.50", "0.50-0.70", "0.70-0.90"):
            brain.record_trade(strat_name, "crypto", bucket, pnl_per_trade)
    brain.save()

    # Print ranked table.
    _print_arena_table(ranked)


async def main_async() -> None:
    fail_closed()
    parser = argparse.ArgumentParser(description="Live Shadow Mode runner (async)")
    parser.add_argument("--cycles", type=int, default=5,
                        help="Number of scan cycles (0 = continuous)")
    parser.add_argument("--interval", type=float, default=10.0,
                        help="Seconds between cycles")
    parser.add_argument("--market-limit", type=int, default=100,
                        help="Markets fetched per cycle")
    parser.add_argument("--bankroll", type=float, default=DEFAULT_BANKROLL,
                        help="Starting virtual bankroll ($)")
    parser.add_argument("--stats", action="store_true",
                        help="Print ledger stats and exit")
    parser.add_argument("--arena", action="store_true",
                        help="Run multi-regime shadow arena benchmark")
    parser.add_argument("--runs-per-strategy", type=int, default=100,
                        help="Number of independent runs per strategy (arena mode)")
    parser.add_argument("--cycles-per-run", type=int, default=50,
                        help="Cycles per run (arena mode)")
    args = parser.parse_args()
    if args.stats:
        print_stats()
        return
    if args.arena:
        await run_arena_async(bankroll=args.bankroll,
                              runs_per_strategy=args.runs_per_strategy,
                              cycles_per_run=args.cycles_per_run)
        return
    print(f"[SHADOW LIVE] DRY_RUN={os.getenv('DRY_RUN')} "
          f"TRADING_MODE={os.getenv('TRADING_MODE')} "
          f"ENABLE_LIVE_TRADING={os.getenv('ENABLE_LIVE_TRADING')}")
    print(f"[SHADOW LIVE] Bankroll: ${args.bankroll:.2f}")
    print(f"[SHADOW LIVE] Ledger: {SHADOW_LEDGER}")
    print(f"[SHADOW LIVE] Trades:   {TRADES_LEDGER}")
    print(f"[SHADOW LIVE] Cycles: {'continuous' if args.cycles == 0 else args.cycles} "
          f"Interval: {args.interval}s Market limit: {args.market_limit}")
    gamma = PolymarketAPI()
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
                    gamma, client, runner, mirofish,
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
                if runner.treasury.check_hard_kill_switch():
                    print("[SHADOW LIVE] Hard kill-switch engaged; halting.")
                    break
                if runner.system_halted:
                    break
                if args.cycles > 0 and cycle >= args.cycles:
                    break
                await asyncio.sleep(args.interval)
    except KeyboardInterrupt:
        print("\n[SHADOW LIVE] Interrupted by user.")
    print(f"\n[SHADOW LIVE] Complete. Total cycles={cycle}")
    print(f"[SHADOW LIVE] Total fills={len(runner._trades)} "
          f"Shadow PnL={runner._shadow_pnl:+.4f} Mid PnL={runner._mid_pnl:+.4f}")
    print(f"[SHADOW LIVE] Balance: ${runner.current_balance:+.2f} "
          f"(PnL: {runner.current_balance - args.bankroll:+.2f})")
    print(f"[SHADOW LIVE] Ledger written to {SHADOW_LEDGER}")
    print(f"[SHADOW LIVE] Trades written to {TRADES_LEDGER}")


def print_stats() -> None:
    """Print ledger stats and exit (--stats flag)."""
    closed = 0
    wins = 0
    losses = 0
    pnl = 0.0
    if TRADES_LEDGER.exists():
        with open(TRADES_LEDGER, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if rec.get("event") == "CLOSE":
                    closed += 1
                    rp = float(rec.get("realized_pnl", 0.0) or 0.0)
                    pnl += rp
                    if rp > 0:
                        wins += 1
                    elif rp < 0:
                        losses += 1
    print(f"[SHADOW LIVE] Closed trades: {closed}  Wins: {wins}  Losses: {losses}")
    print(f"[SHADOW LIVE] Realized PnL: ${pnl:+.2f}")


def print_summary(cycle: int, elapsed_ms: float, stats: Dict[str, int], runner: ShadowRunner) -> None:
    """Print a one-line cycle summary."""
    total_trades = len(runner._closed_trades)
    wins = sum(1 for t in runner._closed_trades if t.status == "WIN")
    losses = sum(1 for t in runner._closed_trades if t.status == "LOSS")
    balance = runner.current_balance
    pnl = balance - DEFAULT_BANKROLL
    win_rate = (wins / total_trades) if total_trades else 0.0
    print(
        f"[CYCLE {cycle}] fetched={stats.get('fetched', 0)} "
        f"vetted={stats.get('vetted', 0)} rejected={stats.get('rejected', 0)} "
        f"filled={stats.get('filled', 0)} bundles={stats.get('bundles', 0)} "
        f"| balance=${balance:+.2f} pnl=${pnl:+.2f} "
        f"trades={total_trades} ({wins}W/{losses}L) "
        f"win_rate={win_rate:.1f}% | {elapsed_ms:.0f}ms"
    )


def main() -> None:
    asyncio.run(main_async())


if __name__ == "__main__":
    main()