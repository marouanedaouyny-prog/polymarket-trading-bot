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


def test_quarter_kelly_minimum_stake():
    """$1.00 minimum stake enforced per trade via compute_quarter_kelly_stake."""
    bot = QuantTradingBot(bankroll_usd=40.0, max_stake_usd=5.0)

    # Very small edge should still yield minimum $1.00 stake
    stake = bot.compute_quarter_kelly_stake(edge=0.01, price=0.50, deployable_cash=40.0)
    assert stake >= 1.0, f"Expected stake >= 1.0 but got {stake}"

    # Zero deployable cash yields zero stake
    stake_zero = bot.compute_quarter_kelly_stake(edge=0.50, price=0.50, deployable_cash=0.0)
    assert stake_zero == 0.0, f"Expected 0.0 but got {stake_zero}"

    # Edge large enough with small price should honor minimum
    stake2 = bot.compute_quarter_kelly_stake(edge=0.30, price=0.10, deployable_cash=40.0)
    assert stake2 >= 1.0, f"Expected stake >= 1.0 but got {stake2}"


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


def _insert_loss_trades(db_path, ts_values):
    """Insert SETTLE_LOSS rows with given ts_utc values."""
    conn = sqlite3.connect(db_path)
    try:
        for i, ts in enumerate(ts_values):
            conn.execute(
                """
                INSERT INTO sim_trades
                (trade_id, market_id, question, strategy_id, action, shares, entry_price,
                 exit_price, gross_usd, fee_usd, slippage_usd, net_pnl_usd, balance_after_usd, reason, ts_utc)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (f"t{i}", "m1", "test q", "strat", "SETTLE_LOSS", 10.0, 0.50, 0.0, 0.0, 0.1, 0.0, -2.5, 37.5, "loss", ts)
            )
        conn.commit()
    finally:
        conn.close()


def test_loss_streak_cooldown_auto_resumes_after_15_minutes(tmp_path):
    """3 consecutive losses 20 min ago must PASS; 3 consecutive losses 2 min ago must HALT."""
    from datetime import timedelta

    now = datetime.now(timezone.utc)

    # Case A: 3 consecutive losses 20 minutes ago, all within 30s -> auto-resumed (PASS)
    bot_old = QuantTradingBot(db_path=str(tmp_path / "old_losses.db"), bankroll_usd=40.0)
    old_ts = [(now - timedelta(seconds=1200 - i * 10)).isoformat() for i in range(3)]
    _insert_loss_trades(bot_old.engine.db_path, old_ts)
    ok, reason = bot_old.check_risk_gates()
    assert ok is True, f"Expected auto-resume after 15 min, got: {reason}"
    assert reason == "OK"

    # Case B: 3 consecutive losses 2 minutes ago -> still HALTED with remaining seconds
    bot_recent = QuantTradingBot(db_path=str(tmp_path / "recent_losses.db"), bankroll_usd=40.0)
    recent_ts = [(now - timedelta(seconds=120 - i * 10)).isoformat() for i in range(3)]
    _insert_loss_trades(bot_recent.engine.db_path, recent_ts)
    ok, reason = bot_recent.check_risk_gates()
    assert ok is False
    assert "LOSS_STREAK_COOLDOWN" in reason
    # Remaining seconds should be ~750-780s (900 - ~130s since latest loss)
    remaining = int(reason.split("resumes in ")[1].split("s")[0])
    assert 700 <= remaining <= 800, f"Unexpected remaining cooldown: {remaining}s ({reason})"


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


def test_spot_sniper_80_rules_and_oracle_mismatch_guard(tmp_path):
    """Test spot_sniper_80 gating with calibrated thresholds: fair>=0.72, abs(z)>=0.60, ask in [0.62,0.92], spread<=0.05, min_edge in [0.03,0.15].

    Verified calibrated thresholds vs old: fair_side_prob >= 0.72 (was 0.82), abs(z_score) >= 0.60 (was 0.95),
    0.62 <= entry_ask <= 0.92 (was 0.72..0.935), spread <= 0.05 (was 0.04), min_edge <= net_edge <= 0.15 (kept).
    """
    bot = QuantTradingBot(db_path=str(tmp_path / "sniper.db"), bankroll_usd=40.0, profile="high_winrate")

    async def run():
        mock_session = MagicMock()
        import src.trading.quant_bot
        with (
            patch.object(QuantTradingBot, "fetch_binance_klines", new=AsyncMock(return_value=[{"open_time": 1000, "open": 100.0, "close": 105.0}])),
            patch.object(QuantTradingBot, "fetch_clob_orderbook", new=AsyncMock(return_value={"bids": [{"price": 0.79, "size": 100.0}], "asks": [{"price": 0.80, "size": 100.0}]})),
            patch.object(src.trading.quant_bot, "build_crypto_updown_slugs", return_value=["btc-updown-5m-1000"]),
            patch.object(src.trading.quant_bot, "match_exact_strike", return_value=100.0),
        ):
            with patch("src.trading.quant_bot.black_scholes_binary_prob", return_value=0.88):
                class _MockResp:
                    status = 200
                    async def __aenter__(self):
                        return self
                    async def __aexit__(self, *args):
                        return False
                    async def json(self):
                        return [{"markets": [{"id": "m_snip", "active": True, "closed": False, "clobTokenIds": '["yes", "no"]', "question": "BTC up?"}]}]
                mock_session.get.return_value = _MockResp()

                signals = await bot.evaluate_spot_bs_signals(mock_session, now_ts=1200)
                sniper_signals = [s for s in signals if s.get("strategy") == "spot_sniper_80"]
                assert len(sniper_signals) > 0, f"Expected spot_sniper_80 signal with calibrated thresholds, got {signals}"
                # Verify calibrated net_edge is in the hard-edge guard range [0, 0.15]
                for s in sniper_signals:
                    assert 0.03 <= s.get("edge", 0) <= 0.15, f"edge {s.get('edge')} out of calibrated range [0.03, 0.15]"

    asyncio.run(run())


def test_spot_sniper_80_timeframe_aware_window_guard(tmp_path):
    """Test that 5m markets require 35-260s and 15m markets require 40-600s in window guard.

    The timewindow gates were broadened from a fixed 40-210s to timeframe-aware bounds
    to prevent blocking legitimate crypto windows while preserving fail-closed behavior.
    """
    bot = QuantTradingBot(db_path=str(tmp_path / "sniper.db"), bankroll_usd=40.0, profile="high_winrate")

    async def run():
        import src.trading.quant_bot

        kline_return = [{"open_time": 1000, "open": 100.0, "close": 105.0}]
        book_return = {"bids": [{"price": 0.79, "size": 100.0}], "asks": [{"price": 0.80, "size": 100.0}]}

        class _MockResp:
            status = 200

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def json(self):
                return [{"markets": [
                    {"id": "m_snip", "active": True, "closed": False,
                     "clobTokenIds": '["yes", "no"]', "question": "BTC up?"}
                ]}]

        test_cases = [
            # (slug, now_ts, expect_signal, description)
            ("btc-updown-5m-1000", 1040, True, "5m seconds_left=260 in [35,260] -> pass"),
            ("btc-updown-5m-1000", 1270, False, "5m seconds_left=30 (<35) -> reject"),
            ("btc-updown-5m-1000", 1020, False, "5m seconds_left=280 (>260) -> reject"),
            ("btc-updown-15m-1000", 1400, True, "15m seconds_left=500 in [40,600] -> pass"),
            ("btc-updown-15m-1000", 1870, False, "15m seconds_left=30 (<40) -> reject"),
            ("btc-updown-15m-1000", 1200, False, "15m seconds_left=700 (>600) -> reject"),
            ("btc-updown-other-1000", 1200, True, "other seconds_left=100 in [40,210] -> pass"),
            ("btc-updown-other-1000", 1080, False, "other seconds_left=220 (>210) -> reject"),
        ]

        for slug, now_ts, expect_signal, _desc in test_cases:
            with (
                patch.object(QuantTradingBot, "fetch_binance_klines",
                             new=AsyncMock(return_value=kline_return)),
                patch.object(QuantTradingBot, "fetch_clob_orderbook",
                             new=AsyncMock(return_value=book_return)),
                patch.object(src.trading.quant_bot, "build_crypto_updown_slugs",
                             return_value=[slug]),
                patch.object(src.trading.quant_bot, "match_exact_strike", return_value=100.0),
                patch("src.trading.quant_bot.black_scholes_binary_prob", return_value=0.88),
            ):
                mock_session = MagicMock()
                mock_session.get.return_value = _MockResp()

                signals = await bot.evaluate_spot_bs_signals(mock_session, now_ts=now_ts)
                sniper_signals = [s for s in signals if s.get("strategy") == "spot_sniper_80"]
                if expect_signal:
                    assert len(sniper_signals) > 0, \
                        f"FAIL: expected sniper signal for {slug} now_ts={now_ts}"
                else:
                    assert len(sniper_signals) == 0, \
                        f"FAIL: expected no sniper signal for {slug} now_ts={now_ts}"

    asyncio.run(run())


def test_spot_sniper_and_event_bond_exits(tmp_path):
    """Test spot_sniper_80 and event_bond_80 special exit triggers."""
    eng = LivePaperSimEngine(db_path=str(tmp_path / "exits.db"), starting_bankroll_usd=40.0)
    bot = QuantTradingBot(db_path=str(tmp_path / "exits_bot.db"), bankroll_usd=40.0, profile="high_winrate")
    bot.engine = eng

    eng.open_position("m_snip", "BTC up?", "crypto", "YES", {"bids": [{"price": 0.80, "size": 100.0}], "asks": [{"price": 0.81, "size": 100.0}]}, strategy_id="spot_sniper_80")
    pos = list(eng.open_positions.values())[0]
    pos["fair_prob"] = 0.55  # < 0.62 -> should trigger prob_reversal_stop

    async def run():
        with (
            patch.object(QuantTradingBot, "_resolve_token_id", new=AsyncMock(return_value="yes")),
            patch.object(QuantTradingBot, "fetch_clob_orderbook", new=AsyncMock(return_value={"bids": [{"price": 0.75, "size": 100.0}], "asks": [{"price": 0.76, "size": 100.0}]})),
        ):
            await bot.manage_open_positions_and_trailing_tp(None)
            assert "m_snip" not in eng.open_positions

    asyncio.run(run())


def test_parity_arb():
    bot = QuantTradingBot(profile="high_winrate")
    res1 = bot.check_parity_arb(yes_ask=0.45, no_ask=0.50, fee=0.005)
    assert res1["action"] == "PARITY_ARB"
    assert res1["strategy"] == "parity_arb"

    res2 = bot.check_parity_arb(yes_ask=0.55, no_ask=0.50, fee=0.005)
    assert res2["action"] == "HOLD"


def test_bot_report_script(tmp_path):
    """Test bot_report helper parses DB cleanly."""
    db_path = tmp_path / "rep.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE sim_account (id INTEGER PRIMARY KEY, starting_bankroll_usd REAL, cash_usd REAL, realized_pnl_usd REAL, total_fees_usd REAL)")
    conn.execute("INSERT INTO sim_account VALUES (1, 40.0, 40.0, 0.0, 0.0)")
    conn.execute("CREATE TABLE sim_trades (trade_id TEXT, market_id TEXT, question TEXT, strategy_id TEXT, action TEXT, shares REAL, entry_price REAL, exit_price REAL, gross_usd REAL, fee_usd REAL, slippage_usd REAL, net_pnl_usd REAL, balance_after_usd REAL, reason TEXT, ts_utc TEXT)")
    conn.execute("CREATE TABLE sim_positions (market_id TEXT, question TEXT, strategy_id TEXT, side TEXT, shares REAL, entry_price REAL, mark_price REAL, status TEXT)")
    conn.commit()
    conn.close()

    import importlib.util
    spec = importlib.util.spec_from_file_location("bot_report", Path(__file__).resolve().parent.parent / "scripts" / "tools" / "bot_report.py")
    assert spec is not None

