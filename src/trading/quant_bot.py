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

        # 2. Loss Streak Cooldown (last 3 closed trades consecutive losses within 900s)
        try:
            conn = sqlite3.connect(self.engine.db_path)
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT net_pnl_usd, ts_utc FROM sim_trades WHERE action IN ('SETTLE_LOSS', 'SELL_EXIT') ORDER BY ts_utc DESC LIMIT 3"
            ).fetchall()
            conn.close()

            if len(rows) >= 3:
                all_losses = all(float(r["net_pnl_usd"]) < 0 for r in rows)
                if all_losses:
                    t_vals = [datetime.fromisoformat(r["ts_utc"].replace("Z", "+00:00")).timestamp() for r in rows if r["ts_utc"]]
                    if t_vals and (max(t_vals) - min(t_vals) <= 900):
                        return False, "LOSS_STREAK_COOLDOWN: 3 consecutive losses within 15 minutes"
        except Exception as e:
            logger.debug(f"Error checking loss streak: {e}")

        return True, "OK"

    def compute_quarter_kelly_stake(self, edge: float, price: float, deployable_cash: float) -> float:
        """Compute quarter-Kelly fraction stake bounded by [1.0, max_stake_usd] and deployable cash."""
        if edge <= 0 or not 0.01 <= price <= 0.99:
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

    async def evaluate_spot_bs_signals(
        self,
        session: aiohttp.ClientSession,
        now_ts: int,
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
                                # Strict spot_sniper_80 rules
                                if not (45 <= seconds_left <= 180):
                                    continue
                                if not (0.72 <= best_ask <= 0.92):
                                    continue
                                if spread > 0.04:
                                    continue
                                if fair_yes < 0.85 or abs(z_score) < 1.15:
                                    continue

                                taker_fee = FeeCalculator.fee(1.0, best_ask, "crypto", is_maker=False) / max(1.0, best_ask)
                                net_edge = fair_yes - best_ask - taker_fee

                                # Hard max-edge guard (anti-mismatch filter)
                                if net_edge > 0.12:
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
                                        "reason": f"oracle_mismatch_guard (edge {net_edge*100:.1f}% > 12%)",
                                    })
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
                                if not (45 <= seconds_left <= 180):
                                    continue
                                if not (0.72 <= best_ask_no <= 0.92):
                                    continue
                                if spread_no > 0.04:
                                    continue
                                if fair_no < 0.85 or abs(z_score) < 1.15:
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
                if fair_prob < 0.62:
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

            signals = []
            if risk_ok:
                spot_signals = await self.evaluate_spot_bs_signals(session, now_ts)
                l2_signals = await self.evaluate_l2_imbalance_signals(session)
                signals = spot_signals + l2_signals

            # Market scan: fetch active markets, save a snapshot for every
            # market with a valid CLOB orderbook, collect scan telemetry.
            scan_stats = {
                "markets_fetched": 0,
                "crypto_markets": 0,
                "event_markets": 0,
                "books_ok": 0,
                "binance_assets_ok": 0,
                "skip_reasons": {},
            }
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

            sig_by_market: Dict[str, Dict[str, Any]] = {}
            for s in signals:
                sig_by_market.setdefault(str(s.get("market_id", "")), s)

            for m in markets:
                mid = str(m.get("id", ""))
                tokens = m.get("clobTokenIds") or []
                if not mid or not tokens:
                    scan_stats["skip_reasons"]["no_clob_token_ids"] = scan_stats["skip_reasons"].get("no_clob_token_ids", 0) + 1
                    continue
                try:
                    book = await self.fetch_clob_orderbook(session, str(tokens[0]))
                except Exception:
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
                try:
                    self.engine._save_market_snapshot(
                        market_id=mid,
                        question=str(m.get("question", mid)),
                        domain=str(m.get("domain", "")),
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
        return state
