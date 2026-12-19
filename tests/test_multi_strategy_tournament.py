"""
Phase 2 & 3 regression tests for execution realism, fee calculations, and double-counting cash fixes:
1. FeeCalculator fee_rate_bps and taker_fee exponent formula tests.
2. Resting maker fill test (queue ahead & fill at limit price with zero slippage/fee).
3. Unfilled limit order test (zero price, zero slippage, not in engine.fills).
4. Exact round-trip cash invariant test (buy @ 0.50, close @ 0.70 -> exact cash increment without double counting).
5. Stake & reserve limits enforcement ($5 max stake, $30 protected reserve).
6. Executable Bid mark-to-market test.
"""

import importlib
import sys
import pytest

from src.execution.execution import PaperExecutionEngine, ExecutionManager
from src.trading.fees import FeeCalculator
from src.trading.tournament import IsolatedStrategyAccount, SharedPortfolioAllocator, StrategyTournament


def test_limit_buy_unfilled_above_limit():
    engine = PaperExecutionEngine(latency_ms=10.0, default_slippage_bps=20)
    orderbook = {"asks": [{"price": 0.52, "size": 10.0}, {"price": 0.53, "size": 100.0}]}
    res = engine.execute_order(
        order_id="t1", market_id="m1", side="buy", shares=15.0, limit_price=0.50,
        orderbook=orderbook, category="crypto", is_maker=False,
    )
    assert res["fill_status"] == "unfilled"
    assert res["shares"] == 0.0


def test_market_buy_weighted_avg_and_real_spread():
    engine = PaperExecutionEngine(latency_ms=10.0, default_slippage_bps=20)
    orderbook = {
        "bids": [{"price": 0.48, "size": 100.0}],
        "asks": [{"price": 0.52, "size": 10.0}, {"price": 0.53, "size": 100.0}],
    }
    res = engine.execute_order(
        order_id="t2", market_id="m1", side="buy", shares=15.0, limit_price=0.55,
        orderbook=orderbook, category="crypto", is_maker=False,
        order_type="market",
    )
    assert res["fill_status"] == "filled"
    assert res["shares"] == 15.0
    assert res["entry_price"] > 0.52
    assert res["entry_spread"] == 0.04


def test_partial_fill_exceeds_depth():
    engine = PaperExecutionEngine(latency_ms=10.0, default_slippage_bps=20)
    orderbook = {"asks": [{"price": 0.52, "size": 20.0}]}
    res = engine.execute_order(
        order_id="t3", market_id="m1", side="buy", shares=50.0, limit_price=0.55,
        orderbook=orderbook, category="crypto", is_maker=False,
    )
    assert res["fill_status"] == "partial"
    assert res["shares"] == 20.0
    assert res["unfilled_shares"] == 30.0


def test_missing_empty_orderbook_unfilled():
    engine = PaperExecutionEngine(latency_ms=10.0, default_slippage_bps=20)

    res_none = engine.execute_order(
        order_id="t4a", market_id="m1", side="buy", shares=10.0, limit_price=0.50,
        orderbook=None, category="crypto", is_maker=False,
    )
    assert res_none["fill_status"] == "unfilled"
    assert res_none["shares"] == 0.0
    assert res_none["entry_fee"] == 0.0

    res_empty = engine.execute_order(
        order_id="t4b", market_id="m1", side="buy", shares=10.0, limit_price=0.50,
        orderbook={"asks": [], "bids": []}, category="crypto", is_maker=False,
    )
    assert res_empty["fill_status"] == "unfilled"
    assert res_empty["shares"] == 0.0


def test_maker_limit_stays_unfilled_unless_volume_exceeds_queue():
    engine = PaperExecutionEngine(latency_ms=10.0, default_slippage_bps=20, queue_ahead_shares=10.0)
    orderbook = {"asks": [{"price": 0.52, "size": 100.0}]}

    res_zero = engine.execute_order(
        order_id="t5a", market_id="m1", side="buy", shares=10.0, limit_price=0.50,
        orderbook=orderbook, category="crypto", is_maker=True,
        order_type="limit", observed_trade_volume=0.0,
    )
    assert res_zero["fill_status"] == "unfilled"
    assert res_zero["shares"] == 0.0

    res_above = engine.execute_order(
        order_id="t5b", market_id="m1", side="buy", shares=10.0, limit_price=0.50,
        orderbook=orderbook, category="crypto", is_maker=True,
        order_type="limit", observed_trade_volume=15.0,
    )
    assert res_above["fill_status"] in ("filled", "partial")
    assert res_above["shares"] > 0.0

    res_low_vol = engine.execute_order(
        order_id="t5c", market_id="m1", side="buy", shares=10.0, limit_price=0.50,
        orderbook=orderbook, category="crypto", is_maker=True,
        order_type="limit", observed_trade_volume=5.0,
    )
    assert res_low_vol["fill_status"] == "unfilled"
    assert res_low_vol["shares"] == 0.0


