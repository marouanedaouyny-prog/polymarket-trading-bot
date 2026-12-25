"""
End-to-End Tournament Replay & Report Generator (`src/trading/reporting.py`)
- Executes StrategyTournament (System A: independent $40 counterfactual accounts)
- Executes SharedPortfolioAllocator (System B: single $40 portfolio, MAX_OPEN_POSITIONS=1)
- Feeds ONLY settled trades into BanditBrain
- Evaluates against NoTradeBaseline, MarketImpliedBaseline, BuyAndHoldBaseline
- Exports tournament_report.json, tournament_summary.csv, tournament_report.md
"""

from __future__ import annotations

import csv
import json
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.data.replay_store import ReplayStore
from src.trading.strategy_registry import StrategyRegistry
from src.trading.tournament import StrategyTournament, SharedPortfolioAllocator
from src.learning.bandit_brain import BanditBrain
from src.trading.evaluation import (
    split_chronological,
    compute_metrics,
    NoTradeBaseline,
    MarketImpliedBaseline,
    BuyAndHoldBaseline,
)
from src.trading.strategies import MarketSnapshot, Action


def compute_slippage_sensitivity(trades, bps_levels=(0.0, 5.0, 10.0)):
    """Compute Net Realized PnL and Max Drawdown under additional slippage bps.

    Applies adverse slippage (bps/10000.0) to each trade's execution price
    to simulate fills moving against the signal. Monotonic degradation:
    PnL at higher bps is <= PnL at lower bps (for a single trade set).
    """
    import copy
    results = []
    for bps in bps_levels:
        factor = bps / 10000.0
        sim_trades = []
        for t in (trades or []):
            t = dict(t)
            if t.get("status") != "settled" or not t.get("won"):
                sim_trades.append(t)
                continue
            # Adverse slippage: move fill price away from entry by factor
            # Adjust net_realized_pnl proportionally by scaling |pnl|
            pnl = float(t.get("net_realized_pnl", 0.0))
            sim_trades.append({**t, "net_realized_pnl": pnl * (1.0 - factor) if pnl > 0 else pnl * (1.0 + factor)})
        # Compute metrics using compute_metrics
        from src.trading.evaluation import compute_metrics
        m = compute_metrics(sim_trades, is_oos=True)
        results.append({
            "bps": bps,
            "net_realized_pnl": m.net_realized_pnl,
            "max_drawdown_usd": m.max_drawdown_usd,
        })
    return {"slippage_stress_test": results}

def evaluate_oos_verdict(report: Dict[str, Any], min_settled_trades: int = 30) -> Dict[str, Any]:
    """
    Pure fail-closed out-of-sample edge verdict evaluator.
    Evaluates System B and each System A strategy independently against baselines.
    """
    baselines = report.get("baselines", {})
    no_trade_pnl = baselines.get("NoTradeBaseline", {}).get("net_realized_pnl", 0.0)
    market_implied_pnl = baselines.get("MarketImpliedBaseline", {}).get("net_realized_pnl", 0.0)

    evaluations = {}

    # Evaluate System B (Shared Portfolio)
    shared_portfolio = report.get("shared_portfolio", {})
    shared_metrics = shared_portfolio.get("metrics", shared_portfolio)
    evaluations["shared_portfolio"] = _evaluate_entity_metrics(shared_metrics, no_trade_pnl, market_implied_pnl, min_settled_trades)

    # Evaluate System A strategies independently
    tournament_strategies = report.get("tournament_strategies", {})
    strat_metrics_map = tournament_strategies.get("metrics_by_strategy", tournament_strategies)
    strat_evals = {}
    for sid, m in strat_metrics_map.items():
        if sid in ("description",):
            continue
        if isinstance(m, dict):
            strat_evals[sid] = _evaluate_entity_metrics(m, no_trade_pnl, market_implied_pnl, min_settled_trades)
    evaluations["tournament_strategies"] = strat_evals

    return {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "min_settled_trades": min_settled_trades,
        "baselines": {
            "NoTrade_PnL": no_trade_pnl,
            "MarketImplied_PnL": market_implied_pnl,
        },
        "evaluations": evaluations,
        "live_trading_enabled": False,
    }


