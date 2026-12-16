# Polymarket Trading Mechanics, Limits, Fees & Terms Reference (2026)

## 1. Order Mechanics & Minimums
- Prediction market contracts represent binary outcomes (`YES` / `NO` or `UP` / `DOWN`) that settle at **$1.00** per winning share or **$0.00** per losing share upon resolution.
- **Market orders** require a minimum of **$1.00** and fill immediately against existing resting liquidity on the Central Limit Order Book (CLOB), crossing the bid-ask spread and paying applicable taker fees.
- **Limit orders** require a minimum of **5 shares** and rest on the CLOB at a specified price (`GTC`, `GTD`, or post-only where supported); resting maker orders do not pay taker fees, while marketable limit orders that cross the book act as takers.
- Standard binary event contracts are **fully collateralized** (no margin/leverage liquidation on standard shares; maximum loss on a share purchase is the amount paid for those shares). Polymarket also offers a separate Perps product with leverage, which is distinct from binary event contracts.

## 2. Orderbook, Spread & Price Bounds
- Valid CLOB prices range between **$0.00 and $1.00** (typically quoted in decimals/cents such as `0.01` to `0.99`).
- **Best Bid** is the highest resting buy price; **Best Ask** is the lowest resting sell price; **Spread** is `best_ask - best_bid`.
- Buying at `best_ask` and marking-to-market at `best_bid` starts slightly below entry by the spread (`best_bid - best_ask < 0`) until price moves favorably.

## 3. Fees & Rebates Schedule (Updated Nov 20, 2026 on Polymarket International)
- **Makers:** $0.00 trading fee on resting limit orders. Maker rebates (funded from taker fees) moved on Nov 20, 2026 to 30-day maker-weighted volume tiers starting at **$200,000** (below that threshold, no maker rebate).
- **Redemption / Settlement:** Redeeming winning shares at $1.00 has no platform fee.
- **Takers:** Charged in USDC on liquidity-taking fills using:
  `fee = C * feeRate * p * (1 - p)`
  where `C` = shares traded, `feeRate` = category coefficient, and `p` = share price.
- **Category Taker Coefficients (since Nov 20, 2026 on Polymarket.com):**
  - `0.00` (fee-free): Geopolitics
  - `0.01`: Crypto (non-5m/15m BTC up/down), Politics (excluding elections & geopolitics), Economics, Culture, Weather, Mentions
  - `0.05`: BTC 5-minute and 15-minute up/down, Sports, Elections, Finance, Tech, Combos, Other/General

## 4. Jurisdictions, Compliance & Operational Constraints for Bots
- **Jurisdiction & Geoblocking:** Feature availability and permitted actions depend on jurisdiction and platform terms (for example, US users on the international venue face close-only restrictions while a separate US CFTC-regulated venue exists). Always verify local laws and platform Terms of Use before live trading.
- **Market Microstructure & Rate Limits:** CLOB and Gamma APIs enforce rate limits, market-specific rules/delays (such as game-start order cancellations or taker delays on certain markets), and thin-book slippage risks.
- **Bot Guardrails in This Repository:**
  - Keep `DRY_RUN=true`, `TRADING_MODE=paper`, `ENABLE_LIVE_TRADING=false`, and `POLYMARKET_ALLOW_REAL_ORDERS=false` while running shadow/paper mode.
  - Enforce the **$40.00** bankroll, **$30.00** protected reserve, and per-trade stake sizing (`>= $1.00` market minimum; `$3.00–$5.00` configured stake).