def test_market_metadata_overrides_category_rate():
    default_rate = FeeCalculator.rate_for("sports")
    assert default_rate == 0.05

    md = {"fee_rate_bps": 200}
    overridden_rate = FeeCalculator.rate_for("sports", market_metadata=md)
    assert overridden_rate == 0.02

    md_exp = {"exponent": 2}
    fee_exp = FeeCalculator.taker_fee(10.0, 0.50, "sports", market_metadata=md_exp)
    assert fee_exp == pytest.approx(10.0 * 0.05 * (0.25 ** 2))

    md_base = {"base_fee": 0.99, "fee_rate_bps": 300}
    rate_with_base = FeeCalculator.rate_for("sports", market_metadata=md_base)
    assert rate_with_base == 0.03

    fee_overridden = FeeCalculator.taker_fee(10.0, 0.50, "sports", market_metadata=md)
    assert abs(fee_overridden - 10.0 * 0.02 * 0.50 * 0.50) < 1e-12


def test_paper_execution_never_imports_clob_adapter():
    import src.execution.execution as exec_mod
    assert not hasattr(exec_mod, "clob_adapter")
    with open(exec_mod.__file__) as fh:
        content = fh.read()
    assert "clob_adapter" not in content


def test_regression_1_fee_calculator_metadata():
    assert FeeCalculator.rate_for("crypto", {"fee_rate_bps": 100}) == 0.01
    assert FeeCalculator.taker_fee(10, 0.5, "crypto", {"rate": 0.04, "exponent": 2}) == pytest.approx(10 * 0.04 * (0.25 ** 2))


def test_regression_2_resting_maker_fill():
    engine = PaperExecutionEngine(latency_ms=10.0, default_slippage_bps=20, queue_ahead_shares=10.0)
    orderbook = {"asks": [{"price": 0.52, "size": 100.0}], "bids": [{"price": 0.48, "size": 100.0}]}
    res = engine.execute_order(
        order_id="maker-1", market_id="m1", side="buy", shares=5.0, limit_price=0.50,
        orderbook=orderbook, category="crypto", is_maker=True, order_type="limit",
        observed_trade_volume=15.0,
    )
    assert res["fill_status"] == "filled"
    assert res["shares"] == 5.0
    assert res["entry_price"] == 0.50
    assert res["entry_slippage"] == 0.0
    assert res["entry_fee"] == 0.0


def test_regression_3_unfilled_limit_order_telemetry():
    engine = PaperExecutionEngine(latency_ms=10.0, default_slippage_bps=20)
    initial_fills_len = len(engine.fills)
    orderbook = {"asks": [{"price": 0.55, "size": 100.0}]}
    res = engine.execute_order(
        order_id="unfilled-1", market_id="m1", side="buy", shares=10.0, limit_price=0.50,
        orderbook=orderbook, category="crypto", is_maker=False, order_type="limit",
    )
    assert res["fill_status"] == "unfilled"
    assert res["entry_price"] == 0.0
    assert res["entry_slippage"] == 0.0
    assert res["entry_fee"] == 0.0
    assert len(engine.fills) == initial_fills_len


def test_regression_4_exact_round_trip_cash_invariant():
    acc = IsolatedStrategyAccount("strat_test")
    acc.engine.default_slippage_bps = 0
    orderbook = {"asks": [{"price": 0.50, "size": 100.0}], "bids": [{"price": 0.48, "size": 100.0}]}
    res = acc.simulate_trade("mkt-geo", "buy", 6.0, 0.50, orderbook, category="geopolitics")
    assert res["fill_status"] == "filled"
    assert acc.state.cash == pytest.approx(37.0)

    pnl = acc.close_position("mkt-geo", 0.70)
    assert pnl == pytest.approx(1.20)
    assert acc.state.cash == pytest.approx(41.20)
    assert acc.state.realized_pnl == pytest.approx(1.20)


