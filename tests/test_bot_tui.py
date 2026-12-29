"""
V3.0 Phase 3 — Unit tests for the bot_tui dashboard renderer and --cycles 1 smoke run.
"""
import importlib.util
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from rich.console import Console

REPO_ROOT = Path(__file__).resolve().parent.parent
_SPEC = importlib.util.spec_from_file_location(
    "bot_tui", REPO_ROOT / "scripts" / "tools" / "bot_tui.py"
)
bot_tui = importlib.util.module_from_spec(_SPEC)
sys.modules.setdefault("bot_tui", bot_tui)
_SPEC.loader.exec_module(bot_tui)


def _render(state, cycle=1, interval=8, last_utc="2026-12-26T06:00:00+00:00", profile="high_winrate"):
    console = Console(record=True, width=220, force_terminal=True)
    console.print(bot_tui.build_dashboard_renderable(state, cycle, interval, last_utc, profile=profile))
    return console.export_text()


def _populated_state():
    return {
        "account": {
            "starting_bankroll_usd": 40.0,
            "cash_usd": 30.0,
            "deployed_usd": 5.1,
            "equity_usd": 40.25,
            "realized_pnl_usd": 1.25,
            "unrealized_pnl_usd": 0.4,
            "total_fees_usd": 0.12,
            "win_rate": 0.5,
            "wins": 1,
            "total_closed_trades": 2,
        },
        "risk_status": {"ok": True, "reason": "OK"},
        "open_positions": [
            {
                "market_id": "mkt_123",
                "question": "Will BTC be up at 6:05 PM UTC?",
                "side": "YES",
                "strategy_id": "spot_bs",
                "shares": 10.0,
                "entry_price": 0.51,
                "mark_price": 0.55,
            }
        ],
        "signals": [
            {
                "strategy": "spot_bs",
                "action": "HOLD",
                "fair_prob": 0.40,
                "price": 0.50,
                "edge": 0.01,
                "question": "Will ETH be up?",
                "reason": "spread too wide",
            },
            {
                "strategy": "l2_imbalance",
                "action": "BUY_YES",
                "fair_prob": 0.70,
                "price": 0.58,
                "edge": 0.09,
                "question": "Will rates rise?",
                "reason": "imbalance 0.72",
            },
        ],
        "recent_trades": [
            {
                "ts_utc": "2026-12-26T05:59:01+00:00",
                "action": "SETTLE_WIN",
                "market_id": "mkt_999",
                "question": "BTC up 5m?",
                "entry_price": 0.48,
                "exit_price": 1.0,
                "shares": 10.0,
                "fee_usd": 0.05,
                "net_pnl_usd": 5.15,
                "reason": "resolved YES",
            }
        ],
    }


def test_render_populated_state_pass():
    text = _render(_populated_state())
    assert "HIGH_WINRATE" in text
    assert "PASS" in text
    assert "Equity" in text and "40.25" in text
    assert "Will BTC be up" in text  # open position question
    assert "BUY_YES" in text  # signal action
    assert "5.15" in text  # trade PnL
    assert "HALTED" not in text


def test_render_populated_state_halted():
    state = _populated_state()
    state["risk_status"] = {"ok": False, "reason": "KILL_SWITCH_DRAWDOWN: Equity 33.00 down 17.5% from starting 40.00"}
    state["account"]["equity_usd"] = 33.0
    text = _render(state)
    assert "HALTED" in text
    assert "KILL_SWITCH_DRAWDOWN" in text
    assert "17.5%" in text
    assert "PASS" not in text


def test_render_empty_state():
    state = {
        "account": {"starting_bankroll_usd": 40.0, "cash_usd": 40.0, "equity_usd": 40.0},
        "risk_status": {"ok": True, "reason": "OK"},
        "open_positions": [],
        "recent_trades": [],
        "signals": [],
    }
    text = _render(state, cycle=0)
    assert "HIGH_WINRATE" in text
    assert "PASS" in text
    assert "(no open positions)" in text
    assert "(no live signals)" in text
    assert "(no trades yet)" in text


def test_cycles_one_exits_cleanly_with_mocked_run_cycle(tmp_path, monkeypatch):
    """--cycles 1 end-to-end with mocked QuantTradingBot.run_cycle exits with code 0."""
    state = _populated_state()
    argv = [
        "bot_tui.py",
        "--db", str(tmp_path / "tui_smoke.db"),
        "--bankroll", "40",
        "--cycles", "1",
        "--interval", "0",
        "--limit", "8",
        "--reset",
    ]
    monkeypatch.setattr(sys, "argv", argv)
    with patch(
        "src.trading.quant_bot.QuantTradingBot.run_cycle",
        new=AsyncMock(return_value=state),
    ):
        bot_tui.main()  # completing without exception == clean exit (code 0)


def test_duration_002_executes_at_least_two_cycles(tmp_path, monkeypatch):
    """--duration-hours 0.002 (~7.2s) runs >=2 cycles then exits cleanly at deadline."""
    call_count = {"n": 0}
    state = _populated_state()

    async def fake_run_cycle(*args, **kwargs):
        call_count["n"] += 1
        return state

    argv = [
        "bot_tui.py",
        "--db", str(tmp_path / "tui_dur.db"),
        "--bankroll", "40",
        "--duration-hours", "0.002",
        "--interval", "0",
        "--limit", "8",
        "--reset",
    ]
    monkeypatch.setattr(sys, "argv", argv)
    mock_cycle = AsyncMock(side_effect=fake_run_cycle)
    with patch(
        "src.trading.quant_bot.QuantTradingBot.run_cycle",
        new=mock_cycle,
    ):
        bot_tui.main()  # exiting without exception == clean exit (code 0)
    assert call_count["n"] >= 2, f"expected >=2 cycles before duration deadline, got {call_count['n']}"
