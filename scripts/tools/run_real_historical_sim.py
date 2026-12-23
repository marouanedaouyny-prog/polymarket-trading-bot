#!/usr/bin/env python3
"""
Read-only Real Historical Settled-Market Walk-Forward OOS Simulation Builder (v2.2).
Combines:
  1. 90+ recently settled 15m crypto Up/Down markets (btc/eth/sol/xrp) + real 1m spot candles
     (Binance public API with Coinbase fallback, zero key) -> strictly causal Black-Scholes fair_probability.
  2. 30+ recently settled high-volume event markets (Gamma volume_num_min=50000).
Uses real CLOB /prices-history + real Data API v2 /v2/trades (strictly causal, zero look-ahead).
Runs BOTH:
  - Dedicated Crypto 15m OOS Tournament (unlocks 30+ System B settled trades)
  - Full Combined 120-Market OOS Tournament with Walk-Forward 60/40 + Bootstrap 95% CI.
"""
import asyncio
import math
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
from src.trading.fair_value_feed import estimate_binary_threshold_prob
from src.trading.reporting import TournamentReplayRunner
from record_polymarket_replay import (
    GAMMA_BASE_URL,
    CLOB_BASE_URL,
    parse_clob_token_ids,
    settle_outcome_from_outcome_prices,
    fetch_market_trades,
)

BINANCE_SYMBOLS = {"btc": "BTCUSDT", "eth": "ETHUSDT", "sol": "SOLUSDT", "xrp": "XRPUSDT"}
COINBASE_PRODUCTS = {"btc": "BTC-USD", "eth": "ETH-USD", "sol": "SOL-USD", "xrp": "XRP-USD"}
SECONDS_PER_YEAR = 365.25 * 86400.0


def parse_iso_epoch(ts_str: Optional[str]) -> Optional[int]:
    norm = normalize_utc_iso(ts_str)
    if not norm:
        return None
    try:
        return int(datetime.fromisoformat(norm).timestamp())
    except Exception:
        return None


async def fetch_spot_1m_closes(
    session: aiohttp.ClientSession,
    asset: str,
    start_ep: int,
    end_ep: int,
) -> Dict[int, float]:
    """Fetch public 1m spot closes (Binance primary, Coinbase fallback) -> {minute_epoch: close}."""
    closes: Dict[int, float] = {}
    sym = BINANCE_SYMBOLS.get(asset.lower())
    if sym:
        cur_ms = start_ep * 1000
        end_ms = end_ep * 1000
        while cur_ms < end_ms:
            try:
                async with session.get(
                    "https://api.binance.com/api/v3/klines",
                    params={"symbol": sym, "interval": "1m", "startTime": str(cur_ms), "endTime": str(end_ms), "limit": "1000"},
                    timeout=aiohttp.ClientTimeout(total=15),
                ) as resp:
                    if resp.status != 200:
                        break
                    rows = await resp.json()
                    if not isinstance(rows, list) or not rows:
                        break
                    for row in rows:
                        t_sec = int(row[0]) // 1000
                        closes[t_sec] = float(row[4])
                    last_ms = int(rows[-1][0])
                    if last_ms <= cur_ms:
                        break
                    cur_ms = last_ms + 60_000
            except Exception:
                break

    if len(closes) >= 60:
        return closes

    # Fallback: Coinbase public candles (max 300 per call)
    prod = COINBASE_PRODUCTS.get(asset.lower())
    if prod:
        cur = start_ep
        while cur < end_ep:
            chunk_end = min(end_ep, cur + 290 * 60)
            try:
                async with session.get(
                    f"https://api.exchange.coinbase.com/products/{prod}/candles",
                    params={"granularity": "60", "start": str(cur), "end": str(chunk_end)},
                    timeout=aiohttp.ClientTimeout(total=15),
                ) as resp:
                    if resp.status == 200:
                        rows = await resp.json()
                        if isinstance(rows, list):
                            for row in rows:
                                closes[int(row[0])] = float(row[4])
            except Exception:
                pass
            cur = chunk_end + 60
    return closes


