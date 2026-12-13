"""
Collateral onramp for Polymarket V2 execution.

Wraps USDC.e into pUSD (1:1) and verifies pUSD buying power before order
sizing. In dry-run / paper mode (DRY_RUN=true or TRADING_MODE != live) the
wrap and balance are simulated at 1:1 with no chain calls. In live mode a
missing wallet client yields zero buying power, which blocks sizing
(fail-closed).
"""

from __future__ import annotations

import os
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

from src.protocol.v2 import CollateralError, CollateralOnramp as _ProtocolCollateralOnramp
from src.utils.config import config


class CollateralOnramp:
    """USDC.e -> pUSD wrapping + buying-power verification (dry-run aware)."""

    def __init__(
        self,
        wallet_client: Optional[Any] = None,
        paper: Optional[bool] = None,
        starting_balance: float = 0.0,
    ) -> None:
        if paper is None:
            paper = (
                os.getenv("DRY_RUN", "true").lower() == "true"
                or os.getenv("TRADING_MODE", "paper").lower() != "live"
            )
        self._inner = _ProtocolCollateralOnramp(
            wallet_client=wallet_client,
            paper=paper,
            starting_balance=starting_balance,
        )
        self.paper = self._inner.paper
        self.starting_balance = self._inner.starting_balance

    @classmethod
    def from_config(cls) -> "CollateralOnramp":
        paper = (
            os.getenv("DRY_RUN", "true").lower() == "true"
            or os.getenv("TRADING_MODE", "paper").lower() != "live"
        )
        balance = float(os.getenv("STARTING_BALANCE", config.STARTING_BALANCE))
        return cls(paper=paper, starting_balance=balance)

    @staticmethod
    def _amount(value: Any) -> Decimal:
        try:
            amount = Decimal(str(value))
        except (InvalidOperation, ValueError, TypeError) as exc:
            raise CollateralError("collateral amount is not numeric") from exc
        if amount <= 0:
            raise CollateralError("collateral amount must be positive")
        return amount

    def wrap(self, usdc_e_amount: Any) -> Decimal:
        """Wrap USDC.e 1:1 into pUSD. Simulated in dry-run mode."""
        return self._inner.wrap(usdc_e_amount)

    def buying_power(self) -> Decimal:
        """Return verified pUSD buying power (never raw USDC.e in live)."""
        return self._inner.buying_power()

    def ensure_buying_power(self, required: Any) -> bool:
        """Return True if verified pUSD buying power covers ``required``."""
        required_amount = self._amount(required)
        return self.buying_power() >= required_amount
