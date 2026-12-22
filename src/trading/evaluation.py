"""
Out-of-Sample Evaluation & Baselines (`src/trading/evaluation.py`)
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Dict, List, Tuple
from datetime import datetime


@dataclass
class EvaluationMetrics:
    net_realized_pnl: float = 0.0
    net_roi_pct: float = 0.0
    win_rate: float = 0.0
    profit_factor: float = 0.0
    max_drawdown_usd: float = 0.0
    sharpe_ratio: float = 0.0
    brier_score: float = 0.0
    log_loss: float = 0.0
    calibration_error: float = 0.0
    ev_per_trade: float = 0.0
    total_fees_usd: float = 0.0
    total_slippage_usd: float = 0.0
    fill_rate: float = 0.0
    partial_fill_rate: float = 0.0
    avg_hold_seconds: float = 0.0
    unsettled_exposure_usd: float = 0.0
    trade_count: int = 0
    is_oos: bool = True
    sample_size: int = 0


def split_chronological(records: List[Dict[str, Any]], train_frac: float = 0.7) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    Chronological train/test split that raises ValueError if any test timestamp
    precedes the latest train timestamp (prevents look-ahead bias / data leakage).
    Records must contain a 'timestamp' (isoformat string or datetime).
    """
    if not records:
        return [], []

    # Sort records chronologically
    sorted_recs = sorted(records, key=lambda x: str(x.get("timestamp", "")))
    split_idx = int(len(sorted_recs) * train_frac)

    train_set = sorted_recs[:split_idx]
    test_set = sorted_recs[split_idx:]

    if train_set and test_set:
        latest_train_ts = str(train_set[-1].get("timestamp", ""))
        earliest_test_ts = str(test_set[0].get("timestamp", ""))
        if earliest_test_ts < latest_train_ts:
            raise ValueError(f"Data leakage detected: test timestamp {earliest_test_ts} precedes latest train timestamp {latest_train_ts}")

    return train_set, test_set


def compute_metrics(trades: List[Dict[str, Any]], is_oos: bool = True) -> EvaluationMetrics:
    """
    Compute comprehensive evaluation metrics for a strategy or baseline over a set of trade records.
    """
    if not trades:
        return EvaluationMetrics(is_oos=is_oos, sample_size=0)

    trade_count = len(trades)
    net_realized_pnl = sum(t.get("net_realized_pnl", t.get("pnl", 0.0)) for t in trades)
    total_fees = sum(t.get("fee", 0.0) for t in trades)
    total_slippage = sum(t.get("slippage", 0.0) for t in trades)

    wins = [t for t in trades if t.get("net_realized_pnl", t.get("pnl", 0.0)) > 0]
    losses = [t for t in trades if t.get("net_realized_pnl", t.get("pnl", 0.0)) < 0]

    win_rate = len(wins) / trade_count if trade_count > 0 else 0.0
    gross_profit = sum(t.get("net_realized_pnl", t.get("pnl", 0.0)) for t in wins)
    gross_loss = abs(sum(t.get("net_realized_pnl", t.get("pnl", 0.0)) for t in losses))
    profit_factor = gross_profit / gross_loss if gross_loss > 0 else (999.0 if gross_profit > 0 else 0.0)

    # Max drawdown calculation
    peak = 0.0
    cum_pnl = 0.0
    max_dd = 0.0
    for t in trades:
        cum_pnl += t.get("net_realized_pnl", t.get("pnl", 0.0))
        if cum_pnl > peak:
            peak = cum_pnl
        dd = peak - cum_pnl
        if dd > max_dd:
            max_dd = dd

    # Probability quality metrics (Brier score, log loss, calibration error)
    brier_sum = 0.0
    log_loss_sum = 0.0
    prob_bins: Dict[float, list] = {}

    for t in trades:
        pred_prob = t.get("predicted_probability", t.get("confidence", 0.5))
        actual_outcome = 1.0 if t.get("won", t.get("net_realized_pnl", 0.0) > 0) else 0.0

        brier_sum += (pred_prob - actual_outcome) ** 2
        eps = 1e-15
        p_clipped = max(min(pred_prob, 1.0 - eps), eps)
        log_loss_sum += -(actual_outcome * math.log(p_clipped) + (1.0 - actual_outcome) * math.log(1.0 - p_clipped))

        bin_key = round(pred_prob, 1)
        if bin_key not in prob_bins:
            prob_bins[bin_key] = []
        prob_bins[bin_key].append((pred_prob, actual_outcome))

    brier_score = brier_sum / trade_count
    log_loss = log_loss_sum / trade_count

    cal_error = 0.0
    for bin_key, items in prob_bins.items():
        if items:
            avg_pred = sum(x[0] for x in items) / len(items)
            actual_rate = sum(x[1] for x in items) / len(items)
            cal_error += (len(items) / trade_count) * abs(avg_pred - actual_rate)

    initial_capital = 40.0
    net_roi_pct = (net_realized_pnl / initial_capital) * 100.0
    ev_per_trade = net_realized_pnl / trade_count if trade_count > 0 else 0.0

    return EvaluationMetrics(
        net_realized_pnl=round(net_realized_pnl, 4),
        net_roi_pct=round(net_roi_pct, 4),
        win_rate=round(win_rate, 4),
        profit_factor=round(profit_factor, 4),
        max_drawdown_usd=round(max_dd, 4),
        sharpe_ratio=round(ev_per_trade / (max(0.01, sum((t.get("pnl", 0.0) - ev_per_trade)**2 for t in trades) / trade_count)**0.5), 4) if trade_count > 1 else 0.0,
        brier_score=round(brier_score, 4),
        log_loss=round(log_loss, 4),
        calibration_error=round(cal_error, 4),
        ev_per_trade=round(ev_per_trade, 4),
        total_fees_usd=round(total_fees, 4),
        total_slippage_usd=round(total_slippage, 4),
        fill_rate=round(sum(1 for t in trades if t.get("fill_status") == "filled") / trade_count, 4) if trade_count > 0 else 0.0,
        partial_fill_rate=0.0,
        avg_hold_seconds=round(sum(t.get("hold_seconds", 60.0) for t in trades) / trade_count, 2) if trade_count > 0 else 0.0,
        unsettled_exposure_usd=0.0,
        trade_count=trade_count,
        is_oos=is_oos,
        sample_size=trade_count,
    )


class NoTradeBaseline:
    """Baseline that takes no trades (zero PnL, zero risk)."""
    def evaluate(self, observations: List[Dict[str, Any]]) -> EvaluationMetrics:
        return EvaluationMetrics(is_oos=True, sample_size=len(observations))


class MarketImpliedBaseline:
    """Baseline that follows market implied price."""
    def evaluate(self, observations: List[Dict[str, Any]]) -> EvaluationMetrics:
        trades = []
        for obs in observations:
            won = obs.get("won", False)
            px = obs.get("price", obs.get("market_price", 0.5))
            pnl = (1.0 - px) if won else -px
            trades.append({"net_realized_pnl": pnl, "predicted_probability": px, "won": won})
        return compute_metrics(trades, is_oos=True)


class BuyAndHoldBaseline:
    """Baseline that buys and holds YES on all markets."""
    def evaluate(self, observations: List[Dict[str, Any]]) -> EvaluationMetrics:
        trades = []
        for obs in observations:
            won = obs.get("won", False)
            px = obs.get("price", 0.5)
            pnl = (1.0 - px) if won else -px
            trades.append({"net_realized_pnl": pnl, "predicted_probability": 1.0, "won": won})
        return compute_metrics(trades, is_oos=True)