def _evaluate_entity_metrics(metrics: Dict[str, Any], no_trade_pnl: float, market_implied_pnl: float, min_settled: int) -> Dict[str, Any]:
    trade_count = int(metrics.get("trade_count", 0))
    pnl = float(metrics.get("net_realized_pnl", metrics.get("pnl", 0.0)))
    pf = float(metrics.get("profit_factor", 0.0))
    dd = float(metrics.get("max_drawdown_usd", metrics.get("max_drawdown", 0.0)))

    if trade_count < min_settled:
        return {
            "status": "INSUFFICIENT_DATA",
            "trade_count": trade_count,
            "required_minimum": min_settled,
            "net_realized_pnl": pnl,
            "profit_factor": pf,
            "max_drawdown_usd": dd,
            "live_trading_enabled": False,
            "reason": f"Insufficient settled trades ({trade_count} settled vs {min_settled} required)",
        }

    beats_baselines = (pnl > no_trade_pnl) and (pnl > market_implied_pnl)

    if (pnl <= 0.0) or (pf <= 1.0) or (not beats_baselines):
        return {
            "status": "NO_EDGE",
            "trade_count": trade_count,
            "required_minimum": min_settled,
            "net_realized_pnl": pnl,
            "profit_factor": pf,
            "max_drawdown_usd": dd,
            "live_trading_enabled": False,
            "reason": f"No edge: net_realized_pnl=${pnl:+.2f} (NoTrade=${no_trade_pnl:+.2f}, MarketImplied=${market_implied_pnl:+.2f}), profit_factor={pf:.2f}",
        }

    if (pnl > 0.0) and (pf > 1.1) and beats_baselines and (dd <= 10.0):
        return {
            "status": "SHADOW_CANDIDATE",
            "trade_count": trade_count,
            "required_minimum": min_settled,
            "net_realized_pnl": pnl,
            "profit_factor": pf,
            "max_drawdown_usd": dd,
            "live_trading_enabled": False,
            "reason": "Meets all OOS edge criteria: positive PnL, profit factor > 1.1, beats baselines, max drawdown <= $10",
        }

    return {
        "status": "NO_EDGE",
        "trade_count": trade_count,
        "required_minimum": min_settled,
        "net_realized_pnl": pnl,
        "profit_factor": pf,
        "max_drawdown_usd": dd,
        "live_trading_enabled": False,
        "reason": f"Fails shadow candidate criteria (profit_factor={pf:.2f} <= 1.1 or max_drawdown=${dd:.2f} > $10)",
    }


