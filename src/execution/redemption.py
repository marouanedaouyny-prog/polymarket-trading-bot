"""Automated position redemption, gated by eth_call simulation.

No transaction is sent unless the RPC simulation succeeds and the position is
marked resolved. Single-container background use only; notifications must stay
non-blocking so cancellation is never delayed.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


@dataclass
class RedemptionResult:
    position_id: str
    attempted: bool
    success: bool
    reason: str


class RedemptionTask:
    def __init__(self, rpc_client: Optional[Any] = None, wallet_client: Optional[Any] = None) -> None:
        self.rpc_client = rpc_client
        self.wallet_client = wallet_client

    def simulate(self, position: Dict[str, Any]) -> bool:
        """eth_call dry-run; missing/broken RPC means fail closed."""
        if self.rpc_client is None or not hasattr(self.rpc_client, "eth_call"):
            return False
        if not position.get("resolved", False):
            return False
        try:
            result = self.rpc_client.eth_call(
                {
                    "to": position.get("position_manager", ""),
                    "data": "redeemPositions",
                    "args": {
                        "condition_id": position.get("condition_id", ""),
                        "outcome_index": position.get("outcome_index", 0),
                    },
                }
            )
        except Exception as exc:
            logger.warning("redeem simulation failed: %s", type(exc).__name__)
            return False
        if isinstance(result, bool):
            return result
        if isinstance(result, (int, float)):
            return float(result) > 0
        if isinstance(result, str):
            return result.lower() in {"0x1", "true", "ok"}
        return bool(getattr(result, "success", False))

    async def run_once(self, positions: List[Dict[str, Any]]) -> List[RedemptionResult]:
        results: List[RedemptionResult] = []
        for position in positions:
            position_id = str(position.get("position_id", position.get("condition_id", "")))
            if not self.simulate(position):
                results.append(RedemptionResult(position_id, False, False, "eth_call failed or unresolved"))
                continue
            if self.wallet_client is None or not hasattr(self.wallet_client, "redeem_positions"):
                results.append(RedemptionResult(position_id, False, False, "wallet client unavailable"))
                continue
            try:
                response = self.wallet_client.redeem_positions(
                    condition_id=position.get("condition_id", ""),
                    outcome_index=position.get("outcome_index", 0),
                )
                success = bool(getattr(response, "success", response))
                results.append(RedemptionResult(position_id, True, success, "submitted"))
            except Exception as exc:
                results.append(RedemptionResult(position_id, True, False, type(exc).__name__))
        return results
