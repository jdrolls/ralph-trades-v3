---
task: Fix executor P&L accuracy, NG data issues, and bracket order reliability
slug: 20260405-executor-fixes
effort: Advanced
phase: complete
progress: 22/28
mode: algorithm
started: 2026-04-05T10:00:00
updated: 2026-04-05T10:30:00
---

## Context

The live executor has three categories of issues discovered during the week of March 30 - April 3:
1. **P&L accuracy** — exit prices (and some entry prices) are IBKR bar approximations, not actual fill prices
2. **NG reliability** — NinjaTrader loses NG data subscription mid-session, causing rejection cascades
3. **NG parameter mismatch** — the Ultra Giant winner (grid_scalp, NG) has TP=211/SL=55, which is 20x outside the grid_scalp schema bounds (max TP=10, SL=12), meaning TP/SL effectively never fire

Additionally: an orphaned NG position exists on SimRalph-2 right now (Long 2x NG MAY26 @ 2.8075).

### Investigation Results
- CrossTrade `/executions` endpoint returns **404** — confirmed on VPS. No way to get actual fill prices from CrossTrade API.
- CrossTrade `/positions` returns `averagePrice` (accurate entry) and `unrealizedProfitLoss` — but only while position is open
- NG rejection patterns: "Market data unavailable for 'NG MAY26'" (data subscription dropped) and "No market data connection is active" (broader NinjaTrader data loss)
- Session close flattening at 15:59 ET is what closes NG positions — NOT TP/SL bracket orders
- NG fills DO work when NinjaTrader has data (2 successful fills on April 2-3 at 13:30 UTC)

### Risks
- NinjaTrader sim data subscriptions are inherently fragile — no programmatic fix exists
- Without `/executions`, exit price accuracy requires a workaround (computed exits)
- NG strategies with wide TP/SL will always be session-close trades, not bracket exits

## Criteria

### Phase 1: Immediate Fixes (this weekend)

**P&L Exit Price Accuracy:**
- [ ] ISC-1: Compute exit price from entry + TP/SL ticks when bracket exit detected
- [ ] ISC-2: Use IBKR bar close direction to determine if TP or SL hit
- [ ] ISC-3: Fall back to IBKR bar close only when computed price unavailable
- [ ] ISC-4: Log computed vs IBKR-bar exit price for comparison auditing
- [ ] ISC-5: Entry price uses CrossTrade `averagePrice` (already works — verify)
- [ ] ISC-6: `ct_fill_assumed` fallback path uses IBKR bar only after 60s timeout (verify, document)

**NG Orphaned Position Cleanup:**
- [ ] ISC-7: Flatten orphaned NG position on SimRalph-2 before Monday market open
- [ ] ISC-8: Reconcile DB state with actual NinjaTrader position state

**NG Data Subscription Resilience:**
- [ ] ISC-9: Add NinjaTrader Market Analyzer watchlist for NG to maintain data subscription
- [ ] ISC-10: Executor logs specific instrument when data unavailable (not just strategy_id)
- [ ] ISC-11: Failure pause works correctly for NG rejections (3 failures → 30min cooldown)
- [ ] ISC-12: After failure pause expires, executor re-checks data before rapid-fire retries

### Phase 2: NG Strategy Viability

**Parameter Validation:**
- [ ] ISC-13: Identify all NG winners in DB with TP/SL outside grid_scalp schema bounds
- [ ] ISC-14: Determine if optimizer allowed out-of-bound parameters (config bug)
- [ ] ISC-15: Query best NG winners that have IN-BOUND parameters for grid_scalp
- [ ] ISC-16: Query best NG winners across ALL strategy types (not just grid_scalp)

**NG-Appropriate Strategy Selection:**
- [ ] ISC-17: Evaluate which strategy types work best for NG's volatility profile
- [ ] ISC-18: If Ultra Giant parameters are out of spec, find or create replacement NG winner
- [ ] ISC-19: New NG strategy has TP/SL that can realistically fire within a session

### Phase 3: Structural Improvements

**Fill Detection Enhancement:**
- [ ] ISC-20: Poll CrossTrade positions every 5s (not 10s) for faster exit detection
- [ ] ISC-21: Track `unrealizedProfitLoss` from positions API before exit
- [ ] ISC-22: When position disappears, use last known unrealized P&L as exit verification

**Session Flattening Verification:**
- [ ] ISC-23: After flatten command, verify position actually closed on CrossTrade
- [ ] ISC-24: If flatten fails, retry up to 3 times with 5s delay
- [ ] ISC-25: Log flatten success/failure with actual position state

**Monitoring:**
- [ ] ISC-26: Health check reports fill price accuracy (computed vs IBKR bar delta)
- [ ] ISC-27: Health check flags orphaned positions (DB says closed, CrossTrade says open)
- [ ] ISC-28: Telegram alert when NG data subscription drops mid-session

## Decisions

### Exit Price Computation Strategy (since /executions returns 404)

When `_check_fills_crosstrade` detects a position is gone:

1. Look up the open position's entry price and TP/SL ticks from DB
2. Get current IBKR bar close to determine direction:
   - **Long position**: if IBKR close > entry → likely TP hit → exit = entry + (tp_ticks × tick_size)
   - **Long position**: if IBKR close < entry → likely SL hit → exit = entry - (sl_ticks × tick_size)
   - Same logic inverted for short positions
3. Validate: computed exit should be within reasonable range of IBKR close (e.g., ±20 ticks)
4. If validation fails (e.g., session flatten, manual close), fall back to IBKR bar close
5. Log both values for auditing: `exit_price_computed=X exit_price_ibkr=Y source=computed|ibkr`

**Why this works:** NinjaTrader bracket orders fire at EXACT tick levels. If the position closed via TP/SL, we know exactly what price it was. The only ambiguity is WHICH one (TP vs SL), and the IBKR bar direction resolves that.

**Edge cases:**
- Session flattening → IBKR bar close is correct (no bracket involved)
- Manual close → IBKR bar close is best available
- Partial fills → shouldn't happen with bracket orders on sim

### NG Data Subscription Fix

**Root cause:** NinjaTrader sim loads market data on-demand. An instrument needs an open chart or Market Analyzer entry. NG's subscription drops when NinjaTrader recycles data connections.

**Fix approach:**
1. **NinjaTrader Market Analyzer** — add NG to a persistent watchlist that keeps the subscription alive
2. **Executor resilience** — after failure pause expires, single retry with 60s backoff (not rapid-fire)
3. **Better monitoring** — Telegram alert when NG goes 30 min without successful signal generation

**Why we can't fully automate this:** NinjaTrader's data subscription is a GUI-level feature. There's no API to force-subscribe an instrument. The Market Analyzer approach is the standard workaround. Jonathan will need to set this up manually on the NinjaTrader instance.

### NG Strategy Selection

Ultra Giant (grid_scalp, TP=211, SL=55) is effectively NOT a grid scalp. It's a position trade that:
- Enters at a grid level
- Never hits TP (211 ticks = $2,110 move at $10/tick)
- Rarely hits SL (55 ticks = $550 move)
- Gets session-close-flattened at whatever random price

**Options:**
a. Find a proper NG grid_scalp winner with in-bound TP/SL (3-10 ticks)
b. Find the best NG winners from ANY strategy type (trend, donchian, etc.)
c. Keep Ultra Giant but accept it's a session-hold strategy (rename/reclassify)

**Recommendation:** Option (b) — query all NG winners across strategy types, pick the best by optimization_score with realistic TP/SL that fires within sessions.

## Verification