def test_regression_5_stake_and_reserve_limits():
    allocator = SharedPortfolioAllocator()
    orderbook = {"asks": [{"price": 0.50, "size": 100.0}], "bids": [{"price": 0.48, "size": 100.0}]}
    signals = [
        {"strategy_id": "strat_a", "market_id": "m1", "side": "buy", "price": 0.50, "shares": 20.0, "model_probability": 0.60, "category": "crypto"}
    ]
    res = allocator.evaluate_and_allocate(signals, orderbook)
    assert res["status"] == "TRADED"
    assert allocator.open_position["shares"] == pytest.approx(10.0)
    assert allocator.state.cash >= allocator.state.protected_reserve


def test_regression_6_bid_mark_to_market():
    acc = IsolatedStrategyAccount("strat_mtm")
    acc.engine.default_slippage_bps = 0
    orderbook = {"asks": [{"price": 0.50, "size": 100.0}], "bids": [{"price": 0.48, "size": 100.0}]}
    acc.simulate_trade("mkt-1", "buy", 6.0, 0.50, orderbook, category="crypto")
    assert acc.state.unrealized_pnl == 0.0

    orderbook_higher = {"asks": [{"price": 0.58, "size": 100.0}], "bids": [{"price": 0.55, "size": 100.0}]}
    acc.mark_to_market(orderbook_higher)
    assert acc.state.unrealized_pnl == pytest.approx(0.30)
    assert acc.state.realized_pnl == pytest.approx(0.0)


def test_phase3_two_tier_accounting_and_shared_allocator():
    tournament = StrategyTournament(["strat_a", "strat_b"])
    acc_a = tournament.get_account("strat_a")
    acc_b = tournament.get_account("strat_b")

    assert acc_a.is_counterfactual is True
    assert acc_a.state.equity == 40.0
    assert acc_b.state.equity == 40.0

    orderbook = {"asks": [{"price": 0.50, "size": 100.0}], "bids": [{"price": 0.48, "size": 100.0}]}
    res_a = acc_a.simulate_trade("mkt-1", "buy", 6.0, 0.50, orderbook, category="crypto")
    assert res_a["fill_status"] in ("filled", "partial")

    assert acc_a.state.equity != 40.0
    assert acc_b.state.equity == 40.0

    with pytest.raises(RuntimeError, match="Cross-account balance aggregation"):
        _ = tournament.total_equity_sum_prohibited

    allocator = SharedPortfolioAllocator()
    signals = [
        {"strategy_id": "strat_a", "market_id": "mkt-1", "side": "buy", "price": 0.50, "shares": 6.0, "model_probability": 0.60, "category": "crypto"},
        {"strategy_id": "strat_b", "market_id": "mkt-2", "side": "buy", "price": 0.50, "shares": 6.0, "model_probability": 0.58, "category": "crypto"},
    ]
    alloc_res = allocator.evaluate_and_allocate(signals, orderbook)
    assert alloc_res["status"] == "TRADED"
    assert allocator.open_position is not None

    signals_second = [
        {"strategy_id": "strat_b", "market_id": "mkt-2", "side": "buy", "price": 0.50, "shares": 6.0, "model_probability": 0.58, "category": "crypto"},
    ]
    alloc_res_2 = allocator.evaluate_and_allocate(signals_second, orderbook)
    assert alloc_res_2["status"] == "NO TRADE"
    assert "MAX_OPEN_POSITIONS=1 already active" in list(alloc_res_2["rejection_reasons"].values())[0]

    allocator.close_open_position(0.55)
    assert allocator.open_position is None

    allocator_no_ev = SharedPortfolioAllocator()
    orderbook_high_ask = {"asks": [{"price": 0.60, "size": 100.0}], "bids": [{"price": 0.58, "size": 100.0}]}
    signals_negative_ev = [
        {"strategy_id": "strat_a", "market_id": "mkt-1", "side": "buy", "price": 0.50, "shares": 5.0, "model_probability": 0.50, "category": "crypto"},
    ]
    res_no_ev = allocator_no_ev.evaluate_and_allocate(signals_negative_ev, orderbook_high_ask)
    assert res_no_ev["status"] == "NO TRADE"
    assert any("net EV" in r for r in res_no_ev["rejection_reasons"].values())


def test_ui_data_adapter_exit_valuation_bid():
    from ui.data_adapter import ReadOnlyBotAdapter, BotSnapshot
    from pathlib import Path
    import tempfile

    adapter = ReadOnlyBotAdapter(demo=True)
    snap = adapter.load_snapshot()
    assert snap is not None
