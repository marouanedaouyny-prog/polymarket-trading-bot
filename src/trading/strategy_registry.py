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

        # Register default repository strategies
        self.register("momentum", MomentumStrategy(), StrategyConfig(strategy_id="momentum", domain="both"))
        self.register("mean_reversion", MeanReversionStrategy(), StrategyConfig(strategy_id="mean_reversion", domain="both"))
        self.register("volume_spike", VolumeSpikeStrategy(), StrategyConfig(strategy_id="volume_spike", domain="both"))

    def register(self, strategy_id: str, strategy: BaseStrategy, config: StrategyConfig) -> None:
        self.strategies[strategy_id] = strategy
        self.configs[strategy_id] = config

    def unregister(self, strategy_id: str) -> None:
        self.strategies.pop(strategy_id, None)
        self.configs.pop(strategy_id, None)

    def evaluate_all(self, snapshot: MarketSnapshot) -> List[Signal]:
        """
        Evaluate all enabled strategies against a market snapshot, respecting domain tags.
        Logs every accepted signal and rejected opportunity with explicit rejection_reason.
        """
        signals: List[Signal] = []
        market_domain = snapshot.metadata.get("domain", "event_yesno")
        if "crypto" in snapshot.market_id.lower() or "updown" in snapshot.market_id.lower() or "btc" in snapshot.question.lower() or "eth" in snapshot.question.lower():
            market_domain = "crypto_updown"

        for strat_id, strategy in self.strategies.items():
            config = self.configs.get(strat_id, StrategyConfig(strategy_id=strat_id))

            if not config.enabled:
                reason = "strategy disabled in config"
                self.evaluation_logs.append({
                    "strategy_id": strat_id,
                    "market_id": snapshot.market_id,
                    "status": "rejected",
                    "rejection_reason": reason,
                })
                logger.info(f"Strategy {strat_id} rejected for {snapshot.market_id}: {reason}")
                continue

            if config.domain != "both" and config.domain != market_domain:
                reason = f"domain mismatch: strategy domain '{config.domain}' does not match market domain '{market_domain}'"
                self.evaluation_logs.append({
                    "strategy_id": strat_id,
                    "market_id": snapshot.market_id,
                    "status": "rejected",
                    "rejection_reason": reason,
                })
                logger.info(f"Strategy {strat_id} rejected for {snapshot.market_id}: {reason}")
                continue

            try:
                signal = strategy.generate_signal(snapshot)
                if signal.is_tradeable:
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
                    self.evaluation_logs.append({
                        "strategy_id": strat_id,
                        "market_id": snapshot.market_id,
                        "status": "rejected",
                        "rejection_reason": reason,
                    })
            except Exception as e:
                reason = f"exception during signal generation: {e}"
                self.evaluation_logs.append({
                    "strategy_id": strat_id,
                    "market_id": snapshot.market_id,
                    "status": "rejected",
                    "rejection_reason": reason,
                })
                logger.error(f"Strategy {strat_id} error on {snapshot.market_id}: {e}")

        return signals
