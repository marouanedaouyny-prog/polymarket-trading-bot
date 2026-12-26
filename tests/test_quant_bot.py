"""
Unit tests for V3.0 Core Autonomous Quant Trading Bot (`QuantTradingBot`).
Covers Black-Scholes probability bounds & monotonicity, Quarter-Kelly sizing,
drawdown kill-switch, loss-streak cooldown, exact strike alignment, L2 imbalance
signals, multi-cycle position management (no KeyError), trailing take-profit, and
offline fail-closed behaviour.
"""
import asyncio
import tempfile
import sqlite3
from pathlib import Path
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

from src.trading.quant_bot import QuantTradingBot, black_scholes_binary_prob, match_exact_strike
from src.trading.live_paper_sim import LivePaperSimEngine


def test_black_scholes_binary_prob_bounds_and_monotonicity():
    p_itm = black_scholes_binary_prob(spot=105.0, strike=100.0, sigma=0.6, t_years=0.01)
    assert 0.03 <= p_itm <= 0.97
    assert p_itm > 0.5

    p_otm = black_scholes_binary_prob(spot=95.0, strike=100.0, sigma=0.6, t_years=0.01)
    assert 0.03 <= p_otm <= 0.97
    assert p_otm < 0.5

    p1 = black_scholes_binary_prob(spot=100.0, strike=100.0, sigma=0.5, t_years=0.01)
    p2 = black_scholes_binary_prob(spot=105.0, strike=100.0, sigma=0.5, t_years=0.01)
    assert p2 > p1


def test_quarter_kelly_sizing():
    bot = QuantTradingBot(bankroll_usd=40.0, max_stake_usd=5.0)
    stake = bot.compute_quarter_kelly_stake(edge=0.10, price=0.50, deployable_cash=40.0)
    assert 1.0 <= stake <= 5.0

    stake_zero = bot.compute_quarter_kelly_stake(edge=-0.02, price=0.50, deployable_cash=40.0)
    assert stake_zero == 0.0


def test_quant_bot_risk_gates_drawdown():
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = str(Path(tmpdir) / "quant_test.db")
        bot = QuantTradingBot(db_path=db_path, bankroll_usd=40.0)

        ok, reason = bot.check_risk_gates()
        assert ok is True
        assert reason == "OK"

        bot.engine.account["cash_usd"] = 30.0
        conn = sqlite3.connect(db_path)
        try:
            bot.engine._persist_account(conn)
            conn.commit()
        finally:
            conn.close()

        ok, reason = bot.check_risk_gates()
        assert ok is False
        assert "KILL_SWITCH_DRAWDOWN" in reason


