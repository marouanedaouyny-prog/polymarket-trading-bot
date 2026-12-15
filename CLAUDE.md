# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project (polymarket shadow bot)

This repo runs a **fail-closed paper/shadow trading simulation** for Polymarket prediction markets. Real money is never sent to a CLOB — every entry in `CLAUDE.md` and `AGENTS.md` below assumes paper/shadow-only operation unless explicitly noted otherwise.

### Bankroll & risk accounting (deterministic, auditable)

- **$40.00 starting bankroll**, **$30.00 protected reserve** (never deployed), **$3.00–$5.00 stake per trade** ($3.00 default in `STAKE_USD`), strict reserve protection.
- Exact accounting of `cash / locked / equity / realized P&L / unrealized P&L`.
- `MAX_OPEN_POSITIONS = 1` (one position at a time so capital isn't locked); `MAX_DEPLOYED_USD = 10.00`.
- Runtime artifacts live under `data/shadow/` (`shadow_ledger.jsonl`, `trades_history.jsonl`, `crypto_training.jsonl`); these are generated runtime artifacts — **do not commit them**.
- **Order minimums**: $1.00 minimum for market orders, 5 shares minimum for limit orders, $0.00–$1.00 CLOB price bounds, bid-ask spread impact on entry/mark-to-market.
- **Fees & rebates (post-Nov 20, 2026 schedule, Polymarket International)**: $0.00 maker fee, $200,000 30-day maker-weighted volume rebate threshold, $0.00 fee on $1.00 redemptions, taker fee `fee = C * feeRate * p * (1 - p)` (`0.00` Geopolitics; `0.01` standard Crypto, non-election Politics, Economics, Culture, Weather, Mentions; `0.05` BTC 5m/15m up/down, Sports, Elections, Finance, Tech, Combos, Other).
- **Jurisdiction, platform terms, API rate limits, market-specific rules, slippage**: respect jurisdiction/terms constraints, CLOB/Gamma rate limits, and market-specific rules in any future agent/live planning; model spread-driven slippage on entry and mark-to-market.

### Safety invariants (fail-closed)

- **Fail-closed paper/shadow mode only**: `DRY_RUN=true`, `TRADING_MODE=paper`, `ENABLE_LIVE_TRADING=false`, `POLYMARKET_ALLOW_REAL_ORDERS=false`.
- The live-order gate requires three independent switches to all be true simultaneously (`TRADING_MODE=live`, `ENABLE_LIVE_TRADING=true`, `POLYMARKET_ALLOW_REAL_ORDERS=true`) plus credentials and a fresh passing `data/readiness_verdict.json`. That gate is currently off and must never be weakened by default — do not flip it unless the user explicitly asks and a fresh readiness check passes.
- The API fails at import when `FASTAPI_API_KEY` is missing; protected routes require `X-API-Key`.
- Treat model metrics as evidence, not guaranteed performance. Preserve chronological validation, calibration checks, leakage rejection, and fail-closed fallbacks in money paths.

### Commands

Use Python 3.11 (the CI and container version). Run commands from the repository root.

```bash
# Install runtime and CI/development dependencies
python -m pip install -r requirements.txt
python -m pip install mypy flake8 black isort pytest pytest-cov pytest-asyncio

# Run the shadow-live trading loop (paper mode, fail-closed)
python scripts/tools/run_shadow_live.py

# Run the finite synthetic paper-trading loop
python -m src.polymarket_bot.scripts.run_paper

# Build/syntax smoke check
python -m compileall -q src entrypoint.py agent_trading_system.py scripts/tools/run_shadow_live.py ui/

# Tests
python -m pytest tests
python -m pytest tests/test_shadow_live_entry_settlement.py
python -m pytest tests --cov=src --cov-report=term-missing

# CI checks
python -m flake8 src --count --select=E9,F63,F7,F82 --show-source --statistics
python -m mypy src/utils/config.py src/utils/logger.py --ignore-missing-imports
python -m black --check src
python -m isort --check src
python -m flake8 src --max-line-length=120

# Container
docker build -t polymarket-bot .
docker compose up
```

`pytest.ini` is the active pytest configuration; it overrides the pytest table in `pyproject.toml`. Some older tests call the public Polymarket API and can be slow or network-dependent; prefer focused mocked tests while iterating, then run the full suite. **Always run `pytest tests/`, never `pytest .`** — root-level `test_100_trades.py`, `test_mocked_sim.py`, `test_simulation.py` plus `simulate.py`, `trusted_run.py`, `high_win_rate_sim.py`, `ultra_high_win_rate.py` are throwaway simulations, not pytest tests, and are unmaintained.

## Architecture

Two runtime entrypoints:

- `entrypoint.py` imports `src.api.main:app` and starts Uvicorn on port 7860. `src/api/main.py` owns middleware, API-key authentication, startup safety checks, and router registration. Routers under `src/api/routers/` use process-local managers from `src/api/state.py`.
- `agent_trading_system.py` is the standalone orchestration path (`TradingAgentSystem`).

**Shadow-live path (the active money path):** `scripts/tools/run_shadow_live.py` → `src/execution/shadow_runner.py` (`ShadowRunner`, async `httpx.AsyncClient` + `asyncio` CLOB execution) → `ui/app.py` (TUI) with `ui/data_adapter.py` (read-only adapter).

### Two-domain architecture (do NOT mix blindly)

**a) Crypto (`BTC / ETH / SOL`, `Up / Down`, short-term price markets)** — fast async CLOB execution (`httpx.AsyncClient` + `asyncio`), Monte Carlo + EVT/GPD tail risk + Game Theory microstructure filtering (spread, bid/ask depth imbalance, anti-sell-wall), loss cooldown, position rotation, training data logged to `data/shadow/crypto_training.jsonl`.

