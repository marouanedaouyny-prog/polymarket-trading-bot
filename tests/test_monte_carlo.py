"""Unit tests for the Monte Carlo simulation module.

All tests are seeded/deterministic — no network, no RNG flakiness.
"""

import math

import numpy as np
import pytest

from src.monte_carlo.engine import MonteCarloEngine, MonteCarloResult
from src.monte_carlo.edge import EdgeFilter, OrderBook
from src.monte_carlo.sizing import fractional_kelly, size_position


@pytest.fixture
def engine():
    rng = np.random.default_rng(seed=42)
    return MonteCarloEngine(rng=rng)


# ── Engine ──

class TestEngine:
    def test_deep_itm_prob_near_one(self, engine):
        result = engine.simulate_gbm(0.9, 0.5, 30.0, 0.2, n_sims=10_000)
        assert result.fair_prob > 0.95

    def test_deep_otm_prob_near_zero(self, engine):
        result = engine.simulate_gbm(0.1, 0.5, 30.0, 0.2, n_sims=10_000)
        assert result.fair_prob < 0.05

    def test_atm_prob_near_half(self, engine):
        result = engine.simulate_gbm(0.5, 0.5, 30.0, 0.3, n_sims=10_000)
        assert 0.42 < result.fair_prob < 0.58

    def test_zero_time_step_function(self, engine):
        result = engine.simulate_gbm(0.6, 0.5, 0.0, 0.4, n_sims=100)
        assert result.fair_prob == 1.0
        result2 = engine.simulate_gbm(0.4, 0.5, 0.0, 0.4, n_sims=100)
        assert result2.fair_prob == 0.0

    def test_ci_brackets_fair_prob(self, engine):
        result = engine.simulate_gbm(0.5, 0.5, 30.0, 0.3, n_sims=10_000)
        assert result.ci_low <= result.fair_prob <= result.ci_high
        assert result.ci_low >= 0.0
        assert result.ci_high <= 1.0

    def test_runtime_recorded(self, engine):
        result = engine.simulate_gbm(0.5, 0.5, 30.0, 0.3, n_sims=1000)
        assert result.runtime_ms >= 0

    def test_matches_black_scholes_digital(self, engine):
        S, K, T, sigma = 0.6, 0.5, 30.0, 0.3
        T_years = T / 365.0
        d2 = (math.log(S / K) - 0.5 * sigma ** 2 * T_years) / (sigma * math.sqrt(T_years))
        bs_prob = 0.5 * (1 + math.erf(d2 / math.sqrt(2)))
        result = engine.simulate_gbm(S, K, T, sigma, n_sims=20_000)
        assert abs(result.fair_prob - bs_prob) < 0.03

    def test_estimate_volatility_fallback(self, engine):
        assert engine.estimate_volatility([]) == 0.2
        assert engine.estimate_volatility([0.5]) == 0.2

    def test_estimate_volatility_positive(self, engine):
        prices = [0.5 * (1 + 0.02 * np.sin(i)) for i in range(30)]
        vol = engine.estimate_volatility(prices)
        assert 0 < vol < 2.0


# ── Edge filter ──

class TestEdgeFilter:
    def _mc(self, fair=0.8, ci_low=0.75, ci_high=0.85):
        return MonteCarloResult(
            fair_prob=fair, ci_low=ci_low, ci_high=ci_high,
            runtime_ms=1.0, n_sims=10_000, current_price=0.6,
            strike=0.5, time_to_expiry=30.0, volatility=0.3,
            seeds_terminal=np.array([0.6] * 10),
        )

    def test_clear_yes_edge_passes(self):
        ef = EdgeFilter(min_edge=0.04)
        book = OrderBook(best_bid=0.60, best_ask=0.63, bid_size=500.0, ask_size=800.0)
        result = ef.compute_edge(self._mc(), book, category="crypto")
        assert result.side == "YES"
        assert result.passes is True
        assert result.net_edge >= 0.04

    def test_no_edge_fails(self):
        ef = EdgeFilter(min_edge=0.04)
        book = OrderBook(best_bid=0.78, best_ask=0.80, bid_size=500.0, ask_size=500.0)
        result = ef.compute_edge(self._mc(fair=0.8), book, category="crypto")
        assert result.passes is False

    def test_ci_not_clearing_fails(self):
        ef = EdgeFilter(min_edge=0.04)
        mc = self._mc(fair=0.75, ci_low=0.55, ci_high=0.95)
        book = OrderBook(best_bid=0.60, best_ask=0.65, bid_size=500.0, ask_size=500.0)
        result = ef.compute_edge(mc, book, category="crypto")
        assert result.passes is False
        assert "CI does not clear" in result.reason

    def test_no_side_edge(self):
        ef = EdgeFilter(min_edge=0.04)
        mc = self._mc(fair=0.2, ci_low=0.15, ci_high=0.25)
        book = OrderBook(best_bid=0.48, best_ask=0.50, bid_size=500.0, ask_size=500.0)
        result = ef.compute_edge(mc, book, category="crypto")
        assert result.side == "NO"
        assert result.passes is True

    def test_fee_reduces_edge(self):
        ef = EdgeFilter(min_edge=0.04)
        book = OrderBook(best_bid=0.60, best_ask=0.63, bid_size=500.0, ask_size=800.0)
        result_crypto = ef.compute_edge(self._mc(), book, category="crypto")
        result_geo = ef.compute_edge(self._mc(), book, category="geopolitics")
        assert result_geo.net_edge > result_crypto.net_edge


# ── Sizing ──

class TestSizing:
    def test_kelly_positive_edge(self):
        f = fractional_kelly(net_edge=0.1, ask_price=0.6, kelly_fraction=0.25)
        assert f > 0

    def test_kelly_no_edge_zero(self):
        assert fractional_kelly(0.0, 0.5) == 0.0
        assert fractional_kelly(-0.1, 0.5) == 0.0

    def test_kelly_degenerate_price(self):
        assert fractional_kelly(0.1, 0.0) == 0.0
        assert fractional_kelly(0.1, 1.0) == 0.0

    def test_size_capped_by_max_position(self):
        size = size_position(
            net_edge=0.5, ask_price=0.5, balance=100.0,
            kelly_fraction=0.25, ask_depth_shares=10_000.0,
        )
        assert size.size_usd <= size.balance * 0.10 + 1e-9
        assert size.capped_by in ("max_position_pct", "")

    def test_size_capped_by_liquidity(self):
        size = size_position(
            net_edge=0.3, ask_price=0.5, balance=1000.0,
            kelly_fraction=0.25, ask_depth_shares=10.0,
        )
        assert size.size_usd <= 1.50 + 1e-9

    def test_size_below_min_bet_zero(self):
        size = size_position(
            net_edge=0.01, ask_price=0.9, balance=10.0,
            kelly_fraction=0.25, ask_depth_shares=1000.0,
        )
        assert size.size_usd == 0.0
        assert size.size_shares == 0.0

    def test_size_shares_math(self):
        size = size_position(
            net_edge=0.2, ask_price=0.5, balance=100.0,
            kelly_fraction=0.25, ask_depth_shares=10_000.0,
        )
        if size.size_usd > 0:
            assert abs(size.size_shares - size.size_usd / 0.5) < 1e-6
