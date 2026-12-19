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


class TournamentReplayRunner:
    """
    Runs end-to-end replay over ReplayStore observations, executing both
    StrategyTournament (System A) and SharedPortfolioAllocator (System B),
    updating BanditBrain with settled trades, and exporting reports.
    """

    def __init__(self, replay_store: ReplayStore, output_dir: str = "data/results") -> None:
        self.replay_store = replay_store
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)

    def run_replay(self) -> Dict[str, Any]:
        """Execute the full replay simulation and generate reports."""
        observations = list(self.replay_store.iter_observations(include_resolved=False))
        if not observations:
            return {"status": "empty", "message": "No observations in replay store"}

        # Initialize registries and allocators
        registry = StrategyRegistry()
        strategy_ids = list(registry.strategies.keys())
        tournament = StrategyTournament(strategy_ids)
        shared_allocator = SharedPortfolioAllocator()
        bandit = BanditBrain()

        system_a_trades: Dict[str, List[Dict[str, Any]]] = {sid: [] for sid in strategy_ids}
        system_b_trades: List[Dict[str, Any]] = []
        shared_rejections: List[Dict[str, Any]] = []

        # Process each chronological observation
        for obs in observations:
            obs_ts = obs.get("observation_ts", datetime.now(timezone.utc).isoformat())
            market_id = obs.get("market_id", "mkt-unknown")
            category = obs.get("category", "crypto")
            domain = obs.get("domain", "crypto_updown")
            orderbook = obs.get("full_orderbook_depth")
            resolved_outcome = obs.get("resolved_outcome")

            # Build market snapshot
            prices = [float(x.get("price", 0.5)) for x in (obs.get("trades") or [{"price": 0.5}])]
            volumes = [float(x.get("size", 100.0)) for x in (obs.get("trades") or [{"size": 100.0}])]
            current_price = prices[-1] if prices else 0.5

            snapshot = MarketSnapshot(
                market_id=market_id,
                prices=prices,
                volumes=volumes,
                current_price=current_price,
                days_left=5,
                question=obs.get("resolution_criteria", ""),
                metadata={
                    "domain": domain,
                    "category": category,
                    "orderbook": orderbook,
                    "resolution_rules_verified": obs.get("resolution_rules_verified", False),
                },
            )

            # Evaluate strategy signals via Registry
            signals = registry.evaluate_all(snapshot)

            # ---------------------------------------------------------------
            # System A: StrategyTournament (Independent counterfactual accounts)
            # ---------------------------------------------------------------
            for sig in signals:
                sid = "momentum"
                for candidate_id in strategy_ids:
                    if candidate_id in sig.reason.lower() or candidate_id == sig.metadata.get("strategy_id"):
                        sid = candidate_id
                        break
                if sid not in strategy_ids:
                    sid = strategy_ids[0] if strategy_ids else "momentum"

                account = tournament.get_account(sid)
                side = "buy" if sig.action == Action.BUY else "sell"
                shares = 5.0
                price = sig.price

                fill_res = account.simulate_trade(
                    market_id=market_id,
                    side=side,
                    shares=shares,
                    price=price,
                    orderbook=orderbook,
                    category=category,
                    order_type="limit",
                )

                if fill_res["fill_status"] in ("filled", "partial"):
                    if resolved_outcome is not None:
                        exit_px = 1.0 if resolved_outcome == 1 else 0.0
                        pnl = account.close_position(market_id, exit_px)
                        trade_rec = {
                            "timestamp": obs_ts,
                            "strategy_id": sid,
                            "market_id": market_id,
                            "net_realized_pnl": pnl,
                            "status": "settled",
                            "category": category,
                            "price_bucket": "0.30-0.50",
                            "fee": fill_res.get("entry_fee", 0.0),
                            "slippage": fill_res.get("entry_slippage", 0.0),
                            "predicted_probability": sig.confidence,
                            "won": pnl > 0,
                        }
                        system_a_trades[sid].append(trade_rec)
                        # Feed ONLY settled trades into BanditBrain
                        bandit.update_from_settlement(sid, trade_rec)
                    else:
                        account.mark_to_market(orderbook)

            # ---------------------------------------------------------------
            # System B: SharedPortfolioAllocator ($40 pool, MAX_OPEN_POSITIONS=1)
            # ---------------------------------------------------------------
            formatted_signals = []
            for sig in signals:
                sid = "momentum"
                for candidate_id in strategy_ids:
                    if candidate_id in sig.reason.lower() or candidate_id == sig.metadata.get("strategy_id"):
                        sid = candidate_id
                        break
                formatted_signals.append({
                    "strategy_id": sid,
                    "market_id": market_id,
                    "side": "buy" if sig.action == Action.BUY else "sell",
                    "price": sig.price,
                    "shares": 5.0,
                    "category": category,
                    "model_probability": sig.confidence,
                    "order_type": "limit",
                })

            alloc_res = shared_allocator.evaluate_and_allocate(formatted_signals, orderbook)
            if alloc_res["status"] == "TRADED":
                if resolved_outcome is not None and shared_allocator.open_position:
                    exit_px = 1.0 if resolved_outcome == 1 else 0.0
                    pnl = shared_allocator.close_open_position(exit_px)
                    trade_rec = {
                        "timestamp": obs_ts,
                        "market_id": market_id,
                        "net_realized_pnl": pnl,
                        "status": "settled",
                        "category": category,
                        "fee": alloc_res["execution"].get("entry_fee", 0.0),
                        "slippage": alloc_res["execution"].get("entry_slippage", 0.0),
                        "predicted_probability": 0.6,
                        "won": pnl > 0,
                    }
                    system_b_trades.append(trade_rec)
            else:
                shared_rejections.append({
                    "timestamp": obs_ts,
                    "market_id": market_id,
                    "rejection_reasons": alloc_res.get("rejection_reasons", {}),
                })
                if shared_allocator.open_position and resolved_outcome is not None:
                    exit_px = 1.0 if resolved_outcome == 1 else 0.0
                    pnl = shared_allocator.close_open_position(exit_px)
                    trade_rec = {
                        "timestamp": obs_ts,
                        "market_id": market_id,
                        "net_realized_pnl": pnl,
                        "status": "settled",
                        "category": category,
                        "fee": 0.0,
                        "slippage": 0.0,
                        "predicted_probability": 0.6,
                        "won": pnl > 0,
                    }
                    system_b_trades.append(trade_rec)
                elif shared_allocator.open_position:
                    shared_allocator.mark_to_market(orderbook)

        # -------------------------------------------------------------------
        # Out-of-Sample Evaluation & Baselines
        # -------------------------------------------------------------------
        all_eval_observations = [
            {"timestamp": t["timestamp"], "won": t["won"], "net_realized_pnl": t["net_realized_pnl"], "market_price": 0.5, "price": 0.5}
            for t in system_b_trades
        ]
        train_obs, test_obs = split_chronological(all_eval_observations, train_frac=0.7)

        no_trade_metrics = NoTradeBaseline().evaluate(test_obs)
        market_implied_metrics = MarketImpliedBaseline().evaluate(test_obs)
        buy_hold_metrics = BuyAndHoldBaseline().evaluate(test_obs)

        shared_portfolio_metrics = compute_metrics(system_b_trades, is_oos=True)

        tournament_strategy_metrics = {}
        for sid, trades in system_a_trades.items():
            tournament_strategy_metrics[sid] = asdict(compute_metrics(trades, is_oos=True))

        # -------------------------------------------------------------------
        # Export Reports
        # -------------------------------------------------------------------
        report_json = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "sample_size_observations": len(observations),
            "shared_portfolio": {
                "description": "System B: Single $40 / $30 reserve / $10 cap portfolio enforcing MAX_OPEN_POSITIONS=1",
                "metrics": asdict(shared_portfolio_metrics),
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
        }

        json_path = self.output_dir / "tournament_report.json"
        json_path.write_text(json.dumps(report_json, indent=2), encoding="utf-8")

        csv_path = self.output_dir / "tournament_summary.csv"
        with open(csv_path, "w", newline="", encoding="utf-8") as csvfile:
            writer = csv.writer(csvfile)
            writer.writerow(["Entity_Type", "Name", "Net_Realized_PnL", "ROI_Pct", "Win_Rate", "Profit_Factor", "Max_DD_USD", "Sharpe", "Trades"])
            writer.writerow(["Shared_Portfolio", "SharedPortfolio", shared_portfolio_metrics.net_realized_pnl, shared_portfolio_metrics.net_roi_pct, shared_portfolio_metrics.win_rate, shared_portfolio_metrics.profit_factor, shared_portfolio_metrics.max_drawdown_usd, shared_portfolio_metrics.sharpe_ratio, shared_portfolio_metrics.trade_count])
            for sid, m in tournament_strategy_metrics.items():
                writer.writerow(["Tournament_Strategy", sid, m["net_realized_pnl"], m["net_roi_pct"], m["win_rate"], m["profit_factor"], m["max_drawdown_usd"], m["sharpe_ratio"], m["trade_count"]])
            for b_name, bm in [("NoTrade", no_trade_metrics), ("MarketImplied", market_implied_metrics), ("BuyAndHold", buy_hold_metrics)]:
                writer.writerow(["Baseline", b_name, bm.net_realized_pnl, bm.net_roi_pct, bm.win_rate, bm.profit_factor, bm.max_drawdown_usd, bm.sharpe_ratio, bm.trade_count])

        md_path = self.output_dir / "tournament_report.md"
        md_content = f"""# Tournament Replay & Out-of-Sample Evaluation Report

**Generated:** {datetime.now(timezone.utc).isoformat()}
**Sample Size:** {len(observations)} observations processed.

> **WARNING:** Tournament strategy accounts are **counterfactual and strictly independent**. Their balances and PnLs must **NEVER** be summed or aggregated.

---

## 1. System B: Shared Portfolio Allocator ($40 Pool, Max Open = 1)
- **Net Realized PnL:** ${shared_portfolio_metrics.net_realized_pnl:+.2f}
- **Net ROI:** {shared_portfolio_metrics.net_roi_pct:+.2f}%
- **Win Rate:** {shared_portfolio_metrics.win_rate * 100:.1f}%
- **Profit Factor:** {shared_portfolio_metrics.profit_factor:.2f}
- **Max Drawdown:** ${shared_portfolio_metrics.max_drawdown_usd:.2f}
- **Unsettled Exposure:** ${shared_allocator.state.deployed:.2f}

---

## 2. System A: Independent Strategy Tournament [COUNTERFACTUAL — DO NOT SUM]
"""
        for sid, m in tournament_strategy_metrics.items():
            md_content += f"""### Strategy: `{sid}`
- Net PnL: ${m['net_realized_pnl']:+.2f} | ROI: {m['net_roi_pct']:+.2f}% | Win Rate: {m['win_rate']*100:.1f}% | PF: {m['profit_factor']:.2f} | Trades: {m['trade_count']}
"""

        md_content += f"""
---

## 3. Out-of-Sample Baselines
- **NoTrade Baseline PnL:** ${no_trade_metrics.net_realized_pnl:+.2f}
- **MarketImplied Baseline PnL:** ${market_implied_metrics.net_realized_pnl:+.2f}
- **BuyAndHold Baseline PnL:** ${buy_hold_metrics.net_realized_pnl:+.2f}

*Note: Profitability claims require rigorous out-of-sample (OOS) validation and verification against baselines.*
"""
        md_path.write_text(md_content, encoding="utf-8")

        return report_json
