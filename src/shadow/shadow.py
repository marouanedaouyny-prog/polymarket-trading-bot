"""Shadow Mode — replay live-feed orders without touching a venue.

DRY_RUN is a hard default. The simulator is deliberately conservative: no L2
snapshot, insufficient depth, or an adverse latency move means zero fill.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from src.protocol.v2 import TakerFeeSchedule


@dataclass
class ShadowFill:
    filled_pct: float
    fill_price: float
    latency_ms: float
    fee_usdc: float
    reason: str
    l2_timestamp: Optional[float] = None


@dataclass
class ShadowMode:
    dry_run: bool = field(default_factory=lambda: os.getenv("DRY_RUN", "true").lower() == "true")
    latency_ms: float = 150.0
    adverse_bps_per_ms: float = 0.02
    max_fill_fraction: float = 0.5
    snapshots: Dict[str, Dict[str, Any]] = field(default_factory=dict)

    def capture_l2(self, asset_id: str, snapshot: Dict[str, Any]) -> None:
        """Store a timestamped L2 snapshot from the live WebSocket feed."""
        stored = dict(snapshot)
        stored["_shadow_ts"] = stored.get("_shadow_ts", time.time())
        self.snapshots[str(asset_id)] = stored

    def _depth(self, snapshot: Dict[str, Any], side: str, post_only: bool) -> float:
        # A resting maker consumes depth on its own side; a taker consumes the
        # opposite side of the book.
        if post_only:
            book = "bids" if side == "buy" else "asks"
        else:
            book = "asks" if side == "buy" else "bids"
        levels = snapshot.get(book) or []
        depth = 0.0
        for level in levels:
            if isinstance(level, (list, tuple)) and len(level) >= 2:
                depth += float(level[1])
            elif isinstance(level, dict):
                depth += float(level.get("size", 0))
        return depth

    def estimate_fill(
        self,
        order: Dict[str, Any],
        asset_id: Optional[str] = None,
        reference_price: Optional[float] = None,
    ) -> ShadowFill:
        """Conservative fill estimate; never assumes a full fill on thin books."""
        price = float(order.get("price", 0.0))
        size = float(order.get("size", 0.0))
        side = str(order.get("side", "buy")).lower()
        category = str(order.get("category", "other"))
        post_only = bool(order.get("post_only", False))
        adverse = price * (self.latency_ms * self.adverse_bps_per_ms) / 10000.0
        if not self.dry_run:
            return ShadowFill(0.0, price, self.latency_ms, 0.0, "dry_run=false: no simulation")
        if price <= 0 or size <= 0:
            return ShadowFill(0.0, price, self.latency_ms, 0.0, "invalid order")
        snapshot = self.snapshots.get(str(asset_id)) if asset_id else None
        if not snapshot:
            return ShadowFill(0.0, price, self.latency_ms, 0.0, "no L2 snapshot")
        depth = self._depth(snapshot, side, post_only)
        if depth <= 0:
            return ShadowFill(0.0, price, self.latency_ms, 0.0, "no real depth")
        # A maker limit must be through the latency-adjusted reference to fill.
        ref = reference_price if reference_price is not None else float(snapshot.get("mid", price))
        if post_only and ref > 0:
            if side == "buy" and price >= ref - adverse:
                return ShadowFill(0.0, price, self.latency_ms, 0.0, "maker not through book after latency")
            if side == "sell" and price <= ref + adverse:
                return ShadowFill(0.0, price, self.latency_ms, 0.0, "maker not through book after latency")
        fill_pct = min(1.0, depth / size) * self.max_fill_fraction
        fill_price = price + adverse if side == "buy" else price - adverse
        fee = 0.0 if post_only else TakerFeeSchedule.taker_fee(size * fill_pct, fill_price, category)
        return ShadowFill(
            fill_pct,
            fill_price,
            self.latency_ms,
            fee,
            "conservative shadow fill",
            l2_timestamp=float(snapshot.get("_shadow_ts", 0.0)),
        )

    def replay(self, orders: List[Dict[str, Any]], asset_id: Optional[str] = None) -> List[ShadowFill]:
        return [self.estimate_fill(order, asset_id) for order in orders]
