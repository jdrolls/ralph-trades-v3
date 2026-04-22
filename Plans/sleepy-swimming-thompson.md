# Plan: Eliminate Phantom Fills + Orphaned Positions

**Branch suggestion:** `fix/no-phantom-fills-no-orphan-lies`  
**Targets:** V4.1.16 (executor) + audit script v2

---

## Context

Today's PostMarketCheck (2026-04-22) caught **two distinct executor bugs** that have been silently corrupting Ralph's trade record on a daily basis. Neither was caught by the audit script — both required hand cross-referencing the NinjaTrader CSV against the DB:

1. **F-1 — `ct_fill_assumed` phantom intra-session fills.** When CrossTrade's webhook returns `success: True` but no broker position appears within 60 s of polling, `_check_fills_crosstrade` synthesizes a fake fill price from the IBKR bar and writes a `live_positions` row anyway. Today: **24 events, 13 phantom rows** across s49 / s54 / s59 / s65. The DB shows trades the broker never executed; downstream stats (P&L, win rate, count) are silently corrupt for those strategies.

2. **F-2 — Phantom session-close exits over real broker orphans.** `session_close_flattening` and `post_session_sweep_flattening` both keep going after `flatten_failed_after_retries: ORPHANED POSITION` fires — they grab an IBKR bar, write `_close_position(...)` with realized P&L, and zero `strategy.current_position`. The DB lies; the broker still holds the position. Today: **4 positions held overnight at the broker** (SimRalph-2, SimRalph-8, SimCT-MFFU-1, SimCT-Lucid-1); two of those copy-trade to live MFFU and Lucid funded accounts. They closed in profit by luck; next time they won't.

Two secondary issues surfaced too:
- **Audit script blind to today's session.** `BT_DATA_STALE` short-circuited every strategy because the parquet cache cutoff was 02:59 UTC and the combined-data fallback didn't help.
- **Audit's broker-side blind spot.** No live CrossTrade `/positions` check; no NT CSV cross-reference. The 4 orphans only surfaced because we manually queried CT during this audit.

This plan fixes both bugs at the root in `executor.py`, hardens the audit to detect both classes automatically, and adds an orphan-quarantine path so a failed flatten never silently re-becomes a clean state.

---

## Bug F-1: Discard, never assume, when CT shows no position after 60 s

### Files
- `engine/src/live/executor.py` — `_check_fills_crosstrade`, lines 1676–1701

### Current behavior (broken)
```
elapsed > 60s and no CT position
  → bars = md_feed.get_bars(strategy.instrument_id, limit=1)
  → approx_price = bars.iloc[-1]["Close"]
  → _update_order_fill(... fill_price=approx_price)
  → _record_fill(...)
  → _create_position(strategy, pending, approx_price)   ← PHANTOM
  → resolved.append(pending)
```
The CT API was already polled at line 1642 and returned no position. The only justification this code ever had was "maybe CT is lagging." 24 events today proves it's not lag — it's never-filled orders being immortalized as DB positions.

### Replacement
Mirror the V4.1.13 post-session gate (lines 1607–1638): re-check CT *one more time* and, if no position, mark the order `Discarded` in `live_orders` and drop it from `_pending_orders`. No `_create_position`. No phantom row.

```
elapsed > 60s
  → re-poll: ct_check = await self.ct_trader.get_positions(broker_account_name)
  → if any matching position:
        # rare but possible — late fill. Use real CT avg_price, not IBKR.
        log "ct_late_fill_detected"
        proceed with the same _update_order_fill / _create_position path as the
        normal in-window fill branch above (lines 1658–1674). Reuse the existing
        fill_price from ct.avg_price, NOT IBKR bar close.
    else:
        log "ct_fill_discarded: strategy_id=N instrument=I — no CT position after 60s"
        _mark_order_discarded(pending["order_db_id"])  # new helper
        resolved.append(pending)
```

### New helper: `_mark_order_discarded`
- Update `live_orders` row: `status = 'Discarded'`, `error_message = 'no_ct_fill_within_60s'`, `filled_at = NULL`.
- One sentence; modeled on `_update_order_fill` (lines 1377–1406) but flipped sense.
- Telemetry value: lets the dashboard / audit count discards as a first-class outcome.

