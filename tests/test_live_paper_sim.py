"""
Comprehensive Unit & Invariant Tests for V3.0 Phase 1 LivePaperSimEngine.
"""
import asyncio
import math
from unittest.mock import AsyncMock, patch

import pytest

from src.trading.live_paper_sim import LivePaperSimEngine


def _book(bid: float, ask: float, size: float = 200.0):
    return {
        "bids": [{"price": bid, "size": size}, {"price": round(max(0.01, bid - 0.01), 4), "size": size}],
        "asks": [{"price": ask, "size": size}, {"price": round(min(0.99, ask + 0.01), 4), "size": size}],
    }


def _assert_accounting_invariant(state: dict) -> None:
    acc = state["account"]
    lhs = acc["starting_bankroll_usd"] + acc["realized_pnl_usd"] + acc["unrealized_pnl_usd"]
    assert math.isclose(lhs, acc["equity_usd"], abs_tol=1e-4), f"Drift: {lhs} != {acc['equity_usd']}"
    expected_equity = acc["cash_usd"] + acc["open_mark_value_usd"]
    assert math.isclose(expected_equity, acc["equity_usd"], abs_tol=1e-4)


def test_buy_yes_fill_and_exact_cash_deduction(tmp_path):
    eng = LivePaperSimEngine(db_path=str(tmp_path / "sim.db"), starting_bankroll_usd=40.0, max_stake_per_trade_usd=5.0)
    tr = eng.open_position("m1", "Will BTC hit 120k?", "event_yesno", "YES", _book(0.49, 0.51), strategy_id="test")
    assert tr is not None
    assert tr["action"] == "BUY_YES"
    state = eng.get_dashboard_state()
    acc = state["account"]
    assert acc["cash_usd"] < 40.0
    assert acc["deployed_usd"] <= 5.05
    assert acc["total_closed_trades"] == 0
    assert acc["win_rate"] == 0.0
    _assert_accounting_invariant(state)


def test_buy_no_fill_and_exact_fee_math(tmp_path):
    eng = LivePaperSimEngine(db_path=str(tmp_path / "sim.db"), starting_bankroll_usd=40.0, max_stake_per_trade_usd=5.0)
    # YES book bid=0.59, ask=0.61 -> NO ask=0.41, NO bid=0.39
    tr = eng.open_position("m2", "Will ETH drop?", "crypto_updown", "NO", _book(0.59, 0.61), strategy_id="test")
    assert tr is not None
    assert tr["action"] == "BUY_NO"
    assert math.isclose(tr["entry_price"], 0.41, abs_tol=0.01)
    assert tr["fee_usd"] > 0.0
    state = eng.get_dashboard_state()
    assert state["open_positions"][0]["side"] == "NO"
    _assert_accounting_invariant(state)


def test_take_profit_exit_logs_sell_exit(tmp_path):
    eng = LivePaperSimEngine(db_path=str(tmp_path / "sim.db"), starting_bankroll_usd=40.0, take_profit_pct=0.20)
    eng.open_position("m_tp", "TP Market", "event_yesno", "YES", _book(0.49, 0.50))
    exit_tr = eng.mark_and_check_exits("m_tp", _book(0.62, 0.64))
    assert exit_tr is not None
    assert exit_tr["action"] == "SELL_EXIT"
    assert exit_tr["reason"] == "take_profit"
    assert exit_tr["net_pnl_usd"] > 0.0
    state = eng.get_dashboard_state()
    assert len(state["open_positions"]) == 0
    assert state["account"]["wins"] == 1
    assert state["account"]["total_closed_trades"] == 1
    assert state["account"]["win_rate"] == 1.0
    _assert_accounting_invariant(state)


def test_stop_loss_exit_logs_sell_exit_and_cooldown(tmp_path):
    eng = LivePaperSimEngine(
        db_path=str(tmp_path / "sim.db"), starting_bankroll_usd=40.0, stop_loss_pct=0.15, reentry_cooldown_sec=300
    )
    eng.open_position("m_sl", "SL Market", "event_yesno", "YES", _book(0.49, 0.50))
    exit_tr = eng.mark_and_check_exits("m_sl", _book(0.40, 0.42))
    assert exit_tr is not None
    assert exit_tr["action"] == "SELL_EXIT"
    assert exit_tr["reason"] == "stop_loss"
    assert exit_tr["net_pnl_usd"] < 0.0
    # Immediate re-entry must be blocked by cooldown
    assert eng.open_position("m_sl", "SL Market", "event_yesno", "YES", _book(0.49, 0.50)) is None
    state = eng.get_dashboard_state()
    assert state["account"]["losses"] == 1
    assert state["account"]["win_rate"] == 0.0
    _assert_accounting_invariant(state)


def test_binary_settlement_win_and_loss(tmp_path):
    eng = LivePaperSimEngine(db_path=str(tmp_path / "sim.db"), starting_bankroll_usd=40.0)
    eng.open_position("m_win", "Win Market", "crypto_updown", "YES", _book(0.49, 0.50))
    eng.open_position("m_loss", "Loss Market", "crypto_updown", "YES", _book(0.49, 0.50))
    w = eng.settle_position("m_win", outcome=1)
    l = eng.settle_position("m_loss", outcome=0)
    assert w["action"] == "SETTLE_WIN" and w["exit_price"] == 1.0 and w["net_pnl_usd"] > 0.0
    assert l["action"] == "SETTLE_LOSS" and l["exit_price"] == 0.0 and l["net_pnl_usd"] < 0.0
    state = eng.get_dashboard_state()
    assert state["account"]["wins"] == 1
    assert state["account"]["losses"] == 1
    assert state["account"]["win_rate"] == 0.5
    _assert_accounting_invariant(state)