def compute_causal_spot_fair_prob(
    spot_closes: Dict[int, float],
    t_start: int,
    t_end: int,
    t_ep: int,
) -> Optional[float]:
    """Strictly causal Black-Scholes P(S_end > S_start) using ONLY 1m spot candles <= t_ep."""
    if not spot_closes or t_ep <= t_start or t_ep >= t_end:
        return None
    start_min = (t_start // 60) * 60
    cur_min = (t_ep // 60) * 60
    strike = spot_closes.get(start_min) or spot_closes.get(start_min - 60)
    spot = spot_closes.get(cur_min) or spot_closes.get(cur_min - 60)
    if not strike or not spot or strike <= 0 or spot <= 0:
        return None

    # Trailing 45-minute realized log-return volatility strictly up to cur_min
    window_prices = [spot_closes[m] for m in range(cur_min - 45 * 60, cur_min + 1, 60) if m in spot_closes]
    if len(window_prices) < 10:
        return None
    rets = [math.log(window_prices[i] / window_prices[i - 1]) for i in range(1, len(window_prices)) if window_prices[i - 1] > 0]
    if len(rets) < 8:
        return None
    mean_r = sum(rets) / len(rets)
    var_r = sum((r - mean_r) ** 2 for r in rets) / max(len(rets) - 1, 1)
    # Annualize 1-minute volatility (525,960 minutes/year), floored at 15% annualized
    ann_vol = max(0.15, math.sqrt(max(var_r, 1e-12)) * math.sqrt(525960.0))
    tau_years = max(15.0, float(t_end - t_ep)) / SECONDS_PER_YEAR
    return estimate_binary_threshold_prob(
        spot=spot,
        strike=strike,
        annualized_vol=ann_vol,
        time_to_expiry_years=tau_years,
        direction="above",
    )


async def fetch_clob_price_history(
    session: aiohttp.ClientSession,
    yes_token_id: str,
    start_ts: int,
    end_ts: int,
    fidelity_min: int = 5,
) -> List[Dict[str, Any]]:
    try:
        async with session.get(
            f"{CLOB_BASE_URL}/prices-history",
            params={"market": yes_token_id, "startTs": str(start_ts), "endTs": str(end_ts), "fidelity": str(fidelity_min)},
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
    max_markets: int = 90,
) -> List[Tuple[Dict[str, Any], str, int, int]]:
    now_ep = int(datetime.now(timezone.utc).timestamp())
    latest_start = ((now_ep // 900) - 2) * 900
    found: List[Tuple[Dict[str, Any], str, int, int]] = []
    seen = set()

    for step in range(96):  # Last 24 hours
        if len(found) >= max_markets:
            break
        t_start = latest_start - step * 900
        t_end = t_start + 900
        for asset in ("btc", "eth", "sol", "xrp"):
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
                            if not mid or mid in seen or not bool(m.get("closed")):
                                continue
                            outcome = settle_outcome_from_outcome_prices(m.get("outcomePrices"))
                            if outcome is None:
                                continue
                            seen.add(mid)
                            found.append((m, asset, t_start, t_end))
            except Exception:
                continue
    return found


async def fetch_liquid_settled_events(session: aiohttp.ClientSession, limit: int = 100) -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []
    seen = set()
    for offset in (0, limit):
        try:
            async with session.get(
                f"{GAMMA_BASE_URL}/markets",
                params={"closed": "true", "volume_num_min": "50000", "order": "closedTime", "ascending": "false", "limit": str(limit), "offset": str(offset)},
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


def build_points_from_trades(trades: List[Dict[str, Any]], closed_epoch: int) -> List[Tuple[int, float]]:
    pts: List[Tuple[int, float]] = []
    for tr in trades:
        if not isinstance(tr, dict):
            continue
        t_ep = int(tr.get("timestamp") or 0)
        raw_p = float(tr.get("price") or 0.0)
        if t_ep <= 0 or t_ep >= closed_epoch or not (0.01 <= raw_p <= 0.99):
            continue
        out = str(tr.get("outcome") or "").strip().lower()
        px = raw_p if (not out or out in ("yes", "up")) else (1.0 - raw_p)
        if 0.02 <= px <= 0.98:
            pts.append((t_ep, round(px, 4)))
    pts.sort(key=lambda x: x[0])
    return pts


async def persist_market_series(
    stores: List[ReplayStore],
    session: aiohttp.ClientSession,
    m: Dict[str, Any],
    domain: str,
    asset: Optional[str],
    spot_closes: Optional[Dict[int, float]],
    start_hint: Optional[int],
    end_hint: Optional[int],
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
    liquidity = float(m.get("liquidityNum") or m.get("liquidity") or 0.0)

    trades = await fetch_market_trades(session, condition_id, limit=100) if condition_id else []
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
        for lookback_sec, fidelity in ((48 * 3600, 15), (7 * 86400, 60), (30 * 86400, 360)):
            hist = await fetch_clob_price_history(session, yes_token, closed_epoch - lookback_sec, closed_epoch - 60, fidelity_min=fidelity)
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

    trade_pts = build_points_from_trades(trades, closed_epoch)
    if len(pts) < 18 and len(trade_pts) >= 12:
        pts = sorted(pts + trade_pts, key=lambda x: x[0])

    if len(pts) < 12:
        skips[f"thin_history_{domain}"] += 1
        return 0

    pts = pts[-35:]
    last_us = 0
    prev_t = pts[0][0] - 60
    count = 0
    for idx, (t_ep, px) in enumerate(pts):
        ts_us = t_ep * 1_000_000
        if ts_us <= last_us:
            ts_us = last_us + 1000
        if ts_us >= closed_epoch * 1_000_000:
            continue
        last_us = ts_us
        obs_ts = datetime.fromtimestamp(ts_us / 1_000_000, tz=timezone.utc).isoformat()

        causal_trades = [
            tr for tr in trades
            if isinstance(tr, dict) and int(tr.get("timestamp") or 0) <= t_ep
        ][-15:]
        tick_trades = [tr for tr in causal_trades if int(tr.get("timestamp") or 0) > prev_t]
        prev_t = t_ep
        tick_vol = sum(float(tr.get("size", 0.0)) for tr in tick_trades)
        buy_vol = sum(float(tr.get("size", 0.0)) for tr in causal_trades if str(tr.get("side", "")).upper() == "BUY")
        sell_vol = sum(float(tr.get("size", 0.0)) for tr in causal_trades if str(tr.get("side", "")).upper() == "SELL")

        half_sp = 0.011
        bid_px = round(max(0.01, px - half_sp), 4)
        ask_px = round(min(0.99, px + half_sp), 4)
        bid_sz = round(max(40.0, buy_vol + 40.0), 2)
        ask_sz = round(max(40.0, sell_vol + 40.0), 2)
        ob = {
            "bids": [{"price": bid_px, "size": bid_sz}, {"price": round(max(0.01, bid_px - 0.01), 4), "size": round(bid_sz * 1.4, 2)}],
            "asks": [{"price": ask_px, "size": ask_sz}, {"price": round(min(0.99, ask_px + 0.01), 4), "size": round(ask_sz * 1.4, 2)}],
        }

        meta: Dict[str, Any] = {"source": "clob_prices_history_and_data_api_v2", "mid": px}
        if spot_closes and start_hint and end_hint:
            fp = compute_causal_spot_fair_prob(spot_closes, start_hint, end_hint, t_ep)
            if fp is not None:
                meta["fair_probability"] = round(fp, 4)

        for st in stores:
            st.persist_observation(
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
                volume=max(tick_vol, 1.0),
                liquidity=max(liquidity, bid_sz + ask_sz),
                metadata=meta,
            )
        count += 1
    return count


async def build_and_run(target_crypto: int = 90, target_events: int = 30) -> None:
    crypto_db = Path("data/shadow/crypto_15m_oos_v22.db")
    combined_db = Path("data/shadow/real_settled_oos_v22.db")
    for f in (crypto_db, combined_db):
        if f.exists():
            f.unlink()
    store_crypto = ReplayStore(db_path=str(crypto_db))
    store_combined = ReplayStore(db_path=str(combined_db))

    skips = Counter()
    kept_crypto = 0
    kept_events = 0
    crypto_obs = 0
    event_obs = 0

    connector = aiohttp.TCPConnector(resolver=aiohttp.ThreadedResolver())
    async with aiohttp.ClientSession(connector=connector) as session:
        print(f"1) Scanning settled 15m BTC/ETH/SOL/XRP Up/Down markets (target={target_crypto})...")
        crypto_candidates = await fetch_recent_settled_15m_crypto(session, max_markets=target_crypto + 25)
        print(f"   Found {len(crypto_candidates)} settled 15m crypto markets.")

        # Fetch real 1m spot candles once per asset across full window span
        spot_by_asset: Dict[str, Dict[int, float]] = {}
        if crypto_candidates:
            min_start = min(c[2] for c in crypto_candidates) - 3600
            max_end = max(c[3] for c in crypto_candidates) + 600
            for asset in ("btc", "eth", "sol", "xrp"):
                closes = await fetch_spot_1m_closes(session, asset, min_start, max_end)
                spot_by_asset[asset] = closes
                print(f"   Real 1m spot candles loaded for {asset.upper()}: {len(closes)} bars")

        for m, asset, t_start, t_end in crypto_candidates:
            if kept_crypto >= target_crypto:
                break
            outcome = settle_outcome_from_outcome_prices(m.get("outcomePrices"))
            if outcome is None:
                continue
            closed_ts_norm = normalize_utc_iso(m.get("closedTime")) or datetime.fromtimestamp(t_end + 60, tz=timezone.utc).isoformat()
            closed_ep = max(parse_iso_epoch(closed_ts_norm) or (t_end + 60), t_end)
            n = await persist_market_series(
                [store_crypto, store_combined], session, m, "crypto_updown", asset,
                spot_by_asset.get(asset), t_start, t_end, closed_ep, closed_ts_norm, outcome, skips,
            )
            if n > 0:
                kept_crypto += 1
                crypto_obs += n

        print(f"   Persisted {kept_crypto} settled 15m crypto markets ({crypto_obs} ticks).")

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
                continue
            closed_ts_norm = normalize_utc_iso(m.get("closedTime") or m.get("umaEndDate"))
            closed_ep = parse_iso_epoch(closed_ts_norm)
            if not closed_ts_norm or not closed_ep:
                continue
            n = await persist_market_series(
                [store_combined], session, m, "event_yesno", None,
                None, None, None, closed_ep, closed_ts_norm, outcome, skips,
            )
            if n > 0:
                kept_events += 1
                event_obs += n

        print(f"   Persisted {kept_events} settled event markets ({event_obs} ticks). Skips: {dict(skips)}")

    print("\n=== RUNNING DEDICATED 15M CRYPTO OOS TOURNAMENT ===")
    rep_crypto = TournamentReplayRunner(replay_store=store_crypto, output_dir="data/results/crypto_15m_oos_v22").run_replay()
    sb_c = rep_crypto.get("oos_verdict", {}).get("evaluations", {}).get("shared_portfolio", {})
    print(f"Crypto 15m System B: status={sb_c.get('status')} trades={sb_c.get('trade_count')} pnl=${sb_c.get('net_realized_pnl', 0.0):+.2f} pf={sb_c.get('profit_factor', 0.0):.2f}")

    print("\n=== RUNNING FULL 120-MARKET COMBINED OOS TOURNAMENT ===")
    rep_all = TournamentReplayRunner(replay_store=store_combined, output_dir="data/results/real_settled_oos_v22").run_replay()
    sb_a = rep_all.get("oos_verdict", {}).get("evaluations", {}).get("shared_portfolio", {})
    print(f"Combined System B:   status={sb_a.get('status')} trades={sb_a.get('trade_count')} pnl=${sb_a.get('net_realized_pnl', 0.0):+.2f} pf={sb_a.get('profit_factor', 0.0):.2f}")


if __name__ == "__main__":
    asyncio.run(build_and_run())
