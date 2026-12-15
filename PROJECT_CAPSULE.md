# PROJECT CAPSULE — Polymarket Shadow Bot (v10_crypto_training)

## Project Identity
- **Name**: Polymarket Shadow Bot
- **Purpose**: Fail-closed paper/shadow trading simulation with $40 bankroll, $30 protected reserve, $3.00–$5.00 stake per trade, and deterministic accounting (cash/locked/equity/realized/unrealized P&L)
- **Vision**: Fast async crypto trading (BTC/ETH/SOL Up/Down) + isolated LLM/agents for YES/NO markets + clear ABOVE/BELOW visual cues

## Current State (v10_crypto_training)
- **Active Files**: 
  - `scripts/tools/run_shadow_live.py` (shadow runner + bankroll enforcement)
  - `ui/app.py` (TUI with red/green P&L, ABOVE/BELOW price indicators)
  - `ui/data_adapter.py` (PINNED trade tape with live bid/ask visualization)
  - `data/shadow/shadow_ledger.jsonl` (runtime trade ledger)
- **Key Invariants**:
  - Fail-closed paper mode only (`DRY_RUN=true`, `TRADING_MODE=paper`, `ENABLE_LIVE_TRADING=false`, `POLYMARKET_ALLOW_REAL_ORDERS=false`)
  - Bankroll: $40.00 total, $30.00 protected reserve, $3.00–$5.00 stake per trade
  - Two-domain architecture: crypto (fast CLOB) vs. YES/NO (slow LLM/agents)
  - TUI shows entry ask → live bid, % change, and $ P&L with red (#ef4444) for losses / BELOW / negative P&L and green (#22c55e) for wins / ABOVE / positive P&L

## Trading Rules & Boundaries (Polymarket International, post-Nov 20, 2026)

- Order minimums: **$1.00** market orders; **5 shares** limit orders; **$0.00–$1.00** CLOB price bounds.
- Bid-ask spread impact on entry and mark-to-market must be accounted for in every simulation.
- Fees & rebates: **$0.00 maker fee**, **$200,000** 30-day maker-weighted volume rebate threshold, **$0.00** fee on $1.00 redemptions, taker fee formula `fee = C * feeRate * p * (1 - p)` — rates: `0.00` Geopolitics; `0.01` standard Crypto, non-election Politics, Economics, Culture, Weather, Mentions; `0.05` BTC 5m/15m up/down, Sports, Elections, Finance, Tech, Combos, Other.
- Jurisdiction, platform terms, API rate limits, market-specific rules, and slippage awareness apply across shadow/paper simulations and any future agent/live planning.

## Next Roadmap Steps
1. **Win-rate optimization on crypto training data** (complete after `data/shadow/crypto_training.jsonl` is populated)
2. **Isolated LLM/agents for YES/NO markets** (separate research pipeline)
3. **Clearer visual cues** (ABOVE/BELOW with dynamic color thresholds, stake → returned amount display)
4. **Reduce cycle latency to ~1s–2s** (optimize async CLOB execution)

## Commit & Push Plan
- Stage: `CLAUDE.md`, `AGENTS.md`, `PROJECT_CAPSULE.md`, `scripts/tools/run_shadow_live.py`, `ui/app.py`, `ui/data_adapter.py`, and related config/scripts
- Commit message: "Update docs & code for fail-closed paper mode ($40 bankroll, $30 reserve, $3–$5 stake), two-domain crypto/YES-NO architecture, and TUI visual clarity (ABOVE/BELOW P&L with red/green)"
- Push to current GitHub remote branch (worktree-shadow-live-upgrade)
- Exclude runtime artifacts: `data/shadow/*.jsonl`, `ui/app.py` cache, `scripts/tools/run_shadow_live.py` temp files, and local `.claude/settings.local.json`
