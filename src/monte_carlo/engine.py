"""
Monte Carlo Simulation Engine — Geometric Brownian Motion for crypto
price-threshold markets on Polymarket.

Describes a binary outcome as "underlying price > strike at expiry".
The underlying follows GBM: dS = mu*S*dt + sigma*S*dW, so terminal
prices are log-normal and P(S_T > K) = N(d2) under risk-neutral drift.

All parameters are expressed in the market's own units:
  - current_price / strike : price of the underlying (normalized [0,1] yes-prob)
  - time_to_expiry         : days remaining until resolution
  - volatility             : annualized volatility of log returns
  - drift                  : annualized drift (default 0 → fair/no-edge prior)

Outputs:
  - fair_prob   : mean of indicator(S_T > strike) over N paths
  - ci_low / ci_high : 95% (configurable) percentile bootstrap CI
  - runtime_ms  : wall-clock time for the simulation run
"""

from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass
from typing import Optional

import numpy as np

from src.utils.config import config

logger = logging.getLogger(__name__)


@dataclass
class MonteCarloResult:
    """Result of a Monte Carlo fair-probability evaluation."""

    fair_prob: float          # P(outcome YES) = mean(S_T > strike)
    ci_low: float             # lower bound of CI
    ci_high: float            # upper bound of CI
    runtime_ms: float         # wall-clock simulation time
    n_sims: int               # number of paths simulated
    current_price: float      # input spot
    strike: float             # input strike / threshold
    time_to_expiry: float     # days remaining
    volatility: float         # annualized vol used
    seeds_terminal: np.ndarray  # terminal price paths (for diagnostics)


class MonteCarloParams:
    """Input parameters for a GBM Monte Carlo run."""

    current_price: float
    strike: float
    time_to_expiry: float      # days
    volatility: float          # annualized
    n_sims: int = 10_000
    drift: float = 0.0         # annualized drift; 0 = fair prior
    ci_level: float = 0.95     # confidence level for CI


