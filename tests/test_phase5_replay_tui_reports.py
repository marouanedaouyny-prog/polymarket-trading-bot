"""
Strict Unit & Integration Tests for Phase 5 (`tests/test_phase5_replay_tui_reports.py`)
- ReplayStore persistence, chronology, and zero look-ahead leakage mask.
- End-to-end tournament replay & report generator (JSON, CSV, MD, strict separation).
- TUI data adapter & app split views (Shared $40 Portfolio vs Strategy Tournament).
- Zero calls / imports of clob_adapter in replay and reporting modules.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
import pytest

from src.data.replay_store import ReplayStore
from src.trading.reporting import TournamentReplayRunner
from ui.data_adapter import ReadOnlyBotAdapter
from ui.app import PolymarketCommandCenter


def test_replay_store_chronology_and_leakage_mask(tmp_path):
    db_file = tmp_path / "test_replay.db"
    store = ReplayStore(db_path=str(db_file))

    # Persist out of order
    store.persist_observation(
        observation_ts="2026-12-19T02:00:00",
        market_id="m2",
        resolution_rules_verified=True,
        resolved_outcome=1,
        resolved_ts="2026-12-19T01:00:00",  # resolved before observation -> kept
    )
    store.persist_observation(
        observation_ts="2026-12-19T00:00:00",
        market_id="m1",
        resolution_rules_verified=True,
        resolved_outcome=0,
        resolved_ts="2026-12-19T03:00:00",  # resolved after observation -> leaked future outcome -> stripped
    )

    reobs = list(store.iter_observations(include_resolved=False))
    assert len(reobs) == 2
    assert reobs[0]["market_id"] == "m1"  # chronological 00:00 first
    assert reobs[1]["market_id"] == "m2"  # chronological 02:00 second

    # Check leakage mask
    assert reobs[0]["resolved_outcome"] is None  # m1 future resolved_ts > observation_ts
    assert reobs[1]["resolved_outcome"] == 1      # m2 past resolved_ts <= observation_ts


def test_end_to_end_replay_and_reports(tmp_path):
    db_file = tmp_path / "replay_e2e.db"
    out_dir = tmp_path / "results"
    store = ReplayStore(db_path=str(db_file))

    # Seed observations with resolution
    store.persist_observation(
        observation_ts="2026-12-19T10:00:00",
        market_id="mkt-e2e-1",
        domain="crypto_updown",
        category="crypto",
        resolution_criteria="BTC above 100k",
        resolution_rules_verified=True,
        resolved_outcome=1,
        resolved_ts="2026-12-19T09:00:00",
        full_orderbook_depth={"bids": [{"price": 0.48, "size": 100}], "asks": [{"price": 0.52, "size": 100}]},
        trades=[{"price": 0.52, "size": 10}],
        volume=50000.0,
        liquidity=10000.0,
    )

    runner = TournamentReplayRunner(replay_store=store, output_dir=str(out_dir))
    report = runner.run_replay()

    assert "shared_portfolio" in report
    assert "tournament_strategies" in report
    assert "baselines" in report

    # Verify exported report files exist
    assert (out_dir / "tournament_report.json").exists()
    assert (out_dir / "tournament_summary.csv").exists()
    assert (out_dir / "tournament_report.md").exists()

    md_text = (out_dir / "tournament_report.md").read_text(encoding="utf-8")
    assert "COUNTERFACTUAL" in md_text


def test_ui_adapter_exposes_split_views(tmp_path):
    adapter = ReadOnlyBotAdapter(demo=True)
    snap = adapter.load_snapshot()

    assert hasattr(snap, "shared_portfolio_view")
    assert hasattr(snap, "tournament_strategies_view")
    assert snap.shared_portfolio_view["protected_reserve"] == 30.0
    assert snap.shared_portfolio_view["max_open_positions"] == 1
    assert len(snap.tournament_strategies_view) > 0
    assert "[COUNTERFACTUAL — DO NOT SUM]" in snap.tournament_strategies_view[0]["label"]


@pytest.mark.asyncio
async def test_tui_view_toggle_and_render() -> None:
    app = PolymarketCommandCenter(demo=True, no_anim=True)
    async with app.run_test() as pilot:
        assert app.view_mode == "SHARED"
        app.action_toggle_view()
        assert app.view_mode == "TOURNAMENT"
        app._render_all()
        app.action_toggle_view()
        assert app.view_mode == "SHARED"


def test_zero_clob_adapter_in_replay_and_reporting():
    import inspect
    from src.data import replay_store
    from src.trading import reporting

    for mod in (replay_store, reporting):
        source = inspect.getsource(mod)
        assert "clob_adapter" not in source.lower()
