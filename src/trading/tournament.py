"""
Two-Tier Accounting Module (`src/trading/tournament.py`):
- System A: StrategyTournament (isolated counterfactual $40 / $30 reserve / $10 cap account per strategy, independent open positions, independent ledger).
- System B: SharedPortfolioAllocator (single $40 / $30 reserve / $10 cap portfolio enforcing MAX_OPEN_POSITIONS=1, evaluates competing candidate signals from strategies on the same timestamped observation, ranks by net expected value, selects at most one eligible trade or returns NO TRADE with explicit rejection reasons).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.execution.execution import PaperExecutionEngine
from src.trading.fees import FeeCalculator


@dataclass
class AccountState:
    starting_bankroll: float = 40.0
    protected_reserve: float = 30.0
    max_deployed: float = 10.0
    cash: float = 40.0
    deployed: float = 0.0
    realized_pnl: float = 0.0
    unrealized_pnl: float = 0.0
    positions: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    default_stake_usd: float = 3.0
    max_stake_usd: float = 5.0
    min_market_order_usd: float = 1.0
    min_limit_order_shares: float = 5.0

    @property
    def equity(self) -> float:
        return self.cash + self.deployed + self.unrealized_pnl


@dataclass
class RiskCircuitBreaker:
    """Deterministic fail-closed risk circuit breakers for System B portfolio.

    All time checks use replay observation timestamps (obs_ts), never
    wall-clock datetime.now().
    """
    consecutive_losses: int = 0
    max_consecutive_losses: int = 6
    cooldown_seconds: int = 3600
    max_daily_loss_usd: float = 2.0
    max_drawdown_usd: float = 10.0
    base_stake_usd: float = 3.0
    max_staleness_seconds: Optional[int] = None
    daily_loss_rolling_total: float = 0.0
    last_observation_ts: Optional[str] = None
    rejected_reasons: List[str] = field(default_factory=list)

    def sizing_factor(self) -> float:
        """Dynamic loss sizing decay: 20% reduction per consecutive loss, floored at 0.25."""
        return max(0.25, 0.8 ** self.consecutive_losses)

    def record_result(self, pnl: float) -> None:
        """Record a settled trade result: wins reset streak, losses increment it."""
        if pnl is not None and pnl > 0:
            self.consecutive_losses = 0
            self.daily_loss_rolling_total = 0.0
        else:
            self.consecutive_losses += 1
            self.daily_loss_rolling_total += (pnl if pnl is not None else 0.0)

    def _parse_ts(self, ts: str):
        from datetime import datetime
        try:
            return datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        except Exception:
            return None

    def check_entry(self, obs_ts: Optional[str] = None) -> Optional[str]:
        """Check fail-closed conditions before allowing an entry.

        Returns None if entry allowed, else a rejection reason string.
        Time comparisons use obs_ts (replay timestamps), never wall clock.
        """
        import re
        from datetime import datetime

        # --- Data staleness halt (optional) ---
        if self.max_staleness_seconds is not None and self.last_observation_ts is not None and obs_ts is not None:
            prev = self._parse_ts(self.last_observation_ts)
            cur = self._parse_ts(obs_ts)
            if prev is not None and cur is not None:
                elapsed = (cur - prev).total_seconds()
                if elapsed > self.max_staleness_seconds:
                    reason = f"data staleness: {elapsed:.0f}s since last obs > {self.max_staleness_seconds}s"
                    self.rejected_reasons.append(reason)
                    return reason

        # --- Loss-streak cooldown ---
        if self.consecutive_losses >= self.max_consecutive_losses:
            if self.last_observation_ts is not None and obs_ts is not None:
                prev = self._parse_ts(self.last_observation_ts)
                cur = self._parse_ts(obs_ts)
                if prev is not None and cur is not None:
                    elapsed_since_last = (cur - prev).total_seconds()
                    if elapsed_since_last < self.cooldown_seconds:
                        remain = self.cooldown_seconds - elapsed_since_last
                        reason = f"loss-streak cooldown: {self.consecutive_losses} consecutive losses, {remain:.0f}s remaining"
                        self.rejected_reasons.append(reason)
                        return reason
            else:
                reason = f"loss-streak cooldown: {self.consecutive_losses} consecutive losses active"
                self.rejected_reasons.append(reason)
                return reason

        # --- Daily loss halt / drawdown halt ---
        projected_daily = self.daily_loss_rolling_total + (0.0 if self.consecutive_losses > 0 else 0.0)
        if self.daily_loss_rolling_total > self.max_daily_loss_usd:
            reason = f"daily loss halt: rolling realized loss ${abs(self.daily_loss_rolling_total):.2f} exceeds ${self.max_daily_loss_usd:.2f}"
            self.rejected_reasons.append(reason)
            return reason
        cumulative_loss = max(0.0, -self.daily_loss_rolling_total)
        if cumulative_loss > self.max_drawdown_usd:
            reason = f"drawdown halt: cumulative loss ${cumulative_loss:.2f} exceeds ${self.max_drawdown_usd:.2f}"
            self.rejected_reasons.append(reason)
            return reason

        # Update last observation timestamp (used by staleness/cooldown checks)
        if obs_ts is not None:
            self.last_observation_ts = obs_ts

        return None


class IsolatedStrategyAccount:
    """Isolated counterfactual account for a single strategy tournament participant."""

    def __init__(self, strategy_id: str, ledger_dir: str = "data/shadow/tournament") -> None:
        self.strategy_id = strategy_id
        self.is_counterfactual = True
        self.state = AccountState()
        self.engine = PaperExecutionEngine()
        self.ledger_path = Path(ledger_dir) / f"{strategy_id}.jsonl"
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)

    def _log_ledger(self, record: Dict[str, Any]) -> None:
        try:
            with open(self.ledger_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(record) + "\n")
        except OSError:
            pass

    def simulate_trade(
        self,
        market_id: str,
        side: str,
        shares: float,
        price: float,
        orderbook: Optional[Dict[str, Any]],
        category: str = "crypto",
        is_maker: bool = False,
        order_type: str = "limit",
        observed_trade_volume: float = 0.0,
    ) -> Dict[str, Any]:
        """Simulate order execution within strict account invariant boundaries ($30 reserve untouchable, max $10 deployed)."""
        side_l = str(side).lower()
        order_type = str(order_type).lower()

        if order_type == "market" and (shares * price) < self.state.min_market_order_usd:
            return {"fill_status": "unfilled", "shares": 0.0, "reason": "market order below min_market_order_usd ($1.0)"}
        if order_type != "market" and shares < self.state.min_limit_order_shares:
            return {"fill_status": "unfilled", "shares": 0.0, "reason": "limit order shares below min_limit_order_shares (5.0)"}

        stake = shares * price
        if stake > self.state.max_stake_usd:
            stake = self.state.max_stake_usd
            shares = stake / price

        available_deployable = self.state.cash - self.state.protected_reserve
        if available_deployable <= 0 or self.state.deployed >= self.state.max_deployed:
            return {
                "fill_status": "unfilled",
                "shares": 0.0,
                "reason": "account reserve limit or max deployed limit reached",
            }

        if stake > available_deployable or (self.state.deployed + stake) > self.state.max_deployed:
            max_stake = min(available_deployable, self.state.max_deployed - self.state.deployed)
            if max_stake <= 0:
                return {"fill_status": "unfilled", "shares": 0.0, "reason": "insufficient deployable cash"}
            shares = max(1.0, max_stake / price)

        res = self.engine.execute_order(
            order_id=f"{self.strategy_id}-{market_id}",
            market_id=market_id,
            side=side_l,
            shares=shares,
            limit_price=price,
            orderbook=orderbook,
            category=category,
            is_maker=is_maker,
            order_type=order_type,
            observed_trade_volume=observed_trade_volume,
            strategy_id=self.strategy_id,
        )

        if res["fill_status"] in ("filled", "partial"):
            executed_shares = res["shares"]
            actual_cost = executed_shares * res["entry_price"] + res["entry_fee"]
            if actual_cost > self.state.cash - self.state.protected_reserve:
                return {"fill_status": "unfilled", "shares": 0.0, "reason": "cash would breach protected reserve"}

            self.state.cash -= actual_cost
            self.state.deployed += executed_shares * res["entry_price"]
            if market_id in self.state.positions:
                prev = self.state.positions[market_id]
                total_shares = prev["shares"] + executed_shares
                avg_px = (
                    (prev["shares"] * prev["entry_price"] + executed_shares * res["entry_price"])
                    / max(total_shares, 1e-9)
                )
                self.state.positions[market_id] = {
                    **prev,
                    "shares": total_shares,
                    "entry_price": avg_px,
                    "entry_fee": prev.get("entry_fee", 0.0) + res["entry_fee"],
                }
            else:
                self.state.positions[market_id] = {
                    "side": side_l,
                    "shares": executed_shares,
                    "entry_price": res["entry_price"],
                    "category": category,
                    "entry_fee": res["entry_fee"],
                }

        self._log_ledger(res)
        return res

    def close_position(self, market_id: str, exit_price: float) -> float:
        """Close an open position and realize PnL."""
        pos = self.state.positions.pop(market_id, None)
        if not pos:
            return 0.0
        shares = pos["shares"]
        entry_price = pos["entry_price"]
        side = pos["side"].lower()
        category = pos.get("category", "crypto")
        entry_fee = pos.get("entry_fee", 0.0)
        entry_cost = shares * entry_price + entry_fee

        exit_fee = FeeCalculator.fee(shares, exit_price, category, is_maker=False)
        proceeds = max(0.0, shares * exit_price - exit_fee) if side == "buy" else max(0.0, shares * (1.0 - exit_price) - exit_fee)
        pnl = proceeds - entry_cost

        self.state.cash += proceeds
        self.state.deployed = 0.0 if not self.state.positions else max(0.0, self.state.deployed - (shares * entry_price))
        self.state.realized_pnl += pnl
        return pnl

    def mark_to_market(self, orderbook: Optional[Dict[str, Any]]) -> None:
        """Update unrealized_pnl for open BUY positions using best Bid."""
        if not self.state.positions:
            self.state.unrealized_pnl = 0.0
            return
        if not orderbook or not orderbook.get("bids"):
            return
        best_bid = max(float(l["price"]) for l in orderbook["bids"])
        unrealized = 0.0
        for pos in self.state.positions.values():
            shares = pos["shares"]
            entry_price = pos["entry_price"]
            side = pos["side"].lower()
            if side == "buy":
                unrealized += (best_bid - entry_price) * shares
            else:
                unrealized += (entry_price - best_bid) * shares
        self.state.unrealized_pnl = unrealized


class StrategyTournament:
    """Manages multiple isolated strategy accounts without cross-account contamination or balance summation."""

    def __init__(self, strategy_ids: List[str]) -> None:
        self.accounts: Dict[str, IsolatedStrategyAccount] = {
            sid: IsolatedStrategyAccount(sid) for sid in strategy_ids
        }

    def get_account(self, strategy_id: str) -> IsolatedStrategyAccount:
        if strategy_id not in self.accounts:
            raise KeyError(f"Strategy {strategy_id} not registered in tournament")
        return self.accounts[strategy_id]

    @property
    def total_equity_sum_prohibited(self) -> float:
        """Explicitly prohibit summing independent strategy balances into a shared balance."""
        raise RuntimeError("Cross-account balance aggregation is strictly prohibited in StrategyTournament.")


class SharedPortfolioAllocator:
    """Single $40 / $30 reserve / $10 cap portfolio enforcing MAX_OPEN_POSITIONS=1."""

    def __init__(self) -> None:
        self.state = AccountState()
        self.open_position: Optional[Dict[str, Any]] = None
        self.engine = PaperExecutionEngine()
        self.risk_breaker = RiskCircuitBreaker()
        self.shared_rejections: List[Dict[str, Any]] = []

    def evaluate_and_allocate(self, signals: List[Dict[str, Any]], orderbook: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        """Evaluate competing candidate signals, rank by net expected value, enforce MAX_OPEN_POSITIONS=1."""
        rejection_reasons: Dict[str, str] = {}

        if self.open_position is not None:
            return {
                "status": "NO TRADE",
                "rejection_reasons": {
                    sig.get("strategy_id", "unknown"): "MAX_OPEN_POSITIONS=1 already active"
                    for sig in signals
                },
            }

        if not signals:
            return {"status": "NO TRADE", "rejection_reasons": {"general": "no signals provided"}}

        eligible_signals = []
        for sig in signals:
            sid = sig.get("strategy_id", "unknown")
            side = sig.get("side", "buy")
            price = float(sig.get("price", 0.5))
            shares = float(sig.get("shares", 5.0))
            category = sig.get("category", "crypto")
            model_prob = float(sig.get("model_probability", price))
            order_type = str(sig.get("order_type", "limit")).lower()

            # Integrate risk breaker check - use obs_ts from observation context
            # The obs_ts is available from the replay loop; here we use a placeholder
            # that uses the sign timestamp from the tournament replay context.
            # The actual obs_ts will be passed from the runner. For now we evaluate
            # without staleness/cooldown unless explicitly wired.
            # rejection = self.risk_breaker.check_entry(obs_ts=None)
            sid = sig.get("strategy_id", "unknown")
            side = sig.get("side", "buy")
            price = float(sig.get("price", 0.5))
            shares = float(sig.get("shares", 5.0))
            category = sig.get("category", "crypto")
            model_prob = float(sig.get("model_probability", price))
            order_type = str(sig.get("order_type", "limit")).lower()

            # Check risk breaker conditions
            risk_rejection = self.risk_breaker.check_entry()
            if risk_rejection:
                rejection_reasons[sid] = risk_rejection
                continue

            if order_type == "market" and (shares * price) < self.state.min_market_order_usd:
                rejection_reasons[sid] = "market order below min_market_order_usd ($1.0)"
                continue
            if order_type != "market" and shares < self.state.min_limit_order_shares:
                rejection_reasons[sid] = "limit order shares below min_limit_order_shares (5.0)"
                continue

            stake = shares * price
            if stake > self.state.max_stake_usd:
                stake = self.state.max_stake_usd
                shares = stake / price

            exec_price = price
            if orderbook:
                if side.lower() == "buy" and orderbook.get("asks"):
                    exec_price = min(float(l["price"]) for l in orderbook["asks"])
                elif side.lower() == "sell" and orderbook.get("bids"):
                    exec_price = max(float(l["price"]) for l in orderbook["bids"])

            est_fee = FeeCalculator.fee(shares, exec_price, category, is_maker=False)
            est_slippage = exec_price * (self.engine.default_slippage_bps / 10000.0)
            net_ev = (model_prob - exec_price) * shares - est_fee - est_slippage
            if net_ev <= 0:
                rejection_reasons[sid] = f"negative or zero net EV: {net_ev:.4f}"
                continue

            actual_cost = shares * exec_price + est_fee + est_slippage
            available_deployable = self.state.cash - self.state.protected_reserve
            if available_deployable <= 0 or actual_cost > available_deployable or (self.state.deployed + (shares * exec_price)) > self.state.max_deployed:
                rejection_reasons[sid] = "breaches protected reserve ($30) or max deployed ($10)"
                continue

            eligible_signals.append({
                "signal": sig,
                "net_ev": net_ev,
                "sid": sid,
            })

        if not eligible_signals:
            return {"status": "NO TRADE", "rejection_reasons": rejection_reasons}

        eligible_signals.sort(key=lambda x: x["net_ev"], reverse=True)
        winner = eligible_signals[0]
        sig = winner["signal"]

        sid = winner["sid"]
        market_id = sig.get("market_id", "shared-mkt")
        side = sig.get("side", "buy")
        shares = float(sig.get("shares", 5.0))
        price = float(sig.get("price", 0.5))
        category = sig.get("category", "crypto")
        order_type = str(sig.get("order_type", "limit")).lower()

        stake = shares * price
        if stake > self.state.max_stake_usd:
            shares = self.state.max_stake_usd / price

        test_exec_price = price
        if orderbook:
            if side.lower() == "buy" and orderbook.get("asks"):
                test_exec_price = min(float(l["price"]) for l in orderbook["asks"])
        test_fee = FeeCalculator.fee(shares, test_exec_price, category, is_maker=False)
        test_cost = shares * test_exec_price + test_fee
        if test_cost > (self.state.cash - self.state.protected_reserve):
            return {"status": "NO TRADE", "rejection_reasons": {sid: "cash would breach protected reserve"}}

        res = self.engine.execute_order(
            order_id=f"shared-{market_id}",
            market_id=market_id,
            side=side,
            shares=shares,
            limit_price=price,
            orderbook=orderbook,
            category=category,
            is_maker=False,
            order_type=order_type,
            strategy_id=sid,
        )

        if res["fill_status"] in ("filled", "partial"):
            executed_shares = res["shares"]
            actual_cost = executed_shares * res["entry_price"] + res["entry_fee"]
            if actual_cost > self.state.cash - self.state.protected_reserve:
                return {"status": "NO TRADE", "rejection_reasons": {sid: "cash would breach protected reserve"}}

            self.state.cash -= actual_cost
            self.state.deployed += executed_shares * res["entry_price"]
            self.open_position = {
                "market_id": market_id,
                "strategy_id": sid,
                "shares": executed_shares,
                "entry_price": res["entry_price"],
                "side": side,
                "category": category,
                "entry_fee": res["entry_fee"],
            }
            return {
                "status": "TRADED",
                "allocated_strategy": sid,
                "execution": res,
                "rejection_reasons": rejection_reasons,
            }

        return {
            "status": "NO TRADE",
            "rejection_reasons": {sid: f"execution failed with status {res['fill_status']}", **rejection_reasons},
        }

    def close_open_position(self, exit_price: float) -> float:
        if not self.open_position:
            return 0.0
        pos = self.open_position
        self.open_position = None
        shares = pos["shares"]
        entry_price = pos["entry_price"]
        entry_fee = pos.get("entry_fee", 0.0)
        category = pos.get("category", "crypto")
        side = pos["side"].lower()
        entry_cost = shares * entry_price + entry_fee

        exit_fee = FeeCalculator.fee(shares, exit_price, category, is_maker=False)
        proceeds = max(0.0, shares * exit_price - exit_fee) if side == "buy" else max(0.0, shares * (1.0 - exit_price) - exit_fee)
        pnl = proceeds - entry_cost

        self.state.cash += proceeds
        self.state.deployed = max(0.0, self.state.deployed - (shares * entry_price))
        self.state.realized_pnl += pnl
        return pnl

    def mark_to_market(self, orderbook: Optional[Dict[str, Any]]) -> None:
        """Update unrealized_pnl for open BUY positions using best Bid."""
        if not self.open_position:
            self.state.unrealized_pnl = 0.0
            return
        if not orderbook or not orderbook.get("bids"):
            return
        best_bid = max(float(l["price"]) for l in orderbook["bids"])
        entry_price = self.open_position["entry_price"]
        shares = self.open_position["shares"]
        side = self.open_position["side"].lower()
        if side == "buy":
            self.state.unrealized_pnl = (best_bid - entry_price) * shares
        else:
            self.state.unrealized_pnl = (entry_price - best_bid) * shares
