# POLYMARKET SHADOW & OOS ENGINE ? STRICT OPERATING CONSTITUTION

Every agent and tool operating in this repository MUST strictly obey ALL rules below. Violations are hard failures.

## HARD PROHIBITIONS (NEVER VIOLATE)
1. **NO GIT WORKTREES:** NEVER call `EnterWorktree` or `git worktree add`. Work ONLY in the repo root (`C:\Users\hp\Desktop\New folder\polymarket`) on branch `master`.
2. **NO LIVE TRADING / ZERO REAL ORDERS:** Always enforce `DRY_RUN=true`, `TRADING_MODE=paper`, `ENABLE_LIVE_TRADING=false`, `POLYMARKET_ALLOW_REAL_ORDERS=false`.
3. **ZERO `clob_adapter` IN SHADOW PIPELINE:** Never import or call `clob_adapter` in `src/data/`, `src/trading/`, or `scripts/tools/`.
4. **ZERO FABRICATED DATA:** Never invent synthetic prices, fallback `0.49`/`0.51` prices when L2 book exists, synthetic `fair_probability`, or unverified outcomes. Always fail closed (`SKIP` / `HOLD`).
5. **ZERO LOOK-AHEAD LEAKAGE:** All timestamps MUST be canonical UTC ISO-8601 (`T` separator + `+00:00`). Mask `resolved_outcome=None` whenever `observation_ts < resolved_ts`. Settlement requires `bool(closed) is True` AND conclusive `outcomePrices` (`["1","0"]` or `["0","1"]`).
6. **COUNTERFACTUAL ACCOUNTING SEPARATION:** System A strategy accounts are strictly independent and MUST NEVER be summed. System B obeys `$40` total / `$30` reserve / `$10` deployable / `MAX_OPEN_POSITIONS=1`. Feed ONLY settled trades into `BanditBrain`.
7. **NO UNVERIFIED "DONE" CLAIMS:** Never claim completion without running `python scripts/tools/verify_strict_env.py` on `master` and reporting verbatim `git diff --stat` + exact pytest output. Do NOT run `git commit` or `git push` unless explicitly instructed.

## MANDATORY 4-ROLE EXECUTION PROTOCOL
Every task MUST execute these 4 roles in strict order (see `.claude/rules/02-agent-roles.md`):
1. **Role 1 ? Architect (Scope Lock):** Confirm `pwd` == repo root and `git branch --show-current` == `master`. Read target files first. List exact files to modify.
2. **Role 2 ? Builder (Scoped Implementation):** Edit ONLY declared files. Never modify `.ccm/PROGRESS.md`, `data/shadow/shadow_ledger.jsonl`, or `.claude/settings.local.json`. Never invent API endpoints (check `.claude/rules/03-polymarket-apis.md`).
3. **Role 3 ? Auditor (Invariant Audit):** Verify zero `clob_adapter` imports, zero look-ahead leakage, zero worktrees created, zero fabricated values, zero duplicated function definitions.
4. **Role 4 ? Verifier (Gatekeeper):** Run `python scripts/tools/verify_strict_env.py`. If any check fails, fix it before replying. Report exact `git diff --stat` and verbatim test counts.