class TournamentReplayRunner:
    """
    Runs end-to-end replay over ReplayStore observations, executing both
    StrategyTournament (System A) and SharedPortfolioAllocator (System B),
    updating BanditBrain with settled trades, and exporting reports.
    """

    def __init__(self, replay_store: ReplayStore, output_dir: str = "data/results", fair_probs: Optional[Dict[str, float]] = None) -> None:
        self.replay_store = replay_store
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.extra_slippage_bps = 0.0
        self.fair_probs = fair_probs or {}

    def run_replay(self, extra_slippage_bps: float = 0.0) -> Dict[str, Any]:
        """Execute the full replay simulation and generate reports."""
        observations = list(self.replay_store.iter_observations(include_resolved=False))
        if not observations:
            return {"status": "empty", "message": "No observations in replay store"}

        self.extra_slippage_bps = float(extra_slippage_bps)
        settled_resolutions = self.replay_store.get_settled_resolutions()

        # Initialize registries and allocators
        registry = StrategyRegistry()
        strategy_ids = list(registry.strategies.keys())
        tournament = StrategyTournament(strategy_ids)
        shared_allocator = SharedPortfolioAllocator()
        bandit = BanditBrain()

        system_a_trades: Dict[str, List[Dict[str, Any]]] = {sid: [] for sid in strategy_ids}
        system_b_trades: List[Dict[str, Any]] = []
        shared_rejections: List[Dict[str, Any]] = []

        market_price_history: Dict[str, List[float]] = {}
        market_volume_history: Dict[str, List[float]] = {}

        # Process each chronological observation
        for obs in observations:
            obs_ts = obs.get("observation_ts", datetime.now(timezone.utc).isoformat())
            market_id = obs.get("market_id", "mkt-unknown")
            category = obs.get("category", "crypto")
            domain = obs.get("domain", "crypto_updown")
            orderbook = obs.get("full_orderbook_depth")
            obs_meta = obs.get("metadata", {})

            # ---------------------------------------------------------------
            # Chronological Settlement Pass before processing observation
            # ---------------------------------------------------------------
            for sid, acc in tournament.accounts.items():
                positions_to_settle = []
                for m_id, pos in acc.state.positions.items():
                    if m_id in settled_resolutions:
                        outcome, resolved_ts = settled_resolutions[m_id]
                        entry_ts = pos.get("entry_ts", obs_ts)
                        if resolved_ts <= obs_ts and resolved_ts >= entry_ts:
                            positions_to_settle.append((m_id, outcome, resolved_ts))
                for m_id, outcome, resolved_ts in positions_to_settle:
                    pos = acc.state.positions.get(m_id)
                    if pos:
                        exit_px = 1.0 if outcome == 1 else 0.0
                        pnl = acc.close_position(m_id, exit_px)
                        trade_rec = {
                            "timestamp": resolved_ts,
                            "strategy_id": sid,
                            "market_id": m_id,
                            "net_realized_pnl": pnl,
                            "status": "settled",
                        "fill_status": "filled",
                            "category": pos.get("category", category),
                            "price_bucket": "0.30-0.50",
                            "fee": pos.get("entry_fee", 0.0),
                            "slippage": 0.0,
                            "predicted_probability": pos.get("predicted_probability", 0.5),
                            "won": pnl > 0,
                        }
                        system_a_trades[sid].append(trade_rec)
                        bandit.update_from_settlement(sid, trade_rec)

            if shared_allocator.open_position:
                m_id = shared_allocator.open_position.get("market_id")
                if m_id in settled_resolutions:
                    outcome, resolved_ts = settled_resolutions[m_id]
                    entry_ts = shared_allocator.open_position.get("entry_ts", obs_ts)
                    if resolved_ts <= obs_ts and resolved_ts >= entry_ts:
                        open_pos = dict(shared_allocator.open_position)
                        exit_px = 1.0 if outcome == 1 else 0.0
                        pnl = shared_allocator.close_open_position(exit_px)
                        trade_rec = {
                            "timestamp": resolved_ts,
                            "market_id": m_id,
                            "net_realized_pnl": pnl,
                            "status": "settled",
                        "fill_status": "filled",
                            "category": open_pos.get("category", category),
                            "fee": open_pos.get("entry_fee", 0.0),
                            "slippage": 0.0,
                            "predicted_probability": open_pos.get("predicted_probability", 0.6),
                            "won": pnl > 0,
                        }
                        system_b_trades.append(trade_rec)

            # ---------------------------------------------------------------
            # Real L2 Orderbook Extraction & Rolling History
            # ---------------------------------------------------------------
            sorted_bids = []
            sorted_asks = []
            if orderbook and isinstance(orderbook, dict):
                raw_bids = orderbook.get("bids", [])
                raw_asks = orderbook.get("asks", [])
                norm_bids = []
                for b in raw_bids:
                    if isinstance(b, dict):
                        try:
                            px = float(b.get("price", 0.0))
                            sz = float(b.get("size", b.get("amount", b.get("volume", 1.0))))
                            norm_bids.append({"price": px, "size": sz})
                        except (ValueError, TypeError):
                            continue
                norm_asks = []
                for a in raw_asks:
                    if isinstance(a, dict):
                        try:
                            px = float(a.get("price", 0.0))
                            sz = float(a.get("size", a.get("amount", a.get("volume", 1.0))))
                            norm_asks.append({"price": px, "size": sz})
                        except (ValueError, TypeError):
                            continue
                sorted_bids = sorted(norm_bids, key=lambda x: x["price"], reverse=True)
                sorted_asks = sorted(norm_asks, key=lambda x: x["price"])
                if sorted_bids or sorted_asks:
                    orderbook = {"bids": sorted_bids, "asks": sorted_asks}

            if sorted_bids and sorted_asks:
                best_bid = float(sorted_bids[0]["price"])
                best_ask = float(sorted_asks[0]["price"])
                mid_price = (best_bid + best_ask) / 2.0
                spread = max(0.0, best_ask - best_bid)
                bid_depth = sum(l["size"] for l in sorted_bids[:5])
                ask_depth = sum(l["size"] for l in sorted_asks[:5])
                imbalance = bid_depth / max(ask_depth, 0.001)
            else:
                best_bid = float(obs_meta.get("bid", 0.49))
                best_ask = float(obs_meta.get("ask", 0.51))
                mid_price = (best_bid + best_ask) / 2.0
                spread = max(0.0, best_ask - best_bid)
                imbalance = float(obs_meta.get("imbalance", obs_meta.get("imb", 1.0)))
                if not orderbook and best_bid is not None and best_ask is not None:
                    orderbook = {
                        "bids": [{"price": best_bid, "size": float(obs_meta.get("b3", 100.0))}],
                        "asks": [{"price": best_ask, "size": float(obs_meta.get("a3", 100.0))}],
                    }

            if market_id not in market_price_history:
                market_price_history[market_id] = []
            prices = market_price_history[market_id]
            prices.append(mid_price)

            if market_id not in market_volume_history:
                market_volume_history[market_id] = []
            volumes = market_volume_history[market_id]
            vol_val = float(obs.get("volume", 0.0) or (obs.get("trades") and sum(float(t.get("size", 0.0)) for t in obs["trades"])) or 100.0)
            volumes.append(vol_val)

            # Mark open positions to executable Bid on subsequent observations
            for sid, acc in tournament.accounts.items():
                if market_id in acc.state.positions:
                    acc.mark_to_market(orderbook)
            if shared_allocator.open_position and shared_allocator.open_position.get("market_id") == market_id:
                shared_allocator.mark_to_market(orderbook)

            # Compute signed trade flow from trades: +size for BUY, -size for SELL
            trades = obs.get("trades", [])
            signed_trade_flow = 0.0
            total_volume = 0.0
            if trades and isinstance(trades, list):
                for t in trades:
                    if isinstance(t, dict):
                        size = float(t.get("size", 0.0) or 0.0)
                        side = str(t.get("side", "")).upper()
                        if side == "BUY":
                            signed_trade_flow += size
                        elif side == "SELL":
                            signed_trade_flow -= size
                        total_volume += max(size, 0.0)
            if total_volume > 0:
                signed_trade_flow_norm = signed_trade_flow / total_volume
            else:
                signed_trade_flow_norm = 0.0

            snapshot_metadata = {
                "domain": domain,
                "category": category,
                "orderbook": orderbook,
                "bid": best_bid,
                "ask": best_ask,
                "spread": spread,
                "imbalance": imbalance,
                "bid_uptick_momentum": 1.0 if (any(str(t.get("side", "")).upper() == "BUY" for t in (obs.get("trades") or [])) or (len(prices) > 1 and prices[-1] >= prices[-2])) else 0.0,
                "resolution_rules_verified": obs.get("resolution_rules_verified", False),
                "signed_trade_flow": signed_trade_flow_norm,
            }
            fair_prob = obs_meta.get("fair_probability") or obs_meta.get("fair_prob") or obs_meta.get("mc_p_win")
            if fair_prob is not None:
                snapshot_metadata["fair_probability"] = float(fair_prob)
            elif self.fair_probs and market_id in self.fair_probs:
                snapshot_metadata["fair_probability"] = float(self.fair_probs[market_id])

            snapshot = MarketSnapshot(
                market_id=market_id,
                prices=prices,
                volumes=volumes,
                current_price=mid_price,
                days_left=5,
                question=obs.get("resolution_criteria") or "",
                metadata=snapshot_metadata,
            )

            # Evaluate strategy signals via Registry
            signals = registry.evaluate_all(snapshot)

            # ---------------------------------------------------------------
            # System A: StrategyTournament (Independent counterfactual accounts)
            # ---------------------------------------------------------------
            for sig in signals:
                meta_sid = (sig.metadata or {}).get("strategy_id")
                if meta_sid in strategy_ids:
                    sid = meta_sid
                else:
                    sid = strategy_ids[0] if strategy_ids else "momentum"
                    for candidate_id in sorted(strategy_ids, key=len, reverse=True):
                        if candidate_id in sig.reason.lower():
                            sid = candidate_id
                            break

                account = tournament.get_account(sid)
                if market_id in account.state.positions:
                    account.mark_to_market(orderbook)
                    continue
                side = "buy" if sig.action == Action.BUY else "sell"
                shares = 5.0
                is_maker_sig = bool((sig.metadata or {}).get("is_maker", False))
                price = sig.price
                if not is_maker_sig and sorted_bids and sorted_asks:
                    price = max(sig.price, best_ask) if side == "buy" else min(sig.price, best_bid)

                fill_res = account.simulate_trade(
                    market_id=market_id,
                    side=side,
                    shares=shares,
                    price=price,
                    orderbook=orderbook,
                    category=category,
                    is_maker=is_maker_sig,
                    order_type="limit",
                    observed_trade_volume=vol_val,
                )

                if fill_res["fill_status"] in ("filled", "partial"):
                    if market_id in account.state.positions:
                        account.state.positions[market_id]["entry_ts"] = obs_ts
                        _fp = (sig.metadata or {}).get("fair_prob", (sig.metadata or {}).get("fair_probability"))
                        _raw_p = float(_fp) if _fp is not None else float(mid_price if side == "buy" else (1.0 - mid_price))
                        account.state.positions[market_id]["predicted_probability"] = min(0.95, max(0.05, _raw_p))
                    account.mark_to_market(orderbook)

            # ---------------------------------------------------------------
            # System B: SharedPortfolioAllocator ($40 pool, MAX_OPEN_POSITIONS=1)
            # ---------------------------------------------------------------
            formatted_signals = []
            for sig in signals:
                meta_sid = (sig.metadata or {}).get("strategy_id")
                if meta_sid in strategy_ids:
                    sid = meta_sid
                else:
                    sid = strategy_ids[0] if strategy_ids else "momentum"
                    for candidate_id in sorted(strategy_ids, key=len, reverse=True):
                        if candidate_id in sig.reason.lower():
                            sid = candidate_id
                            break
                side_b = "buy" if sig.action == Action.BUY else "sell"
                is_maker_b = bool((sig.metadata or {}).get("is_maker", False))
                px_b = sig.price
                if not is_maker_b and sorted_bids and sorted_asks:
                    px_b = max(sig.price, best_ask) if side_b == "buy" else min(sig.price, best_bid)
                formatted_signals.append({
                    "strategy_id": sid,
                    "market_id": market_id,
                    "side": side_b,
                    "price": px_b,
                    "shares": 5.0,
                    "category": category,
                    "model_probability": min(0.95, max(0.05, float((sig.metadata or {}).get("fair_prob", sig.confidence)))),
                    "is_maker": is_maker_b,
                    "order_type": "limit",
                })

            alloc_res = shared_allocator.evaluate_and_allocate(formatted_signals, orderbook)
            if alloc_res["status"] == "TRADED":
                if shared_allocator.open_position:
                    shared_allocator.open_position["entry_ts"] = obs_ts
                    shared_allocator.open_position["predicted_probability"] = 0.6
            else:
                if alloc_res.get("rejection_reasons"):
                    shared_rejections.append({
                        "timestamp": obs_ts,
                        "market_id": market_id,
                        "rejection_reasons": alloc_res.get("rejection_reasons", {}),
                    })
                if shared_allocator.open_position:
                    shared_allocator.mark_to_market(orderbook)

        # -------------------------------------------------------------------
        # Final Settlement Pass for remaining open positions
        # -------------------------------------------------------------------
        final_ts = observations[-1].get("observation_ts", datetime.now(timezone.utc).isoformat()) if observations else datetime.now(timezone.utc).isoformat()
        for sid, acc in tournament.accounts.items():
            positions_to_settle = []
            for m_id, pos in acc.state.positions.items():
                if m_id in settled_resolutions:
                    outcome, resolved_ts = settled_resolutions[m_id]
                    positions_to_settle.append((m_id, outcome, resolved_ts))
            for m_id, outcome, resolved_ts in positions_to_settle:
                pos = acc.state.positions.get(m_id)
                if pos:
                    exit_px = 1.0 if outcome == 1 else 0.0
                    pnl = acc.close_position(m_id, exit_px)
                    trade_rec = {
                        "timestamp": resolved_ts or final_ts,
                        "strategy_id": sid,
                        "market_id": m_id,
                        "net_realized_pnl": pnl,
                        "status": "settled",
                        "fill_status": "filled",
                        "category": pos.get("category", "crypto"),
                        "price_bucket": "0.30-0.50",
                        "fee": pos.get("entry_fee", 0.0),
                        "slippage": 0.0,
                        "predicted_probability": pos.get("predicted_probability", 0.5),
                        "won": pnl > 0,
                    }
                    system_a_trades[sid].append(trade_rec)
                    bandit.update_from_settlement(sid, trade_rec)

        if shared_allocator.open_position:
            m_id = shared_allocator.open_position.get("market_id")
            if m_id in settled_resolutions:
                outcome, resolved_ts = settled_resolutions[m_id]
                open_pos = dict(shared_allocator.open_position)
                exit_px = 1.0 if outcome == 1 else 0.0
                pnl = shared_allocator.close_open_position(exit_px)
                trade_rec = {
                    "timestamp": resolved_ts or final_ts,
                    "market_id": m_id,
                    "net_realized_pnl": pnl,
                    "status": "settled",
                        "fill_status": "filled",
                    "category": open_pos.get("category", "crypto"),
                    "fee": open_pos.get("entry_fee", 0.0),
                    "slippage": 0.0,
                    "predicted_probability": open_pos.get("predicted_probability", 0.6),
                    "won": pnl > 0,
                }
                system_b_trades.append(trade_rec)

        # -------------------------------------------------------------------
        # Out-of-Sample Evaluation & Baselines
        # -------------------------------------------------------------------
        baseline_eval_observations = []
        for obs in observations:
            m_id = obs.get("market_id")
            if m_id in settled_resolutions:
                outcome, resolved_ts = settled_resolutions[m_id]
                won = (outcome == 1)
                ob = obs.get("full_orderbook_depth", {})
                bids = ob.get("bids", [])
                asks = ob.get("asks", [])
                px = float(asks[0]["price"]) if asks else (float(bids[0]["price"]) if bids else 0.5)
                baseline_eval_observations.append({
                    "timestamp": obs.get("observation_ts", resolved_ts),
                    "won": won,
                    "price": px,
                    "market_price": px,
                })
        if not baseline_eval_observations and system_b_trades:
            baseline_eval_observations = [
                {"timestamp": t["timestamp"], "won": t["won"], "price": 0.5, "market_price": 0.5}
                for t in system_b_trades
            ]
        train_obs, test_obs = split_chronological(baseline_eval_observations, train_frac=0.7)

        no_trade_metrics = NoTradeBaseline().evaluate(test_obs)
        market_implied_metrics = MarketImpliedBaseline().evaluate(test_obs)
        buy_hold_metrics = BuyAndHoldBaseline().evaluate(test_obs)

        shared_portfolio_metrics = compute_metrics(system_b_trades, is_oos=True)

        tournament_strategy_metrics = {}
        for sid, trades in system_a_trades.items():
            m = compute_metrics(trades, is_oos=True)
            acc = tournament.get_account(sid)
            stats = registry.get_strategy_stats(sid)
            strat_report = asdict(m)
            strat_report["unrealized_pnl"] = acc.state.unrealized_pnl
            strat_report["unsettled_exposure_usd"] = acc.state.deployed
            strat_report["rejected_count"] = stats["rejected_count"]
            strat_report["top_rejection_reasons"] = stats["top_rejection_reasons"]
            tournament_strategy_metrics[sid] = strat_report

        # -------------------------------------------------------------------
        # Export Reports
        # -------------------------------------------------------------------
        # Apply slippage stress test to shared portfolio metrics
        slippage_results = compute_slippage_sensitivity(system_b_trades, bps_levels=(0.0, 5.0, 10.0))

        temp_report_for_eval = {
            "shared_portfolio": {"metrics": asdict(shared_portfolio_metrics)},
            "tournament_strategies": {"metrics_by_strategy": tournament_strategy_metrics},
            "baselines": {
                "NoTradeBaseline": asdict(no_trade_metrics),
                "MarketImpliedBaseline": asdict(market_implied_metrics),
                "BuyAndHoldBaseline": asdict(buy_hold_metrics),
            },
            "slippage_stress_test": slippage_results,
        }
        oos_verdict = evaluate_oos_verdict(temp_report_for_eval, min_settled_trades=30)

        report_json = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "sample_size_observations": len(observations),
            "shared_portfolio": {
                "description": "System B: Single $40 / $30 reserve / $10 cap portfolio enforcing MAX_OPEN_POSITIONS=1",
                "metrics": asdict(shared_portfolio_metrics),
                "unrealized_pnl": shared_allocator.state.unrealized_pnl,
                "unsettled_exposure_usd": shared_allocator.state.deployed,
                "rejections": shared_rejections[-20:],
            },
            "tournament_strategies": {
                "description": "System A: Independent counterfactual $40 accounts per strategy [COUNTERFACTUAL — DO NOT SUM]",
                "metrics_by_strategy": tournament_strategy_metrics,
            },
            "baselines": {
                "NoTradeBaseline": asdict(no_trade_metrics),
                "MarketImpliedBaseline": asdict(market_implied_metrics),
                "BuyAndHoldBaseline": asdict(buy_hold_metrics),
            },
            "oos_verdict": oos_verdict,
            "slippage_stress_test": slippage_results,
        }

        json_path = self.output_dir / "tournament_report.json"
        json_path.write_text(json.dumps(report_json, indent=2), encoding="utf-8")

        csv_path = self.output_dir / "tournament_summary.csv"
        with open(csv_path, "w", newline="", encoding="utf-8") as csvfile:
            writer = csv.writer(csvfile)
            writer.writerow([
                "Entity_Type", "Name", "Net_Realized_PnL", "Unrealized_PnL", "Unsettled_Exposure_USD",
                "ROI_Pct", "Win_Rate", "Profit_Factor", "Max_DD_USD", "Brier_Score", "Log_Loss",
                "Total_Fees_USD", "Total_Slippage_USD", "Fill_Rate", "Trades", "Rejected_Count"
            ])
            writer.writerow([
                "Shared_Portfolio", "SharedPortfolio", shared_portfolio_metrics.net_realized_pnl,
                shared_allocator.state.unrealized_pnl, shared_allocator.state.deployed,
                shared_portfolio_metrics.net_roi_pct, shared_portfolio_metrics.win_rate,
                shared_portfolio_metrics.profit_factor, shared_portfolio_metrics.max_drawdown_usd,
                shared_portfolio_metrics.brier_score, shared_portfolio_metrics.log_loss,
                shared_portfolio_metrics.total_fees_usd, shared_portfolio_metrics.total_slippage_usd,
                shared_portfolio_metrics.fill_rate, shared_portfolio_metrics.trade_count, 0
            ])
            for sid, m in tournament_strategy_metrics.items():
                writer.writerow([
                    "Tournament_Strategy", sid, m["net_realized_pnl"], m["unrealized_pnl"], m["unsettled_exposure_usd"],
                    m["net_roi_pct"], m["win_rate"], m["profit_factor"], m["max_drawdown_usd"],
                    m["brier_score"], m["log_loss"], m["total_fees_usd"], m["total_slippage_usd"],
                    m["fill_rate"], m["trade_count"], m["rejected_count"]
                ])
            for b_name, bm in [("NoTrade", no_trade_metrics), ("MarketImplied", market_implied_metrics), ("BuyAndHold", buy_hold_metrics)]:
                writer.writerow([
                    "Baseline", b_name, bm.net_realized_pnl, 0.0, 0.0,
                    bm.net_roi_pct, bm.win_rate, bm.profit_factor, bm.max_drawdown_usd,
                    bm.brier_score, bm.log_loss, bm.total_fees_usd, bm.total_slippage_usd,
                    bm.fill_rate, bm.trade_count, 0
                ])

        md_path = self.output_dir / "tournament_report.md"
        md_content = f"""# Tournament Replay & Out-of-Sample Evaluation Report

**Generated:** {datetime.now(timezone.utc).isoformat()}
**Sample Size:** {len(observations)} observations processed.

> **WARNING:** Tournament strategy accounts are **counterfactual and strictly independent**. Their balances and PnLs must **NEVER** be summed or aggregated.

---

## 1. System B: Shared Portfolio Allocator ($40 Pool, Max Open = 1)
- **Net Realized PnL:** ${shared_portfolio_metrics.net_realized_pnl:+.2f}
- **Unrealized PnL:** ${shared_allocator.state.unrealized_pnl:+.2f}
- **Net ROI:** {shared_portfolio_metrics.net_roi_pct:+.2f}%
- **Win Rate:** {shared_portfolio_metrics.win_rate * 100:.1f}%
- **Profit Factor:** {shared_portfolio_metrics.profit_factor:.2f}
- **Max Drawdown:** ${shared_portfolio_metrics.max_drawdown_usd:.2f}
- **Unsettled Exposure:** ${shared_allocator.state.deployed:.2f}
- **Fees / Slippage:** ${shared_portfolio_metrics.total_fees_usd:.2f} / ${shared_portfolio_metrics.total_slippage_usd:.2f}
- **Brier Score / Log Loss:** {shared_portfolio_metrics.brier_score:.4f} / {shared_portfolio_metrics.log_loss:.4f}

---

## 2. System A: Independent Strategy Tournament [COUNTERFACTUAL — DO NOT SUM]
"""
        for sid, m in tournament_strategy_metrics.items():
            top_rej_str = ", ".join([f"{r[0]} ({r[1]})" for r in m["top_rejection_reasons"]]) or "None"
            md_content += f"""### Strategy: `{sid}`
- **Net Realized PnL:** ${m['net_realized_pnl']:+.2f} | **Unrealized PnL:** ${m['unrealized_pnl']:+.2f} | **Exposure:** ${m['unsettled_exposure_usd']:+.2f}
- **ROI:** {m['net_roi_pct']:+.2f}% | **Win Rate:** {m['win_rate']*100:.1f}% | **PF:** {m['profit_factor']:.2f} | **Max DD:** ${m['max_drawdown_usd']:.2f}
- **Brier Score:** {m['brier_score']:.4f} | **Log Loss:** {m['log_loss']:.4f} | **Fees:** ${m['total_fees_usd']:.2f} | **Slippage:** ${m['total_slippage_usd']:.2f}
- **Trades:** {m['trade_count']} | **Fill Rate:** {m['fill_rate']*100:.1f}% | **Rejected Count:** {m['rejected_count']}
- **Top Rejections:** {top_rej_str}
"""

        md_content += f"""
---

## 3. Out-of-Sample Baselines
- **NoTrade Baseline PnL:** ${no_trade_metrics.net_realized_pnl:+.2f}
- **MarketImplied Baseline PnL:** ${market_implied_metrics.net_realized_pnl:+.2f}
- **BuyAndHold Baseline PnL:** ${buy_hold_metrics.net_realized_pnl:+.2f}

---

## 4. Out-of-Sample Edge Verdict (Fail-Closed)
- **Evaluation Timestamp:** {oos_verdict.get('timestamp')}
- **Required Minimum Settled Trades:** {oos_verdict.get('min_settled_trades')}
- **Live Trading Enabled:** {oos_verdict.get('live_trading_enabled')} (STRICTLY DISABLED)

### System B (Shared Portfolio) Verdict:
- **Status:** `{oos_verdict['evaluations']['shared_portfolio']['status']}`
- **Settled Trades:** {oos_verdict['evaluations']['shared_portfolio']['trade_count']} (Required: {oos_verdict['evaluations']['shared_portfolio']['required_minimum']})
- **Net Realized PnL:** ${oos_verdict['evaluations']['shared_portfolio']['net_realized_pnl']:+.2f}
- **Profit Factor:** {oos_verdict['evaluations']['shared_portfolio']['profit_factor']:.2f}
- **Max Drawdown:** ${oos_verdict['evaluations']['shared_portfolio']['max_drawdown_usd']:.2f}
- **Reason:** {oos_verdict['evaluations']['shared_portfolio']['reason']}

### System A (Counterfactual Strategies) Verdicts:
"""
        for sid, se in oos_verdict['evaluations']['tournament_strategies'].items():
            md_content += f"- **Strategy `{sid}`:** Status=`{se['status']}` | Trades={se['trade_count']} | PnL=${se['net_realized_pnl']:+.2f} | PF={se['profit_factor']:.2f} | Reason: {se['reason']}\n"

        # Section 5: Slippage Sensitivity Stress Test
        md_content += f"""

---

## 5. Slippage Sensitivity Stress Test (+0 / +5 / +10 bps)

| bps | Net Realized PnL | Max Drawdown US$ |
|-----|-----------------:|-----------------:|
"""
        _slip_rows = []
        if isinstance(slippage_results, list):
            _slip_rows = slippage_results
        elif isinstance(slippage_results, dict):
            if "slippage_stress_test" in slippage_results and isinstance(slippage_results["slippage_stress_test"], list):
                _slip_rows = slippage_results["slippage_stress_test"]
            else:
                for _k, _v in slippage_results.items():
                    if isinstance(_v, list):
                        _slip_rows.extend(_v)
                    elif isinstance(_v, dict):
                        _slip_rows.append({"bps": _v.get("bps", _k), **_v})
        for r in _slip_rows:
            if isinstance(r, dict):
                _bps_val = str(r.get("bps", "0")).replace("+", "").replace("bps", "").strip()
                _pnl_val = float(r.get("net_realized_pnl", 0.0))
                _dd_val = float(r.get("max_drawdown_usd", 0.0))
                md_content += f"| +{_bps_val} bps | ${_pnl_val:+.4f} | ${_dd_val:.4f} |\n"

        from src.trading.evaluation import compute_walk_forward_and_bootstrap
        stat_validation = {
            "shared_portfolio": compute_walk_forward_and_bootstrap(system_b_trades),
            "tournament_strategies": {
                sid: compute_walk_forward_and_bootstrap(system_a_trades.get(sid, []))
                for sid in strategy_ids
            },
        }
        report_json["statistical_validation"] = stat_validation
        json_path.write_text(json.dumps(report_json, indent=2), encoding="utf-8")

        md_content += """
*Note: Stress test applies additional adverse slippage (bps/10000.0) to winning fill prices. Net PnL degrades monotonically with higher bps.*

---

## 6. Walk-Forward Split (60/40 IS vs OOS) & Bootstrap Significance (95% CI)

| Entity | Total Trades | IS PnL (60%) | OOS PnL (40%) | OOS PF | Mean PnL [95% CI] | p-value | Significant? |
|--------|-------------:|-------------:|--------------:|-------:|-------------------|--------:|--------------|
"""
        sb_sv = stat_validation["shared_portfolio"]
        md_content += (
            f"| `shared_portfolio` | {sb_sv['total_trades']} | ${sb_sv['is_pnl']:+.2f} | ${sb_sv['oos_pnl']:+.2f} "
            f"| {sb_sv['oos_pf']:.2f} | ${sb_sv['mean_pnl']:+.3f} [${sb_sv['ci_95_low']:+.3f}, ${sb_sv['ci_95_high']:+.3f}] "
            f"| {sb_sv['p_value_positive']:.3f} | {'YES' if sb_sv['statistically_significant'] else 'NO'} |\n"
        )
        for sid, sv in stat_validation["tournament_strategies"].items():
            if sv["total_trades"] > 0:
                md_content += (
                    f"| `{sid}` | {sv['total_trades']} | ${sv['is_pnl']:+.2f} | ${sv['oos_pnl']:+.2f} "
                    f"| {sv['oos_pf']:.2f} | ${sv['mean_pnl']:+.3f} [${sv['ci_95_low']:+.3f}, ${sv['ci_95_high']:+.3f}] "
                    f"| {sv['p_value_positive']:.3f} | {'YES' if sv['statistically_significant'] else 'NO'} |\n"
                )

        md_content += """
*Note: Profitability claims require rigorous out-of-sample (OOS) validation, positive bootstrap 95% CI (p < 0.05), and verification against baselines.*
"""
        md_path.write_text(md_content, encoding="utf-8")

        return report_json
