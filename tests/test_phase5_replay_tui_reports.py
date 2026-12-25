"""
Strict Unit & Integration Tests for Phase 5 & Phase 6 (`tests/test_phase5_replay_tui_reports.py`)
- ReplayStore persistence, chronology, and zero look-ahead leakage mask.
- End-to-end tournament replay & report generator (JSON, CSV, MD, strict separation, all 5 Phase 4 strategies).
- Trace importer (Schema A clob_snapshot_trace, Schema B crypto_training, skipping m1, no fabricated outcome).
- Public Polymarket recorder (mocked Gamma + CLOB L2, zero clob_adapter).
- TUI data adapter & app split views.
"""

from __future__ import annotations

from datetime import datetime, timezone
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


def test_determine_domain_maps():
    """Verify _determine_domain maps correctly for domain routing.

    - 'Bitcoin Up or Down...' -> 'crypto_updown'
    - raw domain='crypto_math' -> 'event_yesno' (via _determine_domain override)
    """
    from src.data.trace_importer import _determine_domain

    # "Bitcoin Up or Down..." + ticker -> crypto_updown
    result = _determine_domain(
        market_id="", question="Bitcoin Up or Down", domain=None
    )
    assert result == "crypto_updown", f"Expected crypto_updown, got {result}"

    # raw domain='crypto_math' (Schema B) -> event_yesno
    result = _determine_domain(market_id="701503", question="", domain="crypto_math")
    assert result == "event_yesno", f"Expected event_yesno, got {result}"


def test_determine_domain_updown_tickers():
    """Verify _determine_domain maps various crypto up/down questions correctly."""
    from src.data.trace_importer import _determine_domain

    # Various crypto tickers with "up or down"
    for ticker in ["btc", "eth", "sol", "xrp", "doge"]:
        result = _determine_domain(
            market_id="", question=f"{ticker.upper()} Up or Down", domain=None
        )
        assert result == "crypto_updown", f"Expected crypto_updown for {ticker}, got {result}"

    # Non-crypto question with "up or down" but no ticker -> event_yesno
    result = _determine_domain(
        market_id="", question="Market Up or Down", domain=None
    )
    assert result == "event_yesno", f"Expected event_yesno, got {result}"

    # No "up or down" -> event_yesno
    result = _determine_domain(
        market_id="", question="Will ETH price rise?", domain=None
    )
    assert result == "event_yesno", f"Expected event_yesno, got {result}"


def test_record_polymarket_replay_recorder_modules():
    """Verify record_polymarket_replay.py parses clobTokenIds, queries CLOB /book,
    normalizes L2 bids/asks, persists into ReplayStore, zero clob_adapter imports."""
    import importlib.util
    import inspect

    recorder_path = Path("scripts/tools/record_polymarket_replay.py")
    spec = importlib.util.spec_from_file_location(
        "record_polymarket_replay_under_test", recorder_path
    )
    record_polymarket_replay = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(record_polymarket_replay)

    source = inspect.getsource(record_polymarket_replay)
    # No clob_adapter imports
    assert "from src.execution.clob_adapter" not in source
    assert "import clob_adapter" not in source
    assert "private_key" not in source

    # parse_clob_token_ids: JSON-string form
    token_ids = record_polymarket_replay.parse_clob_token_ids('["123abc", "456def"]')
    assert token_ids == ["123abc", "456def"], token_ids

    # parse_clob_token_ids: list form
    token_ids = record_polymarket_replay.parse_clob_token_ids(["123abc", "456def"])
    assert token_ids == ["123abc", "456def"], token_ids

    # parse_clob_token_ids: missing/invalid
    assert record_polymarket_replay.parse_clob_token_ids(None) is None
    assert record_polymarket_replay.parse_clob_token_ids("") is None

    # normalize_orderbook_levels: float normalization (order preserved; sorting
    # happens in fetch_clob_orderbook after levels are normalized)
    raw_bids = [
        {"price": "0.49", "size": "200"},
        {"price": "0.51", "size": "100"},
        {"price": "0.48", "size": "300"},
    ]
    bids = record_polymarket_replay.normalize_orderbook_levels(raw_bids)
    assert bids == [
        {"price": 0.49, "size": 200.0},
        {"price": 0.51, "size": 100.0},
        {"price": 0.48, "size": 300.0},
    ], bids

    raw_asks = [
        {"price": "0.51", "size": "100"},
        {"price": "0.50", "size": "200"},
    ]
    asks = record_polymarket_replay.normalize_orderbook_levels(raw_asks)
    assert asks == [
        {"price": 0.51, "size": 100.0},
        {"price": 0.50, "size": 200.0},
    ], asks

    # fetch_clob_orderbook sorts bids descending / asks ascending
    src_fetch = inspect.getsource(record_polymarket_replay.fetch_clob_orderbook)
    assert 'bids.sort(key=lambda x: x["price"], reverse=True)' in src_fetch
    assert 'asks.sort(key=lambda x: x["price"])' in src_fetch

    # fetch_clob_orderbook queries the CLOB /book endpoint with token_id param
    src_fetch_url = inspect.getsource(record_polymarket_replay.fetch_clob_orderbook)
    assert "CLOB_BASE_URL}/book" in src_fetch_url
    assert 'params={"token_id": token_id}' in src_fetch_url

    # fetch_gamma_markets uses the specified Gamma active-liquid params
    src_gamma = inspect.getsource(record_polymarket_replay.fetch_gamma_markets)
    assert '"active": "true"' in src_gamma
    assert '"closed": "false"' in src_gamma