**b) Politics / News / Sports (`YES / NO` markets)** — isolated LLM + multi-agent research/reasoning workflow so slow LLM calls never block or pollute the fast crypto math loop.

### Core trading flow (shadow)

1. `src/data/` fetches and normalizes Gamma/CLOB market data and stores price history/state.
2. `src/trading/signal_filter.py`, `src/trading/strategies.py`, and `src/ml/` filter markets and produce signals. Untrained `MarketPredictor` falls back to market price rather than inventing confidence.
3. `src/risk/` enforces position, drawdown, daily-loss, and kill-switch limits.
4. `src/execution/order_manager.py` / `shadow_runner.py` track orders, fills, positions, realized and unrealized P&L. Paper mode simulates fills; live mode delegates to `src/execution/clob_adapter.py` only after all safety gates pass (currently blocked).
5. Runtime artifacts written under `data/` and `models/`.

The tree also contains parallel/legacy implementations (`legacy/`, older `src/core/`, `src/polymarket_bot/`, and duplicate storage/risk modules). Before changing one, trace imports from the active entrypoint or router and update callers/tests for the wired implementation only.

### TUI & reporting (`ui/app.py`, `ui/data_adapter.py`, `scripts/tools/run_shadow_live.py`)

Every trade clearly shows **entry ask → live bid**, % change, **ABOVE/BELOW entry price**, and **$ P&L**:
- Red (#ef4444) for losses / BELOW / negative P&L.
- Green (#22c55e) for wins / ABOVE / positive P&L.
- Trade tape prepends open positions as `[PINNED]` with `[live unrealized]` trail.

## Repository Conventions

- Keep changes minimal and validate inputs at API, connector, and execution boundaries.
- Read files before editing. Keep source files under 500 lines where practical; do not place new scripts, tests, or generated output at repository root — use `scripts/`, `tests/`, `src/`, `config/`, or `docs/` (keep temporary helpers in `temp/` or `_archive_root/`).
- Do not rewrite generated trading data, model artifacts, or the user's unrelated worktree changes unless the task explicitly requires it.
- After code changes, run the narrowest affected test first, then the full applicable CI checks above.

## Layout

`agent_trading_system.py` is the real standalone entry point. `src/` holds the packages (`agents`, `api`, `backtesting`, `core`, `data`, `events`, `execution`, `ml`, `prediction`, `risk`, `strategies`, `trading`, `utils`). `tests/` is the collected pytest suite; `src/tests/` has two extra tests that are not collected. `ui/` holds the textual TUI (`app.py`, `data_adapter.py`). `frontend/` is a legacy Next.js dashboard (not the active UI).

### Conventions

- Absolute imports from `src` (`from src.utils.config import config`).
- Logging via `get_logger(name)` from `src/utils/logger.py`; JSON logs land in `data/logs/trading_YYYYMMDD.log`.
- Black + isort, line length 120, isort profile `black`. Type hints enforced by mypy with `ignore_missing_imports = true`.
- `asyncio_mode = auto` comes from `pytest.ini`, which takes precedence over `pyproject.toml`; most async tests need no decorator.
- Dev SQLite DB is `src/data/trading.db`; `data/price_history.db` is separate. Postgres only under the `full` compose profile.

### Repo etiquette

- `master` is the working branch; `.github/workflows/ci.yml` triggers on `main`/`develop`, so **CI does not run on `master` pushes** — run the checks locally before claiming a change passes.
- Generated/ignored: `*.db`, `*.log`, `models/*.pkl`, `data/test_runs/`, `data/identity/`, `config/.env`, `data/shadow/*.jsonl`. `ruvector.db` is tracked despite the ignore rule — do not add more like it.
- Ports: API 8000 local / 7860 Docker+HF, frontend 3333, Redis 6379, Postgres 5432, Prometheus 9090, Grafana 3000.

## Stale or duplicate paths — do not trust

- `src/pyproject.toml`, `src/requirements.txt` — stale nested mini-project (`requires-python >=3.8`). Never `pip install -e src/`.
- `src/polymarket_bot/` — standalone nested copy with its own Docker/CI/scripts. Not the running app.
- `package.json` — not real tooling (lists Python packages as npm deps; `main.py` does not exist). `npm start` / `npm test` are broken.
- `Dockerfile.api` — references `api_server.py`, which does not exist.
- `docker-compose.mirofish.yml` — builds `./mirofish`, which is gitignored and absent.
- `legacy/`, `scripts/legacy/` — archived; do not wire into new code.
- Generic Claude-Flow/ruflo boilerplate (`npx @claude-flow/...`, `npm run build`) — none of it applies to this Python repo.
