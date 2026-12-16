"""Hard circuit breakers with time-bounded halts."""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from typing import Callable, List


@dataclass
class CircuitState:
    halted: bool
    reason: str = ""
    until: float = 0.0


class CircuitBreaker:
    """Daily loss, >2% underlying move/10s, and >10 API errors/min."""

    MOVE_PCT = 2.0
    MOVE_HALT_SECONDS = 30.0
    ERROR_LIMIT = 10
    ERROR_HALT_SECONDS = 60.0

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self.api_errors: List[float] = []
        self.halt_until = 0.0
        self.halt_reason = ""
        self.daily_start: float | None = None

    def start_day(self, balance: float) -> None:
        self.daily_start = float(balance)

    def reset_daily(self, balance: float) -> None:
        self.daily_start = float(balance)

    def record_api_error(self) -> None:
        now = self.clock()
        self.api_errors.append(now)
        cutoff = now - 60.0
        self.api_errors = [t for t in self.api_errors if t > cutoff]
        if len(self.api_errors) > self.ERROR_LIMIT:
            self._halt("api error rate", self.ERROR_HALT_SECONDS)

    def record_underlying_move(self, pct_change: float) -> None:
        if abs(float(pct_change)) > self.MOVE_PCT:
            self._halt("underlying move >2%/10s", self.MOVE_HALT_SECONDS)

    def check_daily_loss(self, balance: float) -> bool:
        limit = float(os.getenv("DAILY_LOSS_LIMIT", "0.05"))
        if self.daily_start is None or self.daily_start <= 0:
            return False
        if (self.daily_start - float(balance)) / self.daily_start >= limit:
            self._halt("daily loss limit", float("inf"))
            return True
        return False

    def _halt(self, reason: str, seconds: float) -> None:
        self.halt_reason = reason
        self.halt_until = max(self.halt_until, self.clock() + seconds)

    def check(self, balance: float | None = None) -> CircuitState:
        if balance is not None:
            self.check_daily_loss(balance)
        now = self.clock()
        if now < self.halt_until:
            return CircuitState(True, self.halt_reason, self.halt_until)
        self.halt_until = 0.0
        self.halt_reason = ""
        return CircuitState(False)
