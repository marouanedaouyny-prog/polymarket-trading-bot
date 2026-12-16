# Phase 3: LLM, Multi-Agent & MiroFish Reasoning for YES/NO Event Markets (`HOW_TO_TRADE`)

## 1. Strict Isolation & Fail-Closed Guardrails
- Runs as a standalone process (`HOW_TO_TRADE/phase3_yesno_sim.py`) writing to `data/shadow/phase3_trades.jsonl`.
- Never blocks or pollutes the fast crypto math/CLOB loop (`HOW_TO_TRADE/phase2_evt_gpd_sim.py`).
- Enforces paper/shadow mode (`DRY_RUN=true`, `TRADING_MODE=paper`, `ENABLE_LIVE_TRADING=false`, `POLYMARKET_ALLOW_REAL_ORDERS=false`), `$40.00` bankroll, `$30.00` protected reserve, and `$3.00` stake (`>= $1.00` market minimum).

## 2. Pipeline for YES/NO Markets (Politics, News, Sports)
- Filters active non-crypto `YES / NO` markets with live CLOB orderbooks.
- Combines deterministic agent + MiroFish scenario stub/estimate into a bounded probability $\hat{p} \in [0.05, 0.95]$.
- Tracks `OPEN -> HOLD -> CLOSE` (`WIN` / `LOSS`, `stake -> returned`, `pnl`) without sending live orders.