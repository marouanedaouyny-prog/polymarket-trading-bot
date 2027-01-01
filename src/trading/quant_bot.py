"""
V3.0 Core Autonomous Quant Trading Bot (`QuantTradingBot`) — Pure Math (Zero LLM / Zero API Keys).
Engines:
1. Crypto 5m/15m Spot-to-Polymarket Black-Scholes (`spot_bs`) via Binance 1m klines.
2. L2 Orderbook Imbalance & Microprice Skew (`l2_imbalance`) for liquid non-crypto markets.
Risk Management:
- Quarter-Kelly fractional sizing (0.25) bounded by [1.0, max_stake_usd].
- Trailing Take-Profit (+12% peak gain with 5% pullback) & hard TP/SL.
- Circuit breakers: 15% session drawdown kill-switch and 3-consecutive-loss cooldown in 900s.
"""
from __future__ import annotations

import asyncio
import math
import sqlite3
import statistics
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import aiohttp

from src.trading.fees import FeeCalculator
from src.trading.live_paper_sim import (
    LivePaperSimEngine,
    build_crypto_updown_slugs,
    parse_clob_token_ids,
    normalize_orderbook_levels,
    flip_orderbook_for_no,
)
from src.utils.logger import logger

GAMMA_BASE_URL = "https://gamma-api.polymarket.com"
CLOB_BASE_URL = "https://clob.polymarket.com"
BINANCE_KLINE_URL = "https://api.binance.com/api/v3/klines"


def norm_cdf(x: float) -> float:
    """Standard normal cumulative distribution function using error function."""
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def match_exact_strike(klines: List[Dict[str, Any]], t_start: int) -> Optional[float]:
    """Return the open price of the EXACT Binance 1m candle whose open_time_ms//1000 == t_start.
    Never falls back to an older candle; returns None when the exact candle is missing."""
    for k in klines:
        if k["open_time"] // 1000 == t_start:
            return float(k["open"])
    return None


def black_scholes_binary_prob(spot: float, strike: float, sigma: float, t_years: float, r: float = 0.0) -> float:
    """Compute Black-Scholes binary call probability P(S_T > K) clamped to [0.03, 0.97]."""
    if spot <= 0 or strike <= 0 or t_years <= 0 or sigma <= 0:
        return 0.5
    try:
        denom = sigma * math.sqrt(t_years)
        if denom == 0:
            return 1.0 if spot > strike else 0.0
        d2 = (math.log(spot / strike) + (r - 0.5 * sigma ** 2) * t_years) / denom
        prob = norm_cdf(d2)
        return max(0.03, min(0.97, prob))
    except (ValueError, ZeroDivisionError):
        return 0.5


