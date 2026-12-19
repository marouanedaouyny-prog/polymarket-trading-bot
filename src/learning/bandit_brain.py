"""
BanditBrain — Thompson Sampling contextual bandit for Shadow Mode with Settled-Only Learning Guard.
"""

from __future__ import annotations

import json
import os
import random
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

BRAIN_PATH = Path("data/shadow/brain_state.json")


@dataclass
class ArmStats:
    alpha: float = 1.0
    beta: float = 1.0
    total_pnl: float = 0.0
    num_trades: int = 0
    pf_window: List[float] = field(default_factory=list)


class BanditBrain:
    def __init__(self, brain_path: Path = BRAIN_PATH):
        self.brain_path = brain_path
        self.arms: Dict[str, ArmStats] = {}
        self._load()
        if not self.arms:
            self._seed_arena_winners()

    def _seed_arena_winners(self) -> None:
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
        self.brain_path.parent.mkdir(parents=True, exist_ok=True)
        data = {}
        for arm_key, stats in self.arms.items():
            data[arm_key] = {
                "alpha": stats.alpha,
                "beta": stats.beta,
                "total_pnl": stats.total_pnl,
                "num_trades": stats.num_trades,
                "pf_window": stats.pf_window[-20:],
            }
        with open(self.brain_path, "w") as f:
            json.dump(data, f, indent=2)

    def _arm_key(self, strategy: str, category: str, price_bucket: str) -> str:
        return f"{strategy}|{category}|{price_bucket}"

    def sample(self, strategy: str, category: str, price_bucket: str) -> float:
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
        self.update_from_settlement(strategy, {
            "category": category,
            "price_bucket": price_bucket,
            "net_realized_pnl": pnl,
            "status": "settled",
            "timestamp": datetime.now(timezone.utc).isoformat()
        })

    def update_from_settlement(self, arm_or_strategy_id: str, trade_record: dict) -> None:
        """
        Settled-Only Online Learning Guard:
        REJECTS updates from open, unsettled, or missing-timestamp trades.
        Updates weights ONLY from valid, timestamped, settled observations with net realized P&L.
        """
        status = trade_record.get("status", "").lower()
        timestamp = trade_record.get("timestamp")
        pnl = trade_record.get("net_realized_pnl")

        if status not in ("settled", "closed") or not timestamp or pnl is None:
            return

        category = trade_record.get("category", "crypto")
        price_bucket = trade_record.get("price_bucket", "0.30-0.50")

        key = self._arm_key(arm_or_strategy_id, category, price_bucket)
        stats = self.arms.get(key)
        if stats is None:
            stats = ArmStats()
            self.arms[key] = stats

        stats.num_trades += 1
        stats.total_pnl += pnl
        stats.pf_window.append(pnl)
        if len(stats.pf_window) > 20:
            stats.pf_window = stats.pf_window[-20:]

        if pnl > 0:
            stats.alpha += 1.0
        else:
            stats.beta += 1.0

        self.save()

    def get_allocation_multiplier(self, strategy: str, category: str, price_bucket: str) -> float:
        key = self._arm_key(strategy, category, price_bucket)
        stats = self.arms.get(key)
        if stats is None:
            return 1.0

        if strategy in ("arbitrage", "mean_reversion", "order_flow"):
            return max(0.25, self._kelly_multiplier(stats))

        if len(stats.pf_window) >= 20:
            gross_profit = sum(p for p in stats.pf_window if p > 0)
            gross_loss = abs(sum(p for p in stats.pf_window if p < 0))
            if gross_loss > 0:
                pf = gross_profit / gross_loss
                if pf < 1.15:
                    return 0.0

        return self._kelly_multiplier(stats)

    def _kelly_multiplier(self, stats: ArmStats) -> float:
        total = stats.alpha + stats.beta
        if total == 0:
            return 1.0
        win_rate = stats.alpha / total if total > 0 else 0.0
        return win_rate

    def get_suspended_arms(self) -> List[Tuple[str, float]]:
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
        scored = []
        for key, stats in self.arms.items():
            total = stats.alpha + stats.beta
            if total == 0:
                continue
            win_rate = stats.alpha / total
            scored.append((key, win_rate))
        scored.sort(key=lambda x: x[1], reverse=True)
        return scored[:n]
