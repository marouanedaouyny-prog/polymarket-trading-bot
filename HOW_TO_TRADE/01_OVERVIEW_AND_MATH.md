# HOW TO TRADE — Architecture & Quant Roadmap

## 1. Phase 1: Clean Trade Simulation (Learn to Open & Close Cleanly)
- Pull real market/CLOB data via API in paper/simulation mode (`DRY_RUN=true`, `TRADING_MODE=paper`, `ENABLE_LIVE_TRADING=false`, `POLYMARKET_ALLOW_REAL_ORDERS=false`).
- Keep accounting simple and transparent: stake in, exit out, realized P&L, WIN / LOSS, and clear tracking of what the stake became.
- Respect bankroll & reserve guardrails ($40 bankroll, $30 protected reserve, clear stake sizing).

## 2. Phase 2: Quant Extreme Math (EVT + GPD on Short-Term Crypto Moves)
- Model short-term crypto price moves using logarithmic returns:
  $$r = \ln(S_t / S_0)$$
  where $S_0$ is the starting price and $S_t$ is the price at period end.
- Use Extreme Value Theory (EVT) and Generalized Pareto Distribution (GPD) for directional tail moves exceeding threshold $u$:
  $$P(M > x) \approx p_u \left[1 + \frac{\xi(x - u)}{\beta}\right]^{-1/\xi}$$
  where $\xi$ is the tail shape parameter, $\beta$ is the scale parameter, $M$ is directional return, and $p_u$ is exceedance probability.
- Enter only when model-estimated probability beats market-implied probability by enough margin to cover costs and risk.

## 3. Phase 3: LLM + Multi-Agent + MiroFish (Q&A / Event Markets)
- Once the crypto math loop and win rate are solid, add an isolated LLM + Agents + MiroFish layer focused on question/event markets (`YES / NO`).