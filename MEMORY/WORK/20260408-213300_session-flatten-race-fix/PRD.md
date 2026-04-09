---
task: Fix session flatten race condition + flatten orphaned positions
slug: 20260408-213300_session-flatten-race-fix
effort: standard
phase: complete
progress: 8/8
mode: algorithm
started: 2026-04-08T21:33:00
updated: 2026-04-08T21:33:00
---

## Context

Session flatten at 15:59 ET iterates all 39 strategies sequentially. Each flatten takes ~3s (send + 3s wait + verify). With 14 strategies needing flattening, the loop took 47 seconds (19:59:11 to 19:59:58 UTC). Strategies 45, 46, 48 were reached AFTER 16:00 ET, when `is_active()` and `should_flatten()` both return False due to strict `< end_time` comparison. Result: 3 orphaned Long positions on SimRalph-18/19.

Root cause: flatten decision is re-evaluated per-strategy using wall clock, not snapshot. The 1-minute flatten window (15:59-16:00) is too narrow when many strategies need flattening.

### Risks
- Manual flatten may fail if NinjaTrader data subscription is down for NG
- DB state must be updated after manual flatten
- Fix must handle edge case: strategy enters position DURING flatten loop

## Criteria

- [x] ISC-1: Strategy 45 (Solar Falcon) position flattened in NinjaTrader
- [x] ISC-2: Strategy 46 (Phantom Knight) position flattened in NinjaTrader
- [x] ISC-3: Strategy 48 (Shadow Knight) position flattened in NinjaTrader
- [x] ISC-4: DB current_position=0 for strategies 45, 46, 48
- [x] ISC-5: Flatten loop snapshots strategies-to-flatten before iterating
- [x] ISC-6: Post-session sweep catches positions missed by timed flatten
- [x] ISC-7: Fix deployed to VPS and executor restarted
- [x] ISC-8: Executor log confirms new flatten logic active

## Decisions

## Verification