def test_quant_bot_risk_gates_loss_streak():
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = str(Path(tmpdir) / "quant_test.db")
        bot = QuantTradingBot(db_path=db_path, bankroll_usd=40.0)

        now_iso = datetime.now(timezone.utc).isoformat()
        conn = sqlite3.connect(db_path)
        try:
            for i in range(3):
                conn.execute(
                    """
                    INSERT INTO sim_trades
                    (trade_id, market_id, question, strategy_id, action, shares, entry_price,
                     exit_price, gross_usd, fee_usd, slippage_usd, net_pnl_usd, balance_after_usd, reason, ts_utc)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (f"t{i}", "m1", "test q", "strat", "SETTLE_LOSS", 10.0, 0.50, 0.0, 0.0, 0.1, 0.0, -2.5, 37.5, "loss", now_iso)
                )
            conn.commit()
        finally:
            conn.close()

        ok, reason = bot.check_risk_gates()
        assert ok is False
        assert "LOSS_STREAK_COOLDOWN" in reason


def test_match_exact_strike_aligns_exact_t_start_and_none_when_missing():
    klines = [
        {"open_time": 1000 * 100, "open": 100.0},
        {"open_time": 1000 * 101, "open": 101.0},
        {"open_time": 1000 * 103, "open": 103.0},
    ]
    assert match_exact_strike(klines, 101) == 101.0
    # Exact match only: t_start 102 is not present -> None (never fall back to older candle)
    assert match_exact_strike(klines, 102) is None
    assert match_exact_strike(klines, 999) is None


def _gamma_markets_response():
    class _MockResp:
        def __init__(self, data):
            self._data = data
            self.status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def json(self):
            return self._data

    return _MockResp([{
        "id": "m_l2",
        "question": "Will rates rise?",
        "category": "politics",
        "clobTokenIds": '["yes_tk", "no_tk"]',
        "active": True,
        "closed": False,
    }])


def test_l2_imbalance_buy_signal_and_reject_wide_spread():
    # microprice at best_ask gives edge ≈ -fee, so use permissive min_edge
    bot = QuantTradingBot(bankroll_usd=40.0, max_stake_usd=5.0, min_edge=-0.02)

    async def run():
        # Scenario 1: wide spread (0.40 -> 0.55 > 0.03) -> reject
        wide_book = {"bids": [{"price": 0.40, "size": 100.0}], "asks": [{"price": 0.55, "size": 100.0}]}
        with patch.object(QuantTradingBot, "fetch_clob_orderbook", new=AsyncMock(return_value=wide_book)):
            mock_session = MagicMock()
            mock_resp = _gamma_markets_response()
            mock_session.get.return_value.__aenter__.return_value = mock_resp
            mock_session.get.return_value.__aexit__.return_value = None
            signals = await bot.evaluate_l2_imbalance_signals(mock_session)
            assert signals == []

        # Scenario 2: bid-heavy imbalance -> BUY_YES signal
        imbalanced_book = {
            "bids": [{"price": 0.80, "size": 200.0}] * 5,
            "asks": [{"price": 0.81, "size": 10.0}] * 5,
        }
        with patch.object(QuantTradingBot, "fetch_clob_orderbook", new=AsyncMock(return_value=imbalanced_book)):
            mock_session = MagicMock()
            mock_resp = _gamma_markets_response()
            mock_session.get.return_value.__aenter__.return_value = mock_resp
            mock_session.get.return_value.__aexit__.return_value = None
            signals = await bot.evaluate_l2_imbalance_signals(mock_session)
            assert len(signals) == 1, signals
            sig = signals[0]
            assert sig["action"] == "BUY_YES"
            assert sig["market_id"] == "m_l2"
            assert sig["token_id"] == "yes_tk"
            assert sig["strategy"] == "l2_imbalance"
            assert sig["category"] == "politics"

    asyncio.run(run())


def test_multi_cycle_run_cycle_no_keyerror(tmp_path):
    """Cycle 1 opens a position; Cycle 2 manages it without KeyError('token_id')."""
    bot = QuantTradingBot(db_path=str(tmp_path / "mc.db"), bankroll_usd=40.0, max_open_positions=4)
    book = {"bids": [{"price": 0.51, "size": 100.0}], "asks": [{"price": 0.52, "size": 100.0}]}
    signal = {
        "market_id": "m1", "question": "Q?", "token_id": "yes_tk",
        "action": "BUY_YES", "fair_prob": 0.60, "price": 0.52, "edge": 0.05,
        "strategy": "spot_bs", "category": "crypto", "reason": "r",
    }

    async def run():
        with (
            patch.object(QuantTradingBot, "evaluate_spot_bs_signals", new=AsyncMock()) as mock_spot,
            patch.object(QuantTradingBot, "evaluate_l2_imbalance_signals", new=AsyncMock()) as mock_l2,
            patch.object(QuantTradingBot, "fetch_clob_orderbook", new=AsyncMock()) as mock_book,
            patch.object(QuantTradingBot, "_resolve_token_id", new=AsyncMock()) as mock_token,
            patch.object(LivePaperSimEngine, "_check_open_position_resolutions", new=AsyncMock()) as mock_res,
        ):
            mock_spot.return_value = [signal]
            mock_l2.return_value = []
            mock_book.return_value = book
            mock_token.return_value = "yes_tk"
            mock_res.return_value = None

            # Cycle 1 -> opens a position
            state1 = await bot.run_cycle()
            assert len(state1["open_positions"]) == 1, state1["open_positions"]

            # Cycle 2 -> manage must not raise KeyError('token_id')
            mock_spot.return_value = []
            state2 = await bot.run_cycle()
            assert len(state2["open_positions"]) == 1

    asyncio.run(run())


def test_trailing_take_profit_exit(tmp_path):
    """Trailing TP (+12% peak, 5% pullback) exits; hard TP/SL must not fire first."""
    eng = LivePaperSimEngine(
        db_path=str(tmp_path / "tp.db"), starting_bankroll_usd=40.0,
        take_profit_pct=0.50, stop_loss_pct=0.15,
    )
    eng.open_position("m_tp", "Will it moon?", "crypto_updown", "YES",
                      {"bids": [{"price": 0.49, "size": 100.0}], "asks": [{"price": 0.50, "size": 100.0}]})

    bot = QuantTradingBot(db_path=str(tmp_path / "tp_bot.db"), bankroll_usd=40.0)
    bot.engine = eng
    bot.peak_bids = {}

    book_peak = {"bids": [{"price": 0.60, "size": 100.0}], "asks": [{"price": 0.61, "size": 100.0}]}
    book_pullback = {"bids": [{"price": 0.57, "size": 100.0}], "asks": [{"price": 0.58, "size": 100.0}]}

    async def run():
        with (
            patch.object(QuantTradingBot, "_resolve_token_id", new=AsyncMock()) as mock_token,
            patch.object(QuantTradingBot, "fetch_clob_orderbook", new=AsyncMock()) as mock_book,
        ):
            mock_token.return_value = "yes_tk"
            mock_book.side_effect = [book_peak, book_pullback]

            # Cycle A: bid rallies to 0.60 -> peak set, no trailing exit (no pullback yet), no hard TP (tp=50% -> 0.75)
            await bot.manage_open_positions_and_trailing_tp(None)
            assert "m_tp" in eng.open_positions
            assert bot.peak_bids.get("m_tp") == 0.60

            # Cycle B: bid pulls back to 0.57 from peak 0.60 -> gain 14%>=12%, pullback 5%>=5% -> trailing exit
            await bot.manage_open_positions_and_trailing_tp(None)
            assert "m_tp" not in eng.open_positions, "position should be closed by trailing TP"
            assert "m_tp" not in bot.peak_bids

    asyncio.run(run())


def test_run_cycle_fail_closed_when_no_signals(tmp_path):
    """With no actionable signals (offline/empty market data), run_cycle completes with zero trades."""
    bot = QuantTradingBot(db_path=str(tmp_path / "offline.db"), bankroll_usd=40.0)

    async def run():
        with (
            patch.object(QuantTradingBot, "evaluate_spot_bs_signals", new=AsyncMock()) as mock_spot,
            patch.object(QuantTradingBot, "evaluate_l2_imbalance_signals", new=AsyncMock()) as mock_l2,
            patch.object(LivePaperSimEngine, "_check_open_position_resolutions", new=AsyncMock()) as mock_res,
        ):
            mock_spot.return_value = []
            mock_l2.return_value = []
            mock_res.return_value = None

            state = await bot.run_cycle()
            assert state["open_positions"] == []
            assert state["account"]["cash_usd"] == 40.0
            assert state["account"]["equity_usd"] == 40.0

    asyncio.run(run())