### Why this is safe
- `_create_position` (lines 1431–1470) is the *only* writer of new `live_positions` rows on the entry path. Removing the phantom call removes the entire phantom-row vector for F-1.
- `_pending_orders` is in-memory; `resolved.append(...)` followed by the existing removal at line 1703–1705 is sufficient cleanup. No transaction left dangling.
- If CT really did fill late (rare), the LATE_FILL branch above still records it correctly.

---

## Bug F-2: Never write a phantom close on flatten failure

### Files
- `engine/src/live/executor.py` — `session_close_flattening`, lines 2310–2378
- `engine/src/live/executor.py` — `post_session_sweep_flattening`, lines 2497–2557
- `engine/src/live/executor.py` — `daily_loss_limit_unrealized_hit` flatten branch, lines 2289–2308 (same pattern, also needs guarding)

### Current behavior (broken)
After `flatten_success = False` is set at line 2355 (and 2539), control falls through to:
```
bars = md_feed.get_bars(strategy.instrument_id, limit=1)
exit_price = float(bars.iloc[-1]["Close"]) if not bars.empty else 0.0
if exit_price > 0:
    self._close_position(strategy, exit_price)   ← PHANTOM CLOSE
strategy.current_position = 0                    ← LIE TO STATE MACHINE
strategy._last_entry_bar_time = None
self._save_strategy_state(strategy)
```
This runs regardless of `flatten_success`. Result: DB `live_positions` row gets `closed_at` + `realized_pnl`; in-memory `current_position` becomes 0; the post-session sweep at line 2497–2557 sees nothing to do; the broker still holds the position; nobody knows until human intervention or next session.

### Replacement (apply identically in all three sites)
Wrap the close block in `if flatten_success:`. Add a `quarantine_orphan(strategy)` call when `flatten_success` is False.

```
if flatten_success:
    bars = self.md_feed.get_bars(strategy.instrument_id, limit=1)
    exit_price = float(bars.iloc[-1]["Close"]) if not bars.empty else 0.0
    if exit_price > 0:
        self._close_position(strategy, exit_price)
    strategy.current_position = 0
    strategy._last_entry_bar_time = None
    self._save_strategy_state(strategy)
else:
    self._quarantine_orphan(strategy, ct_instrument)
    # current_position stays non-zero, DB row stays open
    # post-session sweep + risk gate take over from here
```

### New helper: `_quarantine_orphan(strategy, instrument)`
Does four things (idempotent — safe to call repeatedly):

1. **Block new entries** via the existing risk manager: `self.risk.disable_strategy(strategy.id)` (already exists, line 111 of `risk.py`; returns `emergency_disabled` reason). Reuse the existing path — no new flag needed.
2. **Persist the quarantine** so executor restart preserves it. New column `live_strategies.orphan_quarantined_at TIMESTAMP NULL`. On startup, executor reads this column and re-calls `risk.disable_strategy(...)` for any non-null row. (Single migration: `engine/migrations/add_orphan_quarantine_column.sql`.)
3. **Throttle further flatten retries** so we don't spam CT every tick. Track `_last_quarantine_retry: dict[int, float]` keyed by strategy id; first retry at +60 s, then +5 min, then +15 min, then stop spamming logs (still keep alerting hourly).
4. **Telegram on each escalation tier** — first failure, +5 min, +15 min, +1 h. Reuse `_notify_flatten_failure` (lines 942–965) but extend the message with elapsed time and current broker-side state from `ct_trader.get_positions()`.

### Manual-clear path
Add CLI: `python -m src.live.clear_orphan --strategy-id N --confirm`. Verifies CT shows no position for that strategy's account+instrument; if confirmed flat, sets `orphan_quarantined_at = NULL`, closes the open `live_positions` row with `realized_pnl = NULL` + `notes = 'orphan_cleared_manually'`, and removes the strategy from `risk._disabled_strategies`. Refuses to run if CT still shows the position.

Dashboard surface (small): a banner on `/live/strategies` listing any quarantined strategies + a one-click "I cleared this manually, ack" button that POSTs to `/api/live/orphan/clear`. Out of scope for this plan if Jonathan wants to keep it CLI-only — flag for later.

---

## Bug F-1 + F-2 prevention: don't trust webhook `success:True` alone

Both bugs root-cause to the same wrong assumption: *the CrossTrade webhook returning `success:True` means an order will be filled / a flatten will close*. CrossTrade's webhook is fire-and-forget; success means "we accepted your message," not "NinjaTrader executed." The two fixes above each address the post-condition. No code change needed at the webhook layer itself, but worth noting in the V4.1 contract docstring near `place_bracket` and `flatten_position` in `engine/src/crosstrade/trading.py` so the next person to touch this doesn't reintroduce the assumption.

