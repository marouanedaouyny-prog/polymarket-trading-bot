"""Phase 3 — shadow mode, reconciliation, redemption, readiness artifact."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.execution.redemption import RedemptionTask
from src.reconciliation.reconcile import OnChainReconciler
from src.shadow.shadow import ShadowMode


# ---------------------------------------------------------------------------
# Shadow mode
# ---------------------------------------------------------------------------


def test_dry_run_default_and_no_snapshot(monkeypatch):
    monkeypatch.setenv("DRY_RUN", "true")
    shadow = ShadowMode()
    assert shadow.dry_run is True
    fill = shadow.estimate_fill({"price": 0.5, "size": 10, "side": "buy"})
    assert fill.filled_pct == 0.0
    assert "snapshot" in fill.reason


def test_shadow_conservative_maker_fill():
    shadow = ShadowMode(latency_ms=100, adverse_bps_per_ms=0.02)
    shadow.capture_l2("a1", {"bids": [[0.49, 20]], "asks": [[0.51, 20]], "mid": 0.50})
    order = {"price": 0.48, "size": 10, "side": "buy", "post_only": True, "category": "crypto"}
    fill = shadow.estimate_fill(order, "a1")
    assert 0.0 < fill.filled_pct <= 0.5
    assert fill.fee_usdc == 0.0
    assert fill.fill_price > 0.48
    assert fill.l2_timestamp is not None


def test_shadow_rejects_non_crossing_maker_and_thin_depth():
    shadow = ShadowMode()
    shadow.capture_l2("a1", {"bids": [[0.49, 1]], "asks": [[0.51, 1]], "mid": 0.50})
    fill = shadow.estimate_fill(
        {"price": 0.50, "size": 10, "side": "buy", "post_only": True}, "a1"
    )
    assert fill.filled_pct == 0.0
    assert "latency" in fill.reason


def test_shadow_taker_fee_and_disabled_dry_run():
    shadow = ShadowMode()
    shadow.capture_l2("a1", {"asks": [[0.51, 100]], "mid": 0.50})
    fill = shadow.estimate_fill(
        {"price": 0.55, "size": 10, "side": "buy", "post_only": False, "category": "crypto"}, "a1"
    )
    assert fill.fee_usdc > 0
    disabled = ShadowMode(dry_run=False)
    assert disabled.estimate_fill({"price": 0.5, "size": 1, "side": "buy"}).filled_pct == 0.0


# ---------------------------------------------------------------------------
# Reconciliation
# ---------------------------------------------------------------------------


def test_reconcile_matches_mismatches_and_missing():
    local = [
        {"order_id": "a", "side": "buy", "size": 10, "price": 0.5, "status": "filled"},
        {"order_id": "b", "side": "buy", "size": 5, "price": 0.3, "status": "filled"},
        {"order_id": "c", "side": "buy", "size": 1, "price": 0.2, "status": "filled"},
        {"order_id": "c", "side": "buy", "size": 1, "price": 0.2, "status": "filled"},
    ]
    chain = [
        {"order_id": "a", "side": "buy", "size": 10, "price": 0.5, "status": "filled"},
        {"order_id": "b", "side": "sell", "size": 5, "price": 0.3, "status": "filled"},
        {"order_id": "d", "side": "buy", "size": 2, "price": 0.1, "status": "filled"},
    ]
    rows = OnChainReconciler().reconcile(local, chain)
    summary = OnChainReconciler().summary(rows)
    assert summary == {"matched": 1, "mismatch": 1, "missing_on_chain": 1, "missing_local": 1}
    assert len([r for r in rows if r.order_id == "c"]) == 1  # dedupe


# ---------------------------------------------------------------------------
# Redemption
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_redemption_fails_closed_without_simulation():
    wallet = type("W", (), {"redeem_positions": lambda self, **k: {"success": True}})()
    task = RedemptionTask(wallet_client=wallet)
    results = await task.run_once([{"position_id": "p1", "resolved": True, "condition_id": "c"}])
    assert results[0].attempted is False
    assert "eth_call" in results[0].reason


@pytest.mark.asyncio
async def test_redemption_requires_eth_call_success_and_resolved_flag():
    rpc = type("R", (), {"eth_call": lambda self, payload: "0x1"})()
    calls = []

    def _redeem(self, **kwargs):
        calls.append(kwargs)
        return {"success": True}

    wallet = type("W", (), {"redeem_positions": _redeem})()
    task = RedemptionTask(rpc_client=rpc, wallet_client=wallet)
    results = await task.run_once(
        [
            {"position_id": "ok", "resolved": True, "condition_id": "c1"},
            {"position_id": "pending", "resolved": False, "condition_id": "c2"},
        ]
    )
    assert results[0].success is True
    assert results[1].attempted is False
    assert len(calls) == 1


# ---------------------------------------------------------------------------
# Readiness artifact structure
# ---------------------------------------------------------------------------


def test_readiness_verdict_artifact_is_generated_and_well_formed():
    path = Path("data/readiness_verdict.json")
    assert path.exists()
    verdict = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(verdict["passed"], bool)
    assert isinstance(verdict["failed"], list)
    assert isinstance(verdict["checks"], list)
    assert verdict["checks"]
    assert all({"name", "passed", "detail"} <= set(check) for check in verdict["checks"])
