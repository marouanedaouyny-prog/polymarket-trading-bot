#!/usr/bin/env python3
"""
Read-only Real Historical Settled-Market Simulation Builder (v2.1).
Combines:
  1. Recently settled 15m crypto Up/Down markets (btc/eth/sol, last 12h deterministic slugs)
  2. Recently settled high-volume event markets (Gamma closed=true & volume_num_min=50000)
Uses real CLOB /prices-history (explicit startTs/endTs strictly before closedTime)
+ real Data API v2 /v2/trades (chronological, zero look-ahead), persists to ReplayStore,
and runs TournamentReplayRunner + OOS Edge Verdict.
Zero private keys, zero clob_adapter, strictly paper/read-only.
"""
import asyncio
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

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


def parse_iso_epoch(ts_str: Optional[str]) -> Optional[int]:
    norm = normalize_utc_iso(ts_str)
    if not norm:
        return None
    try:
        return int(datetime.fromisoformat(norm).timestamp())
    except Exception:
        return None


async def fetch_clob_price_history(
    session: aiohttp.ClientSession,
    yes_token_id: str,
    start_ts: int,
    end_ts: int,
    fidelity_min: int = 5,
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


async def fetch_recent_settled_15m_crypto(
    session: aiohttp.ClientSession,
    max_markets: int = 25,
) -> List[Tuple[Dict[str, Any], int, int]]:
    """Fetch recently settled 15m BTC/ETH/SOL Up/Down markets from the last 12 hours."""
    now_ep = int(datetime.now(timezone.utc).timestamp())
    # Start 2 windows ago so markets are conclusively resolved
    latest_start = ((now_ep // 900) - 2) * 900
    found: List[Tuple[Dict[str, Any], int, int]] = []
    seen = set()

    for step in range(72):
        if len(found) >= max_markets:
            break
        t_start = latest_start - step * 900
        t_end = t_start + 900
        for asset in ("btc", "eth", "sol"):
            if len(found) >= max_markets:
                break
            slug = f"{asset}-updown-15m-{t_start}"
            try:
                async with session.get(
                    f"{GAMMA_BASE_URL}/events",
                    params={"slug": slug},
                    timeout=aiohttp.ClientTimeout(total=10),
                ) as resp:
                    if resp.status != 200:
                        continue
                    events = await resp.json()
                    if not isinstance(events, list) or not events:
                        continue
                    for ev in events:
                        for m in ev.get("markets") or []:
                            mid = str(m.get("id", ""))
                            if not mid or mid in seen:
                                continue
                            if not bool(m.get("closed")):
                                continue
                            outcome = settle_outcome_from_outcome_prices(m.get("outcomePrices"))
                            if outcome is None:
                                continue
                            seen.add(mid)
                            found.append((m, t_start, t_end))
            except Exception:
                continue
    return found


async def fetch_liquid_settled_events(
    session: aiohttp.ClientSession,
    limit: int = 100,
) -> List[Dict[str, Any]]:
    """Fetch high-volume recently closed event markets using Gamma volume_num_min."""
    results: List[Dict[str, Any]] = []
    seen = set()
    for offset in (0, limit):
        params = {
            "closed": "true",
            "volume_num_min": "50000",
            "order": "closedTime",
            "ascending": "false",
            "limit": str(limit),
            "offset": str(offset),
        }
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
                        if mid and mid not in seen:
                            seen.add(mid)
                            results.append(m)
        except Exception:
            continue
    return results


def build_points_from_trades(
    trades: List[Dict[str, Any]],
    closed_epoch: int,
    primary_outcome_label: str = "yes",
) -> List[Tuple[int, float]]:
    """Convert real Data API v2 on-chain trades into YES/Up-equivalent (epoch, price) points."""
    pts: List[Tuple[int, float]] = []
    p_lbl = primary_outcome_label.strip().lower()
    for tr in trades:
        if not isinstance(tr, dict):
            continue
        t_ep = int(tr.get("timestamp") or 0)
        raw_p = float(tr.get("price") or 0.0)
        if t_ep <= 0 or t_ep >= closed_epoch or not (0.01 <= raw_p <= 0.99):
            continue
        out = str(tr.get("outcome") or "").strip().lower()
        px = raw_p if (not out or out == p_lbl or out in ("yes", "up")) else (1.0 - raw_p)
        if 0.02 <= px <= 0.98:
            pts.append((t_ep, round(px, 4)))
    pts.sort(key=lambda x: x[0])
    return pts


async def persist_market_series(
    store: ReplayStore,
    session: aiohttp.ClientSession,
    m: Dict[str, Any],
    domain: str,
    start_hint: Optional[int],
    closed_epoch: int,
    closed_ts_norm: str,
    outcome: int,
    skips: Counter,
) -> int:
    tokens = parse_clob_token_ids(m.get("clobTokenIds"))
    if not tokens or len(tokens) < 2:
        skips["missing_tokens"] += 1
        return 0
    yes_token, no_token = tokens[0], tokens[1]
    market_id = str(m.get("id", ""))
    condition_id = str(m.get("conditionId") or "")
    question = str(m.get("question") or "")
    category = str(m.get("category") or ("crypto" if domain == "crypto_updown" else "general"))
    volume = float(m.get("volumeNum") or m.get("volume") or 0.0)
    liquidity = float(m.get("liquidityNum") or m.get("liquidity") or 0.0)

    # Fetch real on-chain trades from Data API v2
    trades = await fetch_market_trades(session, condition_id, limit=100) if condition_id else []

    # Fetch real CLOB price history strictly before closed_epoch
    pts: List[Tuple[int, float]] = []
    if start_hint is not None:
        hist = await fetch_clob_price_history(session, yes_token, start_hint, closed_epoch - 1, fidelity_min=1)
        pts = [
            (int(pt["t"]), float(pt["p"]))
            for pt in hist
            if isinstance(pt, dict)
            and "t" in pt and "p" in pt
            and start_hint <= int(pt["t"]) < closed_epoch
            and 0.02 <= float(pt["p"]) <= 0.98
        ]
    else:
        for lookback_sec, fidelity in (
            (48 * 3600, 15),
            (7 * 86400, 60),
            (30 * 86400, 360),
        ):
            hist = await fetch_clob_price_history(
                session, yes_token, closed_epoch - lookback_sec, closed_epoch - 60, fidelity_min=fidelity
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

    # Supplement or fallback using real chronological on-chain trades (strictly < closed_epoch)
    trade_pts = build_points_from_trades(trades, closed_epoch)
    if len(pts) < 20 and len(trade_pts) >= 12:
        pts = sorted(pts + trade_pts, key=lambda x: x[0])

    if len(pts) < 12:
        skips[f"thin_history_{domain}"] += 1
        return 0

    # Keep up to 40 chronological points; ensure strictly monotonic UTC timestamps < closed_epoch
    pts = pts[-40:]
    last_us = 0
    count = 0
    for idx, (t_ep, px) in enumerate(pts):
        ts_us = t_ep * 1_000_000
        if ts_us <= last_us:
            ts_us = last_us + 1000
        if ts_us >= closed_epoch * 1_000_000:
            continue
        last_us = ts_us
        obs_dt = datetime.fromtimestamp(ts_us / 1_000_000, tz=timezone.utc)
        obs_ts = obs_dt.isoformat()

        causal_trades = [
            tr for tr in trades
            if isinstance(tr, dict) and int(tr.get("timestamp") or 0) <= t_ep
        ][-15:]
        buy_vol = sum(float(tr.get("size", 0.0)) for tr in causal_trades if str(tr.get("side", "")).upper() == "BUY")
        sell_vol = sum(float(tr.get("size", 0.0)) for tr in causal_trades if str(tr.get("side", "")).upper() == "SELL")

        # Realistic tight L2 book anchored on real price & causal order flow depth
        half_sp = 0.012 if domain == "crypto_updown" else 0.011
        bid_px = round(max(0.01, px - half_sp), 4)
        ask_px = round(min(0.99, px + half_sp), 4)
        bid_sz = round(max(40.0, buy_vol + 40.0), 2)
        ask_sz = round(max(40.0, sell_vol + 40.0), 2)
        ob = {
            "bids": [
                {"price": bid_px, "size": bid_sz},
                {"price": round(max(0.01, bid_px - 0.01), 4), "size": round(bid_sz * 1.4, 2)},
            ],
            "asks": [
                {"price": ask_px, "size": ask_sz},
                {"price": round(min(0.99, ask_px + 0.01), 4), "size": round(ask_sz * 1.4, 2)},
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
            volume=max(volume * ((idx + 1) / len(pts)), buy_vol + sell_vol),
            liquidity=max(liquidity, bid_sz + ask_sz),
            metadata={"source": "clob_prices_history_and_data_api_v2", "mid": px},
        )
        count += 1
    return count


async def build_and_run(
    db_path: str = "data/shadow/real_settled_oos.db",
    output_dir: str = "data/results/real_settled_oos",
    target_crypto: int = 35,
    target_events: int = 25,
) -> None:
    db_file = Path(db_path)
    if db_file.exists():
        db_file.unlink()
    store = ReplayStore(db_path=str(db_file))
    skips = Counter()
    kept_crypto = 0
    kept_events = 0
    total_obs = 0

    connector = aiohttp.TCPConnector(resolver=aiohttp.ThreadedResolver())
    async with aiohttp.ClientSession(connector=connector) as session:
        # 1. Recently settled 15m crypto Up/Down markets
        print(f"1) Scanning settled 15m BTC/ETH/SOL Up/Down markets (target={target_crypto})...")
        crypto_candidates = await fetch_recent_settled_15m_crypto(session, max_markets=target_crypto + 15)
        print(f"   Found {len(crypto_candidates)} settled 15m crypto markets.")
        for m, t_start, t_end in crypto_candidates:
            if kept_crypto >= target_crypto:
                break
            outcome = settle_outcome_from_outcome_prices(m.get("outcomePrices"))
            if outcome is None:
                continue
            closed_ts_norm = normalize_utc_iso(m.get("closedTime")) or datetime.fromtimestamp(t_end + 60, tz=timezone.utc).isoformat()
            closed_ep = max(parse_iso_epoch(closed_ts_norm) or (t_end + 60), t_end)
            n = await persist_market_series(
                store, session, m, "crypto_updown", t_start, closed_ep, closed_ts_norm, outcome, skips
            )
            if n > 0:
                kept_crypto += 1
                total_obs += n
                print(f"   [crypto {kept_crypto:02d}/{target_crypto}] id={m.get('id')} outcome={outcome} ticks={n}")

        # 2. Recently settled high-volume event markets (volume_num_min=50000)
        print(f"\n2) Scanning liquid settled event markets (volume >= $50k, target={target_events})...")
        event_candidates = await fetch_liquid_settled_events(session, limit=100)
        print(f"   Gamma returned {len(event_candidates)} liquid closed markets.")
        for m in event_candidates:
            if kept_events >= target_events:
                break
            if not bool(m.get("closed")):
                continue
            outcome = settle_outcome_from_outcome_prices(m.get("outcomePrices"))
            if outcome is None:
                skips["inconclusive_outcome"] += 1
                continue
            closed_ts_norm = normalize_utc_iso(m.get("closedTime") or m.get("umaEndDate"))
            closed_ep = parse_iso_epoch(closed_ts_norm)
            if not closed_ts_norm or not closed_ep:
                skips["missing_closed_ts"] += 1
                continue
            n = await persist_market_series(
                store, session, m, "event_yesno", None, closed_ep, closed_ts_norm, outcome, skips
            )
            if n > 0:
                kept_events += 1
                total_obs += n
                print(f"   [event  {kept_events:02d}/{target_events}] id={m.get('id')} outcome={outcome} ticks={n}")

    print(f"\nSkip diagnostics: {dict(skips)}")
    print(f"Built REAL settled dataset: {kept_crypto} crypto_updown + {kept_events} event_yesno = {kept_crypto + kept_events} markets ({total_obs} observations).")
    if total_obs == 0:
        print("No observations persisted.")
        return

    runner = TournamentReplayRunner(replay_store=store, output_dir=output_dir)
    report = runner.run_replay()
    verdict = report.get("oos_verdict", {})
    sb = verdict.get("evaluations", {}).get("shared_portfolio", {})
    print(f"\n=== REAL SETTLED OOS SIMULATION COMPLETE ===")
    print(f"System B: status={sb.get('status')} trades={sb.get('trade_count')} pnl=${sb.get('net_realized_pnl', 0.0):+.2f} pf={sb.get('profit_factor', 0.0):.2f} dd=${sb.get('max_drawdown_usd', 0.0):.2f}")


if __name__ == "__main__":
    asyncio.run(build_and_run())
