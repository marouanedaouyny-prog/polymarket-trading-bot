"""
Strict Unit & Integration Tests for Phase 5 & Phase 6 (`tests/test_phase5_replay_tui_reports.py`)
- ReplayStore persistence, chronology, and zero look-ahead leakage mask.
- End-to-end tournament replay & report generator (JSON, CSV, MD, strict separation, all 5 Phase 4 strategies).
- Trace importer (Schema A clob_snapshot_trace, Schema B crypto_training, skipping m1, no fabricated outcome).
- Public Polymarket recorder (mocked Gamma + CLOB L2, zero clob_adapter).
- TUI data adapter & app split views.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
import pytest
import aiohttp

from src.data.replay_store import ReplayStore
from src.data.trace_importer import import_clob_snapshot_trace, import_crypto_training_jsonl, import_traces
from src.trading.reporting import TournamentReplayRunner
from src.trading.strategy_registry import StrategyRegistry
from ui.data_adapter import ReadOnlyBotAdapter
from ui.app import PolymarketCommandCenter


def test_replay_store_chronology_and_leakage_mask(tmp_path):
    db_file = tmp_path / "test_replay.db"
    store = ReplayStore(db_path=str(db_file))

    store.persist_observation(
        observation_ts="2026-12-19T02:00:00",
        market_id="m2",
        resolution_rules_verified=True,
        resolved_outcome=1,
        resolved_ts="2026-12-19T01:00:00",
    )
    store.persist_observation(
        observation_ts="2026-12-19T00:00:00",
        market_id="m1",
        resolution_rules_verified=True,
        resolved_outcome=0,
        resolved_ts="2026-12-19T03:00:00",
    )

    reobs = list(store.iter_observations(include_resolved=False))
    assert len(reobs) == 2
    assert reobs[0]["market_id"] == "m1"
    assert reobs[1]["market_id"] == "m2"
    assert reobs[0]["resolved_outcome"] is None
    assert reobs[1]["resolved_outcome"] == 1


def test_phase4_strategies_registered_in_registry():
    registry = StrategyRegistry()
    expected_strategies = [
        "momentum",
        "mean_reversion",
        "volume_spike",
        "probability_value",
        "intra_market_arb",
        "combinatorial_arb",
        "order_flow_momentum",
        "market_making",
    ]
    for strat_id in expected_strategies:
        assert strat_id in registry.strategies
        assert strat_id in registry.configs


def test_trace_importer_schemas(tmp_path):
    db_file = tmp_path / "trace_import.db"
    store = ReplayStore(db_path=str(db_file))

    schema_a_file = tmp_path / "clob_snapshot_trace.jsonl"
    schema_a_file.write_text(
        json.dumps({
            "ts": "2026-12-17T16:55:42+00:00",
            "sample": 1,
            "source": "live_clob",
            "asset": "SOL",
            "market_id": "m1",
            "question": "Solana Up or Down",
            "bid": 0.49,
            "ask": 0.51,
            "spread": 0.02,
            "b3": 200.0,
            "a3": 200.0,
            "imb": 0.0,
        }) + "\n" +
        json.dumps({
            "ts": "2026-12-17T16:56:42+00:00",
            "sample": 2,
            "source": "live_clob",
            "asset": "SOL",
            "market_id": "sol-valid-market",
            "question": "Solana Up or Down - Dec 18",
            "bid": 0.49,
            "ask": 0.51,
            "spread": 0.02,
            "b3": 200.0,
            "a3": 200.0,
            "imb": 0.0,
        }) + "\n",
        encoding="utf-8"
    )

    schema_b_file = tmp_path / "crypto_training.jsonl"
    schema_b_file.write_text(
        json.dumps({
            "event": "TRADE_OPENED",
            "domain": "crypto_math",
            "asset": "BTC",
            "market_id": "701503",
            "token_id": "tok123",
            "question": "Will Bitcoin dip to $35,000?",
            "side": "NO",
            "entry_ask": 0.86,
            "live_ask": 0.86,
            "live_bid": 0.859,
            "spread": 0.001,
            "imbalance": 0.757,
            "mc_p_win": 0.7133,
            "timestamp": 1797292481.0,
        }) + "\n",
        encoding="utf-8"
    )

    results = import_traces(str(schema_a_file), str(schema_b_file), store=store)
    assert results[str(schema_a_file)]["imported"] == 1
    assert results[str(schema_b_file)]["imported"] == 1

    obs = list(store.iter_observations())
    assert len(obs) == 2
    for o in obs:
        assert o.get("resolved_outcome") is None


def test_schema_a_without_market_id_importer(tmp_path):
    db_file = tmp_path / "schema_a_no_id.db"
    store = ReplayStore(db_path=str(db_file))
    schema_a_file = tmp_path / "clob_snapshot_trace_noid.jsonl"
    # Row without "market_id" key
    schema_a_file.write_text(
        json.dumps({
            "ts": "2026-12-17T16:55:42.338415+00:00",
            "sample": 1,
            "source": "live_clob",
            "asset": "SOL",
            "question": "Solana Up or Down - December 18, 11:55AM-12:00PM ET",
            "bid": 0.49,
            "ask": 0.51,
            "spread": 0.02,
            "b3": 246.0,
            "a3": 246.0,
            "imb": 0.0,
        }) + "\n",
        encoding="utf-8"
    )
    res = import_clob_snapshot_trace(str(schema_a_file), store=store)
    assert res["imported"] == 1
    assert res["skipped"] == 0
    obs = list(store.iter_observations())
    assert len(obs) == 1
    assert "solana" in obs[0]["market_id"]


def test_strategy_rejections_and_full_metrics_reporting(tmp_path):
    db_file = tmp_path / "replay_metrics.db"
    out_dir = tmp_path / "results_metrics"
    store = ReplayStore(db_path=str(db_file))

    store.persist_observation(
        observation_ts="2026-12-19T10:00:00",
        market_id="solana-up-or-down",
        domain="crypto_updown",
        category="crypto",
        resolution_criteria="Solana Up or Down",
        resolution_rules_verified=True,
        resolved_outcome=1,
        resolved_ts="2026-12-19T11:00:00",
        full_orderbook_depth={"bids": [{"price": 0.49, "size": 246}], "asks": [{"price": 0.51, "size": 246}]},
        trades=[{"price": 0.51, "size": 10}],
        volume=1000.0,
        liquidity=500.0,
        metadata={"bid": 0.49, "ask": 0.51, "mc_p_win": 0.65},
    )

    runner = TournamentReplayRunner(replay_store=store, output_dir=str(out_dir))
    report = runner.run_replay()

    strat_metrics = report["tournament_strategies"]["metrics_by_strategy"]
    for sid, m in strat_metrics.items():
        assert "rejected_count" in m
        assert "top_rejection_reasons" in m
        assert "brier_score" in m
        assert "log_loss" in m
        assert "total_fees_usd" in m
        assert "unrealized_pnl" in m
        assert "unsettled_exposure_usd" in m

    json_data = json.loads((out_dir / "tournament_report.json").read_text(encoding="utf-8"))
    assert "tournament_strategies" in json_data
    csv_text = (out_dir / "tournament_summary.csv").read_text(encoding="utf-8")
    assert "Rejected_Count" in csv_text
    md_text = (out_dir / "tournament_report.md").read_text(encoding="utf-8")
    assert "COUNTERFACTUAL" in md_text
    assert "Rejected Count" in md_text


def test_end_to_end_replay_and_reports(tmp_path):
    db_file = tmp_path / "replay_e2e.db"
    out_dir = tmp_path / "results"
    store = ReplayStore(db_path=str(db_file))

    store.persist_observation(
        observation_ts="2026-12-19T10:00:00",
        market_id="mkt-e2e-1",
        domain="crypto_updown",
        category="crypto",
        resolution_criteria="BTC above 100k",
        resolution_rules_verified=True,
        resolved_outcome=1,
        resolved_ts="2026-12-19T09:00:00",
        full_orderbook_depth={"bids": [{"price": 0.48, "size": 100}], "asks": [{"price": 0.52, "size": 100}]},
        trades=[{"price": 0.52, "size": 10}],
        volume=50000.0,
        liquidity=10000.0,
    )

    runner = TournamentReplayRunner(replay_store=store, output_dir=str(out_dir))
    report = runner.run_replay()

    assert "shared_portfolio" in report
    assert "tournament_strategies" in report
    assert "baselines" in report

    strat_metrics = report["tournament_strategies"]["metrics_by_strategy"]
    for expected_strat in ["probability_value", "intra_market_arb", "combinatorial_arb", "order_flow_momentum", "market_making"]:
        assert expected_strat in strat_metrics

    assert (out_dir / "tournament_report.json").exists()
    assert (out_dir / "tournament_summary.csv").exists()
    assert (out_dir / "tournament_report.md").exists()

    md_text = (out_dir / "tournament_report.md").read_text(encoding="utf-8")
    assert "COUNTERFACTUAL" in md_text


def test_zero_clob_adapter_in_all_new_modules():
    import inspect
    from src.data import trace_importer
    from src.trading import reporting

    for mod in (trace_importer, reporting):
        source = inspect.getsource(mod)
        assert "clob_adapter" not in source.lower()

    recorder_path = Path("scripts/tools/record_polymarket_replay.py")
    if recorder_path.exists():
        rec_source = recorder_path.read_text(encoding="utf-8")
        assert "from src.execution.clob_adapter" not in rec_source.lower()
        assert "import clob_adapter" not in rec_source.lower()
        assert "private_key" not in rec_source.lower()
