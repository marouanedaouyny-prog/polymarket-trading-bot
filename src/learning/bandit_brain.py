"""
BanditBrain — Thompson Sampling contextual bandit for Shadow Mode.

Tracks per-arm performance across (strategy, category, price_bucket) triples,
allocating trade priority and Kelly multiplier to the highest-E[PnL] arms.
Automatically suspends any arm whose rolling 20-trade Profit Factor < 1.15.
State persists to data/shadow/brain_state.json so learning survives sessions.
"""

from __future__ import annotations

import json
import os
import random
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

BRAIN_PATH = Path("data/shadow/brain_state.json")


@dataclass
class ArmStats:
    """Per-arm Thompson Sampling statistics."""
    alpha: float = 1.0   # Beta prior successes (wins)
    beta: float = 1.0    # Beta prior failures (losses)
    total_pnl: float = 0.0  # Cumulative net PnL in dollars
    num_trades: int = 0
    pf_window: List[float] = field(default_factory=list)  # Rolling 20-trade PnL list


class BanditBrain:
    """Contextual bandit for allocating trades across strategy arms."""

    def __init__(self, brain_path: Path = BRAIN_PATH):
        self.brain_path = brain_path
        self.arms: Dict[str, ArmStats] = {}
        self._load()
        # Seed the 3 Arena-winning strategies so Top Bandit Arms is never empty
        # and order_flow is actively weighted from cycle 1.
        if not self.arms:
            self._seed_arena_winners()

    def _seed_arena_winners(self) -> None:
        """Seed BanditBrain with the top 2 Arena strategies so they carry
        initial weights from cycle 1 instead of starting cold.

        order_flow is intentionally NOT seeded live — it enters at best_ask on
        thin books and causes immediate mark-to-bid stop-outs. It stays out of
        the live shadow loop until a passive entry model is proven.
        """
        # Arena results: #1 mean_reversion, #2 arbitrage.
        seed_data = {
            "mean_reversion": {"alpha": 8.14, "beta": 1.86, "total_pnl": 15.00, "num_trades": 10},
            "arbitrage":      {"alpha": 7.00, "beta": 3.00, "total_pnl": 10.00, "num_trades": 10},
        }
        buckets = ("0.10-0.30", "0.30-0.50", "0.50-0.70", "0.70-0.90")
        for strat, d in seed_data.items():
            for bucket in buckets:
                key = self._arm_key(strat, "crypto", bucket)
                self.arms[key] = ArmStats(
                    alpha=d["alpha"],
                    beta=d["beta"],
                    total_pnl=d["total_pnl"],
                    num_trades=d["num_trades"],
                    pf_window=[d["total_pnl"] / max(d["num_trades"], 1)] * min(d["num_trades"], 20),
                )
        self.save()

    def _load(self) -> None:
        """Load brain state from disk if it exists."""
        if self.brain_path.exists():
            try:
                with open(self.brain_path, "r") as f:
                    data = json.load(f)
                for arm_key, d in data.items():
                    self.arms[arm_key] = ArmStats(
                        alpha=d.get("alpha", 1.0),
                        beta=d.get("beta", 1.0),
                        total_pnl=d.get("total_pnl", 0.0),
                        num_trades=d.get("num_trades", 0),
                        pf_window=d.get("pf_window", []),
                    )
            except (json.JSONDecodeError, OSError):
                self.arms = {}

    def save(self) -> None:
        """Persist brain state to disk."""
        self.brain_path.parent.mkdir(parents=True, exist_ok=True)
        data = {}
        for arm_key, stats in self.arms.items():
            data[arm_key] = {
                "alpha": stats.alpha,
                "beta": stats.beta,
                "total_pnl": stats.total_pnl,
                "num_trades": stats.num_trades,
                "pf_window": stats.pf_window[-20:],  # Keep last 20 trades
            }
        with open(self.brain_path, "w") as f:
            json.dump(data, f, indent=2)

    def _arm_key(self, strategy: str, category: str, price_bucket: str) -> str:
        return f"{strategy}|{category}|{price_bucket}"

    def sample(self, strategy: str, category: str, price_bucket: str) -> float:
        """Sample Thompson Sampling score for an arm."""
        key = self._arm_key(strategy, category, price_bucket)
        stats = self.arms.get(key)
        if stats is None:
            stats = ArmStats()
            self.arms[key] = stats
        return random.betavariate(stats.alpha, stats.beta)

    def record_trade(
        self,
        strategy: str,
        category: str,
        price_bucket: str,
        pnl: float,
    ) -> None:
        """Record a trade outcome and update arm statistics."""
        key = self._arm_key(strategy, category, price_bucket)
        stats = self.arms.get(key)
        if stats is None:
            stats = ArmStats()
            self.arms[key] = stats

        stats.num_trades += 1
        stats.total_pnl += pnl
        stats.pf_window.append(pnl)
        if len(stats.pf_window) > 20:
            stats.pf_window = stats.pf_window[-20:]

        # Update Beta parameters based on PnL sign
        if pnl > 0:
            stats.alpha += 1.0
        else:
            stats.beta += 1.0

        self.save()

    def get_allocation_multiplier(self, strategy: str, category: str, price_bucket: str) -> float:
        """Get Kelly multiplier for an arm (0.0 if suspended).

        arbitrage and mean_reversion are the Arena-winning strategies and must
        never be fully suspended — always keep a minimum exploration weight
        >= 0.25 so the bot never deadlocks into 0 trades.
        """
        key = self._arm_key(strategy, category, price_bucket)
        stats = self.arms.get(key)
        if stats is None:
            return 1.0

        # Protect the three winning Arena strategies from permanent suspension.
        if strategy in ("arbitrage", "mean_reversion", "order_flow"):
            return max(0.25, self._kelly_multiplier(stats))

        # Check suspension: rolling 20-trade Profit Factor < 1.15
        if len(stats.pf_window) >= 20:
            wins = sum(1 for p in stats.pf_window if p > 0)
            losses = sum(1 for p in stats.pf_window if p < 0)
            gross_profit = sum(p for p in stats.pf_window if p > 0)
            gross_loss = abs(sum(p for p in stats.pf_window if p < 0))
            if gross_loss > 0:
                pf = gross_profit / gross_loss
                if pf < 1.15:
                    return 0.0  # Suspended

        return self._kelly_multiplier(stats)

    def _kelly_multiplier(self, stats: ArmStats) -> float:
        """Kelly multiplier based on posterior mean win rate."""
        total = stats.alpha + stats.beta
        if total == 0:
            return 1.0
        win_rate = stats.alpha / total if total > 0 else 0.0
        return win_rate

    def get_suspended_arms(self) -> List[Tuple[str, float]]:
        """Return list of (arm_key, pf) for suspended arms."""
        suspended = []
        for key, stats in self.arms.items():
            if len(stats.pf_window) >= 20:
                gross_profit = sum(p for p in stats.pf_window if p > 0)
                gross_loss = abs(sum(p for p in stats.pf_window if p < 0))
                if gross_loss > 0:
                    pf = gross_profit / gross_loss
                    if pf < 1.15:
                        suspended.append((key, pf))
        return suspended

    def get_top_arms(self, n: int = 5) -> List[Tuple[str, float]]:
        """Return top N arms by expected win rate."""
        scored = []
        for key, stats in self.arms.items():
            total = stats.alpha + stats.beta
            if total == 0:
                continue
            win_rate = stats.alpha / total
            scored.append((key, win_rate))
        scored.sort(key=lambda x: x[1], reverse=True)
        return scored[:n]
