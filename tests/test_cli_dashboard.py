"""
Headless test for cli_dashboard.py (delegation to ui.app).

cli_dashboard.py is now a thin entrypoint that delegates to
`ui.app:main` with `--engine` set by default, launching the Cinematic
Command Center TUI and spawning `scripts/tools/run_shadow_live.py` as a
background shadow engine.

Verifies the delegation target imports/instantiates without requiring
Textual's async run_test() (which has layout engine issues on Windows).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.tools.cli_dashboard import main as cli_main
from ui.app import PolymarketCommandCenter

SHADOW_DIR = Path("data/shadow")
TRADES_LEDGER = SHADOW_DIR / "trades_history.jsonl"


def test_cli_dashboard_delegates_to_ui_app() -> None:
    """cli_dashboard.main is a callable wrapper over ui.app.main."""
    assert callable(cli_main)
    import scripts.tools.cli_dashboard as cd

    # cli_dashboard exposes `main` (the delegation wrapper), not DashboardApp.
    assert hasattr(cd, "main")
    assert not hasattr(cd, "DashboardApp")


def test_command_center_instantiates() -> None:
    """PolymarketCommandCenter can be imported and instantiated with demo data."""
    app = PolymarketCommandCenter(demo=True, no_anim=True)
    assert app.demo is True
    assert app.reduce_motion is True
    assert app.replay_mode is False
    assert app.snapshot is not None
    assert app.snapshot.mode == "PAPER"
    assert app.surface_renderer is not None


def test_command_center_has_bindings() -> None:
    """The command center defines the expected key bindings."""
    app = PolymarketCommandCenter(demo=True, no_anim=True)
    binding_keys = {b.key for b in app.BINDINGS}
    assert "q" in binding_keys
    assert "/" in binding_keys
    assert "t" in binding_keys
    assert "r" in binding_keys


def test_trades_ledger_is_jsonl() -> None:
    """trades_history.jsonl exists and contains valid JSONL records (or is empty)."""
    if not TRADES_LEDGER.exists():
        pytest.skip("trades_history.jsonl not yet created")
    with open(TRADES_LEDGER, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            rec = json.loads(line)
            assert "event" in rec
            assert rec["event"] in ("OPEN", "CLOSE")