def test_sqlite_restart_persistence_and_reset(tmp_path):
    db = str(tmp_path / "persist.db")
    eng1 = LivePaperSimEngine(db_path=db, starting_bankroll_usd=40.0)
    eng1.open_position("m_p1", "Persist Q1", "event_yesno", "YES", _book(0.49, 0.51))
    eng1.open_position("m_p2", "Persist Q2", "event_yesno", "YES", _book(0.49, 0.51))
    eng1.settle_position("m_p2", outcome=1)
    s1 = eng1.get_dashboard_state()

    # Re-instantiate fresh engine from same SQLite DB
    eng2 = LivePaperSimEngine(db_path=db, starting_bankroll_usd=999.0)
    s2 = eng2.get_dashboard_state()
    assert math.isclose(s2["account"]["cash_usd"], s1["account"]["cash_usd"], abs_tol=1e-6)
    assert math.isclose(s2["account"]["realized_pnl_usd"], s1["account"]["realized_pnl_usd"], abs_tol=1e-6)
    assert len(s2["open_positions"]) == 1
    assert s2["open_positions"][0]["market_id"] == "m_p1"
    assert len(s2["recent_trades"]) == 3
    _assert_accounting_invariant(s2)

    # Reset restores exact fresh bankroll
    eng2.reset(bankroll_usd=40.0)
    s3 = eng2.get_dashboard_state()
    assert s3["account"]["cash_usd"] == 40.0
    assert s3["account"]["equity_usd"] == 40.0
    assert s3["account"]["realized_pnl_usd"] == 0.0
    assert len(s3["open_positions"]) == 0
    assert len(s3["recent_trades"]) == 0


def test_blocks_penny_junk_and_empty_book_and_duplicates_and_limits(tmp_path):
    eng = LivePaperSimEngine(
        db_path=str(tmp_path / "guards.db"), starting_bankroll_usd=40.0, max_open_positions=2, max_stake_per_trade_usd=5.0
    )
    # Empty book -> fail closed
    assert eng.open_position("m_empty", "Empty", "event_yesno", "YES", {"bids": [], "asks": []}) is None
    # Penny junk (< 0.05) -> rejected
    assert eng.open_position("m_penny", "Penny", "event_yesno", "YES", _book(0.002, 0.004)) is None
    # Wide spread (> 0.08) -> rejected
    assert eng.open_position("m_wide", "Wide", "event_yesno", "YES", _book(0.40, 0.55)) is None

    # Open 2 valid positions
    assert eng.open_position("m_ok1", "OK 1", "event_yesno", "YES", _book(0.49, 0.51)) is not None
    # Duplicate market_id -> rejected
    assert eng.open_position("m_ok1", "OK 1", "event_yesno", "YES", _book(0.49, 0.51)) is None
    assert eng.open_position("m_ok2", "OK 2", "event_yesno", "YES", _book(0.49, 0.51)) is not None
    # 3rd position exceeds max_open_positions=2 -> rejected
    assert eng.open_position("m_ok3", "OK 3", "event_yesno", "YES", _book(0.49, 0.51)) is None


def test_run_cycle_ai_decisions_hook_and_no_fake_default(tmp_path):
    eng = LivePaperSimEngine(db_path=str(tmp_path / "cycle.db"), starting_bankroll_usd=40.0)
    mock_markets = [
        {"id": "m_ai", "question": "Will Fed cut rates?", "domain": "event_yesno", "volume24hr": 50000.0, "liquidity": 10000.0, "clobTokenIds": ["y1", "n1"]},
        {"id": "m_hold", "question": "Will Rain tomorrow?", "domain": "event_yesno", "volume24hr": 20000.0, "liquidity": 5000.0, "clobTokenIds": ["y2", "n2"]},
    ]
    with patch.object(eng, "_fetch_active_markets", new=AsyncMock(return_value=mock_markets)),          patch.object(eng, "_fetch_orderbook", new=AsyncMock(return_value=_book(0.49, 0.51))),          patch.object(eng, "_check_open_position_resolutions", new=AsyncMock(return_value=None)):
        state = asyncio.run(eng.run_cycle(
            limit=5,
            ai_decisions={"m_ai": {"fair_probability": 0.72, "action": "BUY_YES", "summary": "Swarm 72% YES"}},
        ))

    assert len(state["open_positions"]) == 1
    assert state["open_positions"][0]["market_id"] == "m_ai"
    by_id = {m["market_id"]: m for m in state["tracked_markets"]}
    assert by_id["m_ai"]["ai_fair_prob"] == 0.72
    assert by_id["m_ai"]["ai_action"] == "BUY_YES"
    assert by_id["m_ai"]["question"] == "Will Fed cut rates?"
    # Unanalyzed market must NEVER default to 0.50 / buy
    assert by_id["m_hold"]["ai_fair_prob"] is None
    assert by_id["m_hold"]["ai_action"] == "HOLD"
    _assert_accounting_invariant(state)


def test_run_cycle_fail_closed_when_offline(tmp_path):
    eng = LivePaperSimEngine(db_path=str(tmp_path / "offline.db"), starting_bankroll_usd=40.0)
    with patch.object(eng, "_fetch_active_markets", new=AsyncMock(return_value=[])),          patch.object(eng, "_check_open_position_resolutions", new=AsyncMock(return_value=None)):
        state = asyncio.run(eng.run_cycle(limit=5))
    assert state["tracked_markets"] == []
    assert state["open_positions"] == []
    assert state["account"]["cash_usd"] == 40.0
    assert state["account"]["equity_usd"] == 40.0
