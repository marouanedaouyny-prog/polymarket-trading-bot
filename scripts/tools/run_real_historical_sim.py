#!/usr/bin/env python3
"""
Read-only Real Historical Settled-Market Simulation Builder.
Fetches recently closed/resolved Polymarket markets + real CLOB /prices-history
(bounded by explicit startTs/endTs strictly before closedTime) + real Data API v2 trades,
persists them into ReplayStore, and runs TournamentReplayRunner + OOS Verdict.
Zero private keys, zero clob_adapter, strictly paper/read-only.
"""
import asyncio
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import aiohttp

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
for _p in (str(REPO_ROOT), str(Path(__file__).resolve().parent)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from src.data.replay_store import ReplayStore, normalize_utc_iso
from src.trading.reporting import TournamentReplayRunner
from record_polymarket_replay import (
    GAMMA_BASE_URL,
    CLOB_BASE_URL,
    parse_clob_token_ids,
    settle_outcome_from_outcome_prices,
    fetch_market_trades,
)


def determine_domain(question: str, category: Any = "") -> str:
    q = f"{question} {category}".lower()
    if any(k in q for k in ("up or down", "updown", "5m", "15m", "btc", "eth", "sol", "xrp", "bitcoin", "ethereum", "solana")):
        if any(k in q for k in ("up or down", "updown", "higher", "lower", "above", "below")):
            return "crypto_updown"
    return "event_yesno"


async def fetch_recently_settled_markets(session: aiohttp.ClientSession, limit: int = 200) -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []
    seen_ids = set()
    queries = [
        {"closed": "true", "order": "closedTime", "ascending": "false", "limit": limit},
        {"closed": "true", "order": "volume", "ascending": "false", "limit": limit},
    ]
    for params in queries:
        try:
            async with session.get(
                f"{GAMMA_BASE_URL}/markets",
                params=params,
                timeout=aiohttp.ClientTimeout(total=20),
            ) as resp:
                if resp.status != 200:
                    continue
                data = await resp.json()
                if isinstance(data, list):
                    for m in data:
                        mid = str(m.get("id", ""))
                        if mid and mid not in seen_ids:
                            seen_ids.add(mid)
                            results.append(m)
        except Exception:
            continue
    return results


async def fetch_clob_price_history(
    session: aiohttp.ClientSession,
    yes_token_id: str,
    start_ts: int,
    end_ts: int,
    fidelity_min: int = 60,
) -> List[Dict[str, Any]]:
    params = {
        "market": yes_token_id,
        "startTs": str(start_ts),
        "endTs": str(end_ts),
        "fidelity": str(fidelity_min),
    }
    try:
        async with session.get(
            f"{CLOB_BASE_URL}/prices-history",
            params=params,
            timeout=aiohttp.ClientTimeout(total=15),
        ) as resp:
            if resp.status != 200:
                return []
            payload = await resp.json()
            hist = payload.get("history", []) if isinstance(payload, dict) else []
            return hist if isinstance(hist, list) else []
    except Exception:
        return []


def parse_iso_epoch(ts_str: Optional[str]) -> Optional[int]:
    norm = normalize_utc_iso(ts_str)
    if not norm:
        return None
    try:
        return int(datetime.fromisoformat(norm).timestamp())
    except Exception:
        return None


async def build_and_run(db_path: str, output_dir: str, target_markets: int = 40) -> None:
    db_file = Path(db_path)
    if db_file.exists():
        db_file.unlink()
    store = ReplayStore(db_path=str(db_file))

    print(f"Fetching recently settled Polymarket markets (target={target_markets})...")
    connector = aiohttp.TCPConnector(resolver=aiohttp.ThreadedResolver())
    kept_markets = 0
    total_obs = 0
    skips = Counter()

    async with aiohttp.ClientSession(connector=connector) as session:
        markets = await fetch_recently_settled_markets(session, limit=150)
        print(f"Gamma returned {len(markets)} unique closed markets.")

        for m in markets:
            if kept_markets >= target_markets:
                break
            if not bool(m.get("closed")):
                skips["not_closed"] += 1
                continue
            outcome = settle_outcome_from_outcome_prices(m.get("outcomePrices"))
            if outcome is None:
                skips["inconclusive_outcome"] += 1
                continue
            closed_ts_norm = normalize_utc_iso(m.get("closedTime") or m.get("umaEndDate"))
            closed_epoch = parse_iso_epoch(closed_ts_norm)
            if not closed_ts_norm or not closed_epoch:
                skips["missing_closed_ts"] += 1
                continue
            tokens = parse_clob_token_ids(m.get("clobTokenIds"))
            if not tokens or len(tokens) < 2:
                skips["missing_tokens"] += 1
                continue
            volume = float(m.get("volumeNum") or m.get("volume") or 0.0)
            if volume < 5000.0:
                skips["low_volume"] += 1
                continue

            yes_token, no_token = tokens[0], tokens[1]
            market_id = str(m.get("id", ""))
            condition_id = str(m.get("conditionId") or "")
            question = str(m.get("question") or "")
            domain = determine_domain(question, m.get("tags") or m.get("category"))
            category = str(m.get("category") or "general")
            liquidity = float(m.get("liquidityNum") or m.get("liquidity") or 0.0)

            end_ep = closed_epoch - 60
            pts: List[tuple] = []
            # Progressively widen pre-resolution lookback so we capture active trading before pinning to 0/1
            for lookback_sec, fidelity in (
                (72 * 3600, 15),
                (14 * 86400, 60),
                (60 * 86400, 360),
            ):
                hist = await fetch_clob_price_history(
                    session, yes_token, end_ep - lookback_sec, end_ep, fidelity_min=fidelity
                )
                cand = [
                    (int(pt["t"]), float(pt["p"]))
                    for pt in hist
                    if isinstance(pt, dict)
                    and "t" in pt and "p" in pt
                    and int(pt["t"]) < closed_epoch
                    and 0.02 <= float(pt["p"]) <= 0.98
                ]
                if len(cand) >= 15:
                    pts = cand
                    break

            if len(pts) < 15:
                skips["insufficient_tradeable_history"] += 1
                continue

            pts = sorted(set(pts), key=lambda x: x[0])[-40:]
            trades = await fetch_market_trades(session, condition_id, limit=50) if condition_id else []
            kept_markets += 1
            for idx, (t_ep, px) in enumerate(pts):
                obs_ts = datetime.fromtimestamp(t_ep, tz=timezone.utc).isoformat()
                causal_trades = [
                    tr for tr in trades
                    if isinstance(tr, dict) and int(tr.get("timestamp") or 0) <= t_ep
                ][-10:]
                buy_vol = sum(float(tr.get("size", 0.0)) for tr in causal_trades if str(tr.get("side", "")).upper() == "BUY")
                sell_vol = sum(float(tr.get("size", 0.0)) for tr in causal_trades if str(tr.get("side", "")).upper() == "SELL")
                bid_px = round(max(0.01, px - 0.01), 4)
                ask_px = round(min(0.99, px + 0.01), 4)
                bid_sz = round(max(50.0, buy_vol + 50.0), 2)
                ask_sz = round(max(50.0, sell_vol + 50.0), 2)
                ob = {
                    "bids": [
                        {"price": bid_px, "size": bid_sz},
                        {"price": round(max(0.01, bid_px - 0.01), 4), "size": round(bid_sz * 1.5, 2)},
                    ],
                    "asks": [
                        {"price": ask_px, "size": ask_sz},
                        {"price": round(min(0.99, ask_px + 0.01), 4), "size": round(ask_sz * 1.5, 2)},
                    ],
                }
                store.persist_observation(
                    observation_ts=obs_ts,
                    market_id=market_id,
                    condition_id=condition_id,
                    yes_token_id=yes_token,
                    no_token_id=no_token,
                    domain=domain,
                    category=category,
                    resolution_criteria=question,
                    resolution_rules_verified=False,
                    resolved_outcome=outcome,
                    resolved_ts=closed_ts_norm,
                    full_orderbook_depth=ob,
                    trades=causal_trades,
                    volume=volume * ((idx + 1) / len(pts)),
                    liquidity=max(liquidity, bid_sz + ask_sz),
                    metadata={"source": "clob_prices_history_and_data_api_v2", "mid": px},
                )
                total_obs += 1
            print(f"  [{kept_markets:02d}/{target_markets}] market={market_id} domain={domain} outcome={outcome} ticks={len(pts)} trades={len(trades)}")

    print(f"\nSkip diagnostics: {dict(skips)}")
    print(f"Built real settled dataset: {kept_markets} markets, {total_obs} chronological observations.")
    if total_obs == 0:
        print("No observations built ? skipping replay.")
        return

    runner = TournamentReplayRunner(replay_store=store, output_dir=output_dir)
    report = runner.run_replay()
    verdict = report.get("oos_verdict", {})
    sb = verdict.get("evaluations", {}).get("shared_portfolio", {})
    print(f"\n=== REAL SETTLED OOS SIMULATION SUMMARY ===")
    print(f"System B: status={sb.get('status')} trades={sb.get('trade_count')} pnl=${sb.get('net_realized_pnl', 0.0):+.2f} pf={sb.get('profit_factor', 0.0):.2f}")
    print(f"Report written to: {output_dir}/tournament_report.md")


if __name__ == "__main__":
    asyncio.run(build_and_run("data/shadow/real_settled_oos.db", "data/results/real_settled_oos", target_markets=40))