class QuantTradingBot:
    """Autonomous quant trading bot powered by pure math (Black-Scholes & L2 imbalance)."""

    def __init__(
        self,
        db_path: str = "data/shadow/quant_bot.db",
        bankroll_usd: float = 40.0,
        max_open_positions: int = 4,
        max_stake_usd: float = 5.0,
        min_edge: float = 0.035,
        profile: str = "balanced",
    ):
        self.db_path = db_path
        self.max_open_positions = max_open_positions
        self.max_stake_usd = max_stake_usd
        self.min_edge = min_edge
        self.profile = profile
        if self.profile == "high_winrate":
            self.min_edge = max(self.min_edge, 0.025)
        self.engine = LivePaperSimEngine(db_path=db_path, starting_bankroll_usd=bankroll_usd)
        self.peak_bids: Dict[str, float] = {}  # market_id -> peak exitable bid
        self._token_id_cache: Dict[str, str] = {}  # market_id -> YES clob token id

    def check_risk_gates(self) -> Tuple[bool, str]:
        """Check drawdown and consecutive loss streak circuit breakers."""
        dash = self.engine.get_dashboard_state()
        acc = dash.get("account", {})
        starting = float(acc.get("starting_bankroll_usd", 40.0))
        equity = float(acc.get("equity_usd", starting))

        # 1. Drawdown Kill-Switch (>= 15% drawdown)
        if starting > 0 and (starting - equity) / starting >= 0.15:
            return False, f"KILL_SWITCH_DRAWDOWN: Equity {equity:.2f} down {(starting - equity)/starting*100:.1f}% from starting {starting:.2f}"

        # 2. Loss Streak Cooldown (last 3 closed trades all losses AND latest loss < 900s ago)
        try:
            conn = sqlite3.connect(self.engine.db_path)
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT net_pnl_usd, ts_utc FROM sim_trades WHERE action IN ('SELL_EXIT', 'SETTLE_WIN', 'SETTLE_LOSS') ORDER BY ts_utc DESC LIMIT 3"
            ).fetchall()
            conn.close()

            if len(rows) >= 3:
                all_losses = all(float(r["net_pnl_usd"]) < 0 for r in rows)
                if all_losses:
                    t_vals = []
                    for r in rows:
                        ts_raw = r["ts_utc"]
                        if not ts_raw:
                            continue
                        try:
                            ts_val = float(ts_raw)
                            if ts_val > 1e12:  # milliseconds -> seconds
                                ts_val = ts_val / 1000.0
                            t_vals.append(ts_val)
                        except ValueError:
                            ts_str = str(ts_raw).strip()
                            dt = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                            if dt.tzinfo is None:
                                dt = dt.replace(tzinfo=timezone.utc)
                            t_vals.append(dt.timestamp())
                    if t_vals:
                        latest_loss_ts = max(t_vals)  # most recent loss
                        now_utc = datetime.now(timezone.utc).timestamp()
                        elapsed = now_utc - latest_loss_ts
                        if elapsed < 900:
                            remaining = int(900 - elapsed)
                            return False, f"LOSS_STREAK_COOLDOWN: 3 consecutive losses (resumes in {remaining}s)"
                        # elapsed >= 900s since latest loss -> auto-resume (fall through to PASS)
        except Exception as e:
            logger.debug(f"Error checking loss streak: {e}")

        return True, "OK"

    def compute_quarter_kelly_stake(self, edge: float, price: float, deployable_cash: float) -> float:
        """Compute quarter-Kelly fraction stake bounded by [1.0, max_stake_usd] and deployable cash."""
        if edge <= 0 or not 0.01 <= price <= 0.99:
            return 0.0
        if deployable_cash < 1.0:
            return 0.0
        b = (1.0 - price) / price
        if b <= 0:
            return 0.0
        p = max(0.01, min(0.99, price + edge))
        kelly_fraction = (p * (b + 1.0) - 1.0) / b
        if kelly_fraction <= 0:
            return 0.0

        starting_bankroll = self.engine.account.get("starting_bankroll_usd", 40.0)
        # Use 0.20 kelly fraction for high_winrate profile, else 0.25
        k_mult = 0.20 if getattr(self, "profile", "balanced") == "high_winrate" else 0.25
        quarter_kelly = k_mult * kelly_fraction
        stake = starting_bankroll * quarter_kelly
        stake = max(1.0, min(self.max_stake_usd, stake, deployable_cash))
        return round(stake, 2)

    async def fetch_binance_klines(
        self, session: aiohttp.ClientSession, symbol: str, limit: int = 40, start_time_ms: Optional[int] = None
    ) -> List[Dict[str, Any]]:
        """Fetch 1-minute klines from Binance public REST API."""
        url = f"{BINANCE_KLINE_URL}?symbol={symbol.upper()}&interval=1m&limit={int(limit)}"
        if start_time_ms is not None:
            url += f"&startTime={int(start_time_ms)}"
        try:
            async with session.get(url, timeout=5) as resp:
                if resp.status != 200:
                    return []
                data = await resp.json()
                klines = []
                for row in data:
                    klines.append({
                        "open_time": int(row[0]),
                        "open": float(row[1]),
                        "high": float(row[2]),
                        "low": float(row[3]),
                        "close": float(row[4]),
                        "volume": float(row[5]),
                    })
                return klines
        except Exception as e:
            logger.debug(f"Binance kline fetch error for {symbol}: {e}")
            return []

    async def fetch_clob_orderbook(self, session: aiohttp.ClientSession, token_id: str) -> Dict[str, List[Dict[str, float]]]:
        """Fetch public L2 orderbook from CLOB API."""
        url = f"{CLOB_BASE_URL}/book?token_id={token_id}"
        try:
            async with session.get(url, timeout=5) as resp:
                if resp.status != 200:
                    return {"bids": [], "asks": []}
                data = await resp.json()
                bids = normalize_orderbook_levels(data.get("bids", []))
                asks = normalize_orderbook_levels(data.get("asks", []))
                bids.sort(key=lambda x: x["price"], reverse=True)
                asks.sort(key=lambda x: x["price"])
                return {"bids": bids, "asks": asks}
        except Exception as e:
            logger.debug(f"CLOB orderbook error for {token_id}: {e}")
            return {"bids": [], "asks": []}

    async def _gather_limited(self, coros, limit: int = 8):
        """Run multiple coroutines with bounded concurrency."""
        sem = asyncio.Semaphore(limit)
        async def _run(c):
            async with sem:
                return await c
        return await asyncio.gather(*[_run(c) for c in coros], return_exceptions=True)

    async def _fetch_klines_limited(self, session, symbols, limit=8):
        """Fetch Binance klines for multiple symbols concurrently."""
        coros = [self.fetch_binance_klines(session, sym) for sym in symbols]
        return await self._gather_limited(coros, limit)

    async def _fetch_books_limited(self, session, token_ids, limit=8):
        """Fetch CLOB orderbooks for multiple token IDs concurrently."""
        coros = [self.fetch_clob_orderbook(session, tid) for tid in token_ids]
        return await self._gather_limited(coros, limit)

    async def evaluate_spot_bs_signals(
        self,
        session: aiohttp.ClientSession,
        now_ts: int,
        skip_reasons: Optional[Dict[str, int]] = None,
    ) -> List[Dict[str, Any]]:
        """Alpha Engine 1: Spot-to-Polymarket Black-Scholes for 5m/15m crypto up/down events.
        Enforces strict `high_winrate` profile (`spot_sniper_80`) vs balanced (`spot_bs`)."""
        signals = []
        slugs = build_crypto_updown_slugs(now_ts)

        binance_data = {}
        for asset in ("btc", "eth", "sol", "xrp"):
            symbol = f"{asset.upper()}USDT"
            klines = await self.fetch_binance_klines(session, symbol)
            if klines:
                closes = [k["close"] for k in klines]
                returns = [math.log(closes[i] / closes[i-1]) for i in range(1, len(closes)) if closes[i-1] > 0]
                vol = statistics.stdev(returns) * math.sqrt(365 * 24 * 60) if len(returns) > 5 else 0.6
                current_spot = closes[-1]
                binance_data[asset] = {"spot": current_spot, "vol": max(0.1, vol), "klines": klines}

        if not binance_data:
            return signals

        for slug in slugs:
            parts = slug.split("-")
            if len(parts) < 4:
                continue
            asset = parts[0]
            tf = parts[2]
            try:
                t_start = int(parts[3])
            except ValueError:
                continue

            period = 900 if tf == "15m" else 300
            seconds_left = (t_start + period) - now_ts
            if seconds_left < 30 or seconds_left > period - 10:
                continue

            if asset not in binance_data:
                continue

            spot_info = binance_data[asset]
            spot = spot_info["spot"]
            vol = spot_info["vol"]
            ann_vol = vol

            strike = match_exact_strike(spot_info["klines"], t_start)
            if strike is None:
                if now_ts >= t_start:
                    klines = await self.fetch_binance_klines(
                        session, f"{asset.upper()}USDT", limit=5, start_time_ms=t_start * 1000
                    )
                    strike = match_exact_strike(klines, t_start)
                if strike is None:
                    continue

            t_years = max(0.0001, seconds_left / (365.0 * 24.0 * 3600.0))
            fair_yes = black_scholes_binary_prob(spot, strike, vol, t_years)
            fair_no = 1.0 - fair_yes
            z_score = math.log(spot / max(0.0001, strike)) / (ann_vol * math.sqrt(t_years))
            bs_reason = (
                f"spot={spot:.2f} strike={strike:.2f} seconds_left={seconds_left} ann_vol={ann_vol:.3f} z={z_score:.2f}"
            )

            url = f"{GAMMA_BASE_URL}/events?slug={slug}"
            try:
                async with session.get(url, timeout=5) as resp:
                    if resp.status != 200:
                        continue
                    ev_data = await resp.json()
                    if not isinstance(ev_data, list) or not ev_data:
                        continue
                    markets = ev_data[0].get("markets", [])
                    for m in markets:
                        if not m.get("active") or m.get("closed"):
                            continue
                        market_id = str(m.get("id", ""))
                        question = m.get("question", slug)
                        clob_ids = parse_clob_token_ids(m.get("clobTokenIds"))
                        if not clob_ids or len(clob_ids) < 2:
                            continue
                        yes_token = clob_ids[0]
                        no_token = clob_ids[1]

                        yes_book = await self.fetch_clob_orderbook(session, yes_token)
                        no_book = flip_orderbook_for_no(yes_book)

                        yes_asks = yes_book.get("asks", [])
                        if yes_asks:
                            best_ask = yes_asks[0]["price"]
                            yes_bids = yes_book.get("bids", [])
                            spread = round(best_ask - yes_bids[0]["price"], 4) if yes_bids else 0.01

                            if self.profile == "high_winrate":
                                # Timeframe-aware window guard
                                if tf == "5m":
                                    in_window = 35 <= seconds_left <= 260
                                elif tf == "15m":
                                    in_window = 40 <= seconds_left <= 600
                                else:
                                    in_window = 40 <= seconds_left <= 210
                                if not in_window:
                                    if skip_reasons is not None:
                                        skip_reasons["spot_sniper:window_guard"] = skip_reasons.get("spot_sniper:window_guard", 0) + 1
                                    continue
                                if not (0.62 <= best_ask <= 0.92):
                                    if skip_reasons is not None:
                                        skip_reasons["spot_sniper:ask_out_of_range"] = skip_reasons.get("spot_sniper:ask_out_of_range", 0) + 1
                                    continue
                                if spread > 0.05:
                                    if skip_reasons is not None:
                                        skip_reasons["spot_sniper:spread_too_wide"] = skip_reasons.get("spot_sniper:spread_too_wide", 0) + 1
                                    continue
                                if fair_yes < 0.72 or abs(z_score) < 0.60:
                                    if skip_reasons is not None:
                                        skip_reasons["spot_sniper:fair_or_z_below_min"] = skip_reasons.get("spot_sniper:fair_or_z_below_min", 0) + 1
                                    continue

                                taker_fee = FeeCalculator.fee(1.0, best_ask, "crypto", is_maker=False) / max(1.0, best_ask)
                                net_edge = fair_yes - best_ask - taker_fee

                                # Hard max-edge guard (anti-mismatch filter)
                                if net_edge > 0.15:
                                    signals.append({
                                        "market_id": market_id,
                                        "question": question,
                                        "token_id": yes_token,
                                        "action": "HOLD",
                                        "fair_prob": fair_yes,
                                        "price": best_ask,
                                        "edge": net_edge,
                                        "strategy": "spot_sniper_80",
                                        "category": "crypto",
                                        "reason": f"oracle_mismatch_guard (edge {net_edge*100:.1f}% > 15%)",
                                    })
                                    if skip_reasons is not None:
                                        skip_reasons["spot_sniper:oracle_guard"] = skip_reasons.get("spot_sniper:oracle_guard", 0) + 1
                                    continue

                                if net_edge >= self.min_edge:
                                    signals.append({
                                        "market_id": market_id,
                                        "question": question,
                                        "token_id": yes_token,
                                        "action": "BUY_YES",
                                        "fair_prob": fair_yes,
                                        "price": best_ask,
                                        "edge": net_edge,
                                        "strategy": "spot_sniper_80",
                                        "category": "crypto",
                                        "reason": bs_reason,
                                    })
                            else:
                                # Balanced profile (legacy spot_bs)
                                if 0.05 <= best_ask <= 0.95 and spread <= 0.08:
                                    taker_fee = FeeCalculator.fee(1.0, best_ask, "crypto", is_maker=False) / max(1.0, best_ask)
                                    net_edge = fair_yes - best_ask - taker_fee
                                    if net_edge >= self.min_edge:
                                        signals.append({
                                            "market_id": market_id,
                                            "question": question,
                                            "token_id": yes_token,
                                            "action": "BUY_YES",
                                            "fair_prob": fair_yes,
                                            "price": best_ask,
                                            "edge": net_edge,
                                            "strategy": "spot_bs",
                                            "category": "crypto",
                                            "reason": bs_reason,
                                        })

                        no_asks = no_book.get("asks", [])
                        if no_asks:
                            best_ask_no = no_asks[0]["price"]
                            no_bids = no_book.get("bids", [])
                            spread_no = round(best_ask_no - no_bids[0]["price"], 4) if no_bids else 0.01

                            if self.profile == "high_winrate":
                                # Timeframe-aware window guard
                                if tf == "5m":
                                    in_window = 35 <= seconds_left <= 260
                                elif tf == "15m":
                                    in_window = 40 <= seconds_left <= 600
                                else:
                                    in_window = 40 <= seconds_left <= 210
                                if not in_window:
                                    if skip_reasons is not None:
                                        skip_reasons["spot_sniper:window_guard"] = skip_reasons.get("spot_sniper:window_guard", 0) + 1
                                    continue
                                if not (0.62 <= best_ask_no <= 0.92):
                                    if skip_reasons is not None:
                                        skip_reasons["spot_sniper:ask_out_of_range"] = skip_reasons.get("spot_sniper:ask_out_of_range", 0) + 1
                                    continue
                                if spread_no > 0.04:
                                    if skip_reasons is not None:
                                        skip_reasons["spot_sniper:spread_too_wide"] = skip_reasons.get("spot_sniper:spread_too_wide", 0) + 1
                                    continue
                                if fair_no < 0.85 or abs(z_score) < 1.15:
                                    if skip_reasons is not None:
                                        skip_reasons["spot_sniper:fair_or_z_below_min"] = skip_reasons.get("spot_sniper:fair_or_z_below_min", 0) + 1
                                    continue

                                taker_fee_no = FeeCalculator.fee(1.0, best_ask_no, "crypto", is_maker=False) / max(1.0, best_ask_no)
                                net_edge_no = fair_no - best_ask_no - taker_fee_no

                                if net_edge_no > 0.12:
                                    signals.append({
                                        "market_id": market_id,
                                        "question": question,
                                        "token_id": yes_token,
                                        "action": "HOLD",
                                        "fair_prob": fair_no,
                                        "price": best_ask_no,
                                        "edge": net_edge_no,
                                        "strategy": "spot_sniper_80",
                                        "category": "crypto",
                                        "reason": f"oracle_mismatch_guard (edge {net_edge_no*100:.1f}% > 12%)",
                                    })
                                    if skip_reasons is not None:
                                        skip_reasons["spot_sniper:oracle_guard"] = skip_reasons.get("spot_sniper:oracle_guard", 0) + 1
                                    continue

                                if net_edge_no >= self.min_edge:
                                    signals.append({
                                        "market_id": market_id,
                                        "question": question,
                                        "token_id": yes_token,
                                        "action": "BUY_NO",
                                        "fair_prob": fair_no,
                                        "price": best_ask_no,
                                        "edge": net_edge_no,
                                        "strategy": "spot_sniper_80",
                                        "category": "crypto",
                                        "reason": bs_reason,
                                    })
                            else:
                                if 0.05 <= best_ask_no <= 0.95 and spread_no <= 0.08:
                                    taker_fee_no = FeeCalculator.fee(1.0, best_ask_no, "crypto", is_maker=False) / max(1.0, best_ask_no)
                                    net_edge_no = fair_no - best_ask_no - taker_fee_no
                                    if net_edge_no >= self.min_edge:
                                        signals.append({
                                            "market_id": market_id,
                                            "question": question,
                                            "token_id": yes_token,
                                            "action": "BUY_NO",
                                            "fair_prob": fair_no,
                                            "price": best_ask_no,
                                            "edge": net_edge_no,
                                            "strategy": "spot_bs",
                                            "category": "crypto",
                                            "reason": bs_reason,
                                        })
            except Exception as e:
                logger.debug(f"Error evaluating slug {slug}: {e}")

        return signals

    async def evaluate_l2_imbalance_signals(
        self,
        session: aiohttp.ClientSession,
    ) -> List[Dict[str, Any]]:
        """Alpha Engine 2: L2 Orderbook Imbalance & Microprice Skew for non-crypto liquid markets."""
        signals = []
        url = f"{GAMMA_BASE_URL}/markets?active=true&closed=false&order=volume24hr&ascending=false&limit=15"
        try:
            async with session.get(url, timeout=5) as resp:
                if resp.status != 200:
                    return signals
                markets = await resp.json()
                if not isinstance(markets, list):
                    return markets.get("data", []) if isinstance(markets, dict) else []

                for m in markets:
                    category = str(m.get("category", "politics")).lower()
                    if category == "crypto":
                        continue
                    market_id = str(m.get("id", ""))
                    question = m.get("question", "")
                    clob_ids = parse_clob_token_ids(m.get("clobTokenIds"))
                    if not clob_ids or len(clob_ids) < 2:
                        continue
                    yes_token = clob_ids[0]
                    no_token = clob_ids[1]

                    yes_book = await self.fetch_clob_orderbook(session, yes_token)
                    bids = yes_book.get("bids", [])
                    asks = yes_book.get("asks", [])
                    if not bids or not asks:
                        continue

                    best_bid = bids[0]["price"]
                    best_ask = asks[0]["price"]
                    spread = round(best_ask - best_bid, 4)
                    if not (0.12 <= best_ask <= 0.88) or spread > 0.03:
                        continue

                    top5_bid_notional = sum(b["price"] * b["size"] for b in bids[:5])
                    top5_ask_notional = sum(a["price"] * a["size"] for a in asks[:5])
                    total_notional = top5_bid_notional + top5_ask_notional
                    if total_notional < 150.0:
                        continue

                    imbalance = (top5_bid_notional - top5_ask_notional) / total_notional
                    bid_sz = bids[0]["size"]
                    ask_sz = asks[0]["size"]
                    microprice = (best_bid * ask_sz + best_ask * bid_sz) / max(0.0001, bid_sz + ask_sz)

                    fair_prob = microprice
                    if imbalance >= 0.65:
                        taker_fee = FeeCalculator.fee(1.0, best_ask, category, is_maker=False) / max(1.0, best_ask)
                        net_edge = fair_prob - best_ask - taker_fee
                        if net_edge >= self.min_edge:
                            signals.append({
                                "market_id": market_id,
                                "question": question,
                                "token_id": yes_token,
                                "action": "BUY_YES",
                                "fair_prob": fair_prob,
                                "price": best_ask,
                                "edge": net_edge,
                                "strategy": "l2_imbalance",
                                "category": category,
                            })
                    elif imbalance <= -0.65:
                        fair_no = 1.0 - fair_prob
                        no_book = flip_orderbook_for_no(yes_book)
                        no_asks = no_book.get("asks", [])
                        if no_asks:
                            best_ask_no = no_asks[0]["price"]
                            taker_fee_no = FeeCalculator.fee(1.0, best_ask_no, category, is_maker=False) / max(1.0, best_ask_no)
                            net_edge_no = fair_no - best_ask_no - taker_fee_no
                            if net_edge_no >= self.min_edge:
                                signals.append({
                                    "market_id": market_id,
                                    "question": question,
                                    "token_id": no_token,
                                    "action": "BUY_NO",
                                    "fair_prob": fair_no,
                                    "price": best_ask_no,
                                    "edge": net_edge_no,
                                    "strategy": "l2_imbalance",
                                    "category": category,
                                })
        except Exception as e:
            logger.debug(f"Error in l2_imbalance evaluation: {e}")
            print(f"L2 ERROR: {e}")

        return signals

    async def _resolve_token_id(self, session: aiohttp.ClientSession, market_id: str, fetched_books: Dict[str, Dict]) -> Optional[str]:
        """Resolve YES clob token_id for an open position from cache, or Gamma /markets/{id} fallback. None => skip safely."""
        if market_id in self._token_id_cache:
            return self._token_id_cache[market_id]
        try:
            async with session.get(f"{GAMMA_BASE_URL}/markets/{market_id}", timeout=5) as resp:
                if resp.status != 200:
                    return None
                m = await resp.json()
                if not isinstance(m, dict):
                    return None
                clob_ids = parse_clob_token_ids(m.get("clobTokenIds"))
                if not clob_ids:
                    return None
                token_id = clob_ids[0]
                self._token_id_cache[market_id] = token_id
                return token_id
        except Exception as e:
            logger.debug(f"Gamma token_id fallback error for {market_id}: {e}")
            return None

    def check_parity_arb(self, yes_ask: float, no_ask: float, fee: float = 0.005) -> Dict[str, Any]:
        """Detect parity arbitrage when yes_ask + no_ask + fees <= 0.985."""
        total_cost = yes_ask + no_ask + fee
        if total_cost <= 0.985:
            return {"action": "PARITY_ARB", "edge": round(1.0 - total_cost, 4), "strategy": "parity_arb"}
        return {"action": "HOLD", "edge": 0.0, "strategy": "parity_arb"}

    @staticmethod
    def _parse_end_ts(market: Dict[str, Any]) -> Optional[int]:
        """Parse Gamma endDate / endDateIso into a unix epoch int. None when missing/unparseable."""
        raw = market.get("endDateIso") or market.get("endDate")
        if raw is None or raw == "":
            return None
        if isinstance(raw, (int, float)):
            return int(raw) if raw > 0 else None
        s = str(raw).strip()
        try:
            d = datetime.fromisoformat(s.replace("Z", "+00:00"))
            if d.tzinfo is None:
                d = d.replace(tzinfo=timezone.utc)
            return int(d.timestamp())
        except (ValueError, TypeError):
            pass
        try:
            return int(float(s))
        except (ValueError, TypeError):
            return None

    def evaluate_event_bond_80(
        self, market: Dict[str, Any], orderbook: Optional[Dict[str, List[Dict[str, float]]]], now_ts: int
    ) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        """Evaluate event_bond_80 for an event_yesno market.

        Returns (signal, skip_reason). Exactly one is non-None:
        signal is a dict when an entry meets all guards; skip_reason is a
        short explicit reason (missing_end_date / end_gt_24h / end_lt_5m /
        thin_liquid / ask_out_of_range / edge_below_min / edge_above_max).
        """
        end_ts = self._parse_end_ts(market)
        if end_ts is None:
            return None, "missing_end_date"
        seconds_left = end_ts - now_ts
        if seconds_left > 172800:  # 48 hours
            return None, "end_gt_48h"
        if seconds_left < 300:
            return None, "end_lt_5m"

        bids = (orderbook or {}).get("bids", []) if orderbook else []
        asks = (orderbook or {}).get("asks", []) if orderbook else []
        if not bids or not asks:
            return None, "thin_liquid"
        top5_notional = sum(b["price"] * b["size"] for b in bids[:5]) + sum(a["price"] * a["size"] for a in asks[:5])
        if top5_notional < 200.0:
            return None, "thin_liquid"
        volume24hr = float(market.get("volume24hr") or 0.0)
        if volume24hr < 15000.0:
            return None, "thin_liquid"
        best_bid = float(bids[0]["price"])
        best_ask = float(asks[0]["price"])
        spread = round(best_ask - best_bid, 4)
        if spread > 0.03:
            return None, "spread_too_wide"

        bid_notional = sum(b["price"] * b["size"] for b in bids[:5])
        ask_notional = sum(a["price"] * a["size"] for a in asks[:5])
        total_notional = bid_notional + ask_notional
        imbalance = (bid_notional - ask_notional) / total_notional if total_notional > 0 else 0.0

        bid_sz = float(bids[0]["size"])
        ask_sz = float(asks[0]["size"])
        microprice = (best_bid * ask_sz + best_ask * bid_sz) / max(1e-6, bid_sz + ask_sz)
        fair_prob = min(0.97, microprice + 0.04 * abs(imbalance))

        no_book = flip_orderbook_for_no({"bids": bids, "asks": asks})
        no_asks = no_book.get("asks", [])
        no_ask = float(no_asks[0]["price"]) if no_asks else None

        side = None
        entry_price = None
        action = None
        token_id = market.get("clobTokenIds", [None, None])[0]
        if 0.82 <= best_ask <= 0.94 and imbalance >= 0.25:
            side = "YES"
            action = "BUY_YES"
            entry_price = best_ask
        elif no_ask is not None and 0.82 <= no_ask <= 0.94 and imbalance <= -0.25:
            side = "NO"
            action = "BUY_NO"
            entry_price = no_ask

        if action is None:
            return None, "ask_out_of_range"

        cat = "politics" if str(market.get("domain", "")) != "crypto_updown" else "crypto"
        taker_fee = FeeCalculator.fee(1.0, entry_price, cat, is_maker=False) / max(1e-6, entry_price)
        net_edge = fair_prob - entry_price - taker_fee
        if net_edge < self.min_edge or net_edge > 0.12:
            return None, "edge_out_of_range"

        signal = {
            "market_id": str(market.get("id", "")),
            "question": str(market.get("question", market.get("id", ""))),
            "token_id": token_id,
            "action": action,
            "fair_prob": fair_prob,
            "price": entry_price,
            "edge": net_edge,
            "strategy": "event_bond_80",
            "category": cat,
            "reason": f"event_bond_80 imbalance={imbalance:.2f}",
        }
        return signal, None

    async def manage_open_positions_and_trailing_tp(
        self, session: aiohttp.ClientSession, fetched_books: Optional[Dict[str, Dict]] = None
    ) -> None:
        """Manage open positions: trailing TP (+12% peak, 5% pullback) + hard TP/SL.
        Positions never store token_id; resolve via _token_id_cache / Gamma fallback, skip safely when missing."""
        fetched_books = fetched_books if fetched_books is not None else {}

        for pos in list(self.engine.open_positions.values()):
            market_id = pos["market_id"]
            entry_price = float(pos["entry_price"])

            token_id = await self._resolve_token_id(session, market_id, fetched_books)
            if not token_id:
                logger.debug(f"Skipping position {market_id}: no token_id resolvable")
                continue

            if market_id in fetched_books:
                book = fetched_books[market_id]
            else:
                book = await self.fetch_clob_orderbook(session, token_id)
                fetched_books[market_id] = book

            bids = book.get("bids", [])
            asks = book.get("asks", [])
            if not bids:
                continue

            # Exitable bid for YES is best YES bid; for NO it is (1 - best YES ask)
            if pos.get("side") == "NO":
                if not asks:
                    continue
                current_bid = round(max(0.0001, 1.0 - asks[0]["price"]), 4)
            else:
                current_bid = bids[0]["price"]

            strat_id = pos.get("strategy_id")
            if strat_id == "spot_sniper_80":
                # Do not stop out on bid noise; exit early only on prob reversal (< 0.62) or profit lock (>= 0.97)
                fair_prob = float(pos.get("fair_prob", 0.85))
                if fair_prob < 0.55:
                    self.engine.close_position(
                        market_id=market_id,
                        exit_price=current_bid,
                        action="SELL_EXIT",
                        reason="prob_reversal_stop",
                    )
                    self.peak_bids.pop(market_id, None)
                    continue
                elif current_bid >= 0.97:
                    self.engine.close_position(
                        market_id=market_id,
                        exit_price=current_bid,
                        action="SELL_EXIT",
                        reason="sniper_profit_lock",
                    )
                    self.peak_bids.pop(market_id, None)
                    continue
                else:
                    continue  # Hold to settlement
            elif strat_id == "event_bond_80":
                if current_bid < 0.70:
                    self.engine.close_position(
                        market_id=market_id,
                        exit_price=current_bid,
                        action="SELL_EXIT",
                        reason="bond_reversal_stop",
                    )
                    self.peak_bids.pop(market_id, None)
                    continue
                elif current_bid >= 0.98:
                    self.engine.close_position(
                        market_id=market_id,
                        exit_price=current_bid,
                        action="SELL_EXIT",
                        reason="bond_profit_lock",
                    )
                    self.peak_bids.pop(market_id, None)
                    continue
                else:
                    continue

            peak = self.peak_bids.get(market_id, entry_price)
            if current_bid > peak:
                peak = current_bid
                self.peak_bids[market_id] = peak

            gain_pct = (current_bid - entry_price) / max(0.0001, entry_price)
            pullback_from_peak = (peak - current_bid) / max(0.0001, peak)

            if gain_pct >= 0.12 and pullback_from_peak >= 0.05 and current_bid > entry_price:
                self.engine.close_position(
                    market_id=market_id,
                    exit_price=current_bid,
                    action="SELL_EXIT",
                    reason="trailing_take_profit",
                )
                self.peak_bids.pop(market_id, None)
                continue

            # Hard TP/SL via engine (needs a live book)
            if bids or asks:
                self.engine.mark_and_check_exits(market_id, book)

    async def run_cycle(self, limit: int = 10) -> Dict[str, Any]:
        """Execute one complete trading cycle."""
        now_ts = int(time.time())
        connector = aiohttp.TCPConnector(resolver=aiohttp.ThreadedResolver())

        async with aiohttp.ClientSession(connector=connector) as session:
            await self.engine._check_open_position_resolutions(session)
            risk_ok, risk_reason = self.check_risk_gates()

            # Initialize scan telemetry
            scan_stats = {
                "markets_fetched": 0,
                "crypto_markets": 0,
                "event_markets": 0,
                "books_ok": 0,
                "binance_assets_ok": 0,
                "skip_reasons": {},
            }

            signals = []
            if risk_ok:
                spot_signals = await self.evaluate_spot_bs_signals(session, now_ts, skip_reasons=scan_stats["skip_reasons"])
                l2_signals = await self.evaluate_l2_imbalance_signals(session)
                signals = spot_signals + l2_signals

            try:
                markets = await self.engine._fetch_active_markets(session, limit=limit)
            except Exception as e:
                logger.debug(f"Market scan fetch error: {e}")
                markets = []
            scan_stats["markets_fetched"] = len(markets)
            for m in markets:
                if str(m.get("domain", "")) == "crypto_updown":
                    scan_stats["crypto_markets"] += 1
                else:
                    scan_stats["event_markets"] += 1
            binance_ok = 0
            for asset in ("btc", "eth", "sol", "xrp"):
                try:
                    klines = await self.fetch_binance_klines(session, f"{asset.upper()}USDT")
                except Exception:
                    klines = []
                if klines:
                    binance_ok += 1
            scan_stats["binance_assets_ok"] = binance_ok

            # Concurrently fetch CLOB orderbooks for all market first tokens
            token_ids_raw = []
            for m in markets:
                tids = m.get("clobTokenIds") or []
                if tids:
                    token_ids_raw.append(str(tids[0]))
                else:
                    token_ids_raw.append("")
            # Remove duplicates while preserving order (fetch unique token ids only)
            seen = set()
            unique_token_ids = []
            for tid in token_ids_raw:
                if tid and tid not in seen:
                    seen.add(tid)
                    unique_token_ids.append(tid)

            books_gathered = await self._fetch_books_limited(session, unique_token_ids, limit=8)
            # Map gathered book back to market index: create lookup dict
            book_lookup = {}
            for i, tid in enumerate(unique_token_ids):
                if i < len(books_gathered):
                    book_lookup[tid] = books_gathered[i]

            # Sequential fetch fallbacks for any missing
            missing_books: Dict[str, Dict[str, List[Dict[str, float]]]] = {}
            for m in markets:
                mid = str(m.get("id", ""))
                tokens = m.get("clobTokenIds") or []
                if not mid or not tokens:
                    continue
                tid = str(tokens[0])
                if tid not in book_lookup:
                    missing_books[tid] = await self.fetch_clob_orderbook(session, tid)
                    book_lookup[tid] = missing_books[tid]

            sig_by_market: Dict[str, Dict[str, Any]] = {}
            for s in signals:
                sig_by_market.setdefault(str(s.get("market_id", "")), s)

            for m in markets:
                mid = str(m.get("id", ""))
                tokens = m.get("clobTokenIds") or []
                if not mid or not tokens:
                    scan_stats["skip_reasons"]["no_clob_token_ids"] = scan_stats["skip_reasons"].get("no_clob_token_ids", 0) + 1
                    continue
                book = book_lookup.get(str(tokens[0]))
                if book is None or isinstance(book, Exception):
                    book = {"bids": [], "asks": []}
                if not book.get("bids") or not book.get("asks"):
                    scan_stats["skip_reasons"]["no_valid_orderbook"] = scan_stats["skip_reasons"].get("no_valid_orderbook", 0) + 1
                    continue
                best_bid = float(book["bids"][0]["price"])
                best_ask = float(book["asks"][0]["price"])

                sig = sig_by_market.get(mid)
                if sig is not None and sig.get("action") in ("BUY_YES", "BUY_NO"):
                    ai_fair_prob = sig.get("fair_prob")
                    ai_action = str(sig["action"])
                    ai_summary = str(sig.get("reason", sig.get("strategy", "")))
                else:
                    ai_fair_prob = None
                    ai_action = "HOLD"
                    ai_summary = "no_strategy_signal"

                # Evaluate event_bond_80 for non-crypto event_yesno markets (high_winrate profile)
                domain = str(m.get("domain", ""))
                if domain == "event_yesno" and self.profile == "high_winrate":
                    ev_sig, ev_reason = self.evaluate_event_bond_80(m, book, now_ts)
                    if ev_reason is not None:
                        # Exact skip reason recorded in scan_stats["skip_reasons"]
                        scan_stats["skip_reasons"][ev_reason] = scan_stats["skip_reasons"].get(ev_reason, 0) + 1
                        ai_summary = ev_reason
                        ai_fair_prob = None
                        ai_action = "HOLD"
                    elif ev_sig is not None:
                        signals.append(ev_sig)
                        sig_by_market.setdefault(mid, ev_sig)
                        ai_fair_prob = ev_sig.get("fair_prob")
                        ai_action = str(ev_sig.get("action", "HOLD"))
                        ai_summary = str(ev_sig.get("reason", ev_sig.get("strategy", "")))

                # Parity arb: markets with both YES and NO token ids
                if len(tokens) >= 2:
                    no_book = flip_orderbook_for_no(book)
                    no_asks = no_book.get("asks", [])
                    if no_asks:
                        no_ask = float(no_asks[0]["price"])
                        par = self.check_parity_arb(best_ask, no_ask, 0.005)
                        if par.get("action") == "PARITY_ARB":
                            signals.append({
                                "market_id": mid,
                                "question": str(m.get("question", mid)),
                                "token_id": str(tokens[0]),
                                "action": "PARITY_ARB",
                                "fair_prob": None,
                                "price": best_ask,
                                "edge": par.get("edge", 0.0),
                                "strategy": "parity_arb",
                                "category": domain,
                                "reason": "parity_arb yes_ask+no_ask+fees <= 0.985",
                            })

                try:
                    self.engine._save_market_snapshot(
                        market_id=mid,
                        question=str(m.get("question", mid)),
                        domain=domain,
                        best_bid=best_bid,
                        best_ask=best_ask,
                        volume=float(m.get("volume24hr") or 0.0),
                        liquidity=float(m.get("liquidity") or 0.0),
                        ai_fair_prob=ai_fair_prob,
                        ai_action=ai_action,
                        ai_summary=ai_summary,
                    )
                    scan_stats["books_ok"] += 1
                except Exception as e:
                    logger.debug(f"Snapshot save error for {mid}: {e}")

            fetched_books: Dict[str, Dict] = {}
            await self.manage_open_positions_and_trailing_tp(session, fetched_books)

            cycle_trades = []
            if risk_ok and signals:
                open_pos_count = len(self.engine.open_positions)
                dash = self.engine.get_dashboard_state()
                deployable_cash = dash.get("account", {}).get("cash_usd", 40.0)

                for sig in signals:
                    if open_pos_count >= self.max_open_positions or deployable_cash < 1.0:
                        break

                    stake = self.compute_quarter_kelly_stake(
                        edge=sig["edge"],
                        price=sig["price"],
                        deployable_cash=deployable_cash,
                    )
                    if stake < 1.0:
                        continue

                    shares = round(stake / max(0.01, sig["price"]), 2)
                    if shares <= 0:
                        continue

                    # Fetch live orderbook to pass to engine.open_position
                    book = await self.fetch_clob_orderbook(session, sig["token_id"])
                    if not book["bids"] or not book["asks"]:
                        continue

                    trade_result = self.engine.open_position(
                        market_id=sig["market_id"],
                        question=sig["question"],
                        domain=sig["category"],
                        side=sig["action"],
                        orderbook=book,
                        strategy_id=sig["strategy"],
                        stake_usd=stake,
                        reason=f"Strategy: {sig['strategy']} | Edge: {sig['edge']:.3f}",
                    )
                    if trade_result:
                        trade_id = trade_result.get("trade_id", "tr_unknown")
                        cycle_trades.append({
                            "trade_id": trade_id,
                            "market_id": sig["market_id"],
                            "action": sig["action"],
                            "stake": stake,
                            "price": sig["price"],
                            "strategy": sig["strategy"],
                        })
                        open_pos_count += 1
                        deployable_cash -= stake

        state = self.engine.get_dashboard_state()
        state["risk_status"] = {"ok": risk_ok, "reason": risk_reason}
        state["signals"] = signals
        state["cycle_trades"] = cycle_trades
        state["scan_stats"] = scan_stats
        # Top 8 evaluated diagnostics for TUI Live Quant Signals panel
        evaluated = []
        for s in (signals or [])[:8]:
            entry = {
                "strategy": s.get("strategy", ""),
                "fair_pct": round(float(s.get("fair_prob", 0) or 0) * 100.0, 1),
                "ask": round(float(s.get("price", 0) or 0), 4),
                "edge_pct": round(float(s.get("edge", 0) or 0) * 100.0, 1),
                "action": s.get("action", "HOLD"),
                "question": str(s.get("question", ""))[:24],
                "reason": str(s.get("reason", ""))[:22],
            }
            evaluated.append(entry)
        # Fill remaining rows with HOLD diagnostics for empty slots
        while len(evaluated) < 8:
            evaluated.append({
                "strategy": "-", "fair_pct": 0.0, "ask": 0.0, "edge_pct": 0.0,
                "action": "HOLD", "question": "(no eval)", "reason": "-",
            })
        state["evaluated_markets"] = evaluated
        return state
