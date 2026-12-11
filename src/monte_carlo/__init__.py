"""
Monte Carlo Simulation Engine for Polymarket Crypto Threshold Markets.

Provides fair probability estimation via Geometric Brownian Motion (GBM)
simulation, edge-adjusted filtering, and fractional Kelly position sizing.

Typical usage:

    from src.monte_carlo import MonteCarloEngine, EdgeFilter, size_position
    from src.utils.config import config

    engine = MonteCarloEngine()
    result = engine.simulate_gbm(
        current_price=0.65,
        strike=0.50,
        time_to_expiry=30.0,
        volatility=0.4,
        n_sims=config.MC_SIMS,
    )
    edge_filter = EdgeFilter(config)
    edge_result = edge_filter.compute_edge(result, orderbook)
    size = size_position(
        net_edge=edge_result.net_edge,
        market_odds=result.fair_prob,
        kelly_fraction=config.MC_KELLY_FRACTION,
        balance=100.0,
    )
"""

from .engine import MonteCarloEngine, MonteCarloResult
from .edge import EdgeFilter, OrderBook

__all__ = ["MonteCarloEngine", "MonteCarloResult", "EdgeFilter", "OrderBook"]
