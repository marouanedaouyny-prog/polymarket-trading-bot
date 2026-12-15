# AGENTS.md

This file provides guidance to the AI agent when working with code in this repository.

## Project (polymarket shadow bot)

Fail-closed paper/shadow trading simulation for Polymarket prediction markets. Never sends real orders to a CLOB. Two-domain architecture (do not mix blindly):

- **Crypto (`BTC / ETH / SOL`, `Up / Down`, short-term price markets)**: fast async CLOB execution (`httpx.AsyncClient` + `asyncio`), Monte Carlo + EVT/GPD tail risk + Game Theory microstructure filtering (spread, bid/ask depth imbalance, anti-sell-wall), loss cooldown, position rotation, training data logged to `data/shadow/crypto_training.jsonl`.
- **Politics / News / Sports (`YES / NO` markets)**: isolated LLM + multi-agent research/reasoning workflow so slow LLM calls never block or pollute the fast crypto math loop.

## Strict operational rules

- Fail-closed paper/shadow mode only: `DRY_RUN=true`, `TRADING_MODE=paper`, `ENABLE_LIVE_TRADING=false`, `POLYMARKET_ALLOW_REAL_ORDERS=false`.
- Bankroll: **$40.00 starting**, **$30.00 protected reserve** (never deployed), **$3.00–$5.00 stake per trade**, strict reserve protection. `MAX_OPEN_POSITIONS = 1`, `MAX_DEPLOYED_USD = 10.00`.
- Exact accounting: `cash / locked / equity / realized P&L / unrealized P&L`.
- TUI colors: **red (#ef4444)** for losses / BELOW / negative P&L; **green (#22c55e)** for wins / ABOVE / positive P&L.
- Show every trade as entry ask → live bid, % change, ABOVE/BELOW entry price, and $ P&L.
- **Order minimums**: $1.00 minimum for market orders, 5 shares minimum for limit orders, $0.00–$1.00 CLOB price bounds, bid-ask spread impact on entry/mark-to-market.
- **Fees & rebates (post-Nov 20, 2026 schedule, Polymarket International)**: $0.00 maker fee, $200,000 30-day maker-weighted volume rebate threshold, $0.00 fee on $1.00 redemptions, taker fee `fee = C * feeRate * p * (1 - p)` (`0.00` Geopolitics; `0.01` standard Crypto, non-election Politics, Economics, Culture, Weather, Mentions; `0.05` BTC 5m/15m up/down, Sports, Elections, Finance, Tech, Combos, Other).
- **Jurisdiction, platform terms, API rate limits, market-specific rules, slippage**: respect jurisdiction/terms constraints, CLOB/Gamma rate limits, and market-specific rules in any future agent/live planning; model spread-driven slippage on entry and mark-to-market.

## Environment

- **Python 3.11** — Docker uses `python:3.11-slim` and `requirements.txt` deps (`timesfm[torch]`, `lightgbm`) are unreliable on newer interpreters.
- **Use `.venv311`.** The original `.venv` / `.venv312` are unusable: `.venv` has no packages, and `.venv312`'s base interpreter no longer exists, so its `python.exe` fails with "Permission denied" / "cannot execute". `.venv311` (Python 3.11.15) has sklearn 1.9.1, pandas, requests, pytest and torch; the system `C:\Python314\python` also runs the stack (torch 2.10.0+cpu) after installing `requests` and `pytest`.
- **Windows**: `python3` is a Microsoft Store stub that errors; `python` is 3.14.x; `py -3.11` reports "No suitable Python runtime found" even though `py -0` lists a 3.11 entry. Point the venv at a real 3.11 binary explicitly.
- **Install**: `pip install -r requirements.txt`, not `pip install -e .`. `pyproject.toml` lists `sqlite3` as a dependency (not a PyPI package), so editable install fails. Install needs network because `autopredict` comes from GitHub.
- **Tests require `FASTAPI_API_KEY` in the shell.** `src/api/main.py` raises `ValueError` at import time and `tests/test_security_fixes.py` imports it at module level; `main.py` loads only the root `.env`, which does not define it.
- **Env precedence**: `src/utils/config.py` loads `config/.env` with `override=False`, so exported shell variables win. `src/api/main.py` loads only the root `.env`, without override. The two files hold different keys, so check which entry point you are in.

## Commands

| Task | Command |
|------|---------|
| Tests | `pytest tests/ -v` |
| Shadow-live entry settlement test | `pytest tests/test_shadow_live_entry_settlement.py -v` |
| Single test | `pytest tests/test_trading.py::TestRiskManager::test_name -v` |
| Type check | `mypy src/utils/config.py src/utils/logger.py --ignore-missing-imports` (what CI actually runs; a bare `mypy src` is noisy) |
| Lint | `flake8 src --max-line-length=120` (CI gate is only `--select=E9,F63,F7,F82`) |
| Format check | `black --check src && isort --check src` (advisory in CI) |
| Syntax smoke check | `python -m compileall -q src entrypoint.py agent_trading_system.py scripts/tools/run_shadow_live.py ui/` |
| Paper trading | `python agent_trading_system.py` |
| Shadow-live loop | `python scripts/tools/run_shadow_live.py` |
| API (local) | `uvicorn src.api.main:app --port 8000` |
| API (Docker/HF) | `python entrypoint.py` (serves `$PORT`, default 7860) |

**Always run `pytest tests/`, never `pytest .`** — root-level throwaway simulations (`test_100_trades.py`, `test_mocked_sim.py`, `test_simulation.py`, `simulate.py`, `trusted_run.py`, `high_win_rate_sim.py`, `ultra_high_win_rate.py`) are not pytest tests and are unmaintained.

## Configuration and security

- `src/utils/config.py` is the single source of truth for settings; `src/core/config.py` is a re-export shim. Never hardcode thresholds — read them from config.
- **Trust `src/utils/config.py` and `config/.env` over `README.md`.** The README's `MIN_EDGE` / `MIN_CONFIDENCE` values are stale (code defaults 0.08 / 85; local `.env` 0.08 / 70).
- **Live orders need three independent switches in three files**: `TRADING_MODE`, `ENABLE_LIVE_TRADING` (`src/utils/config.py`), and `POLYMARKET_ALLOW_REAL_ORDERS` (`src/execution/order_manager.py`). `POLYMARKET_SANDBOX` defaults `true`. Docs mentioning only two flags are incomplete. Keep paper mode the default for any change.
- **Live mode is additionally gated by a readiness verdict.** `OrderManager` builds the CLOB adapter only if `data/readiness_verdict.json` has `passed: true` and a `checked_at` under 7 days old (`src/utils/readiness_gate.py`). Generate it with `python scripts/tools/readiness_check.py --json data/readiness_verdict.json`; the current verdict fails 5 checks, so live orders are blocked end-to-end. The gate is fail-closed, paper mode is unaffected, and the file is a generated artifact (do not commit it). `READINESS_VERDICT_PATH` overrides the path; `tests/test_readiness_gate.py` covers missing/failing/stale/future verdicts plus both OrderManager modes.
- **Never print, paste, or commit remote URLs.** The `hf` / `hf-old` git remotes embed a live Hugging Face access token in the URL.

## Stale or duplicate paths — do not trust

- `src/pyproject.toml`, `src/requirements.txt` — stale nested mini-project (`requires-python >=3.8`). Never `pip install -e src/`.
- `src/polymarket_bot/` — standalone nested copy with its own Docker/CI/scripts. Not the running app.
- `package.json` — not real tooling (lists Python packages as npm deps; `main.py` does not exist). `npm start` / `npm test` are broken.
- `Dockerfile.api` — references `api_server.py`, which does not exist.
- `docker-compose.mirofish.yml` — builds `./mirofish`, which is gitignored and absent.
- `legacy/`, `scripts/legacy/` — archived; do not wire into new code.
- Generic Claude-Flow/ruflo boilerplate (`npx @claude-flow/...`, `npm run build`) — none of it applies to this Python repo.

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
- Keep root directory clean: never dump scratch scripts into root; keep temporary helpers in `temp/` or `_archive_root/`.
- Ports: API 8000 local / 7860 Docker+HF, frontend 3333, Redis 6379, Postgres 5432, Prometheus 9090, Grafana 3000.
