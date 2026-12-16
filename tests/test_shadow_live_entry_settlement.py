from __future__ import annotations
from src.execution.shadow_runner import L2Book, L2Level, ShadowRunner
from ui.data_adapter import BotSnapshot

def _book(ask: float, ask_depth: float, bid: float, bid_depth: float) -> L2Book:
    return L2Book(
        outcome_id="m1",
        asks=[L2Level(price=ask, depth=ask_depth)],
        bids=[L2Level(price=bid, depth=bid_depth)],
    )

_COMMON = dict(
    market_id="m1",
    question="m1",
    volume=100_000.0,
    liquidity=20_000.0,
    spread=0.02,
    hours_to_close=72.0,
    vpin=0.10,
    model_prob=0.60,
    category="crypto",
    balance=40.0,
    intended_shares=1.0,
    is_maker=True,
)

def test_bankroll_honors_constructor_argument():
    snap = BotSnapshot(starting_bankroll=40.0, total_equity=40.0, session_pnl=0.0)
    assert snap.starting_bankroll == 40.0
    assert snap.total_equity == 40.0

def test_directional_entry_deducts_stake_and_locks_position():
    runner = ShadowRunner(latency_ms=0, fill_hazard_rate=1.0, starting_balance=40.0)
    book = _book(ask=0.40, ask_depth=100.0, bid=0.38, bid_depth=100.0)
    r1 = runner.evaluate_snapshot(book=book, **_COMMON)
    assert runner.current_balance == 37.0
    assert len(runner._positions) == 1
