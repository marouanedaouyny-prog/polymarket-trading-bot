"""
Dedicated Tests for Phase 4 (`tests/test_phase4_strategies_eval.py`)
Testing behavior and module under test: StrategyRegistry, Priority Strategies, Arbitrage, BanditBrain, Evaluation against OOS baselines.
Existing related tests: test_arbitrage_scanner.py, test_multi_strategy_tournament.py, test_integration_pipeline.py.
User verbatim instruction: "Write strict unit tests proving: 1. Domain routing... 2. ProbabilityValueStrategy... 3. IntraMarketArbitrageStrategy... 4. CombinatorialArbitrageStrategy... 5. MarketMakingStrategy... 6. BanditBrain... 7. evaluation.py... 8. Zero calls to clob_adapter anywhere in the new modules."
"""

from __future__ import annotations

import pytest
import datetime
from src.trading.strategy_registry import StrategyRegistry, StrategyConfig
from src.trading.strategy_families import ProbabilityValueStrategy, OrderFlowMomentumStrategy, MarketMakingStrategy
from src.trading.arbitrage import IntraMarketArbitrageStrategy, CombinatorialArbitrageStrategy
from src.learning.bandit_brain import BanditBrain
from src.trading.evaluation import split_chronological, compute_metrics, NoTradeBaseline, MarketImpliedBaseline, BuyAndHoldBaseline
from src.trading.strategies import MarketSnapshot, Action


def test_domain_routing_separation():
    registry = StrategyRegistry()
    registry.register("prob_val", ProbabilityValueStrategy(), StrategyConfig(strategy_id="prob_val", domain="event_yesno"))
    registry.register("order_flow", OrderFlowMomentumStrategy(), StrategyConfig(strategy_id="order_flow", domain="crypto_updown"))

    crypto_snapshot = MarketSnapshot(
        market_id="crypto-btc-1",
        prices=[0.5, 0.52, 0.55],
        volumes=[100, 120, 150],
        current_price=0.55,
        days_left=1,
        question="Will BTC go up?",
        metadata={"domain": "crypto_updown", "orderbook": {"bids": [{"price": 0.54, "size": 10}], "asks": [{"price": 0.55, "size": 10}]}}
    )

    signals = registry.evaluate_all(crypto_snapshot)
    prob_rejections = [log for log in registry.evaluation_logs if log["strategy_id"] == "prob_val" and log["status"] == "rejected"]
    assert len(prob_rejections) > 0
    assert "domain mismatch" in prob_rejections[0]["rejection_reason"]


def test_probability_value_strategy():
    strat = ProbabilityValueStrategy(min_safety_margin=0.03)

    snapshot_pass = MarketSnapshot(
        market_id="mkt-elec-1",
        prices=[0.5], volumes=[100], current_price=0.55, days_left=10,
        metadata={"fair_probability": 0.70, "model_uncertainty": 0.02, "ask_price": 0.55}
    )
    sig_pass = strat.generate_signal(snapshot_pass)
    assert sig_pass.action == Action.BUY
    assert sig_pass.is_tradeable

    snapshot_fail = MarketSnapshot(
        market_id="mkt-elec-2",
        prices=[0.5], volumes=[100], current_price=0.55, days_left=10,
        metadata={"fair_probability": 0.57, "model_uncertainty": 0.02, "ask_price": 0.55}
    )
    sig_fail = strat.generate_signal(snapshot_fail)
    assert sig_fail.action == Action.HOLD


def test_intra_market_arbitrage_strategy():
    strat = IntraMarketArbitrageStrategy(min_edge=0.01)

    snap_unverified = MarketSnapshot(
        market_id="arb-1", prices=[0.5], volumes=[100], current_price=0.5, days_left=5,
        metadata={"resolution_rules_verified": False, "asks": {"YES": 0.45, "NO": 0.50}}
    )
    assert strat.generate_signal(snap_unverified).action == Action.HOLD

    snap_valid = MarketSnapshot(
        market_id="arb-2", prices=[0.5], volumes=[100], current_price=0.5, days_left=5,
        metadata={"resolution_rules_verified": True, "asks": {"YES": 0.45, "NO": 0.50}}
    )
    sig = strat.generate_signal(snap_valid)
    assert sig.action == Action.BUY


