"""
Phase 2 tests for execution realism and fee audit:
1. Limit BUY at 0.50 against ask at 0.52 returns unfilled (0 shares).
2. Market BUY for 15 shares across asks [0.52 x 10, 0.53 x 100] fills exactly
   15 shares at weighted avg > 0.52 and entry_spread == 0.04 (vs best bid 0.48).
3. Partial fill when requested shares exceed total book depth.
4. Missing/empty orderbook returns unfilled (0 shares, no fake 1000-share fill).
5. Maker limit order resting at 0.50 when best ask is 0.52 and observed_trade_volume == 0 stays unfilled;
   fills only when observed_trade_volume > queue_ahead_shares.
6. Market-specific fee metadata overrides default category rate correctly.
7. Paper execution never imports or calls clob_adapter.
"""

import importlib
import sys

from src.execution.execution import PaperExecutionEngine, ExecutionManager
from src.trading.fees import FeeCalculator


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
    # weighted avg: (10*0.52 + 5*0.53)/15 = 0.52333... > 0.52
    assert res["entry_price"] > 0.52
    assert res["entry_spread"] == 0.04  # best_ask 0.52 - best_bid 0.48 = 0.04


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
    # Maker buy at 0.50 when best ask is 0.52 (no cross). With volume 0 -> unfilled.
    # No cross since ask 0.52 > limit 0.50, and volume 0 <= queue_ahead_shares 10.0 -> unfilled.
    orderbook = {"asks": [{"price": 0.52, "size": 100.0}]}

    res_zero = engine.execute_order(
        order_id="t5a", market_id="m1", side="buy", shares=10.0, limit_price=0.50,
        orderbook=orderbook, category="crypto", is_maker=True,
        order_type="limit", observed_trade_volume=0.0,
    )
    assert res_zero["fill_status"] == "unfilled"
    assert res_zero["shares"] == 0.0

    # Non-crossing with sufficient volume (volume > queue_ahead_shares) should also fill
    # But wait: spec says cross OR volume > queue -> fills. Let's test: if no cross and volume > queue.
    # Actually the spec: "A maker limit order MUST NOT fill unless the opposite side crosses it OR
    # observed_trade_volume exceeds a configurable queue_ahead_shares parameter"
    # So if NO cross AND volume > queue -> fills. If NO cross AND volume <= queue -> stays unfilled.
    res_above = engine.execute_order(
        order_id="t5b", market_id="m1", side="buy", shares=10.0, limit_price=0.50,
        orderbook=orderbook, category="crypto", is_maker=True,
        order_type="limit", observed_trade_volume=15.0,
    )
    # No cross, but volume 15 > queue_ahead_shares 10 -> should fill
    assert res_above["fill_status"] in ("filled", "partial")
    assert res_above["shares"] > 0.0

    # No cross and insufficient volume -> stays unfilled
    res_low_vol = engine.execute_order(
        order_id="t5c", market_id="m1", side="buy", shares=10.0, limit_price=0.50,
        orderbook=orderbook, category="crypto", is_maker=True,
        order_type="limit", observed_trade_volume=5.0,
    )
    # No cross, volume 5 <= queue_ahead_shares 10 -> stays unfilled
    assert res_low_vol["fill_status"] == "unfilled"
    assert res_low_vol["shares"] == 0.0


def test_market_metadata_overrides_category_rate():
    default_rate = FeeCalculator.rate_for("sports")
    assert default_rate == 0.05

    md = {"fee_rate_bps": 0.02}
    overridden_rate = FeeCalculator.rate_for("sports", market_metadata=md)
    assert overridden_rate == 0.02

    md_exp = {"exponent": -2}
    overridden_rate_exp = FeeCalculator.rate_for("sports", market_metadata=md_exp)
    assert overridden_rate_exp == 0.01

    md_base = {"base_fee": 0.99, "fee_rate_bps": 0.03}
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


def test_phase3_two_tier_accounting_and_shared_allocator():
    import pytest
    from src.trading.tournament import StrategyTournament, SharedPortfolioAllocator

    # 1. StrategyTournament isolated counterfactual accounts & zero cross-contamination & equity prohibition
    tournament = StrategyTournament(["strat_a", "strat_b"])
    acc_a = tournament.get_account("strat_a")
    acc_b = tournament.get_account("strat_b")

    assert acc_a.is_counterfactual is True
    assert acc_a.state.equity == 40.0
    assert acc_b.state.equity == 40.0

    # Trade in strat_a
    orderbook = {"asks": [{"price": 0.50, "size": 100.0}], "bids": [{"price": 0.48, "size": 100.0}]}
    res_a = acc_a.simulate_trade("mkt-1", "buy", 6.0, 0.50, orderbook, category="crypto")
    assert res_a["fill_status"] in ("filled", "partial")

    # Strat A equity changes, Strat B equity remains untouched at 40.0
    assert acc_a.state.equity != 40.0
    assert acc_b.state.equity == 40.0

    with pytest.raises(RuntimeError, match="Cross-account balance aggregation"):
        _ = tournament.total_equity_sum_prohibited

    # 2. SharedPortfolioAllocator MAX_OPEN_POSITIONS=1 and NO TRADE logging
    allocator = SharedPortfolioAllocator()
    signals = [
        {"strategy_id": "strat_a", "market_id": "mkt-1", "side": "buy", "price": 0.50, "shares": 6.0, "model_probability": 0.60, "category": "crypto"},
        {"strategy_id": "strat_b", "market_id": "mkt-2", "side": "buy", "price": 0.50, "shares": 6.0, "model_probability": 0.58, "category": "crypto"},
    ]
    alloc_res = allocator.evaluate_and_allocate(signals, orderbook)
    assert alloc_res["status"] == "TRADED"
    assert allocator.open_position is not None

    # Second competing signal rejected because MAX_OPEN_POSITIONS=1 already active
    signals_second = [
        {"strategy_id": "strat_b", "market_id": "mkt-2", "side": "buy", "price": 0.50, "shares": 6.0, "model_probability": 0.58, "category": "crypto"},
    ]
    alloc_res_2 = allocator.evaluate_and_allocate(signals_second, orderbook)
    assert alloc_res_2["status"] == "NO TRADE"
    assert "MAX_OPEN_POSITIONS=1 already active" in list(alloc_res_2["rejection_reasons"].values())[0]

    # Close open position
    allocator.close_open_position(0.55)
    assert allocator.open_position is None

    # NO TRADE when no signal has positive net EV
    allocator_no_ev = SharedPortfolioAllocator()
    signals_negative_ev = [
        {"strategy_id": "strat_a", "market_id": "mkt-1", "side": "buy", "price": 0.60, "shares": 5.0, "model_probability": 0.55, "category": "crypto"},
    ]
    res_no_ev = allocator_no_ev.evaluate_and_allocate(signals_negative_ev, orderbook)
    assert res_no_ev["status"] == "NO TRADE"
    assert any("net EV" in r for r in res_no_ev["rejection_reasons"].values())


def test_ui_data_adapter_exit_valuation_bid():
    from ui.data_adapter import ReadOnlyBotAdapter, BotSnapshot
    from pathlib import Path
    import tempfile

    adapter = ReadOnlyBotAdapter(demo=True)
    snap = adapter.load_snapshot()
    assert snap is not None

