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

    @property
    def equity(self) -> float:
        return self.cash + self.deployed + self.unrealized_pnl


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
    ) -> Dict[str, Any]:
        """Simulate order execution within strict account invariant boundaries ($30 reserve untouchable, max $10 deployed)."""
        available_deployable = self.state.cash - self.state.protected_reserve
        if available_deployable <= 0 or self.state.deployed >= self.state.max_deployed:
            return {
                "fill_status": "unfilled",
                "shares": 0.0,
                "reason": "account reserve limit or max deployed limit reached",
            }

        stake = shares * price
        if stake > available_deployable or (self.state.deployed + stake) > self.state.max_deployed:
            max_stake = min(available_deployable, self.state.max_deployed - self.state.deployed)
            if max_stake <= 0:
                return {"fill_status": "unfilled", "shares": 0.0, "reason": "insufficient deployable cash"}
            shares = max(1.0, max_stake / price)

        res = self.engine.execute_order(
            order_id=f"{self.strategy_id}-{market_id}",
            market_id=market_id,
            side=side,
            shares=shares,
            limit_price=price,
            orderbook=orderbook,
            category=category,
            is_maker=is_maker,
        )

        if res["fill_status"] in ("filled", "partial"):
            executed_shares = res["shares"]
            actual_cost = executed_shares * res["entry_price"] + res["entry_fee"]
            if actual_cost > self.state.cash - self.state.protected_reserve:
                return {"fill_status": "unfilled", "shares": 0.0, "reason": "cash would breach protected reserve"}

            self.state.cash -= actual_cost
            self.state.deployed += executed_shares * res["entry_price"]
            self.state.positions[market_id] = {
                "side": side,
                "shares": executed_shares,
                "entry_price": res["entry_price"],
                "category": category,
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

        pnl = (exit_price - entry_price) * shares if side == "buy" else (entry_price - exit_price) * shares
        returned_cash = shares * exit_price + pnl
        self.state.cash += max(0.0, returned_cash)
        self.state.deployed = max(0.0, self.state.deployed - (shares * entry_price))
        self.state.realized_pnl += pnl
        return pnl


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

            fee = FeeCalculator.fee(shares, price, category, is_maker=False)
            net_ev = (model_prob - price) * shares - fee
            if net_ev <= 0:
                rejection_reasons[sid] = f"negative or zero net EV: {net_ev:.4f}"
                continue

            available_deployable = self.state.cash - self.state.protected_reserve
            stake = shares * price
            if available_deployable <= 0 or stake > available_deployable or (self.state.deployed + stake) > self.state.max_deployed:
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

        res = self.engine.execute_order(
            order_id=f"shared-{market_id}",
            market_id=market_id,
            side=side,
            shares=shares,
            limit_price=price,
            orderbook=orderbook,
            category=category,
            is_maker=False,
        )

        if res["fill_status"] in ("filled", "partial"):
            executed_shares = res["shares"]
            actual_cost = executed_shares * res["entry_price"] + res["entry_fee"]
            self.state.cash -= actual_cost
            self.state.deployed += executed_shares * res["entry_price"]
            self.open_position = {
                "market_id": market_id,
                "strategy_id": sid,
                "shares": executed_shares,
                "entry_price": res["entry_price"],
                "side": side,
                "category": category,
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
        side = pos["side"].lower()
        pnl = (exit_price - entry_price) * shares if side == "buy" else (entry_price - exit_price) * shares
        returned_cash = shares * exit_price + pnl
        self.state.cash += max(0.0, returned_cash)
        self.state.deployed = max(0.0, self.state.deployed - (shares * entry_price))
        self.state.realized_pnl += pnl
        return pnl
