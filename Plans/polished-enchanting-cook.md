# Plan: Fix Executor P&L Accuracy, NG Data Issues, and NG Strategy

## Context

The live executor has three compounding issues discovered during trade verification (March 30 - April 3):

1. **Exit prices are IBKR bar approximations** — CrossTrade `/executions` endpoint returns 404 (confirmed on VPS). When a bracket TP/SL fires on NinjaTrader, the executor detects "position gone" and records the IBKR bar close at that moment — NOT the actual fill price. This creates 2-15 tick errors per trade, and occasionally massive discrepancies (position 49: +$1,546 recorded vs +$100 expected TP).

2. **NG data subscription drops mid-session** — NinjaTrader sim requires open charts/Market Analyzer for data subscriptions. NG's subscription drops, causing cascading "Market data unavailable" rejections (100+ on March 30, 8 on April 3). When data IS available, NG fills work fine.

3. **Ultra Giant (NG grid_scalp) has out-of-bound parameters** — TP=211 ticks ($2,110 move) and SL=55 ticks ($550 move) are 20x outside grid_scalp's schema bounds (max TP=10, SL=12). TP/SL never fire during a session, so positions get session-close-flattened at random prices. Zero in-bound grid_scalp NG winners exist. Best NG winners are trend_mtf (score 85, TP=51/SL=12, 92-95% pass rate).

Additionally: an **orphaned NG position** exists right now on SimRalph-2 (Long 2x NG MAY26 @ 2.8075) — DB says closed but NinjaTrader still holds it.

## Plan

### Step 1: Flatten Orphaned NG Position (immediate)

Before Monday market open, flatten the orphaned position on SimRalph-2 and reconcile DB state.

**Actions:**
- Send CrossTrade webhook to flatten SimRalph-2 NG position
- Verify position cleared via `/positions` API
- Update DB: ensure `live_positions` and `live_strategies` match reality

**Files:** None modified — manual VPS commands only.

---

### Step 2: Computed Exit Prices (executor fix)

Replace IBKR bar close with **computed exit prices** when bracket TP/SL exits are detected.

**Logic in `_check_fills_crosstrade` (executor.py:1301-1315):**

```
When position disappears from CrossTrade:
1. Query DB for open position's entry_price, and strategy's tp_ticks/sl_ticks/tick_size
2. Get IBKR bar close (current behavior)
3. Determine exit type by comparing IBKR close to entry:
   - Long + IBKR > entry → TP hit → exit = entry + (tp_ticks * tick_size)
   - Long + IBKR < entry → SL hit → exit = entry - (sl_ticks * tick_size)
   - Short: inverted logic
4. Sanity check: |computed_exit - ibkr_close| should be < 20 ticks
   - If sanity check fails → session flatten or manual close → use IBKR bar close
5. Log both: "exit_computed=X exit_ibkr=Y source=computed|ibkr delta_ticks=Z"
```

Also apply to **session_close_flattening** (executor.py:1517-1536): continue using IBKR bar close for session flattens (correct behavior — no bracket involved).

**File:** `engine/src/live/executor.py`
- Modify `_check_fills_crosstrade()` (~lines 1301-1315): add computed exit logic
- Add helper `_compute_bracket_exit_price(strategy, entry_price, ibkr_close) -> (exit_price, source)`
- Keep session flatten path unchanged (already uses IBKR close correctly)
- Add `tick_size` attribute to `LiveStrategy` dataclass (load from instruments table at startup)

---

### Step 3: Faster Fill Detection Polling

Reduce `_fill_check_interval` from 10s to 5s for tighter exit detection.

**File:** `engine/src/live/executor.py`
- Line 131: `self._fill_check_interval: float = 5.0`

---

### Step 4: Session Flatten Verification

After sending flatten command to CrossTrade, verify the position actually closed.

**Logic in main loop session flattening (executor.py:1522-1536):**
```
After flatten_position():
  wait 3s
  re-query CrossTrade /positions
  if position still open: retry flatten (up to 3 attempts)
  if still open after 3 retries: log ERROR + Telegram alert
```

**File:** `engine/src/live/executor.py`
- Modify session flattening block (~lines 1522-1536)

---

### Step 5: NG Failure Handling Improvements

Reduce NG rejection spam and add better monitoring.

**Changes:**
1. After failure pause expires (30 min), add a **gradual retry** — first retry waits 60s, then 30s, then normal. Prevents rapid-fire rejections when data comes back briefly then drops again.
2. Log instrument name in rejection messages (currently only logs strategy_id)
3. Add Telegram alert when a strategy accumulates 10+ rejections in a day

**File:** `engine/src/live/executor.py`
- Modify failure pause logic (~lines 1553-1557)
- Modify rejection logging (~lines 534-555)

---

### Step 6: Replace Ultra Giant with Best NG trend_mtf Winner

Swap Strategy 7 from the out-of-bound grid_scalp to the top NG trend_mtf winner.

**Top candidate:** trend_mtf, score=85.14, TP=51/SL=12, 5m base, $217K net profit, 8.68 Sharpe, 92.1% pass rate.

**Actions:**
- Disable Strategy 7 (Ultra Giant) in DB
- Enable new live strategy with the top trend_mtf NG winner on SimRalph-2
- Verify executor hot-reloads the new strategy within 60s

**Confirmed:** Jonathan approved swapping to top trend_mtf (score 85.14, TP=51/SL=12, 5m base, 92% pass rate). R:R = 4.25:1. These brackets will actually fire during sessions.

**File:** DB operations only (via SQL on VPS).

---

### Step 7: NinjaTrader Market Analyzer Setup (manual)

Jonathan to add NG to NinjaTrader's Market Analyzer watchlist to maintain persistent data subscription.

**Instructions to provide:**
1. Open NinjaTrader > New > Market Analyzer
2. Add NG MAY26 (or current front month)
3. Add at least one column (Last, Bid, Ask) to activate the subscription
4. Keep Market Analyzer window open at all times
5. After monthly contract roll, update the instrument in Market Analyzer

---

## Files Modified

| File | Changes |
|------|---------|
| `engine/src/live/executor.py` | Computed exit prices, faster polling, session flatten verification, NG failure handling |

## Verification

1. **Computed exits**: Deploy to VPS, wait for bracket exits on MES/YM. Check logs for `exit_computed=X exit_ibkr=Y source=computed` — computed should match expected TP/SL levels.
2. **Orphaned position**: After flatten, query `/positions` — SimRalph-2 should show no NG position.
3. **NG strategy swap**: After enabling new trend_mtf, check executor logs for `contract_resolved_crosstrade: strategy_id=7` with new parameters. Wait for signal generation.
4. **Session flatten verification**: Watch logs at 15:59 ET for `session_close_flattening` followed by position verification.
5. **Fill polling**: Confirm logs show fill checks every ~5s instead of ~10s.