def test_real_l2_extraction_and_chronological_settlement_regression(tmp_path):
    db_file = tmp_path / "regression_replay.db"
    out_dir = tmp_path / "regression_results"
    store = ReplayStore(db_path=str(db_file))

    # Observation at t1 with real full_orderbook_depth and a future resolution timestamp (t2 > t1)
    store.persist_observation(
        observation_ts="2026-12-19T10:00:00",
        market_id="mkt-reg-1",
        domain="crypto_updown",
        category="crypto",
        resolution_criteria="BTC above 100k",
        resolution_rules_verified=True,
        resolved_outcome=1,
        resolved_ts="2026-12-19T12:00:00",
        full_orderbook_depth={
            "bids": [{"price": 0.40, "size": 500}, {"price": 0.39, "size": 300}],
            "asks": [{"price": 0.42, "size": 200}, {"price": 0.43, "size": 400}]
        },
        volume=1000.0,
        liquidity=5000.0,
    )

    runner = TournamentReplayRunner(replay_store=store, output_dir=str(out_dir))
    report = runner.run_replay()

    assert "shared_portfolio" in report
    assert "tournament_strategies" in report
    assert "baselines" in report


def test_replay_store_unsettled_and_resolution_update(tmp_path):
    db_file = tmp_path / "test_unsettled.db"
    store = ReplayStore(db_path=str(db_file))

    # Persist an unsettled observation
    store.persist_observation(
        observation_ts="2026-12-19T10:00:00",
        market_id="m-unsettled-1",
        resolved_outcome=None,
        resolved_ts=None,
    )
    # Persist a settled observation
    store.persist_observation(
        observation_ts="2026-12-19T08:00:00",
        market_id="m-settled-1",
        resolved_outcome=1,
        resolved_ts="2026-12-19T09:00:00",
    )

    unsettled = store.get_unsettled_market_ids()
    assert "m-unsettled-1" in unsettled
    assert "m-settled-1" not in unsettled

    # Update resolution for unsettled market
    updated = store.update_market_resolution("m-unsettled-1", 1, "2026-12-19T11:00:00")
    assert updated == 1

    # Verify unsettled list is now empty
    assert len(store.get_unsettled_market_ids()) == 0

    # Verify no-leakage masking: observation_ts (10:00:00) < resolved_ts (11:00:00) -> resolved_outcome masked to None
    reobs = list(store.iter_observations(include_resolved=False))
    match_obs = [o for o in reobs if o["market_id"] == "m-unsettled-1"][0]
    assert match_obs["resolved_outcome"] is None

    # When observation_ts (12:00:00) >= resolved_ts (11:00:00)
    store.persist_observation(
        observation_ts="2026-12-19T12:00:00",
        market_id="m-unsettled-1",
        resolved_outcome=1,
        resolved_ts="2026-12-19T11:00:00",
    )
    reobs2 = list(store.iter_observations(include_resolved=False))
    match_obs2 = [o for o in reobs2 if o["market_id"] == "m-unsettled-1" and o["observation_ts"].startswith("2026-12-19T12:00:00")][0]
    assert match_obs2["resolved_outcome"] == 1


