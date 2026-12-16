#!/usr/bin/env python3
"""
Phase 2/3 Shadow Mode Runner (v10_crypto_training)
- Strict DRY_RUN=true (never places real orders)
- Bankroll: $40.00 ($30.00 protected reserve, $3.00 stake per trade, max 3 open)
- Focuses on Crypto (BTC/ETH/SOL & Up/Down) markets with real CLOB pricing
- Logs structured training samples to data/shadow/crypto_training.jsonl
- Keeps Politics/Sports/LLM/Agents isolated from fast crypto training loop
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import os
import random
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

os.environ["TRADING_MODE"] = "paper"
os.environ["ENABLE_LIVE_TRADING"] = "false"
os.environ["POLYMARKET_ALLOW_REAL_ORDERS"] = "false"
os.environ["DRY_RUN"] = "true"

try:
    from src.api.state import update_dashboard_state
except Exception:
    update_dashboard_state = None

SHADOW_DIR = Path("data/shadow")
SHADOW_LEDGER = SHADOW_DIR / "shadow_ledger.jsonl"
TRADES_LEDGER = SHADOW_DIR / "trades_history.jsonl"
CRYPTO_TRAINING_LOG = SHADOW_DIR / "crypto_training.jsonl"

GAMMA_MARKETS_URL = "https://gamma-api.polymarket.com/markets"
CLOB_BOOK_URL = "https://clob.polymarket.com/book"

DEFAULT_BANKROLL = 40.0
DEFAULT_STAKE = 3.00
MIN_ORDER_USD = 1.0
PROTECTED_RESERVE_RATIO = 0.75
MAX_OPEN_POSITIONS = 3
TAKE_PROFIT_DELTA = 0.010
STOP_LOSS_DELTA = 0.015
DEFAULT_HOLD_CYCLES = 5
MAX_SPREAD = 0.06
MIN_PRICE = 0.05
MAX_PRICE = 0.95
LOSS_COOLDOWN_CYCLES = 8
MC_PATHS = 300
VERSION = "shadow_live_v11_crypto_calibrated"

CRYPTO_KEYWORDS = (
    "bitcoin", "btc", "ethereum", "eth", "solana", "sol",
    "crypto", "up or down", "up/down", "price of", "above $", "below $"
)
NON_CRYPTO_KEYWORDS = (
    "nfl", "nba", "mlb", "nhl", "soccer", "fc ", " vs. ", " vs ",
    "election", "president", "senate", "trump", "biden", "oscar", "movie", "doomsday"
)


def fail_closed() -> None:
    violations = []
    if os.getenv("TRADING_MODE", "paper").lower() != "paper":
        violations.append(f"TRADING_MODE={os.getenv('TRADING_MODE')}")
    if os.getenv("ENABLE_LIVE_TRADING", "false").lower() != "false":
        violations.append(f"ENABLE_LIVE_TRADING={os.getenv('ENABLE_LIVE_TRADING')}")
    if os.getenv("POLYMARKET_ALLOW_REAL_ORDERS", "false").lower() != "false":
        violations.append(f"POLYMARKET_ALLOW_REAL_ORDERS={os.getenv('POLYMARKET_ALLOW_REAL_ORDERS')}")
    if violations:
        print("[FATAL] Live-order flags detected; Shadow Mode is fail-closed.", flush=True)
        for v in violations:
            print(f"  - {v}", flush=True)
        sys.exit(2)


def append_jsonl(record: Dict[str, Any], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(record) + "\n")
        f.flush()
        os.fsync(f.fileno())


def _parse_json_list(val: Any) -> List[Any]:
    if isinstance(val, list):
        return val
    if isinstance(val, str):
        try:
            parsed = json.loads(val)
            return parsed if isinstance(parsed, list) else [parsed]
        except Exception:
            return []
    return []


def is_crypto_market(market: Dict[str, Any], outcomes: List[Any]) -> bool:
    txt = " ".join([
        str(market.get("question") or ""),
        str(market.get("title") or ""),
        str(market.get("slug") or ""),
        str(market.get("category") or ""),
        " ".join(str(o) for o in outcomes),
    ]).lower()
    if any(k in txt for k in CRYPTO_KEYWORDS):
        return True
    if any(k in txt for k in NON_CRYPTO_KEYWORDS):
        return False
    return False


def detect_asset_tag(question: str) -> str:
    q = question.lower()
    if "btc" in q or "bitcoin" in q:
        return "BTC"
    if "eth" in q or "ethereum" in q:
        return "ETH"
    if "sol" in q or "solana" in q:
        return "SOL"
    return "CRYPTO"


async def fetch_gamma_markets_async(client: httpx.AsyncClient, limit: int = 120) -> List[Dict[str, Any]]:
    all_rows: List[Dict[str, Any]] = []
    seen_ids: set[str] = set()
    queries = [
        {"limit": min(limit, 100), "offset": 0, "order": "volume24hr", "ascending": "false", "active": "true", "closed": "false"},
        {"limit": 100, "offset": 0, "order": "startDate", "ascending": "false", "active": "true", "closed": "false"},
    ]
    for params in queries:
        for _ in range(2):
            try:
                r = await client.get(
                    GAMMA_MARKETS_URL,
                    params=params,
                    timeout=6.0,
                    headers={"User-Agent": "Mozilla/5.0 polymarket-shadow/1.0", "Accept": "application/json"},
                )
                if r.status_code == 200:
                    data = r.json()
                    rows = data if isinstance(data, list) else (data.get("markets") or [] if isinstance(data, dict) else [])
                    for row in rows:
                        mid = str(row.get("id") or row.get("conditionId") or "")
                        if mid and mid not in seen_ids:
                            seen_ids.add(mid)
                            all_rows.append(row)
                    break
            except Exception:
                continue
    return all_rows


def _parse_book_payload(book: Dict[str, Any]) -> Optional[Dict[str, float]]:
    bids_raw = book.get("bids") or []
    asks_raw = book.get("asks") or []
    bids: List[Tuple[float, float]] = []
    asks: List[Tuple[float, float]] = []

    for b in bids_raw:
        try:
            p = float(b["price"])
            s = float(b.get("size", 0.0) or 0.0)
            if 0.0 < p < 1.0 and s > 0.0:
                bids.append((p, s))
        except Exception:
            continue

    for a in asks_raw:
        try:
            p = float(a["price"])
            s = float(a.get("size", 0.0) or 0.0)
            if 0.0 < p < 1.0 and s > 0.0:
                asks.append((p, s))
        except Exception:
            continue

    if not bids or not asks:
        return None

    bids.sort(key=lambda x: x[0], reverse=True)
    asks.sort(key=lambda x: x[0])

    best_bid, best_bid_size = bids[0]
    best_ask, best_ask_size = asks[0]
    spread = best_ask - best_bid
    if best_bid >= best_ask:
        return None

    top_bid_notional = sum(p * s for p, s in bids[:5])
    top_ask_notional = sum(p * s for p, s in asks[:5])
    denom = top_bid_notional + top_ask_notional
    imbalance = ((top_bid_notional - top_ask_notional) / denom) if denom > 0 else 0.0

    return {
        "best_bid": round(best_bid, 4),
        "best_ask": round(best_ask, 4),
        "spread": round(spread, 4),
        "best_bid_size": round(best_bid_size, 2),
        "best_ask_size": round(best_ask_size, 2),
        "bid_notional": round(top_bid_notional, 2),
        "ask_notional": round(top_ask_notional, 2),
        "imbalance": round(imbalance, 4),
    }


async def fetch_clob_tob_async(client: httpx.AsyncClient, token_id: str) -> Optional[Dict[str, float]]:
    if not token_id:
        return None
    try:
        r = await client.get(
            CLOB_BOOK_URL,
            params={"token_id": token_id},
            timeout=1.5,
            headers={"User-Agent": "polymarket-shadow/1.0"},
        )
        if r.status_code != 200:
            return None
        return _parse_book_payload(r.json())
    except Exception:
        return None


def monte_carlo_evt_score(
    token_id: str,
    entry_ask: float,
    best_bid: float,
    spread: float,
    imbalance: float,
    bid_notional: float,
    ask_notional: float,
    stake: float,
) -> Optional[Dict[str, float]]:
    if abs(imbalance) > 0.88 or (ask_notional > 0.0 and bid_notional > 0.0 and (ask_notional / bid_notional) > 3.5):
        return None

    shares = stake / entry_ask
    tp_price = min(0.99, entry_ask + TAKE_PROFIT_DELTA)
    sl_price = max(0.01, entry_ask - STOP_LOSS_DELTA)

    drift = 0.006 * imbalance - 0.015 * max(0.0, spread - 0.02)
    sigma = max(0.008, min(0.03, 0.011 + 0.12 * spread + 0.005 * abs(imbalance)))
    evt_xi = 0.25

    seed_bytes = hashlib.sha256(token_id.encode("utf-8")).digest()
    rng = random.Random(int.from_bytes(seed_bytes[:8], "big"))

    wins = 0
    ev_sum = 0.0

    for _ in range(MC_PATHS):
        px = best_bid
        outcome_pnl = 0.0
        settled = False
        for _step in range(10):
            z = rng.gauss(0.0, 1.0)
            tail_shock = 0.0
            if rng.random() < 0.015:
                u = max(1e-6, min(0.999999, rng.random()))
                gpd_draw = (0.012 / evt_xi) * ((u ** (-evt_xi)) - 1.0)
                tail_shock = -min(0.05, gpd_draw)

            px = max(0.01, min(0.99, px + drift + sigma * z + tail_shock))
            if px >= tp_price:
                outcome_pnl = (tp_price - entry_ask) * shares
                wins += 1
                settled = True
                break
            if px <= sl_price:
                outcome_pnl = (px - entry_ask) * shares
                settled = True
                break

        if not settled:
            outcome_pnl = (px - entry_ask) * shares
            if outcome_pnl > 0:
                wins += 1

        ev_sum += outcome_pnl

    p_win = wins / MC_PATHS
    mc_ev = ev_sum / MC_PATHS

    if p_win < 0.49 or mc_ev <= 0.0:
        return None

    return {
        "mc_p_win": round(p_win, 4),
        "mc_ev": round(mc_ev, 4),
    }


def _enrich_position_metrics(pos: Dict[str, Any], live_bid: float, live_ask: Optional[float] = None) -> None:
    entry_ask = float(pos["entry_price"])
    shares = float(pos["shares"])
    pct_change = ((live_bid - entry_ask) / entry_ask) * 100.0 if entry_ask > 0 else 0.0
    unrealized = (live_bid - entry_ask) * shares

    if live_bid > entry_ask + 1e-9:
        price_rel = "ABOVE"
    elif live_bid < entry_ask - 1e-9:
        price_rel = "BELOW"
    else:
        price_rel = "AT"

    pos["current_price"] = round(live_bid, 4)
    pos["live_bid"] = round(live_bid, 4)
    if live_ask is not None:
        pos["live_ask"] = round(live_ask, 4)
    pos["pct_change"] = round(pct_change, 2)
    pos["price_rel"] = price_rel
    pos["unrealized_pnl"] = round(unrealized, 4)
    pos["pnl"] = round(unrealized, 4)


async def run_shadow_loop_async(
    bankroll: float,
    stake: float,
    cycles: int,
    interval: float,
    market_limit: int,
    hold_cycles: int = DEFAULT_HOLD_CYCLES,
    max_open: int = MAX_OPEN_POSITIONS,
    crypto_only: bool = True,
) -> None:
    protected_reserve = round(bankroll * PROTECTED_RESERVE_RATIO, 2)
    cash = round(bankroll, 6)
    realized_pnl = 0.0
    open_positions: List[Dict[str, Any]] = []
    closed_trades: List[Dict[str, Any]] = []
    cooldown_tokens: Dict[str, int] = {}

    print(
        f"[SHADOW LIVE] Bankroll: ${bankroll:.2f} | Reserve: ${protected_reserve:.2f} | STAKE: ${stake:.2f} | MAX_OPEN={max_open} | CRYPTO_ONLY={crypto_only}",
        flush=True,
    )

    limits = httpx.Limits(max_connections=40, max_keepalive_connections=20)
    async with httpx.AsyncClient(limits=limits) as client:
        cycle = 0
        while True:
            cycle += 1
            t0 = time.perf_counter()

            raw_markets = await fetch_gamma_markets_async(client, limit=market_limit)
            vetted: List[Dict[str, Any]] = []
            filled_this_cycle = 0
            settled_events: List[str] = []
            crypto_found = 0

            # 1. Mark-to-market & settle open positions
            if open_positions:
                open_books = await asyncio.gather(
                    *(fetch_clob_tob_async(client, p["token_id"]) for p in open_positions),
                    return_exceptions=True,
                )
                remaining_positions: List[Dict[str, Any]] = []
                for pos, book_res in zip(open_positions, open_books):
                    pos["held_cycles"] = int(pos.get("held_cycles", 0)) + 1
                    live_bid = float(pos["current_price"])
                    live_ask = float(pos.get("live_ask", pos["entry_price"]))
                    if isinstance(book_res, dict):
                        live_bid = book_res["best_bid"]
                        live_ask = book_res["best_ask"]
                        pos["spread"] = book_res["spread"]

                    _enrich_position_metrics(pos, live_bid, live_ask)
                    entry_ask = float(pos["entry_price"])
                    shares = float(pos["shares"])

                    exit_reason: Optional[str] = None
                    if live_bid >= entry_ask + TAKE_PROFIT_DELTA or live_bid >= 0.98:
                        exit_reason = "TAKE_PROFIT"
                    elif live_bid <= entry_ask - STOP_LOSS_DELTA or live_bid <= 0.02:
                        exit_reason = "STOP_LOSS"
                    elif pos["held_cycles"] >= hold_cycles:
                        exit_reason = "CYCLE_ROTATION"

                    if exit_reason is not None:
                        proceeds = shares * live_bid
                        net_pnl = round(proceeds - float(pos["stake"]), 4)
                        cash = round(cash + proceeds, 6)
                        realized_pnl = round(realized_pnl + net_pnl, 6)
                        status = "WIN" if net_pnl > 0 else "LOSS"

                        if status == "LOSS" or exit_reason == "STOP_LOSS":
                            cooldown_tokens[pos["token_id"]] = cycle + LOSS_COOLDOWN_CYCLES

                        returned_amt = round(float(pos["stake"]) + net_pnl, 4)
                        closed_rec = {
                            "event": "TRADE_CLOSED",
                            "returned": returned_amt,
                            "domain": "crypto_math",
                            "asset": pos.get("asset", "CRYPTO"),
                            "order_id": pos["order_id"],
                            "market_id": pos["market_id"],
                            "token_id": pos["token_id"],
                            "question": pos["question"],
                            "side": pos["side"],
                            "status": status,
                            "pinned": False,
                            "exit_reason": exit_reason,
                            "entry_price": entry_ask,
                            "exit_price": live_bid,
                            "current_price": live_bid,
                            "pct_change": pos["pct_change"],
                            "price_rel": pos["price_rel"],
                            "spread": pos.get("spread", 0.0),
                            "imbalance": pos.get("imbalance", 0.0),
                            "mc_p_win": pos.get("mc_p_win", 0.0),
                            "mc_ev": pos.get("mc_ev", 0.0),
                            "stake": pos["stake"],
                            "shares": round(shares, 4),
                            "realized_pnl": net_pnl,
                            "pnl": net_pnl,
                            "cash_after": round(cash, 2),
                            "timestamp": time.time(),
                            "version": VERSION,
                        }
                        append_jsonl(closed_rec, TRADES_LEDGER)
                        append_jsonl({**closed_rec, "label_win": 1 if status == "WIN" else 0}, CRYPTO_TRAINING_LOG)
                        closed_trades.append(closed_rec)
                        settled_events.append(
                            f"[{status}] [{pos.get('asset','CRYPTO')}/{pos['side']}] {pos['question'][:18]} "
                            f"${float(pos['stake']):.2f}->${returned_amt:.2f} ({pos['pct_change']:+.1f}% {pos['price_rel']} ${net_pnl:+.2f})"
                        )
                    else:
                        remaining_positions.append(pos)

                open_positions = remaining_positions

            # 2. Scan candidates (Crypto focus by default; politics/sports/LLM isolated)
            slots_free = max_open - len(open_positions)
            if slots_free > 0 and (cash - stake) >= protected_reserve:
                open_tids = {p["token_id"] for p in open_positions}
                candidates: List[Dict[str, Any]] = []
                for m in raw_markets:
                    outcomes = _parse_json_list(m.get("outcomes"))
                    token_ids = _parse_json_list(m.get("clobTokenIds"))
                    prices = _parse_json_list(m.get("outcomePrices"))
                    if len(outcomes) != 2 or len(token_ids) != 2:
                        continue
                    is_cryp = is_crypto_market(m, outcomes)
                    if is_cryp:
                        crypto_found += 1
                    if crypto_only and not is_cryp:
                        continue

                    vol24 = float(m.get("volume24hr") or m.get("volumeNum") or m.get("volume") or 0.0)
                    liq = float(m.get("liquidityNum") or m.get("liquidity") or 0.0)
                    if vol24 < 100.0:
                        continue
                    mid = str(m.get("id") or m.get("conditionId") or "unknown")
                    q = str(m.get("question") or m.get("title") or mid).strip()
                    asset_tag = detect_asset_tag(q) if is_cryp else "GENERAL"

                    for idx in (0, 1):
                        tid = str(token_ids[idx])
                        if tid in open_tids or cycle < cooldown_tokens.get(tid, 0):
                            continue
                        try:
                            ap = float(prices[idx]) if idx < len(prices) else 0.5
                        except Exception:
                            ap = 0.5
                        if not (MIN_PRICE <= ap <= MAX_PRICE):
                            continue
                        candidates.append({
                            "market_id": mid,
                            "token_id": tid,
                            "question": q,
                            "asset": asset_tag,
                            "side": str(outcomes[idx]).strip().upper(),
                            "volume24hr": vol24,
                            "liquidity": liq,
                        })

                candidates.sort(key=lambda x: x["volume24hr"], reverse=True)
                shortlist = candidates[:14]
                if shortlist:
                    books_res = await asyncio.gather(
                        *(fetch_clob_tob_async(client, c["token_id"]) for c in shortlist),
                        return_exceptions=True,
                    )
                    for cand, tob in zip(shortlist, books_res):
                        if not isinstance(tob, dict):
                            continue
                        if not (MIN_PRICE <= tob["best_bid"] < tob["best_ask"] <= MAX_PRICE):
                            continue
                        if tob["spread"] <= 0.0 or tob["spread"] > MAX_SPREAD:
                            continue
                        if (tob["best_ask"] * tob["best_ask_size"]) < MIN_ORDER_USD:
                            continue
                        mc = monte_carlo_evt_score(
                            token_id=cand["token_id"],
                            entry_ask=tob["best_ask"],
                            best_bid=tob["best_bid"],
                            spread=tob["spread"],
                            imbalance=tob["imbalance"],
                            bid_notional=tob["bid_notional"],
                            ask_notional=tob["ask_notional"],
                            stake=stake,
                        )
                        if mc is None:
                            continue
                        item = dict(cand)
                        item.update(tob)
                        item.update(mc)
                        item["score"] = round(mc["mc_ev"] * 100.0 + tob["imbalance"] + (0.06 - tob["spread"]) * 10.0, 4)
                        vetted.append(item)

                    vetted.sort(key=lambda x: x["score"], reverse=True)

                for cand in vetted:
                    if len(open_positions) >= max_open:
                        break
                    if (cash - stake) < protected_reserve - 1e-9:
                        break
                    entry_ask = cand["best_ask"]
                    live_bid = cand["best_bid"]
                    shares = stake / entry_ask
                    cash = round(cash - stake, 6)
                    order_id = f"SH-{cycle}-{cand['token_id'][:8]}"

                    new_pos: Dict[str, Any] = {
                        "event": "TRADE_OPENED",
                        "domain": "crypto_math",
                        "asset": cand["asset"],
                        "order_id": order_id,
                        "market_id": cand["market_id"],
                        "token_id": cand["token_id"],
                        "question": cand["question"],
                        "side": cand["side"],
                        "status": "OPEN",
                        "pinned": True,
                        "held_cycles": 0,
                        "entry_price": entry_ask,
                        "entry_ask": entry_ask,
                        "live_ask": entry_ask,
                        "spread": cand["spread"],
                        "imbalance": cand["imbalance"],
                        "mc_p_win": cand["mc_p_win"],
                        "mc_ev": cand["mc_ev"],
                        "stake": stake,
                        "shares": round(shares, 4),
                        "cash_after": round(cash, 2),
                        "timestamp": time.time(),
                        "version": VERSION,
                    }
                    _enrich_position_metrics(new_pos, live_bid, entry_ask)
                    append_jsonl(new_pos, TRADES_LEDGER)
                    append_jsonl(new_pos, CRYPTO_TRAINING_LOG)
                    open_positions.append(new_pos)
                    filled_this_cycle += 1
            else:
                vetted = [{"market_id": p["market_id"]} for p in open_positions]

            open_count = len(open_positions)
            locked = round(sum(float(p["stake"]) for p in open_positions), 4)
            unrealized_pnl = round(sum(float(p["unrealized_pnl"]) for p in open_positions), 4)
            equity = round(cash + locked + unrealized_pnl, 4)
            session_pnl = round(equity - bankroll, 4)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0

            stats = {
                "fetched": len(raw_markets),
                "crypto_found": crypto_found,
                "vetted": len(vetted),
                "rejected": max(0, len(raw_markets) - len(vetted)),
                "filled": filled_this_cycle,
                "open_positions": open_count,
                "elapsed_ms": round(elapsed_ms, 1),
                "cycle": cycle,
            }

            append_jsonl({
                "event": "CYCLE_SNAPSHOT",
                "version": VERSION,
                "starting_bankroll": bankroll,
                "current_balance": round(cash, 4),
                "cash": round(cash, 4),
                "locked": locked,
                "unrealized_pnl": unrealized_pnl,
                "realized_pnl": round(realized_pnl, 4),
                "total_equity": equity,
                "session_pnl": session_pnl,
                "open_positions": open_count,
                "active_position": open_positions[0] if open_positions else None,
                "open_positions_list": open_positions,
                "stats": stats,
                "timestamp": time.time(),
            }, SHADOW_LEDGER)

            if update_dashboard_state is not None:
                wins = sum(1 for t in closed_trades if t["status"] == "WIN")
                losses = sum(1 for t in closed_trades if t["status"] == "LOSS")
                total = len(closed_trades)
                try:
                    update_dashboard_state(
                        balance=equity,
                        total_trades=total,
                        winning_trades=wins,
                        losing_trades=losses,
                        daily_pnl=session_pnl,
                        win_rate=(wins / total) if total else 0.0,
                    )
                except Exception:
                    pass

            pos_parts = [
                f"[{p.get('asset','CRYPTO')}/{p['side']}] {p['question'][:18]} ask={p['entry_price']:.2f} bid={p['current_price']:.2f} ({p['pct_change']:+.1f}% {p['price_rel']} ${p['unrealized_pnl']:+.2f})"
                for p in open_positions
            ]
            if pos_parts and settled_events:
                active_str = settled_events[-1] + " | OPEN: " + " ; ".join(pos_parts)
            elif pos_parts:
                active_str = "OPEN: " + " ; ".join(pos_parts)
            elif settled_events:
                active_str = settled_events[-1]
            else:
                active_str = f"IDLE (crypto_mkts={crypto_found}, awaiting liquid CLOB)"

            print(
                f"[CYCLE {cycle}] fetched={stats['fetched']} cryp={crypto_found} vetted={stats['vetted']} OPEN={open_count}/{max_open} "
                f"| CASH=${cash:.2f} LOCKED=${locked:.2f} EQUITY=${equity:.2f} pnl=${session_pnl:+.2f} "
                f"| {active_str} | {elapsed_ms:.0f}ms",
                flush=True,
            )

            if cycles > 0 and cycle >= cycles:
                break
            await asyncio.sleep(interval)


def main() -> None:
    fail_closed()
    parser = argparse.ArgumentParser(description="Crypto Shadow Training Runner")
    parser.add_argument("--cycles", type=int, default=6)
    parser.add_argument("--interval", type=float, default=1.0)
    parser.add_argument("--market-limit", type=int, default=120)
    parser.add_argument("--bankroll", "--starting-bankroll", dest="bankroll", type=float, default=DEFAULT_BANKROLL)
    parser.add_argument("--stake", type=float, default=DEFAULT_STAKE)
    parser.add_argument("--hold-cycles", type=int, default=DEFAULT_HOLD_CYCLES)
    parser.add_argument("--max-open", type=int, default=MAX_OPEN_POSITIONS)
    parser.add_argument("--all-markets", action="store_true", help="Include non-crypto markets too")
    args = parser.parse_args()

    try:
        asyncio.run(
            run_shadow_loop_async(
                bankroll=args.bankroll,
                stake=args.stake,
                cycles=args.cycles,
                interval=args.interval,
                market_limit=args.market_limit,
                hold_cycles=args.hold_cycles,
                max_open=args.max_open,
                crypto_only=not args.all_markets,
            )
        )
    except KeyboardInterrupt:
        print("\n[SHADOW LIVE] Stopped by user.", flush=True)


if __name__ == "__main__":
    main()