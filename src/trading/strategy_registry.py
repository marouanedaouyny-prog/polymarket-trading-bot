"""
Strategy Registry & Domain Separation (`src/trading/strategy_registry.py`)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from src.trading.strategies import (
    BaseStrategy,
    MarketSnapshot,
    Signal,
    Action,
    MomentumStrategy,
    MeanReversionStrategy,
    VolumeSpikeStrategy,
)
from src.trading.strategy_families import (
    ProbabilityValueStrategy,
    OrderFlowMomentumStrategy,
    MarketMakingStrategy,
)
from src.trading.arbitrage import (
    IntraMarketArbitrageStrategy,
    CombinatorialArbitrageStrategy,
)

logger = logging.getLogger(__name__)


@dataclass
class StrategyConfig:
    strategy_id: str
    enabled: bool = True
    domain: str = "both"  # "crypto_updown" | "event_yesno" | "both"
    params: Dict[str, Any] = field(default_factory=dict)


class StrategyRegistry:
    """
    Registry for trading strategies with domain separation and structured logging
    of every evaluated opportunity (accepted signals and rejections).
    """

    def __init__(self) -> None:
        self.strategies: Dict[str, BaseStrategy] = {}
        self.configs: Dict[str, StrategyConfig] = {}
        self.evaluation_logs: List[Dict[str, Any]] = []
        self.rejection_counts: Dict[str, int] = {}
        self.rejection_reasons: Dict[str, Dict[str, int]] = {}

        # Register default repository strategies & Phase 4 strategies
        self.register("momentum", MomentumStrategy(), StrategyConfig(strategy_id="momentum", domain="both"))
        self.register("mean_reversion", MeanReversionStrategy(), StrategyConfig(strategy_id="mean_reversion", domain="both"))
        self.register("volume_spike", VolumeSpikeStrategy(), StrategyConfig(strategy_id="volume_spike", domain="both"))
        self.register("probability_value", ProbabilityValueStrategy(), StrategyConfig(strategy_id="probability_value", domain="event_yesno"))
        self.register("intra_market_arb", IntraMarketArbitrageStrategy(), StrategyConfig(strategy_id="intra_market_arb", domain="both"))
        self.register("combinatorial_arb", CombinatorialArbitrageStrategy(), StrategyConfig(strategy_id="combinatorial_arb", domain="both"))
        self.register("order_flow_momentum", OrderFlowMomentumStrategy(), StrategyConfig(strategy_id="order_flow_momentum", domain="crypto_updown"))
        self.register("market_making", MarketMakingStrategy(), StrategyConfig(strategy_id="market_making", domain="both"))

    def register(self, strategy_id: str, strategy: BaseStrategy, config: StrategyConfig) -> None:
        self.strategies[strategy_id] = strategy
        self.configs[strategy_id] = config
        if strategy_id not in self.rejection_counts:
            self.rejection_counts[strategy_id] = 0
        if strategy_id not in self.rejection_reasons:
            self.rejection_reasons[strategy_id] = {}

    def unregister(self, strategy_id: str) -> None:
        self.strategies.pop(strategy_id, None)
        self.configs.pop(strategy_id, None)
        self.rejection_counts.pop(strategy_id, None)
        self.rejection_reasons.pop(strategy_id, None)

    def _record_rejection(self, strat_id: str, market_id: str, reason: str):
        self.rejection_counts[strat_id] = self.rejection_counts.get(strat_id, 0) + 1
        if strat_id not in self.rejection_reasons:
            self.rejection_reasons[strat_id] = {}
        self.rejection_reasons[strat_id][reason] = self.rejection_reasons[strat_id].get(reason, 0) + 1
        self.evaluation_logs.append({
            "strategy_id": strat_id,
            "market_id": market_id,
            "status": "rejected",
            "rejection_reason": reason,
        })

    def get_strategy_stats(self, strat_id: str) -> Dict[str, Any]:
        count = self.rejection_counts.get(strat_id, 0)
        reasons_dict = self.rejection_reasons.get(strat_id, {})
        top_reasons = sorted(reasons_dict.items(), key=lambda x: x[1], reverse=True)
        return {
            "rejected_count": count,
            "top_rejection_reasons": top_reasons[:5],
        }

    def evaluate_all(self, snapshot: MarketSnapshot) -> List[Signal]:
        """
        Evaluate all enabled strategies against a market snapshot, respecting domain tags.
        Logs every accepted signal and rejected opportunity with explicit rejection_reason.
        """
        signals: List[Signal] = []
        market_domain = snapshot.metadata.get("domain", "event_yesno")
        if "crypto" in snapshot.market_id.lower() or "updown" in snapshot.market_id.lower() or "btc" in (snapshot.question or "").lower() or "eth" in (snapshot.question or "").lower():
            market_domain = "crypto_updown"

        for strat_id, strategy in self.strategies.items():
            config = self.configs.get(strat_id, StrategyConfig(strategy_id=strat_id))

            if not config.enabled:
                reason = "strategy disabled in config"
                self._record_rejection(strat_id, snapshot.market_id, reason)
                logger.info(f"Strategy {strat_id} rejected for {snapshot.market_id}: {reason}")
                continue

            if config.domain != "both" and config.domain != market_domain:
                reason = f"domain mismatch: strategy domain '{config.domain}' does not match market domain '{market_domain}'"
                self._record_rejection(strat_id, snapshot.market_id, reason)
                logger.info(f"Strategy {strat_id} rejected for {snapshot.market_id}: {reason}")
                continue

            try:
                signal = strategy.generate_signal(snapshot)
                if signal.is_tradeable:
                    if signal.metadata is None:
                        signal.metadata = {}
                    signal.metadata["strategy_id"] = strat_id
                    self.evaluation_logs.append({
                        "strategy_id": strat_id,
                        "market_id": snapshot.market_id,
                        "status": "accepted",
                        "action": signal.action.value,
                        "confidence": signal.confidence,
                        "reason": signal.reason,
                    })
                    signals.append(signal)
                    logger.info(f"Strategy {strat_id} accepted signal for {snapshot.market_id}")
                else:
                    reason = f"signal not tradeable: action={signal.action}, conf={signal.confidence}, reason={signal.reason}"
                    self._record_rejection(strat_id, snapshot.market_id, reason)
            except Exception as e:
                reason = f"exception during signal generation: {e}"
                self._record_rejection(strat_id, snapshot.market_id, reason)
                logger.error(f"Strategy {strat_id} error on {snapshot.market_id}: {e}")

        return signals