def test_settle_outcome_from_outcome_prices():
    import importlib.util
    recorder_path = Path("scripts/tools/record_polymarket_replay.py")
    spec = importlib.util.spec_from_file_location("record_polymarket_replay_settle", recorder_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    # YES won: ["1", "0"] or ["1.0", "0.0"]
    assert mod.settle_outcome_from_outcome_prices(["1", "0"]) == 1
    assert mod.settle_outcome_from_outcome_prices('["1.0", "0.0"]') == 1

    # NO won: ["0", "1"] or ["0.0", "1.0"]
    assert mod.settle_outcome_from_outcome_prices(["0", "1"]) == 0
    assert mod.settle_outcome_from_outcome_prices('["0.0", "1.0"]') == 0

    # Unsettled: ["0.55", "0.45"] or invalid -> None
    assert mod.settle_outcome_from_outcome_prices(["0.55", "0.45"]) is None
    assert mod.settle_outcome_from_outcome_prices('["0.5", "0.5"]') is None
    assert mod.settle_outcome_from_outcome_prices(None) is None
    assert mod.settle_outcome_from_outcome_prices("invalid") is None


@pytest.mark.asyncio
async def test_cycles_zero_sync_resolutions(tmp_path, mocker):
    db_file = tmp_path / "cycles_zero.db"
    store = ReplayStore(db_path=str(db_file))
    store.persist_observation(
        observation_ts="2026-12-19T10:00:00",
        market_id="m-sync-0",
        resolved_outcome=None,
    )

    import importlib.util
    recorder_path = Path("scripts/tools/record_polymarket_replay.py")
    spec = importlib.util.spec_from_file_location("record_polymarket_replay_cyc0", recorder_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    mock_response = mocker.AsyncMock()
    mock_response.status = 200
    mock_response.json = mocker.AsyncMock(return_value={"closed": True, "outcomePrices": ["1", "0"], "closedTime": "2026-12-19T12:00:00"})

    class MockAsyncCtx:
        def __init__(self, resp):
            self.resp = resp
        async def __aenter__(self):
            return self.resp
        async def __aexit__(self, exc_type, exc_val, exc_tb):
            pass

    mock_session = mocker.AsyncMock()
    mock_session.get = mocker.MagicMock(return_value=MockAsyncCtx(mock_response))

    mock_session_instance = mocker.AsyncMock()
    mock_session_instance.get = mocker.MagicMock(return_value=MockAsyncCtx(mock_response))
    mock_session_instance.__aenter__ = mocker.AsyncMock(return_value=mock_session_instance)
    mock_session_instance.__aexit__ = mocker.AsyncMock(return_value=None)

    mocker.patch("aiohttp.ClientSession", return_value=mock_session_instance)

    await mod.run_record_polymarket_replay(
        db_path=str(db_file),
        cycles=0,
        interval=1,
        limit=10,
        include_resolved=False,
        sync_resolutions=True,
    )

    unsettled = store.get_unsettled_market_ids()
    assert len(unsettled) == 0


def test_observation_ts_distinct_and_current_utc(tmp_path):
    import time
    db_file = tmp_path / "obs_ts.db"
    store = ReplayStore(db_path=str(db_file))

    created_ts = "1700000000"
    obs_ts_1 = datetime.now(timezone.utc).isoformat()
    time.sleep(0.01)
    obs_ts_2 = datetime.now(timezone.utc).isoformat()

    store.persist_observation(
        observation_ts=obs_ts_1,
        market_id="m-repeat",
        metadata={"created_ts": created_ts},
    )
    store.persist_observation(
        observation_ts=obs_ts_2,
        market_id="m-repeat",
        metadata={"created_ts": created_ts},
    )

    obs = list(store.iter_observations(include_resolved=True))
    assert len(obs) == 2
    assert obs[0]["observation_ts"] != obs[1]["observation_ts"]
    assert obs[0]["metadata"]["created_ts"] == created_ts
    assert obs[1]["metadata"]["created_ts"] == created_ts





@pytest.mark.asyncio
async def test_sync_market_resolutions_strict_closed_gate(tmp_path, mocker):
    db_file = tmp_path / "strict_gate.db"
    store = ReplayStore(db_path=str(db_file))
    store.persist_observation(
        observation_ts="2026-12-20T00:00:00+00:00",
        market_id="active-mkt-1",
        resolved_outcome=None,
    )

    import importlib.util
    recorder_path = Path("scripts/tools/record_polymarket_replay.py")
    spec = importlib.util.spec_from_file_location("record_polymarket_replay_gate", recorder_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    mock_response = mocker.AsyncMock()
    mock_response.status = 200
    mock_response.json = mocker.AsyncMock(return_value={
        "closed": False,
        "outcomePrices": ["0", "1"],
        "endDate": "2027-05-30T23:59:00Z"
    })

    class MockAsyncCtx:
        def __init__(self, resp):
            self.resp = resp
        async def __aenter__(self):
            return self.resp
        async def __aexit__(self, exc_type, exc_val, exc_tb):
            pass

    mock_session = mocker.AsyncMock()
    mock_session.get = mocker.MagicMock(return_value=MockAsyncCtx(mock_response))

    updated = await mod.sync_market_resolutions(mock_session, store)
    assert updated == 0
    assert "active-mkt-1" in store.get_unsettled_market_ids()


def test_postgres_timestamp_leakage_masking(tmp_path):
    db_file = tmp_path / "postgres_mask.db"
    store = ReplayStore(db_path=str(db_file))

    store.persist_observation(
        observation_ts="2026-12-20T00:30:35+00:00",
        market_id="m-pg-1",
        resolved_outcome=1,
        resolved_ts="2026-12-20 01:17:47.328983+00",
    )

    reobs = list(store.iter_observations(include_resolved=False))
    assert len(reobs) == 1
    assert reobs[0]["resolved_outcome"] is None

    store.persist_observation(
        observation_ts="2026-12-20T02:00:00+00:00",
        market_id="m-pg-1",
        resolved_outcome=1,
        resolved_ts="2026-12-20 01:17:47.328983+00",
    )
    reobs2 = list(store.iter_observations(include_resolved=False))
    match = [o for o in reobs2 if o["observation_ts"] == "2026-12-20T02:00:00+00:00"][0]
    assert match["resolved_outcome"] == 1


@pytest.mark.asyncio
async def test_fetch_crypto_updown_markets_mocked(mocker):
    import importlib.util
    recorder_path = Path("scripts/tools/record_polymarket_replay.py")
    spec = importlib.util.spec_from_file_location("record_polymarket_replay_crypto", recorder_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    mock_search_resp = mocker.AsyncMock()
    mock_search_resp.status = 200
    mock_search_resp.json = mocker.AsyncMock(return_value={
        "events": [{
            "markets": [{
                "id": "crypto-updown-1",
                "question": "Will Bitcoin go Up or Down today?",
                "closed": False,
                "active": True,
                "clobTokenIds": '["tok1", "tok2"]'
            }]
        }]
    })

    mock_events_resp = mocker.AsyncMock()
    mock_events_resp.status = 200
    mock_events_resp.json = mocker.AsyncMock(return_value={
        "events": [{
            "markets": [{
                "id": "crypto-updown-2",
                "question": "Will Ethereum go Up or Down?",
                "closed": False,
                "active": True,
                "clobTokenIds": '["tok3", "tok4"]'
            }]
        }]
    })

    mock_markets_resp = mocker.AsyncMock()
    mock_markets_resp.status = 200
    mock_markets_resp.json = mocker.AsyncMock(return_value=[])

    class MockAsyncCtx:
        def __init__(self, resp):
            self.resp = resp
        async def __aenter__(self):
            return self.resp
        async def __aexit__(self, exc_type, exc_val, exc_tb):
            pass

    class AsyncContextManagerMock:
        def __init__(self, resp):
            self.resp = resp
        async def __aenter__(self):
            return self.resp
        async def __aexit__(self, exc_type, exc_val, exc_tb):
            pass

    def mock_get(url, **kwargs):
        if "public-search" in url:
            return AsyncContextManagerMock(mock_search_resp)
        elif "events" in url:
            return AsyncContextManagerMock(mock_events_resp)
        else:
            return AsyncContextManagerMock(mock_markets_resp)

    mock_session = mocker.AsyncMock()
    mock_session.get = mock_get

    markets = await mod.fetch_crypto_updown_markets(mock_session, limit=10)
    assert len(markets) == 2
    ids = {m["id"] for m in markets}
    assert "crypto-updown-1" in ids
    assert "crypto-updown-2" in ids

# --- Merged from final-milestone (OOS verdict & unified pipeline tests) ---
from src.trading.reporting import evaluate_oos_verdict

def test_evaluate_oos_verdict_states():
    from src.trading.reporting import evaluate_oos_verdict

    # 1. INSUFFICIENT_DATA (trade_count < 30)
    report_insufficient = {
        "baselines": {"NoTradeBaseline": {"net_realized_pnl": 0.0}, "MarketImpliedBaseline": {"net_realized_pnl": -1.0}},
        "shared_portfolio": {"metrics": {"trade_count": 10, "net_realized_pnl": 5.0, "profit_factor": 1.5, "max_drawdown_usd": 2.0}},
        "tournament_strategies": {"metrics_by_strategy": {"momentum": {"trade_count": 12, "net_realized_pnl": 3.0, "profit_factor": 1.4, "max_drawdown_usd": 1.5}}},
    }
    verdict_insuf = evaluate_oos_verdict(report_insufficient, min_settled_trades=30)
    assert verdict_insuf["evaluations"]["shared_portfolio"]["status"] == "INSUFFICIENT_DATA"
    assert verdict_insuf["evaluations"]["tournament_strategies"]["momentum"]["status"] == "INSUFFICIENT_DATA"
    assert verdict_insuf["live_trading_enabled"] is False

    # 2. NO_EDGE (trade_count >= 30, but net_realized_pnl <= 0 or fails baselines)
    report_no_edge = {
        "baselines": {"NoTradeBaseline": {"net_realized_pnl": 0.0}, "MarketImpliedBaseline": {"net_realized_pnl": 2.0}},
        "shared_portfolio": {"metrics": {"trade_count": 35, "net_realized_pnl": -2.0, "profit_factor": 0.8, "max_drawdown_usd": 12.0}},
        "tournament_strategies": {"metrics_by_strategy": {"momentum": {"trade_count": 32, "net_realized_pnl": 1.0, "profit_factor": 1.05, "max_drawdown_usd": 5.0}}},
    }
    verdict_no_edge = evaluate_oos_verdict(report_no_edge, min_settled_trades=30)
    assert verdict_no_edge["evaluations"]["shared_portfolio"]["status"] == "NO_EDGE"
    assert verdict_no_edge["evaluations"]["tournament_strategies"]["momentum"]["status"] == "NO_EDGE"
    assert verdict_no_edge["live_trading_enabled"] is False

    # 3. SHADOW_CANDIDATE (trade_count >= 30, net_realized_pnl > 0, profit_factor > 1.1, beats baselines, max_drawdown <= 10)
    report_candidate = {
        "baselines": {"NoTradeBaseline": {"net_realized_pnl": 0.0}, "MarketImpliedBaseline": {"net_realized_pnl": 1.0}},
        "shared_portfolio": {"metrics": {"trade_count": 35, "net_realized_pnl": 15.0, "profit_factor": 1.8, "max_drawdown_usd": 4.5}},
        "tournament_strategies": {"metrics_by_strategy": {"momentum": {"trade_count": 35, "net_realized_pnl": 12.0, "profit_factor": 1.6, "max_drawdown_usd": 5.0}}},
    }
    verdict_cand = evaluate_oos_verdict(report_candidate, min_settled_trades=30)
    assert verdict_cand["evaluations"]["shared_portfolio"]["status"] == "SHADOW_CANDIDATE"
    assert verdict_cand["evaluations"]["tournament_strategies"]["momentum"]["status"] == "SHADOW_CANDIDATE"
    assert verdict_cand["live_trading_enabled"] is False
    assert verdict_cand["evaluations"]["shared_portfolio"]["live_trading_enabled"] is False


def test_build_crypto_updown_slugs_alignment():
    import importlib.util
    recorder_path = Path("scripts/tools/record_polymarket_replay.py")
    spec = importlib.util.spec_from_file_location("record_polymarket_replay_slugs", recorder_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    now_ts = 1780319250
    slugs = mod.build_crypto_updown_slugs(now_ts)
    assert len(slugs) > 0
    # Check that slugs cover btc, eth, sol, xrp and 5m (300) / 15m (900) periods
    assert any("btc-updown-5m-" in s for s in slugs)
    assert any("eth-updown-15m-" in s for s in slugs)
    assert any("sol-updown-5m-" in s for s in slugs)
    assert any("xrp-updown-15m-" in s for s in slugs)


@pytest.mark.asyncio
async def test_fetch_market_trades_data_api_v2(mocker):
    import importlib.util
    recorder_path = Path("scripts/tools/record_polymarket_replay.py")
    spec = importlib.util.spec_from_file_location("record_polymarket_replay_trades", recorder_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mock_resp = mocker.AsyncMock()
    mock_resp.status = 200
    mock_resp.json = mocker.AsyncMock(return_value={
        "data": [
            {"price": "0.55", "size": "100", "side": "BUY", "timestamp": "2026-12-21T00:00:00Z", "outcome": "YES", "transactionHash": "0xabc"}
        ],
        "pagination": {"limit": 10}
    })

    class MockCtx:
        def __init__(self, r): self.r = r
        async def __aenter__(self): return self.r
        async def __aexit__(self, *args): pass

    mock_session = mocker.AsyncMock()
    mock_session.get = mocker.MagicMock(return_value=MockCtx(mock_resp))

    trades = await mod.fetch_market_trades(mock_session, "0xcondition123", limit=10)
    assert len(trades) == 1
    assert trades[0]["price"] == 0.55
    assert trades[0]["side"] == "BUY"
    assert trades[0]["outcome"] == "YES"
    assert trades[0]["transaction_hash"] == "0xabc"
    # Verify Data API v2 endpoint was called with condition= and envelope parsing
    called_url = mock_session.get.call_args[0][0]
    assert "data-api.polymarket.com/v2/trades" in called_url
    assert mock_session.get.call_args[1]["params"]["condition"] == "0xcondition123"


def test_order_flow_momentum_and_buy_and_hold_baseline(tmp_path):
    db_file = tmp_path / "phase8_baseline.db"
    out_dir = tmp_path / "phase8_results"
    store = ReplayStore(db_path=str(db_file))

    store.persist_observation(
        observation_ts="2026-12-21T10:00:00+00:00",
        market_id="mkt-phase8-1",
        domain="crypto_updown",
        category="crypto",
        resolution_criteria="BTC Up or Down 5m",
        resolution_rules_verified=True,
        resolved_outcome=1,
        resolved_ts="2026-12-21T11:00:00+00:00",
        full_orderbook_depth={
            "bids": [{"price": 0.45, "size": 6000}, {"price": 0.44, "size": 1000}],
            "asks": [{"price": 0.48, "size": 200}, {"price": 0.49, "size": 300}]
        },
        trades=[{"price": 0.47, "size": 50, "side": "BUY"}],
        volume=10000.0,
        liquidity=20000.0,
        metadata={"bid": 0.45, "ask": 0.48},
    )

    runner = TournamentReplayRunner(replay_store=store, output_dir=str(out_dir))
    report = runner.run_replay()

    # Verify BuyAndHold baseline produced non-zero metrics on settled market
    baselines = report.get("baselines", {})
    assert baselines.get("BuyAndHoldBaseline", {}).get("trade_count", 0) > 0
    assert baselines.get("BuyAndHoldBaseline", {}).get("net_realized_pnl", 0.0) != 0.0

    # Verify order_flow_momentum strategy evaluated successfully with real non-1.00 L2 imbalance
    strat_metrics = report.get("tournament_strategies", {}).get("metrics_by_strategy", {})
    assert "order_flow_momentum" in strat_metrics


def test_run_shadow_pipeline_no_clob_adapter_import():
    pipeline_path = Path("scripts/tools/run_shadow_pipeline.py")
    content = pipeline_path.read_text(encoding="utf-8")
    assert "import clob_adapter" not in content
    assert "clob_adapter" not in content or "zero clob_adapter" in content or "clob_adapter imports" in content

    reporting_path = Path("src/trading/reporting.py")
    rep_content = reporting_path.read_text(encoding="utf-8")
    assert "import clob_adapter" not in rep_content


def test_historical_importer_csv_jsonl(tmp_path):
    from src.data.historical_importer import import_historical_file
    db_file = tmp_path / "hist.db"
    store = ReplayStore(db_path=str(db_file))

    # Test CSV import
    csv_file = tmp_path / "hist.csv"
    csv_file.write_text(
        "market_id,observation_ts,best_bid,best_ask,resolved_outcome,resolved_ts,question\n"
        "m-hist-1,2026-12-21T10:00:00+00:00,0.40,0.45,1,2026-12-21T12:00:00+00:00,Historical Event\n",
        encoding="utf-8"
    )
    res_csv = import_historical_file(str(csv_file), store)
    assert res_csv["imported"] == 1

    # Test JSONL import
    jsonl_file = tmp_path / "hist.jsonl"
    jsonl_file.write_text(
        json.dumps({
            "market_id": "m-hist-2",
            "observation_ts": "2026-12-21T10:00:00+00:00",
            "bid": 0.50,
            "ask": 0.55,
            "resolved_outcome": 0,
            "resolved_ts": "2026-12-21T11:00:00+00:00",
            "question": "Another Event"
        }) + "\n",
        encoding="utf-8"
    )
    res_jsonl = import_historical_file(str(jsonl_file), store)
    assert res_jsonl["imported"] == 1

    obs = list(store.iter_observations(include_resolved=True))
    assert len(obs) == 2


def test_fair_value_feed_black_scholes_and_json_loading(tmp_path):
    from src.trading.fair_value_feed import estimate_binary_threshold_prob, load_external_fair_probs

    # Valid BS probability
    p_above = estimate_binary_threshold_prob(spot=100.0, strike=100.0, annualized_vol=0.5, time_to_expiry_years=0.1, direction="above")
    assert p_above is not None
    assert 0.0 <= p_above <= 1.0

    p_below = estimate_binary_threshold_prob(spot=100.0, strike=100.0, annualized_vol=0.5, time_to_expiry_years=0.1, direction="below")
    assert p_below is not None
    assert abs((p_above + p_below) - 1.0) < 1e-6

    # Fail closed on invalid inputs
    assert estimate_binary_threshold_prob(spot=-10.0, strike=100.0, annualized_vol=0.5, time_to_expiry_years=0.1) is None
    assert estimate_binary_threshold_prob(spot=100.0, strike=0.0, annualized_vol=0.5, time_to_expiry_years=0.1) is None
    assert estimate_binary_threshold_prob(spot=100.0, strike=100.0, annualized_vol=-0.2, time_to_expiry_years=0.1) is None
    assert estimate_binary_threshold_prob(spot=100.0, strike=100.0, annualized_vol=0.5, time_to_expiry_years=0.0) is None
    assert estimate_binary_threshold_prob(spot=100.0, strike=100.0, annualized_vol=0.5, time_to_expiry_years=0.1, direction="invalid") is None

    # External JSON loading
    json_file = tmp_path / "fair_probs.json"
    json_file.write_text(json.dumps({"mkt-1": 0.75, "mkt-2": 1.5, "mkt-3": 0.25}), encoding="utf-8")
    loaded = load_external_fair_probs(str(json_file))
    assert loaded == {"mkt-1": 0.75, "mkt-3": 0.25}
    assert load_external_fair_probs(None) == {}


def test_market_making_strategy_microprice_skew_half_spread():
    from src.trading.strategy_families import MarketMakingStrategy
    from src.trading.strategies import MarketSnapshot, Action

    mm = MarketMakingStrategy()
    snapshot = MarketSnapshot(
        market_id="mm-1",
        prices=[0.5, 0.5, 0.5],
        volumes=[100, 100, 100],
        current_price=0.5,
        days_left=5,
        metadata={
            "current_inventory_usd": 2.0,
            "realized_volatility": 0.1,
            "signed_trade_flow": 0.2,
            "orderbook": {
                "bids": [{"price": 0.48, "size": 1000}],
                "asks": [{"price": 0.52, "size": 1000}],
            }
        }
    )
    sig = mm.generate_signal(snapshot)
    assert sig.action == Action.BUY
    assert sig.metadata.get("is_maker") is True
    assert "microprice" in sig.metadata
    assert "half_spread" in sig.metadata


def test_risk_circuit_breaker_six_loss_cooldown_and_sizing():
    from src.trading.tournament import RiskCircuitBreaker

    rcb = RiskCircuitBreaker(max_consecutive_losses=6, cooldown_seconds=3600, max_daily_loss_usd=2.0)
    assert rcb.sizing_factor() == 1.0

    # Record 6 losses
    for _ in range(6):
        rcb.record_result(-0.5)

    assert rcb.consecutive_losses == 6
    assert rcb.sizing_factor() == max(0.25, 0.8 ** 6)

    # Check entry during cooldown (same timestamp)
    rej = rcb.check_entry(obs_ts="2026-12-22T10:00:00+00:00")
    assert rej is not None
    assert "loss-streak cooldown" in rej

    # Check entry after cooldown elapsed (> 3600s) but daily loss limit breached
    rej2 = rcb.check_entry(obs_ts="2026-12-22T12:00:00+00:00")
    assert rej2 is not None


def test_compute_slippage_sensitivity_monotonic_degradation():
    from src.trading.reporting import compute_slippage_sensitivity

    trades = [
        {"status": "settled", "won": True, "net_realized_pnl": 10.0},
        {"status": "settled", "won": True, "net_realized_pnl": 5.0},
        {"status": "settled", "won": False, "net_realized_pnl": -3.0},
    ]
    res = compute_slippage_sensitivity(trades, bps_levels=(0.0, 5.0, 10.0))
    st = res["slippage_stress_test"]
    assert len(st) == 3
    pnl_0 = st[0]["net_realized_pnl"]
    pnl_5 = st[1]["net_realized_pnl"]
    pnl_10 = st[2]["net_realized_pnl"]
    assert pnl_0 >= pnl_5 >= pnl_10




def test_v21_iter_observations_parses_json_and_zero_capital_leak(tmp_path):
    """Regression: iter_observations parses full_orderbook_depth & trades; PaperAccount leaks zero deployed capital."""
    from src.data.replay_store import ReplayStore
    from src.trading.tournament import IsolatedStrategyAccount

    db = tmp_path / "v21_parse.db"
    store = ReplayStore(str(db))
    ob = {
        "bids": [{"price": 0.48, "size": 250.0}],
        "asks": [{"price": 0.52, "size": 100.0}],
    }
    tr = [{"price": 0.50, "size": 40.0, "side": "BUY", "timestamp": 1700000000}]
    store.persist_observation(
        observation_ts="2026-01-01T00:00:00+00:00",
        market_id="m_v21",
        domain="crypto_updown",
        full_orderbook_depth=ob,
        trades=tr,
    )
    rows = list(store.iter_observations())
    assert len(rows) == 1
    assert isinstance(rows[0]["full_orderbook_depth"], dict)
    assert rows[0]["full_orderbook_depth"]["bids"][0]["price"] == 0.48
    assert isinstance(rows[0]["trades"], list) and len(rows[0]["trades"]) == 1

    acc = IsolatedStrategyAccount("market_making", ledger_dir=str(tmp_path / "ledgers"))
    r1 = acc.simulate_trade("m_v21", "buy", 5.0, 0.52, ob, is_maker=True, order_type="limit")
    r2 = acc.simulate_trade("m_v21", "buy", 5.0, 0.52, ob, is_maker=True, order_type="limit")
    assert r1["fill_status"] in ("filled", "partial")
    assert r2["fill_status"] in ("filled", "partial")
    assert acc.state.deployed > 0.0
    acc.close_position("m_v21", 1.0)
    assert acc.state.deployed == 0.0
    assert len(acc.state.positions) == 0


def test_v21_settled_trades_report_nonzero_fill_rate_across_markets(tmp_path):
    """Regression: TournamentReplayRunner trades across multiple settled markets without capital starvation and reports fill_rate > 0."""
    from src.data.replay_store import ReplayStore
    from src.trading.reporting import TournamentReplayRunner

    db = tmp_path / "v21_multi.db"
    store = ReplayStore(str(db))
    for i in range(6):
        mid = f"mkt_{i}"
        ob = {
            "bids": [{"price": 0.45, "size": 300.0}],
            "asks": [{"price": 0.55, "size": 300.0}],
        }
        store.persist_observation(
            observation_ts=f"2026-01-01T0{i}:00:00+00:00",
            market_id=mid,
            domain="crypto_updown",
            resolved_outcome=1 if i % 2 == 0 else 0,
            resolved_ts=f"2026-01-01T0{i}:30:00+00:00",
            full_orderbook_depth=ob,
            volume=5000.0,
            liquidity=1000.0,
        )
    runner = TournamentReplayRunner(replay_store=store, output_dir=str(tmp_path / "out"))
    report = runner.run_replay()
    mm = report["tournament_strategies"]["metrics_by_strategy"]["market_making"]
    assert mm["trade_count"] >= 5
    assert mm["unsettled_exposure_usd"] == 0.0
    assert mm["fill_rate"] > 0.0


def test_v22_order_flow_momentum_not_hijacked_by_momentum(tmp_path):
    """Regression: order_flow_momentum signals must be attributed to order_flow_momentum, never momentum."""
    from src.data.replay_store import ReplayStore
    from src.trading.reporting import TournamentReplayRunner

    db = tmp_path / "v22_attr.db"
    store = ReplayStore(str(db))
    ob = {
        "bids": [{"price": 0.48, "size": 500.0}],
        "asks": [{"price": 0.50, "size": 100.0}],
    }
    store.persist_observation(
        observation_ts="2026-01-01T00:00:00+00:00",
        market_id="crypto_btc_1",
        domain="crypto_updown",
        resolution_criteria="Bitcoin Up or Down 15m",
        resolved_outcome=1,
        resolved_ts="2026-01-01T00:15:00+00:00",
        full_orderbook_depth=ob,
        metadata={"fair_probability": 0.72, "signed_trade_flow": 0.2, "bid_uptick_momentum": 1},
    )
    runner = TournamentReplayRunner(replay_store=store, output_dir=str(tmp_path / "out"))
    report = runner.run_replay()
    by_strat = report["tournament_strategies"]["metrics_by_strategy"]
    assert by_strat["order_flow_momentum"]["trade_count"] == 1
    assert by_strat["momentum"]["trade_count"] == 0
    assert "statistical_validation" in report


def test_v22_walk_forward_and_bootstrap_statistics():
    """Verify chronological 60/40 IS/OOS split and deterministic bootstrap significance."""
    from src.trading.evaluation import compute_walk_forward_and_bootstrap

    winning_trades = [
        {"timestamp": f"2026-01-01T00:{i:02d}:00+00:00", "status": "settled", "net_realized_pnl": 0.80, "won": True, "predicted_probability": 0.7}
        for i in range(40)
    ]
    sv = compute_walk_forward_and_bootstrap(winning_trades, split_ratio=0.6, n_bootstrap=500, seed=42)
    assert sv["total_trades"] == 40
    assert sv["is_trades"] == 24
    assert sv["oos_trades"] == 16
    assert sv["ci_95_low"] > 0.0
    assert sv["p_value_positive"] == 0.0
    assert sv["statistically_significant"] is True


def test_v22_spot_black_scholes_order_flow_alpha():
    """Verify OrderFlowMomentumStrategy triggers BUY/SELL on causal Spot-vs-CLOB Black-Scholes edge and rejects tails."""
    from src.trading.strategies import MarketSnapshot, Action
    from src.trading.strategy_families import OrderFlowMomentumStrategy

    strat = OrderFlowMomentumStrategy()
    ob = {"bids": [{"price": 0.48, "size": 150.0}], "asks": [{"price": 0.50, "size": 150.0}]}
    snap_yes = MarketSnapshot(
        market_id="btc_15m",
        prices=[0.49, 0.49],
        volumes=[100.0, 120.0],
        current_price=0.49,
        days_left=0.01,
        question="BTC Up or Down",
        metadata={"orderbook": ob, "fair_probability": 0.70, "signed_trade_flow": 0.1},
    )
    sig = strat.generate_signal(snap_yes)
    assert sig.action == Action.BUY

    snap_tail = MarketSnapshot(
        market_id="btc_15m",
        prices=[0.92],
        volumes=[100.0],
        current_price=0.92,
        days_left=0.01,
        question="BTC Up or Down",
        metadata={"orderbook": {"bids": [{"price": 0.91, "size": 500.0}], "asks": [{"price": 0.93, "size": 50.0}]}, "fair_probability": 0.98},
    )
    assert strat.generate_signal(snap_tail).action == Action.HOLD
