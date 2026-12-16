# Phase 2: EVT + GPD Tail Modeling for Short-Term Crypto (`HOW_TO_TRADE`)

## 1. Core Math
- Logarithmic return:
  $$r = \ln(S_t / S_0)$$
- Exceedance above threshold $u$ modeled via Generalized Pareto Distribution (GPD):
  $$P(M > x) \approx p_u \left[1 + \frac{\xi(x - u)}{\beta}\right]^{-1/\xi}$$

## 2. Guardrails & Paper Mode
- Strictly paper/simulation mode (`DRY_RUN=true`, `TRADING_MODE=paper`, `ENABLE_LIVE_TRADING=false`, `POLYMARKET_ALLOW_REAL_ORDERS=false`).
- Bankroll: `$40.00` | Protected reserve: `$30.00` | Target stake: `$3.00` (`>= $1.00` market order min).
- Separate from Phase 3 (`YES / NO` LLM + multi-agent + MiroFish).