---

## Audit script v2 — catch both bug classes automatically

### Files
- `scripts/post_market_audit.py`

### Changes

**A. Preflight: live CT position check (CATCHES F-2 ORPHANS).** After loading DB live data (~line 517), call `CrossTradeClient.get_positions()` for each unique broker account. Any position present at CT but with `current_position == 0` in DB → emit a CRITICAL preflight finding listing account, instrument, qty, avg price, and the matching strategy. Block normal report generation; force the script to lead with the orphan section.

**B. Log scan: pick up `ct_fill_assumed` and `ct_fill_discarded` (CATCHES F-1).** Extend `parse_executor_logs` (lines 278–350) to count both event types. The new `ct_fill_discarded` counter validates that the F-1 fix is firing in production. The `ct_fill_assumed` counter must drop to 0 after V4.1.16 deploy — if it doesn't, the deploy didn't take.

**C. NT CSV ingestion (CATCHES BOTH).** Extension point: per-strategy loop at line 574 of `post_market_audit.py`. Auto-discover the latest `~/live/ninjatrader/backtests/NinjaTrader Grid YYYY-MM-DD HH-MM PM.csv` (or accept `--nt-csv PATH`). Use the parser pattern already proven in this audit (`/tmp/nt_parse.py`):
- Filter `Category == 'Execution'`, drop `SimRalph-Test`.
- For each Ralph `live_orders` row with `status='Filled'`, find a matching NT exec on the same account + base instrument within 30 s and 1.5 ticks. Unmatched Ralph fills → `F_BUG_PHANTOM_DB_FILL`.
- For each Ralph `live_positions` row with `closed_at`, find an NT exit execution. Unmatched → `F_BUG_PHANTOM_CLOSE`.
- For each NT exec on a Sim* account, find a Ralph `live_orders` or `live_positions.closed_at` within 60 s. Unmatched → `F_BUG_RACE_FILL_MISS` (the 2026-04-21 race-condition class).
- For SimCT-* accounts, mirror-check against the firm account (`APEX*`, `MFFUEVFLX*`, `TDFYSL*`, `LTE*`). Unmatched mirrors → `F_BUG_COPY_TRADE_BREAK`.

**D. Daily-bars preflight fix.** Replace the bogus `≥15 files` check (line 363–364) with: count unique `instrument_id` from active strategies (already loaded at line 498–501), warn if `daily_bar_count < unique_instrument_count`. With today's roster that's `≥6`, not `≥15`.

**E. Daily-bars-export trigger fix.** In `executor.py:_export_daily_bars` (lines 2577–2618), the trigger condition `all(s.current_position == 0 for s in self.strategies)` (line 2567) means a single orphan blocks the entire export — which is *exactly* what happens after F-2 fires. Fix: change the trigger to per-instrument. Loop instruments instead of all-or-nothing; export an instrument's parquet as soon as every strategy on that instrument is flat. Skip instruments with non-flat strategies (those are quarantined; will be exported next session). Keeps tomorrow's audit usable even when one instrument is stuck.

**F. Audit script: refuse stale-cache classification when daily_bars are present.** When `BT_DATA_STALE` would fire but `daily_bars/{date}_{symbol}.parquet` exists for the strategy's instrument, prefer it over the stitched cache for the day-of bars. This was the silent failure today: cache cutoff 02:59 UTC, but `daily_bars/20260422_*.parquet` had the full session — the script just didn't reach for it correctly. Audit `load_combined_data` (lines 30–68) and ensure when `cache.empty` or `cache.index[-1] < session_start`, the script treats `daily` as primary and emits a single warning, not 15 `BT_DATA_STALE` lines.

---

## CL JUN26 quote rejections (separate, lower priority)

5 `Failed to quote instrument CL JUN26` rejections on s56 today. Not a Ralph bug — CT/Apex side. Mitigation:
- Move the rejection-counter Telegram alert from the existing 10-per-day threshold down to **3 per strategy per hour** for `Failed to quote` errors specifically. Earlier signal we should pause the strategy.
- Don't auto-pause; CT quote feed is intermittent and self-recovers. Just alert.
- Lives in `executor.py` rejection handling — locate by searching `consecutive_failures` patterns. Out of scope for this plan if Jonathan wants to defer.

