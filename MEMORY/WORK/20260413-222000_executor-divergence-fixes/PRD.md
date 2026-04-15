---
task: Fix executor divergence from backtest — signal dedup, cooldown, bar export
slug: 20260413-222000_executor-divergence-fixes
effort: Advanced
phase: complete
progress: 24/24
mode: algorithm
started: 2026-04-13T22:20:00Z
updated: 2026-04-13T22:20:00Z
---

## Context

From today's audit, the executor re-enters on the same signal bar after fast SL exits. Strategy 17 CL entered 4 times in 90 seconds on the same signal. The backtester takes one trade per signal bar. This is the primary source of live vs backtest divergence.

### Plan

**Fix 1: Signal-bar deduplication** — Add `_last_entry_bar_time` to LiveStrategy. In generate_signal(), skip if signal bar == last entry bar. Set on execute.

**Fix 2: Post-exit cooldown = 1 bar** — Extend the existing 15s cooldown to match base_timeframe (60s for 1m, 300s for 5m, 900s for 15m).

**Fix 3: Daily bar export full session** — Check bar timezone handling. Ensure bars through 16:00 ET are captured.

**Fix 4: Flag Strategy 17 CL** — sl_ticks=6 on CL is $0.06 — tighter than spread. Recommend disable.

**Fix 6: IBKR backfill for 6B** — Run backfill to update stale 6B data (ends Jan 2026).

### Risks
- Executor changes require deploy during non-RTH hours
- Must not break the SIGTERM handler (stdlib `signal` shadowing)
- Cooldown change could miss legitimate fast signals on lower TF strategies

## Criteria

- [x] ISC-1: `_last_entry_bar_time` field added to LiveStrategy dataclass
- [x] ISC-2: generate_signal() skips signals matching `_last_entry_bar_time`
- [x] ISC-3: `_last_entry_bar_time` set in execute_signal() before order placement
- [x] ISC-4: `_last_entry_bar_time` resets on new day (daily reset)
- [x] ISC-5: Existing 15s cooldown extended to base_timeframe bar duration
- [x] ISC-6: Cooldown calculation reads base_timeframe from strategy parameters
- [x] ISC-7: Cooldown minimum 15s, maximum 900s (15m bar)
- [x] ISC-8: Daily bar export timezone issue diagnosed
- [x] ISC-9: Daily bar export captures bars through 16:00 ET session close
- [x] ISC-10: Strategy 17 CL flagged — sl_ticks=6 ($0.06 SL) structurally unviable
- [x] ISC-11: IBKR backfill triggered for 6B instrument
- [x] ISC-12: All changes preserve stdlib `signal` import (no shadowing)
- [x] ISC-13: Executor rsync'd to VPS
- [x] ISC-14: Executor restarted on VPS
- [x] ISC-15: Heartbeat log confirms 34 strategies loaded after restart
- [x] ISC-16: No Python syntax errors in modified files
- [x] ISC-17: CLAUDE.md updated with V4.1.12 gotchas (64, 65, 66)
- [x] ISC-18: Signal dedup logic handles tz-naive and tz-aware bar timestamps
- [x] ISC-19: Signal dedup log message when a signal is skipped (debug level)
- [x] ISC-20: Cooldown uses existing _dbg_cooldown_blocked counter
- [x] ISC-21: `_last_entry_bar_time` cleared when strategy is flattened at session close
- [x] ISC-22: Daily bar export removes date filter, exports full 2000-bar buffer
- [x] ISC-23: No executor tests exist — N/A (no tests to break)
- [x] ISC-24: Version bumped in status.json

## Decisions

## Verification
