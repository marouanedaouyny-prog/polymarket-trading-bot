"""Reconcile on-chain fills against the local order database.

Deduplicates by order_id and reports discrepancies. Chain data is injected, so
no RPC call happens here; this is a deterministic accounting utility.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Iterable, List


@dataclass
class ReconciliationRow:
    order_id: str
    status: str
    local: Dict[str, Any]
    chain: Dict[str, Any]


class OnChainReconciler:
    def reconcile(
        self,
        local_orders: Iterable[Dict[str, Any]],
        chain_events: Iterable[Dict[str, Any]],
    ) -> List[ReconciliationRow]:
        chain_by_id: Dict[str, Dict[str, Any]] = {}
        for event in chain_events:
            order_id = str(event.get("order_id", event.get("id", "")))
            if not order_id:
                continue
            # Last event wins for a duplicated chain id.
            chain_by_id[order_id] = dict(event)

        seen: set[str] = set()
        rows: List[ReconciliationRow] = []
        for order in local_orders:
            order_id = str(order.get("order_id", order.get("id", "")))
            if not order_id or order_id in seen:
                continue
            seen.add(order_id)
            chain = chain_by_id.get(order_id)
            if chain is None:
                status = "missing_on_chain"
            elif self._mismatch(order, chain):
                status = "mismatch"
            else:
                status = "matched"
            rows.append(ReconciliationRow(order_id, status, dict(order), chain or {}))

        for order_id, chain in chain_by_id.items():
            if order_id not in seen:
                rows.append(ReconciliationRow(order_id, "missing_local", {}, chain))
        return rows

    @staticmethod
    def _mismatch(local: Dict[str, Any], chain: Dict[str, Any]) -> bool:
        for key in ("side", "size", "price", "status"):
            if key not in local or key not in chain:
                continue
            try:
                if key in ("size", "price"):
                    if abs(float(local[key]) - float(chain[key])) > 1e-9:
                        return True
                elif str(local[key]).lower() != str(chain[key]).lower():
                    return True
            except (TypeError, ValueError):
                return True
        return False

    def summary(self, rows: List[ReconciliationRow]) -> Dict[str, int]:
        out: Dict[str, int] = {}
        for row in rows:
            out[row.status] = out.get(row.status, 0) + 1
        return out
