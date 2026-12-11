# Execution Plan — Monte Carlo Integration for Polymarket Crypto Markets

**Stack**: Python 3.11, NumPy, pandas, FastAPI
**Target**: Crypto price-threshold markets (GBM stochastic process)
**Integration point**: Between `signal_filter.py` (market ingestion) and `order_manager.py` (execution)

---

## Phase 1 — Foundation & Config ✅
- [x] **1.1** Add Monte Carlo config keys to `src/utils/config.py` (Config class attrs):
  `MC_SIMS=10000`, `MC_MIN_EDGE=0.04`, `MC_KELLY_FRACTION=0.25`, `MC_DRY_RUN=true`, `MC_CI_LEVEL=0.95`, `MC_MAX_RUNTIME_MS=500`, `MC_ENABLE_STRATEGY=true`
- [x] **1.2** Create `src/monte_carlo/__init__.py` with public exports
- [x] **1.3** Verified compile: `python -m compileall` on new modules

## Phase 2 — Simulation Engine (`engine.py`) ✅
- [x] **2.1** `MonteCarloEngine.simulate_gbm()` — vectorized NumPy, single-step exact log-normal terminal distribution,
  outputs `fair_prob`, `ci_low`/`ci_high` (normal-approx Bernoulli CI), `runtime_ms`.
  `estimate_volatility()` from price history (log-return std × √365, 0.2 fallback).
- [x] **2.2** Unit test vs Black-Scholes digital closed-form `N(d2)` — passes (seeded)

## Phase 3 — Edge & Fee-Adjusted Filter (`edge.py`) ✅
- [x] **3.1** `EdgeFilter.compute_edge()` — YES/NO net edge after spread, slippage (depth-aware),
  and Polymarket taker fees (`C * rate * p * (1-p)`, canonical import with inline fallback).
  Gates: `net_edge >= MC_MIN_EDGE` AND entire 95% CI clears market price.
  `OrderBook` dataclass is injectable for tests; production should populate from `CLOBConnector.get_orderbook()`.
- [x] **3.2** Unit tests: clear edge passes, no-edge fails, CI-straddle fails, NO side, fee ordering

## Phase 4 — Position Sizing (`sizing.py`) ✅
- [x] **4.1** `fractional_kelly()` + `size_position()` — quarter-Kelly default,
  caps in order: max-position-pct → balance → liquidity (30% of best-ask depth) → min-bet floor.
- [x] **4.2** Unit tests: Kelly math, each cap, below-min-bet → 0

## Phase 5 — Strategy Integration (`strategies.py`) ✅
- [x] **5.1** `MonteCarloStrategy` — GBM → edge → sizing pipeline behind the `Signal` interface.
  Strike is 0.50 placeholder (snapshot has no explicit strike); book is proxied from last two prices.
- [x] **5.2** Registered in `STRATEGIES` when `MC_ENABLE_STRATEGY=true` (default on, guarded import)

## Phase 6 — Tests ✅
- [x] **6.1** `tests/test_monte_carlo.py` — 21 seeded tests, all passing
- [x] **6.2** No regressions: adjacent suites show only pre-existing failures (FASTAPI_API_KEY, network)

## Phase 7 — Follow-ups (not in this PR)
- [ ] **7.1** Real L2 orderbook in `MonteCarloStrategy` (replace price proxy with `CLOBConnector`)
- [ ] **7.2** Market strike extraction from Gamma market metadata
- [ ] **7.3** Wire sized `Signal.metadata` into `order_manager.place_order()` (paper + live gates unchanged)
- [ ] **7.4** Drift calibration: optional μ from TimesFM forecast end-point

---

## Verification

```bash
python -m pytest tests/test_monte_carlo.py -v   # 21 passed
```

## Config (env vars)

| Var | Default | Purpose |
|---|---|---|
| `MC_SIMS` | 10000 | Simulation paths per evaluation |
| `MC_MIN_EDGE` | 0.04 | Minimum net edge to fire |
| `MC_KELLY_FRACTION` | 0.25 | Fractional Kelly multiplier |
| `MC_DRY_RUN` | true | Log-only, no orders placed |
| `MC_CI_LEVEL` | 0.95 | Confidence interval level |
| `MC_MAX_RUNTIME_MS` | 500 | Timeout → HOLD fallback |
| `MC_ENABLE_STRATEGY` | true | Register strategy in pipeline |
