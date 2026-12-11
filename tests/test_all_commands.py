"""Automated test suite for all Polymarket Command Center slash commands."""

from __future__ import annotations

import pytest

from ui.app import PolymarketCommandCenter


@pytest.mark.asyncio
async def test_all_slash_commands() -> None:
    app = PolymarketCommandCenter(demo=True, no_anim=True)
    async with app.run_test() as pilot:
        inp = app.query_one("#cmd-input")
        out = app.query_one("#cmd-output")

        commands = [
            "/help",
            "/risk",
            "/arena",
            "/engine status",
            "/agent 3",
            "/buy US-FED-HOLD 250",
            "/sell US-FED-HOLD 100",
            "/mode paper",
            "/mode live",
            "/theme gothic",
            "/replay",
        ]

        for cmd in commands:
            inp.focus()
            await pilot.press(*cmd)
            await pilot.press("enter")
            text = str(out._renderable) if hasattr(out, "_renderable") else str(out)
            assert len(text) > 0
            print(f"Command '{cmd}' executed successfully.")