---

## Implementation order (deploy in this sequence)

1. **F-2 first** (orphan-quarantine path). Highest risk: leaves real broker exposure. The migration + executor change can ship the same evening.
2. **F-1 second** (discard phantom fills). Lower urgency — phantom rows pollute analytics but don't create broker risk.
3. **Audit v2 third** (preflight CT check + NT CSV + log counters). Validates that F-1 and F-2 actually deployed. CT-positions preflight is an early-warning system that runs every audit.
4. **Daily-bars per-instrument export fourth.** Decouples bar export from orphan state; small but high-value.

Each step is independently shippable.

---

## Critical files

| File | What changes |
|---|---|
| `engine/src/live/executor.py` | F-1 fix (lines 1676–1701), F-2 fix (lines 2310–2378, 2497–2557, 2289–2308), `_quarantine_orphan` helper, `_mark_order_discarded` helper, `_export_daily_bars` per-instrument trigger |
| `engine/src/live/risk.py` | No new methods needed — reuse existing `disable_strategy` / `_disabled_strategies` |
| `engine/migrations/add_orphan_quarantine_column.sql` | New: `ALTER TABLE live_strategies ADD COLUMN orphan_quarantined_at TIMESTAMP` |
| `engine/src/live/clear_orphan.py` | New CLI: `python -m src.live.clear_orphan --strategy-id N --confirm` |
| `scripts/post_market_audit.py` | Preflight CT check, NT CSV ingestion, log counters for `ct_fill_assumed`/`discarded`, daily-bars preflight fix |
| `engine/src/crosstrade/trading.py` | Docstring note on webhook-success semantics (no logic change) |

Tests that should be added (these don't exist today; add at minimum the F-1 and F-2 unit tests):
- `engine/tests/live/test_executor_phantom_fill.py` — assert `_check_fills_crosstrade` does NOT call `_create_position` when CT returns no positions after 60 s.
- `engine/tests/live/test_executor_orphan_quarantine.py` — assert flatten failure path: `current_position` stays non-zero, DB row stays open, `risk.disable_strategy` was called, `_close_position` was NOT called.

---

## Verification

End-to-end sanity, in order:

1. **F-2 unit test** (above) passes. Manual integration: stub `ct_trader.get_positions` to keep returning the position; trigger session close in a test harness; assert no `position_closed` log fires and Telegram alert fires.
2. **F-1 unit test** (above) passes. Manual integration: same harness, send a `place_bracket` that doesn't fill (return `success:True` then empty positions); assert no `live_positions` row written, order ends in `Discarded` status.
3. **Migration**: `psql -h localhost -U ralph -d ralph -f engine/migrations/add_orphan_quarantine_column.sql` on staging. Assert column exists, no data loss.
4. **Deploy executor** to VPS. Restart with `ssh dora 'echo "PASSWORD" | sudo -S systemctl restart ralph-live'`. Tail journal: `sudo journalctl -u ralph-live -f | grep -E 'ct_fill_assumed|ct_fill_discarded|quarantine|ORPHANED'`. Within first session, expect:
   - `ct_fill_assumed` count = 0 (the old code path is gone).
   - `ct_fill_discarded` count > 0 only if there's actual CT/NT divergence (occasional, expected).
   - No `flatten_failed_after_retries` followed by `position_closed` for the same strategy id.
5. **Run new audit** the same evening: `ssh dora "cd ~/live/ralph-trades-v3/engine && source .venv/bin/activate && python3 ../scripts/post_market_audit.py --run-backtests"`. Expect:
   - Preflight CT-positions section shows `0 orphans` (or, if any, leads the report).
   - `ct_fill_assumed` count = 0 in log section.
   - All 15 strategies classified into A/B/C/D/E (not all bucketed into G as today).
   - NT CSV cross-reference auto-runs and emits `0 phantom fills` for the day.
6. **Orphan drill**: in a sim test, manually leave a position open at NT (don't flatten); confirm executor logs `flatten_failed_after_retries` → `quarantine_orphan` → Telegram fires → strategy refuses new entries → next post-session sweep retries → manual `clear_orphan` CLI works after closing at NT.

Once steps 1–6 are green, V4.1.16 is shippable and the daily PostMarketCheck becomes self-validating instead of needing manual NT CSV cross-reference for every audit.
