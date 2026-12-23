"""
Priority Strategy Families (`src/trading/strategy_families.py`)
- ProbabilityValueStrategy (domain: "event_yesno")
- OrderFlowMomentumStrategy (domain: "crypto_updown")
- MarketMakingStrategy (domain: "both")
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Optional

from src.trading.strategies import BaseStrategy, MarketSnapshot, Signal, Action
from src.trading.fees import FeeCalculator

logger = logging.getLogger(__name__)


class ProbabilityValueStrategy(BaseStrategy):
    """
    Evaluates event YES/NO markets by comparing model fair probability with orderbook Ask.
    Computes net EV after taker fee, spread, slippage, and uncertainty penalty.
    Only signals when net_ev > min_safety_margin.
    Domain: "event_yesno"
    """
    name = "probability_value"

    def __init__(self, min_safety_margin: float = 0.03):
        self.min_safety_margin = min_safety_margin

    def generate_signal(self, snapshot: MarketSnapshot) -> Signal:
        fair_prob = snapshot.metadata.get("fair_probability")
        uncertainty = snapshot.metadata.get("model_uncertainty", 0.05)
        ask = snapshot.metadata.get("ask_price", snapshot.current_price)

        if fair_prob is None:
            return self._hold(snapshot, "probability_value rejected: missing fair_probability")

        category = snapshot.metadata.get("category", "politics")
        fee = FeeCalculator.fee(1.0, ask, category=category, is_maker=False)
        slippage = ask * 0.0025  # 25 bps slippage
        effective_cost = ask + fee + slippage

        adjusted_fair_prob = fair_prob - uncertainty
        net_ev = adjusted_fair_prob - effective_cost

        if net_ev > self.min_safety_margin:
            confidence = min(1.0, 0.6 + net_ev * 2)
            return Signal(
                action=Action.BUY,
                confidence=confidence,
                reason=f"probability_value triggered: net_ev {net_ev:.4f} > safety_margin {self.min_safety_margin}",
                market_id=snapshot.market_id,
                price=ask,
                metadata={"net_ev": net_ev, "fair_prob": fair_prob, "effective_cost": effective_cost}
            )

        return self._hold(snapshot, f"probability_value rejected: net_ev {net_ev:.4f} <= safety_margin {self.min_safety_margin}")


class OrderFlowMomentumStrategy(BaseStrategy):
    """
    Evaluates crypto up/down markets using top-of-book bid/ask depth imbalance,
    spread tightness, trade flow direction, and bid uptick momentum.
    Rejects flat or wide-spread books.
    Domain: "crypto_updown"
    """
    name = "order_flow_momentum"

    def __init__(self, max_spread: float = 0.04, min_imbalance: float = 1.5):
        self.max_spread = max_spread
        self.min_imbalance = min_imbalance

    def generate_signal(self, snapshot: MarketSnapshot) -> Signal:
        orderbook = snapshot.metadata.get("orderbook")
        if not orderbook:
            return self._hold(snapshot, "order_flow_momentum rejected: missing orderbook")

        bids = orderbook.get("bids", [])
        asks = orderbook.get("asks", [])
        if not bids or not asks:
            return self._hold(snapshot, "order_flow_momentum rejected: empty bids or asks")

        best_bid = float(bids[0]["price"])
        best_ask = float(asks[0]["price"])
        spread = best_ask - best_bid

        if spread > self.max_spread:
            return self._hold(snapshot, f"order_flow_momentum rejected: spread {spread:.4f} > max_spread {self.max_spread}")
        if best_ask < 0.15 or best_ask > 0.85:
            return self._hold(snapshot, f"order_flow_momentum rejected: extreme binary price {best_ask:.3f}")

        # Compute depth-weighted imbalance from top-of-book L2 levels
        bid_depth = sum(float(b.get("size", b.get("amount", b.get("volume", 1.0)))) for b in bids[:3])
        ask_depth = sum(float(a.get("size", a.get("amount", a.get("volume", 1.0)))) for a in asks[:3])
        imbalance = bid_depth / max(ask_depth, 1e-9)
        momentum_score = float(snapshot.metadata.get("bid_uptick_momentum", 0.0) or 0.0)
        signed_flow = float(snapshot.metadata.get("signed_trade_flow", 0.0) or 0.0)
        fair_prob = snapshot.metadata.get("fair_probability")

        # Causal Spot-vs-CLOB Black-Scholes fair-value edge when real spot feed is attached
        if fair_prob is not None:
            fp = float(fair_prob)
            fee_yes = FeeCalculator.fee(1.0, best_ask, category="crypto", is_maker=False)
            net_edge_yes = fp - (best_ask + fee_yes)
            no_ask = min(0.99, max(0.01, 1.0 - best_bid))
            fee_no = FeeCalculator.fee(1.0, no_ask, category="crypto", is_maker=False)
            net_edge_no = (1.0 - fp) - (no_ask + fee_no)

            if net_edge_yes >= 0.05 and (imbalance >= 1.0 or signed_flow >= 0.0 or momentum_score > 0):
                return Signal(
                    action=Action.BUY,
                    confidence=min(0.95, max(0.55, fp)),
                    reason=f"order_flow_momentum triggered: spot_edge_yes {net_edge_yes:+.3f}, fair={fp:.3f}, imb={imbalance:.2f}",
                    market_id=snapshot.market_id,
                    price=best_ask,
                    metadata={"imbalance": imbalance, "spread": spread, "momentum": momentum_score, "fair_prob": fp, "net_edge": net_edge_yes},
                )
            if net_edge_no >= 0.05 and (imbalance <= 1.0 or signed_flow <= 0.0 or momentum_score <= 0):
                return Signal(
                    action=Action.SELL,
                    confidence=min(0.95, max(0.55, 1.0 - fp)),
                    reason=f"order_flow_momentum triggered: spot_edge_no {net_edge_no:+.3f}, fair={fp:.3f}, imb={imbalance:.2f}",
                    market_id=snapshot.market_id,
                    price=best_bid,
                    metadata={"imbalance": imbalance, "spread": spread, "momentum": momentum_score, "fair_prob": fp, "net_edge": net_edge_no},
                )
            return self._hold(snapshot, f"order_flow_momentum rejected: spot edge too small (yes={net_edge_yes:+.3f}, no={net_edge_no:+.3f})")

        if imbalance >= self.min_imbalance and momentum_score > 0:
            confidence = min(0.95, 0.65 + (imbalance - self.min_imbalance) * 0.1)
            return Signal(
                action=Action.BUY,
                confidence=confidence,
                reason=f"order_flow_momentum triggered: imbalance {imbalance:.2f} >= {self.min_imbalance}, momentum {momentum_score}",
                market_id=snapshot.market_id,
                price=best_ask,
                metadata={"imbalance": imbalance, "spread": spread, "momentum": momentum_score}
            )

        return self._hold(snapshot, f"order_flow_momentum rejected: imbalance {imbalance:.2f} < {self.min_imbalance} or flat momentum")


class MarketMakingStrategy(BaseStrategy):
    """
    Generates passive maker quotes (is_maker=True) with inventory cap (max_inventory_usd),
    spread threshold, volatility/adverse-selection pause, and routing through PaperExecutionEngine.
    Domain: "both"
    """
    name = "market_making"

    def __init__(self, max_inventory_usd: float = 15.0, min_spread: float = 0.02,
                 skew_k: float = 0.05, c_vol: float = 0.02, c_tox: float = 0.01,
                 base_half_spread: float = 0.01):
        self.max_inventory_usd = max_inventory_usd
        self.min_spread = min_spread
        self.skew_k = skew_k
        self.c_vol = c_vol
        self.c_tox = c_tox
        self.base_half_spread = base_half_spread

    def generate_signal(self, snapshot: MarketSnapshot) -> Signal:
        current_inventory = snapshot.metadata.get("current_inventory_usd", 0.0)
        if current_inventory >= self.max_inventory_usd:
            return self._hold(snapshot, f"market_making rejected: inventory {current_inventory} >= max {self.max_inventory_usd}")

        volatility_paused = snapshot.metadata.get("volatility_halt", False)
        if volatility_paused:
            return self._hold(snapshot, "market_making rejected: volatility/adverse-selection pause active")

        orderbook = snapshot.metadata.get("orderbook")
        if not orderbook or not isinstance(orderbook, dict):
            return self._hold(snapshot, "market_making rejected: missing orderbook")

        bids = orderbook.get("bids", [])
        asks = orderbook.get("asks", [])
        if not bids or not asks:
            return self._hold(snapshot, "market_making rejected: empty orderbook side")

        best_bid = float(bids[0]["price"])
        best_ask = float(asks[0]["price"])
        spread = best_ask - best_bid

        if spread < self.min_spread:
            return self._hold(snapshot, f"market_making rejected: spread {spread:.4f} < min_spread {self.min_spread}")
        if best_bid <= 0.0 or best_ask <= 0.0 or best_ask <= best_bid:
            return self._hold(snapshot, "market_making rejected: invalid/crossed book prices")

        # Depth-weighted microprice from top-of-book L2 levels
        bid_size = float(bids[0].get("size", 0.0))
        ask_size = float(asks[0].get("size", 0.0))
        if bid_size > 0.0 and ask_size > 0.0:
            microprice = (best_bid * ask_size + best_ask * bid_size) / max(bid_size + ask_size, 1e-9)
        else:
            microprice = (best_bid + best_ask) / 2.0

        # Inventory skew
        net_inventory_ratio = current_inventory / max(current_inventory + 1000.0, 1e-9)
        reservation_price = microprice - self.skew_k * net_inventory_ratio

        # Dynamic half-spread from realized volatility and signed trade flow toxicity
        realized_vol = float(snapshot.metadata.get("realized_volatility", 0.0) or 0.0)
        signed_flow = float(snapshot.metadata.get("signed_trade_flow", 0.0) or 0.0)
        half_spread = self.base_half_spread + self.c_vol * realized_vol + self.c_tox * abs(signed_flow)

        # Validate book width not too wide & avoid binary adverse-selection tails
        if (best_ask - best_bid) > 0.5:
            return self._hold(snapshot, f"market_making rejected: book too wide ({spread:.4f})")
        if microprice < 0.18 or microprice > 0.82:
            return self._hold(snapshot, f"market_making rejected: binary tail microprice {microprice:.3f}")

        maker_bid_price = reservation_price + half_spread
        maker_ask_price = reservation_price - half_spread
        return Signal(
            action=Action.BUY,
            confidence=0.75,
            reason=f"market_making triggered: maker quote at {maker_bid_price:.3f}, microprice {microprice:.3f}, spread {spread:.3f}",
            market_id=snapshot.market_id,
            price=maker_bid_price,
            metadata={
                "is_maker": True,
                "post_only": True,
                "order_type": "limit",
                "maker_price": maker_bid_price,
                "reservation_price": reservation_price,
                "microprice": microprice,
                "half_spread": half_spread,
                "bid_depth": bid_size,
                "ask_depth": ask_size,
            }
        )
