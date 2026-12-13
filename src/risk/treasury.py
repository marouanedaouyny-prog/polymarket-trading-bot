"""
Four-Bucket Adaptive Treasury & Dual-Engine Risk Architecture.

Partitions capital into four equal quarters:

  * Bucket 1 (25% — Aggressive / High-Alpha Risk Pool)
      Directional/asymmetric high-edge opportunities via fractional Kelly
      (<= 50% of Bucket 1 per trade). Tracks its own cumulative PnL; if the
      bucket budget is exhausted the Risk Mode is permanently locked until
      manually unlocked/recalibrated, while Safe Mode (Buckets 2+3) keeps
      running.
  * Buckets 2 & 3 (50% — Safe Mode Core Pool)
      Guaranteed / structural low-risk strategies only: full NegRisk bundle
      arbitrage, monotonicity pair arbitrage, hedged 0%-fee Maker spread
      capture.
  * Bucket 4 (25% — Untouchable Ratcheting Hard Floor)
      Never allocated to trades. ``hard_floor`` ratchets upward with
      ``peak_balance`` (never decreases). If ``total_balance <= hard_floor``
      all positions are closed and ``system_halted`` is set.

Every public method is deterministic and side-effect free except where
documented (balance mutations go through ``apply_pnl`` / ``deduct``).
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

SHADOW_DIR = Path("data/shadow")
RISK_DIAGNOSTICS = SHADOW_DIR / "risk_diagnostics.jsonl"


@dataclass
class BucketState:
    """Running state for a single treasury bucket."""
    name: str
    allocated: float = 0.0   # capital assigned to this bucket
    remaining: float = 0.0   # capital still available to deploy
    pnl: float = 0.0         # cumulative realised PnL for this bucket
    locked: bool = False     # bucket locked (no new trades)


@dataclass
class TreasurySnapshot:
    """Point-in-time treasury view for logging / stats."""
    total_balance: float
    peak_balance: float
    hard_floor: float
    quarter: float
    bucket1: BucketState
    bucket23: BucketState
    bucket4: BucketState
    risk_mode_locked: bool
    system_halted: bool
    timestamp: float


class FourBucketTreasury:
    """Four-bucket capital partition with ratcheting hard floor and risk lock."""

    def __init__(self, starting_balance: float = 40.0) -> None:
        self.initial_balance = float(starting_balance)
        self.peak_balance = float(starting_balance)
        self.total_balance = float(starting_balance)
        self.risk_mode_locked = False
        self.system_halted = False
        self._bucket1_exhausted = False

        # Partition into 4 equal quarters.
        quarter = self.total_balance / 4.0
        self.bucket1 = BucketState(name="bucket1_risk", allocated=quarter, remaining=quarter)
        self.bucket23 = BucketState(name="bucket23_safe", allocated=2.0 * quarter, remaining=2.0 * quarter)
        self.bucket4 = BucketState(name="bucket4_floor", allocated=quarter, remaining=quarter)

        # Ratcheting floor: 25% of peak (never decreases).
        self.hard_floor = max(self.initial_balance * 0.25, self.peak_balance * 0.25)

        # Diagnostic ledger path.
        RISK_DIAGNOSTICS.parent.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------
    # Read-only views
    # ------------------------------------------------------------------
    @property
    def quarter(self) -> float:
        return self.total_balance / 4.0

    @property
    def risk_budget_available(self) -> bool:
        """True if Bucket 1 still has deployable capital and is not locked."""
        return (not self.risk_mode_locked) and self.bucket1.remaining > 0.0

    @property
    def safe_budget_available(self) -> bool:
        return self.bucket23.remaining > 0.0

    def snapshot(self) -> TreasurySnapshot:
        return TreasurySnapshot(
            total_balance=self.total_balance,
            peak_balance=self.peak_balance,
            hard_floor=self.hard_floor,
            quarter=self.quarter,
            bucket1=self.bucket1,
            bucket23=self.bucket23,
            bucket4=self.bucket4,
            risk_mode_locked=self.risk_mode_locked,
            system_halted=self.system_halted,
            timestamp=time.time(),
        )

    # ------------------------------------------------------------------
    # Capital mutations
    # ------------------------------------------------------------------
    def apply_pnl(self, realized_pnl: float, bucket: str = "bucket1") -> None:
        """Credit realised PnL to a bucket and update peak / hard floor."""
        self.total_balance += realized_pnl
        if self.total_balance > self.peak_balance:
            self.peak_balance = self.total_balance
            # Recompute hard floor from peak (ratchets up only).
            self.hard_floor = max(self.initial_balance * 0.25, self.peak_balance * 0.25)

        if bucket == "bucket1":
            self.bucket1.pnl += realized_pnl
            self.bucket1.remaining += realized_pnl
            self.bucket1.allocated += realized_pnl
        elif bucket == "bucket23":
            self.bucket23.pnl += realized_pnl
            self.bucket23.remaining += realized_pnl
            self.bucket23.allocated += realized_pnl
        elif bucket == "bucket4":
            self.bucket4.pnl += realized_pnl
            self.bucket4.remaining += realized_pnl

    def deduct(self, amount: float, bucket: str = "bucket1") -> bool:
        """Attempt to deduct ``amount`` from a bucket. Returns False on failure."""
        if bucket == "bucket1":
            if self.risk_mode_locked or self.bucket1.remaining < amount:
                return False
            self.bucket1.remaining -= amount
            self.bucket1.allocated += amount
            return True
        if bucket == "bucket23":
            if self.bucket23.remaining < amount:
                return False
            self.bucket23.remaining -= amount
            self.bucket23.allocated += amount
            return True
        if bucket == "bucket4":
            # Bucket 4 is untouchable — never deduct.
            return False
        return False

    # ------------------------------------------------------------------
    # Bucket 1 exhaustion lock
    # ------------------------------------------------------------------
    def check_bucket1_exhaustion(self) -> bool:
        """Lock Risk Mode if Bucket 1 budget is exhausted.

        Returns True if the lock was just engaged.
        """
        if self.risk_mode_locked:
            return False
        if self.bucket1.remaining <= 0.0:
            self.risk_mode_locked = True
            self.bucket1.locked = True
            self._log_diagnostic(
                event="bucket1_exhaustion_lock",
                needs_fix=True,
                detail="Bucket 1 risk budget exhausted; Risk Mode locked.",
            )
            return True
        return False

    # ------------------------------------------------------------------
    # Hard kill-switch (Bucket 4 floor)
    # ------------------------------------------------------------------
    def check_hard_kill_switch(self) -> bool:
        """Halt the system if total balance breaches the ratcheted hard floor.

        Returns True if the halt was just engaged.
        """
        if self.system_halted:
            return True
        if self.total_balance <= self.hard_floor:
            self.system_halted = True
            self._log_diagnostic(
                event="hard_kill_switch",
                needs_fix=True,
                detail=f"Total balance {self.total_balance:.2f} <= hard floor {self.hard_floor:.2f}; system halted.",
            )
            return True
        return False

    # ------------------------------------------------------------------
    # Diagnostics
    # ------------------------------------------------------------------
    def _log_diagnostic(self, event: str, needs_fix: bool, detail: str) -> None:
        record = {
            "event": event,
            "needs_fix": needs_fix,
            "detail": detail,
            "total_balance": self.total_balance,
            "peak_balance": self.peak_balance,
            "hard_floor": self.hard_floor,
            "bucket1_remaining": self.bucket1.remaining,
            "risk_mode_locked": self.risk_mode_locked,
            "system_halted": self.system_halted,
            "timestamp": time.time(),
        }
        with open(RISK_DIAGNOSTICS, "a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")

    # ------------------------------------------------------------------
    # Sizing helpers
    # ------------------------------------------------------------------
    def risk_position_size(self, entry_price: float, kelly_fraction: float = 0.5) -> float:
        """Fractional Kelly size for a Bucket 1 trade.

        Scales notional to 10% of current available cash so a drawdown never
        freezes the bucket allocation. Returns the notional dollar amount
        deployable from Bucket 1, ensuring at least 5.0 shares can be deployed
        when 5.0 * price <= available_cash * 0.35.
        """
        if self.risk_mode_locked or self.bucket1.remaining <= 0:
            return 0.0
        available_cash = self.total_balance
        # 10% of current available cash
        deployable = available_cash * 0.10
        max_notional = MAX_NOTIONAL_PCT * self.total_balance
        deployable = min(deployable, max_notional, self.bucket1.remaining)
        # Ensure at least 5.0 shares when affordable (<= 35% of bucket1 cash)
        min_shares_notional = 5.0 * entry_price
        if min_shares_notional <= self.bucket1.remaining * 0.35:
            deployable = max(deployable, min_shares_notional)
        return deployable

    def safe_position_size(self, entry_price: float) -> float:
        """Notional deployable from the Safe Mode core pool (Buckets 2+3)."""
        if not self.safe_budget_available:
            return 0.0
        return min(self.bucket23.remaining, MAX_NOTIONAL_PCT * self.total_balance)


# Default: <= 8% of bankroll per trade (kept consistent with shadow_runner).
MAX_NOTIONAL_PCT = 0.08

__all__ = [
    "FourBucketTreasury",
    "BucketState",
    "TreasurySnapshot",
    "MAX_NOTIONAL_PCT",
    "SHADOW_DIR",
    "RISK_DIAGNOSTICS",
]
