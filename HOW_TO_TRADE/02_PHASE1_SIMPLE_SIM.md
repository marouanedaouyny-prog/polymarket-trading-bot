# Phase 1: Simple Trade Simulation (`HOW_TO_TRADE`)

## Goal
Teach the bot to pull real Polymarket markets via API, open a paper trade, hold it, close it (`WIN` or `LOSS`), and report clearly:
- **Entry stake** (for example `$3.00` or `$5.00`)
- **Returned amount** (`stake + pnl`, i.e., what the stake became when closed)
- **Net P&L** (`returned - stake`)
- **Status** (`WIN` or `LOSS`)

## Rules for Phase 1
- Strictly paper/simulation mode (`DRY_RUN=true`, `TRADING_MODE=paper`, `ENABLE_LIVE_TRADING=false`, `POLYMARKET_ALLOW_REAL_ORDERS=false`).
- Keep bankroll ($40.00) and protected reserve ($30.00) visible, with simple stake sizing (`>= $1.00` minimum; `$3.00` or `$5.00` test stake).
- No complex EVT/GPD or multi-agent LLM logic yet in Phase 1 — focus first on clean trade lifecycle (`OPEN` -> `CLOSE`) and exact money tracking.