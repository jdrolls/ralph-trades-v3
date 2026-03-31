# Plan: Executor Hot-Reload of Strategies

## Context

The live executor loads strategies **once at startup** (`load_strategies()` in `run()`). When new strategies are enabled via the dashboard after the executor is already running, they're never picked up — requiring a full restart. This caused strategies 7, 8, 9 to sit idle for an entire trading day on 2026-03-30.

**Goal**: Periodically reload the strategy list from DB so new/disabled/changed strategies take effect without restarting.

## Approach: DB-poll reload between loop iterations

Every 60 seconds, query the DB for the current enabled strategy set. If it differs from what's loaded, perform a safe reload: preserve in-flight state, update the strategy list, and add/remove IBKR instrument subscriptions as needed.

## Files to Modify

1. **`engine/src/live/executor.py`** — Add `_maybe_reload_strategies()` and `_reload_strategies()` to `StrategyExecutor`
2. **`engine/src/tradovate/ibkr_feed.py`** — Add `subscribe_instrument()` / `unsubscribe_instrument()` public methods

## Implementation

### 1. `executor.py` — Add reload logic to run loop

Add a `_last_reload_check` timestamp and call `_maybe_reload_strategies()` in the main loop right after `_check_fills()` (safest point — no strategy state mid-mutation):

```python
# In run(), after _check_fills() and before the per-strategy loop:
if time.monotonic() - self._last_reload_check > 60:
    await self._maybe_reload_strategies()
    self._last_reload_check = time.monotonic()
```

**`_maybe_reload_strategies()`**:
1. Query DB: `SELECT id, is_enabled FROM live_strategies` + join to get current enabled set
2. Compare to `{s.id for s in self.strategies}`
3. If sets differ → call `_reload_strategies()`
4. If no change → no-op (cheap query, ~1ms)

**`_reload_strategies()`**:
1. Snapshot current state:
   - `pending = self._pending_orders` (preserve in-flight orders)
   - `failures = self._consecutive_failures` (preserve pause state)
   - `failure_pauses = self._failure_pause_until`
   - `old_instruments = {s.instrument_id for s in self.strategies}`
2. Run existing `load_strategies()` (rebuilds `self.strategies` from DB)
3. Restore preserved state:
   - For each pending order, update its `strategy` reference to the new object (match by `strategy.id`)
   - Orphaned pending orders (strategy deleted/disabled) → log warning, keep monitoring for fill resolution
   - Restore `_consecutive_failures` and `_failure_pause_until` by strategy ID
4. Update IBKR subscriptions:
   - `new_instruments = {s.instrument_id for s in self.strategies}`
   - For instruments in `new - old` → `self.md_feed.subscribe_instrument(inst_id)`
   - For instruments in `old - new` → `self.md_feed.unsubscribe_instrument(inst_id)` (only if no other strategy uses it)
5. Log: `strategies_reloaded: added=[...] removed=[...] total=N`

### 2. `ibkr_feed.py` — Add subscribe/unsubscribe methods

**`async def subscribe_instrument(self, instrument_id: str)`**:
1. Add to `self._instruments` if not already present
2. Qualify the contract (`_qualify_contract()` — extract from existing `_qualify_and_subscribe`)
3. Request historical bars with `keepUpToDate=True`
4. Add to `self._bar_subscriptions`
5. Wait for history to load (with timeout)

**`async def unsubscribe_instrument(self, instrument_id: str)`**:
1. Cancel the historical data subscription for this instrument
2. Remove from `self._instruments`, `self._contracts`, `self._bar_subscriptions`
3. Optionally keep `self._bars[instrument_id]` for a grace period (pending orders may reference it)

### 3. Edge cases handled

- **Strategy with open position disabled**: Keep monitoring via `_check_fills()` until position closes. Don't generate new signals.
- **Pending orders for removed strategy**: Keep in `_pending_orders`, resolve normally. Log warning.
- **Daily PnL reset on reload**: `load_strategies()` already handles this — no extra logic needed.
- **Reload during signal execution**: Safe because reload happens between `_check_fills()` and the strategy loop — no mid-mutation state.
- **Contract size change**: `load_strategies()` re-does mini instrument translation. P&L config updates correctly.

## Verification

1. Start executor with only Golden Eagle enabled
2. Enable a new strategy via DB/dashboard
3. Verify within 60s the log shows `strategies_reloaded: added=[new_id]`
4. Verify IBKR subscribes to the new instrument (log: `ibkr_contract_qualified`)
5. Disable a strategy → verify it's removed from the strategy loop (no new signals)
6. Disable a strategy with open position → verify position monitoring continues until close