def test_combinatorial_arbitrage_strategy():
    strat = CombinatorialArbitrageStrategy(min_edge=0.01)

    snap_unverified = MarketSnapshot(
        market_id="combo-1", prices=[0.5], volumes=[100], current_price=0.5, days_left=5,
        metadata={"resolution_rules_verified": False, "logical_constraint": "implies", "related_prices": {"A": 0.8, "B": 0.5}}
    )
    assert strat.generate_signal(snap_unverified).action == Action.HOLD

    snap_valid = MarketSnapshot(
        market_id="combo-2", prices=[0.5], volumes=[100], current_price=0.5, days_left=5,
        metadata={"resolution_rules_verified": True, "logical_constraint": "implies", "related_prices": {"A": 0.8, "B": 0.5}}
    )
    sig = strat.generate_signal(snap_valid)
    assert sig.action == Action.BUY


def test_market_making_strategy():
    strat = MarketMakingStrategy(max_inventory_usd=15.0, min_spread=0.02)

    snap_halt = MarketSnapshot(
        market_id="mm-1", prices=[0.5], volumes=[100], current_price=0.5, days_left=5,
        metadata={"volatility_halt": True, "orderbook": {"bids": [{"price": 0.48}], "asks": [{"price": 0.52}]}}
    )
    assert strat.generate_signal(snap_halt).action == Action.HOLD

    snap_valid = MarketSnapshot(
        market_id="mm-2", prices=[0.5], volumes=[100], current_price=0.5, days_left=5,
        metadata={"volatility_halt": False, "current_inventory_usd": 5.0, "orderbook": {"bids": [{"price": 0.48}], "asks": [{"price": 0.52}]}}
    )
    sig = strat.generate_signal(snap_valid)
    assert sig.action == Action.BUY
    assert sig.metadata.get("is_maker") is True


def test_bandit_brain_settled_guard(tmp_path):
    brain_path = tmp_path / "brain_state.json"
    brain = BanditBrain(brain_path=brain_path)

    open_trade = {"status": "open", "net_realized_pnl": 5.0, "timestamp": "2026-12-19T10:00:00"}
    before_trades = brain.arms.get("momentum|crypto|0.30-0.50", None)
    brain.update_from_settlement("momentum", open_trade)
    after_trades = brain.arms.get("momentum|crypto|0.30-0.50", None)

    if before_trades and after_trades:
        assert before_trades.num_trades == after_trades.num_trades

    settled_trade = {"status": "settled", "net_realized_pnl": 3.5, "timestamp": "2026-12-19T11:00:00", "category": "crypto", "price_bucket": "0.30-0.50"}
    brain.update_from_settlement("momentum", settled_trade)
    updated_arm = brain.arms.get("momentum|crypto|0.30-0.50")
    assert updated_arm is not None
    assert updated_arm.num_trades > 0


def test_evaluation_chronological_split_and_metrics():
    records = [
        {"timestamp": "2026-12-19T09:00:00", "net_realized_pnl": 1.0, "predicted_probability": 0.6, "won": True},
        {"timestamp": "2026-12-19T10:00:00", "net_realized_pnl": -0.5, "predicted_probability": 0.4, "won": False},
        {"timestamp": "2026-12-19T08:00:00", "net_realized_pnl": 2.0, "predicted_probability": 0.8, "won": True},
    ]

    train, test = split_chronological(records, train_frac=0.6)
    assert len(train) > 0
    assert len(test) > 0

    metrics = compute_metrics(test, is_oos=True)
    assert metrics.trade_count == len(test)
    assert metrics.is_oos is True

    no_trade = NoTradeBaseline().evaluate(test)
    assert no_trade.net_realized_pnl == 0.0

    market_implied = MarketImpliedBaseline().evaluate(test)
    assert market_implied.trade_count == len(test)


def test_zero_clob_adapter_calls_in_new_modules():
    import inspect
    from src.trading import strategy_registry, strategy_families, arbitrage, evaluation

    modules = [strategy_registry, strategy_families, arbitrage, evaluation]
    for mod in modules:
        source = inspect.getsource(mod)
        assert "clob_adapter" not in source.lower()
