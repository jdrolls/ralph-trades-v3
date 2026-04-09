---
task: Investigate executor freeze, harden heartbeat, audit missed trades
slug: 20260408-124000_executor-freeze-hardening
effort: Extended
phase: complete
progress: 18/18
mode: algorithm
started: 2026-04-08T12:40:00Z
updated: 2026-04-08T12:40:00Z
---

## Context

Executor froze at 02:11 UTC on 2026-04-08 despite V4.1.1 heartbeat fix. Process alive but no log output for 10+ hours. The heartbeat is NOT independent — it runs inside the main loop, so if the main loop hangs, the heartbeat hangs too.

Root cause analysis:
1. The heartbeat (line 1657) runs INSIDE the main `while self.running` loop — it's not a separate asyncio task
2. If ANY step in the main loop blocks indefinitely, the heartbeat never fires
3. Possible blocking points: synchronous DB calls (`with get_db()`) in `_close_position`, `_save_strategy_state`, `_compute_bracket_exit_price` all run synchronous SQLAlchemy in the async event loop
4. `_check_fills_crosstrade` makes sequential HTTP requests for each strategy with a position — rate-limited to 1/s, could take 30-40s+ per iteration
5. No watchdog — if main loop hangs, nothing detects or recovers from it

Fix: Make heartbeat an independent asyncio task that acts as a watchdog. If main loop hasn't iterated in N minutes, log the stall and exit the process (systemd restarts).

### Risks
- Changing the loop structure could introduce new bugs
- Must not break existing fill detection or session flatten logic

## Criteria

- [x] ISC-1: Heartbeat runs as independent asyncio task, not inside main loop
- [x] ISC-2: Watchdog detects main loop stall (no iteration in 5 minutes)
- [x] ISC-3: Watchdog triggers process exit on stall (systemd restarts)
- [x] ISC-4: Watchdog logs diagnostic info before exit (last iteration time, strategies count)
- [x] ISC-5: Main loop updates a shared monotonic timestamp each iteration
- [x] ISC-6: Heartbeat task continues logging every 30s regardless of main loop state
- [x] ISC-7: IBKR bar touch still happens in heartbeat (keeps event loop responsive)
- [x] ISC-8: No changes to fill detection or session flatten logic
- [x] ISC-9: asyncio.wait_for timeout on _check_fills call (prevents infinite hang)
- [x] ISC-10: asyncio.wait_for timeout on generate_signal call (prevents infinite hang)
- [x] ISC-11: asyncio.wait_for timeout on _maybe_reload_strategies call
- [x] ISC-12: Strategy session windows checked for 02:11-12:33 UTC coverage
- [x] ISC-13: Report which strategies (if any) could have generated signals during freeze
- [x] ISC-14: Code deployed to VPS via rsync
- [x] ISC-15: Executor restarted with new code
- [x] ISC-16: Heartbeat confirmed running independently in logs
- [x] ISC-17: Watchdog logic verified in logs (main loop iteration timestamp updating)
- [x] ISC-18: No regressions — executor still heartbeating with 39 strategies after deploy

## Decisions

## Verification