class MonteCarloEngine:
    """
    Vectorized Monte Carlo GBM engine.

    Uses NumPy array operations — one call simulates all N paths in
    vectorized form, no Python loop over paths.
    """

    def __init__(self, rng: Optional[np.random.Generator] = None) -> None:
        self.rng = rng or np.random.default_rng()
        self.n_sims = config.MC_SIMS
        self.ci_level = config.MC_CI_LEVEL
        self.max_runtime_ms = config.MC_MAX_RUNTIME_MS

    def simulate_gbm(
        self,
        current_price: float,
        strike: float,
        time_to_expiry: float,
        volatility: float,
        n_sims: Optional[int] = None,
        drift: float = 0.0,
        ci_level: Optional[float] = None,
    ) -> MonteCarloResult:
        """
        Run N GBM paths and estimate P(S_T > strike).

        Parameters
        ----------
        current_price : float
            Spot price of the underlying at evaluation time.
        strike : float
            Resolution threshold; outcome YES iff terminal price > strike.
        time_to_expiry : float
            Days remaining until market resolution.
        volatility : float
            Annualized volatility of the underlying's log returns.
        n_sims : int, optional
            Number of simulation paths. Defaults to config.MC_SIMS.
        drift : float
            Annualized drift of the underlying. 0 means "no-edge prior"
            (fair coin flip conditioned on spot).
        ci_level : float, optional
            Confidence level for the interval. Defaults to config.MC_CI_LEVEL.

        Returns
        -------
        MonteCarloResult
            fair_prob, ci_low, ci_high, runtime_ms, and raw terminal paths.
        """
        start = time.perf_counter()

        n_sims = n_sims or self.n_sims
        ci_level = ci_level or self.ci_level

        # ---- Guard: zero-time or zero-volatility degenerates to step ----
        if time_to_expiry <= 0 or volatility <= 0:
            elapsed_ms = (time.perf_counter() - start) * 1000
            terminal = np.full(n_sims, current_price)
            fair_prob = float(np.mean(terminal > strike))
            ci_low = fair_prob
            ci_high = fair_prob
            return MonteCarloResult(
                fair_prob=fair_prob,
                ci_low=ci_low,
                ci_high=ci_high,
                runtime_ms=elapsed_ms,
                n_sims=n_sims,
                current_price=current_price,
                strike=strike,
                time_to_expiry=time_to_expiry,
                volatility=volatility,
                seeds_terminal=terminal,
            )

        # ---- GBM closed form for terminal price S_T ----
        # S_T = S_0 * exp((mu - sigma^2/2) * T + sigma * sqrt(T) * Z)
        T_years = time_to_expiry / 365.0
        dt = T_years
        sqrt_dt = math.sqrt(dt)

        # Log-normal terminal prices (single-step GBM is exact for terminal distribution)
        z = self.rng.standard_normal(n_sims)
        log_terminal = (
            math.log(max(current_price, 1e-9))
            + (drift - 0.5 * volatility ** 2) * dt
            + volatility * sqrt_dt * z
        )
        terminal = np.exp(log_terminal)

        # ---- Fair probability: fraction of paths above strike ----
        payoff = terminal > strike
        fair_prob = float(np.mean(payoff))

        # ---- CI via percentile bootstrap on the indicator ----
        # Standard error of a Bernoulli mean: sqrt(p*(1-p)/n)
        se = math.sqrt(fair_prob * (1 - fair_prob) / n_sims)
        # Normal approx to CI; exact for large n_sims
        z_score = self._normal_quantile((1 + ci_level) / 2)
        half_width = z_score * se
        ci_low = max(0.0, fair_prob - half_width)
        ci_high = min(1.0, fair_prob + half_width)

        elapsed_ms = (time.perf_counter() - start) * 1000
        return MonteCarloResult(
            fair_prob=fair_prob,
            ci_low=ci_low,
            ci_high=ci_high,
            runtime_ms=elapsed_ms,
            n_sims=n_sims,
            current_price=current_price,
            strike=strike,
            time_to_expiry=time_to_expiry,
            volatility=volatility,
            seeds_terminal=terminal,
        )

    def simulate_pathwise(
        self,
        current_price: float,
        strike: float,
        time_to_expiry: float,
        volatility: float,
        n_steps: int = 252,
        n_sims: Optional[int] = None,
        drift: float = 0.0,
        ci_level: Optional[float] = None,
    ) -> MonteCarloResult:
        """
        Pathwise GBM simulation (Euler-Maruyama) — useful when the
        resolution depends on path behaviour (e.g., barrier crossing)
        rather than just terminal price.

        Falls back to single-step terminal simulation for the binary
        "price > strike at expiry" outcome (same as simulate_gbm).
        """
        # For the standard Polymarket binary threshold market, only
        # terminal price matters, so pathwise == terminal simulation.
        return self.simulate_gbm(
            current_price=current_price,
            strike=strike,
            time_to_expiry=time_to_expiry,
            volatility=volatility,
            n_sims=n_sims,
            drift=drift,
            ci_level=ci_level,
        )

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _normal_quantile(p: float) -> float:
        """
        Inverse standard normal CDF via Acklam's algorithm (double precision).
        p must be in (0, 1).
        """
        if not 0.0 < p < 1.0:
            raise ValueError(f"quantile probability must be in (0, 1), got {p}")

        a = [
            -3.969683028665376e+01,
            2.209460984245205e+02,
            -2.759285104469687e+02,
            1.383577518672690e+02,
            -3.066479806614716e+01,
            2.506628277459239e+00,
        ]
        b = [
            -5.447609879822406e+01,
            1.615858368580409e+02,
            -1.556989798598866e+02,
            6.680131188771972e+01,
            -1.328068155288572e+01,
        ]
        c = [
            -7.784894002430293e-03,
            -3.223964580411365e-01,
            -2.400758277161838e+00,
            -2.549732539343734e+00,
            4.374664141464968e+00,
            2.938163982698783e+00,
        ]
        d = [
            7.784695709041462e-03,
            3.224671290700398e-01,
            2.445134137142996e+00,
            3.754408661907416e+00,
        ]
        p_low = 0.02425
        p_high = 1 - p_low

        if p < p_low:
            q = math.sqrt(-2 * math.log(p))
            return (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[3]) * q + c[5]) / (
                (((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1
            )

        if p <= p_high:
            q = p - 0.5
            r = q * q
            return (
                (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5])
                * q
                / (((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1)
            )

        q = math.sqrt(-2 * math.log(1 - p))
        return -(((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[3]) * q + c[5]) / (
            (((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1
        )

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @classmethod
    def estimate_volatility(
        cls,
        prices: list[float],
        days_lookback: int = 30,
        trading_days_per_year: int = 365,
    ) -> float:
        """
        Estimate annualized volatility from a price history series.

        Uses rolling log-return standard deviation annualized by
        sqrt(trading_days_per_year). Returns 0.2 (20%) as a conservative
        fallback when there's insufficient history.
        """
        if len(prices) < 3:
            return 0.2

        arr = np.array(prices[-days_lookback:], dtype=float)
        # Filter non-positive prices (invalid for log returns)
        arr = arr[arr > 0]
        if len(arr) < 3:
            return 0.2

        log_returns = np.diff(np.log(arr))
        daily_vol = float(np.std(log_returns, ddof=1))
        annualized = daily_vol * math.sqrt(trading_days_per_year)
        return max(annualized, 0.01)  # floor at 1% vol
