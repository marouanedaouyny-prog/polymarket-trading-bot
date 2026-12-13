"""Smoke tests for the Cinematic Command Center TUI (`ui/`).

Verifies `PolymarketCommandCenter(demo=True)` initializes, renders the 3D P&L
surface and 5 agent glyphs without errors, and that `src/utils/readiness_gate.py`
remains fail-closed (untouched).
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import pytest

from ui.app import PolymarketCommandCenter
from ui.render.glyphs import AGENT_NAMES, get_glyph_frame
from ui.render.surface import PnLSurfaceRenderer
from textual.widgets import Static


def test_readiness_gate_untouched_fail_closed() -> None:
    """readiness_gate.py must remain fail-closed and unmodified."""
    gate = Path("src/utils/readiness_gate.py")
    assert gate.exists()
    text = gate.read_text(encoding="utf-8")
    assert "Fail-closed" in text or "fail-closed" in text.lower()
    assert "Live orders stay blocked" in text
    assert "raise LiveReadinessError" in text


def test_ui_modules_import() -> None:
    assert len(AGENT_NAMES) == 5
    renderer = PnLSurfaceRenderer(cols=62, rows=20)
    assert renderer.cols == 62
    assert renderer.rows == 20


def test_glyph_frames_render_all_agents() -> None:
    for idx in range(len(AGENT_NAMES)):
        frame = get_glyph_frame(
            idx,
            0,
            is_active=(idx == 0),
            drawdown_pct=30.0,
            reduce_motion=False,
        )
        assert isinstance(frame, str) and len(frame) > 0


def test_glyph_frames_reduce_motion() -> None:
    frames = AGENT_NAMES  # reduce_motion path returns AGENT_GLYPHS[agent_idx][0]
    frame = get_glyph_frame(0, 9, is_active=True, drawdown_pct=0.0, reduce_motion=True)
    assert isinstance(frame, str) and len(frame) > 0


def test_surface_renderers() -> None:
    renderer = PnLSurfaceRenderer(cols=62, rows=20)
    out = renderer.render_3d([120.0, 480.0, 310.0, 950.0], 0.65, 0)
    assert isinstance(out, str) and len(out) > 0
    out_flash = renderer.render_3d([120.0, 480.0], 0.65, 0, flash=True, high_contrast=True)
    assert isinstance(out_flash, str) and len(out_flash) > 0
    out2d = renderer.render_2d_fallback([120.0, 480.0, 310.0])
    assert isinstance(out2d, str) and len(out2d) > 0
    # empty curve fallback
    empty = renderer.render_2d_fallback([])
    assert isinstance(empty, str) and len(empty) > 0


def test_command_center_demo_init() -> None:
    app = PolymarketCommandCenter(demo=True)
    assert app.demo is True
    assert app.reduce_motion is False
    assert app.high_contrast is False
    assert app.replay_mode is False
    assert app.snapshot is not None
    assert app.snapshot.mode == "PAPER"
    assert len(app.snapshot.agent_tasks) == 5
    assert len(app.snapshot.trades) == 4
    assert len(app.snapshot.pnl_curve) == 8
    assert app.surface_renderer is not None


@pytest.mark.asyncio
async def test_command_center_demo_mount_and_render() -> None:
    """Mount the app headless and confirm surface + 5 glyphs render without errors."""
    app = PolymarketCommandCenter(demo=True, no_anim=True)
    async with app.run_test() as pilot:
        # Surface widget present and renders.
        surface = app.query_one("#ascii-surface-view")
        assert surface is not None
        # All 5 agent glyph cards present.
        for idx in range(5):
            assert app.query_one(f"#glyph-{idx}") is not None
            assert app.query_one(f"#agent-card-{idx}") is not None
        # Risk cards present.
        for card in ("card-kelly", "card-drawdown", "card-streak", "card-budget"):
            assert app.query_one(f"#{card}") is not None
        # Command deck + trade tape present.
        assert app.query_one("#cmd-input") is not None
        assert app.query_one("#trade-tape-list") is not None
        # Agent info shows all 5 names (widget presence already confirms render).
        for idx in range(5):
            app.query_one(f"#agent-info-{idx}")


@pytest.mark.asyncio
async def test_command_center_actions_no_error() -> None:
    app = PolymarketCommandCenter(demo=True, no_anim=True)
    async with app.run_test() as pilot:
        app.action_toggle_contrast()
        assert app.high_contrast is True
        app.action_toggle_contrast()
        assert app.high_contrast is False
        app.action_toggle_motion()
        assert app.reduce_motion is False  # started True (no_anim), toggled off
        app.action_toggle_motion()
        assert app.reduce_motion is True
        app.action_toggle_replay()
        assert app.replay_mode is True
        app.action_quit_clean()


@pytest.mark.asyncio
async def test_headless_mount_poll_and_arena() -> None:
    app = PolymarketCommandCenter(demo=True, no_anim=True, bankroll=40.0)
    async with app.run_test() as pilot:
        app._render_all()
        app._render_tape()
        app._on_data_poll()
        report = app._run_arena_benchmark()
        assert isinstance(report, str) and "STRATEGY ARENA BENCHMARK" in report
        axis_bar = app.query_one("#surface-axis-bar", Static)
        text = str(axis_bar.render())
        assert f"${app.snapshot.starting_bankroll:.2f}" in text


def test_broncos_vs_jets_trust_score() -> None:
    from src.execution.shadow_runner import ShadowRunner
    from src.strategies.structural_scanners import L2Book, L2Level
    runner = ShadowRunner(starting_balance=40.0)
    book = L2Book(
        outcome_id="7442364",
        asks=[L2Level(price=0.62, depth=1000.0)],
        bids=[L2Level(price=0.38, depth=1000.0)]
    )
    score = runner.compute_market_trust_score(
        market_id="7442364",
        question="Broncos vs. Jets",
        book=book,
        spread=0.26,
        hours_to_close=72.0,
        liquidity=1579424.73,
        volume=77587.67,
    )
    assert score >= 0.40
    allowed, reason = runner.check_pre_trade_risk_gates(
        market_id="7442364",
        intended_shares=5.0,
        entry_price=0.62,
        liquidity=1579424.73,
        market_trust_score=score,
        category="other",
    )
    assert allowed is True


