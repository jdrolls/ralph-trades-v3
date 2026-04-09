# Plan: Executor Hardening — Backtest-to-Live Fidelity

## Context

April 8 audit compared backtests vs live execution for all 39 strategies. The executor crashed mid-session (~09:51 ET), was restarted at ~15:24 ET. Results: **86 backtest trades vs 25 live trades**. Three root causes found:

1. **All 39 strategies risk-blocked after restart** — stale `daily_pnl` from DB triggered `global_daily_loss_limit` ($5000). Log proof: `19:24:48 risk_blocked=39`, then after second restart at 19:26:38: `risk_blocked=7`.
2. **6 direction mismatches** — executor only checks `signals.iloc[-1]` (last bar), no position-state replay after restart. Backtester accumulates state across all bars.
3. **Signal timing misses** — signals that fired 1-3 bars before the executor started checking were lost.

## Fixes (in implementation order)

### Fix 1: Risk Gate Logging Enhancement
**File:** `engine/src/live/executor.py` (main loop ~line 1784-1842)

Add `risk_block_breakdown` log showing WHICH gate blocked each strategy (daily_loss_limit vs global_daily_loss_limit vs max_drawdown vs position_limit). Currently only logs `risk_blocked=N` with no breakdown.

Also add `startup_risk_state` log immediately after `load_strategies()` showing computed global P&L and headroom before the main loop starts.

- Track `_risk_block_reasons: dict[int, str]` per strategy in the loop
- Log `Counter(reasons)` in the pipeline log when `risk_blocked > 0`
- Log startup global_daily_pnl + limit + headroom

### Fix 2: Daily P&L Reconciliation on Same-Day Restart
**File:** `engine/src/live/executor.py`, `load_strategies()` ~line 207-220

When `last_trade_date == today` (same-day restart), query `live_positions` for actual realized P&L today instead of trusting stale DB `daily_pnl`:

```sql
SELECT COALESCE(SUM(realized_pnl), 0)
FROM live_positions
WHERE live_strategy_id = :sid
  AND closed_at IS NOT NULL
  AND opened_at::date = :today
```

If the reconciled value differs from stale `daily_pnl`, update both in-memory and DB. Log the correction. This prevents the global risk gate from blocking all strategies on restart.

### Fix 3: Recent Signal Window (Multi-Bar Lookback)
**File:** `engine/src/live/executor.py`, `generate_signal()` ~line 530-537

Replace single-bar check (`signals.iloc[-1]`) with a 3-bar lookback window for 1m strategies (2-bar for higher TFs). Iterate most-recent-first so we take the latest signal. Add a 5-minute staleness check so we don't act on very old signals.

```python
lookback = 3 if base_tf == "1m" else 2
recent = signals.iloc[-lookback:]
now_utc = pd.Timestamp.utcnow()
max_age = pd.Timedelta(minutes=5)

for i in range(len(recent) - 1, -1, -1):
    bar_time = recent.index[i]
    if now_utc - bar_time > max_age:
        continue
    bar = recent.iloc[i]
    if bar.get("entry_long", False):
        return {"action": "Buy", "reason": f"entry_long (bars_ago={len(recent)-1-i})"}
    elif bar.get("entry_short", False):
        return {"action": "Sell", "reason": f"entry_short (bars_ago={len(recent)-1-i})"}
```

### Fix 4: Signal Warmup (Position State Replay)
**File:** `engine/src/live/executor.py`, new method `_warmup_position_state()`

After `_reconcile_positions()` in `run()`, replay today's signal history for each flat strategy using a lightweight position-state machine. Does NOT place orders — instead sets `strategy._warmup_position` and `strategy._warmup_entry_price`.

**In `generate_signal()`:** If a warmup position exists, suppress signals. Check each bar for TP/SL exit of the simulated position. When the simulated position exits, clear the warmup state and resume normal signal generation.

**Why suppress instead of enter:** The backtester's entry price was hours ago at a very different level. Entering now would create immediate divergence. Suppressing prevents opposite-direction entries (the actual cause of the 6 direction mismatches).

**Replay logic:**
- Fetch bars from session start to now
- Walk through signals bar-by-bar maintaining position state
- Track entry_price, check TP/SL on each bar's High/Low
- Exit on session close bars
- Final position state = what we "should" be in

**Reuse:** Extract bar fetching + resampling from `generate_signal()` into a shared `_get_strategy_data()` helper to avoid duplication.

## Files Modified

| File | Changes |
|------|---------|
| `engine/src/live/executor.py` | Fix 1-4: logging, P&L reconciliation, signal lookback, warmup |
| `engine/src/live/risk.py` | No changes needed (already returns reason strings) |

## Verification

1. **Fix 1:** Deploy, restart executor, verify `startup_risk_state` and `risk_block_breakdown` appear in logs
2. **Fix 2:** Query `SELECT SUM(realized_pnl) FROM live_positions WHERE live_strategy_id = X AND opened_at::date = '2026-04-08' AND closed_at IS NOT NULL` for a known strategy. Compare against what `daily_pnl` was
3. **Fix 3:** After deploy, check logs for `bars_ago=1` or `bars_ago=2` signals — these are signals that would have been missed before
4. **Fix 4:** Run warmup on next trading day. Check `warmup_simulated_position` logs. Verify the simulated direction matches what the backtester would produce for the same time window
5. **Full validation:** Re-run `scripts/backtest_vs_live_audit.py` on the next full trading day to compare backtest vs live execution with all fixes in place
