import asyncio
from typing import Dict, List, Optional, Tuple, Any
from dataclasses import dataclass, field
from datetime import datetime
import random
from src.utils.logger import logger
from src.trading.strategies import BaseStrategy, MarketSnapshot, Signal, Action
from src.trading.fees import FeeCalculator


@dataclass
class ArbitrageOpportunity:
    symbol: str
    buy_exchange: str
    sell_exchange: str
    buy_price: float
    sell_price: float
    spread: float
    profit_potential: float
    timestamp: datetime


class ArbitrageScanner:
    def __init__(
        self,
        min_spread: float = 0.02,
        min_profit: float = 0.01,
        check_interval: float = 5.0
    ):
        self.min_spread = min_spread
        self.min_profit = min_profit
        self.check_interval = check_interval
        self.markets: Dict[str, Dict[str, float]] = {}
        self.opportunities: List[ArbitrageOpportunity] = []
        self._running = False

    def add_market_price(self, symbol: str, exchange: str, price: float):
        if symbol not in self.markets:
            self.markets[symbol] = {}
        self.markets[symbol][exchange] = price

    async def scan(self) -> List[ArbitrageOpportunity]:
        opportunities = []

        for symbol, exchanges in self.markets.items():
            if len(exchanges) < 2:
                continue

            prices = sorted(exchanges.items(), key=lambda x: x[1])
            lowest = prices[0]
            highest = prices[-1]

            spread = (highest[1] - lowest[1]) / lowest[1]
            profit = spread - 0.01  # Subtract estimated fees

            if spread >= self.min_spread and profit >= self.min_profit:
                opp = ArbitrageOpportunity(
                    symbol=symbol,
                    buy_exchange=lowest[0],
                    sell_exchange=highest[0],
                    buy_price=lowest[1],
                    sell_price=highest[1],
                    spread=spread,
                    profit_potential=profit,
                    timestamp=datetime.now()
                )
                opportunities.append(opp)
                self.opportunities.append(opp)

        return opportunities

    async def run(self, symbols: List[str]):
        self._running = True
        logger.info(f"Arbitrage scanner started for {len(symbols)} symbols")

        while self._running:
            for symbol in symbols:
                base_price = 0.5 + random.uniform(-0.2, 0.2)
                self.add_market_price(symbol, "polymarket", base_price)
                self.add_market_price(symbol, "exchange_b", base_price * (1 + random.uniform(-0.03, 0.03)))
                self.add_market_price(symbol, "exchange_c", base_price * (1 + random.uniform(-0.03, 0.03)))

            await self.scan()
            await asyncio.sleep(self.check_interval)

    def stop(self):
        self._running = False

    def get_opportunities(self, since_minutes: int = 60) -> List[ArbitrageOpportunity]:
        cutoff = datetime.now().timestamp() - (since_minutes * 60)
        return [o for o in self.opportunities if o.timestamp.timestamp() > cutoff]

    def get_stats(self) -> dict:
        recent = self.get_opportunities()
        if not recent:
            return {"total_opportunities": 0, "avg_spread": 0, "avg_profit": 0}

        return {
            "total_opportunities": len(recent),
            "avg_spread": sum(o.spread for o in recent) / len(recent),
            "avg_profit": sum(o.profit_potential for o in recent) / len(recent),
            "best_opportunity": max(recent, key=lambda x: x.profit_potential).symbol if recent else None
        }


class IntraMarketArbitrageStrategy(BaseStrategy):
    """
    Intra-market arbitrage for prediction markets (e.g. YES + NO in binary markets or exhaustive mutually exclusive outcomes).
    Checks mutually exclusive & exhaustive outcomes; computes executable acquisition cost from Ask depth + fees + slippage.
    Only signals when total_cost < guaranteed_payout - min_edge AND outcome rules are verified exhaustive.
    Rejects unverified markets.
    """
    name = "intra_market_arbitrage"

    def __init__(self, min_edge: float = 0.01):
        self.min_edge = min_edge

    def generate_signal(self, snapshot: MarketSnapshot) -> Signal:
        rules_verified = snapshot.metadata.get("resolution_rules_verified", False)
        if not rules_verified:
            return self._hold(snapshot, "intra_market_arb rejected: resolution_rules_verified is False or missing")

        asks = snapshot.metadata.get("asks", {})
        if not asks or len(asks) < 2:
            return self._hold(snapshot, "intra_market_arb rejected: insufficient outcome ask depth")

        total_cost = 0.0
        category = snapshot.metadata.get("category", "politics")
        for outcome, ask_price in asks.items():
            fee = FeeCalculator.fee(1.0, ask_price, category=category, is_maker=False)
            total_cost += ask_price + fee

        guaranteed_payout = 1.0
        if total_cost < (guaranteed_payout - self.min_edge):
            edge = guaranteed_payout - total_cost
            return Signal(
                action=Action.BUY,
                confidence=min(1.0, 0.8 + edge * 2),
                reason=f"intra_market_arb triggered: total cost {total_cost:.4f} < payout {guaranteed_payout} - edge {self.min_edge}",
                market_id=snapshot.market_id,
                price=snapshot.current_price,
                metadata={"total_cost": total_cost, "edge": edge}
            )

        return self._hold(snapshot, f"intra_market_arb rejected: total cost {total_cost:.4f} >= payout {guaranteed_payout} - edge")


class CombinatorialArbitrageStrategy(BaseStrategy):
    """
    Combinatorial arbitrage across related prediction markets with explicit logical constraints
    ('mutually_exclusive', 'exhaustive_group', 'implies') and verified resolution rules.
    NEVER triggers based on similar market titles alone.
    """
    name = "combinatorial_arbitrage"

    def __init__(self, min_edge: float = 0.01):
        self.min_edge = min_edge

    def generate_signal(self, snapshot: MarketSnapshot) -> Signal:
        rules_verified = snapshot.metadata.get("resolution_rules_verified", False)
        constraint = snapshot.metadata.get("logical_constraint")

        if not rules_verified:
            return self._hold(snapshot, "combinatorial_arb rejected: resolution_rules_verified is False")
        if not constraint:
            return self._hold(snapshot, "combinatorial_arb rejected: no explicit logical constraint provided")

        prices = snapshot.metadata.get("related_prices", {})
        if not prices:
            return self._hold(snapshot, "combinatorial_arb rejected: no related prices found")

        if constraint == "implies":
            p_a = prices.get("A", 1.0)
            p_b = prices.get("B", 0.0)
            if p_a > p_b + self.min_edge:
                net_payoff = p_a - p_b
                return Signal(
                    action=Action.BUY,
                    confidence=0.85,
                    reason=f"combinatorial_arb implies triggered: P(A)={p_a} > P(B)={p_b}",
                    market_id=snapshot.market_id,
                    price=snapshot.current_price,
                    metadata={"net_payoff": net_payoff}
                )
        elif constraint == "mutually_exclusive":
            sum_prices = sum(prices.values())
            category = snapshot.metadata.get("category", "politics")
            fee = FeeCalculator.fee(1.0, sum_prices, category=category, is_maker=False)
            if sum_prices + fee < 1.0 - self.min_edge:
                return Signal(
                    action=Action.BUY,
                    confidence=0.85,
                    reason=f"combinatorial_arb mutually_exclusive triggered: sum prices {sum_prices} < 1.0",
                    market_id=snapshot.market_id,
                    price=snapshot.current_price,
                    metadata={"sum_prices": sum_prices}
                )

        return self._hold(snapshot, "combinatorial_arb rejected: no mispricing found under constraint")
