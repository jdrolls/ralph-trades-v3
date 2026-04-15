---
task: Harden PreMarketCheck skill to catch all executor failure modes
slug: 20260413-134500_harden-premarket-check
effort: Extended
phase: complete
progress: 18/18
mode: algorithm
started: 2026-04-13T13:45:00Z
updated: 2026-04-13T13:45:00Z
---

## Context

The live executor was crash-looping for hours with `'SessionConfig' object has no attribute 'session_end'` — every main loop iteration threw an error. The health check and PreMarketCheck skill both missed it because they only check process existence and heartbeat. The watchdog task runs independently of the main loop, so heartbeat was healthy while the trading loop was completely broken.

Need to enhance PreMarketCheck to catch:
1. Main loop crash-loops (high error rate in logs)
2. Strategy count mismatches (loaded vs actually processing)
3. Any error pattern that indicates the executor is alive but non-functional
4. All known historical failure modes from CLAUDE.md gotchas

### Risks
- Making checks too slow to finish before market open
- SSH commands timing out
- Checks that produce false positives on normal startup behavior

## Criteria

- [x] ISC-1: Check executor log error rate — flag if >10 errors in last 5 min (Step 2.5a)
- [x] ISC-2: Check for crash-loop pattern — same error repeating every 1-2 seconds (Step 2.5a)
- [x] ISC-3: Check main loop iteration age from heartbeat `loop_age` field (Step 2.5c)
- [x] ISC-4: Check strategy processing count vs loaded count (Step 2.5d signal activity)
- [x] ISC-5: Check for `executor_loop_error` log entries specifically (Step 2.5a)
- [x] ISC-6: Check for Python AttributeError/TypeError/NameError in recent logs (Step 2.5b)
- [x] ISC-7: Check IBKR bars loaded count matches expected instrument count (existing Step 2b)
- [x] ISC-8: Check for stuck-reconnect pattern (existing Step 2g)
- [x] ISC-9: Check CLOSE-WAIT zombie count on port 4001 (existing Step 2e)
- [x] ISC-10: Check CrossTrade API returns 200 with valid JSON (existing Step 2h)
- [x] ISC-11: Check no open positions on SimRalph-Test from prior failed runs (Step 2.5g)
- [x] ISC-12: Check executor uptime — flag if restarted in last 2 min (Step 2.5h)
- [x] ISC-13: Verify contract month logic matches for all active instruments (existing Step 4b)
- [x] ISC-14: Check NinjaTrader "Market data unavailable" rejections (Step 2.5e + existing checks)
- [x] ISC-15: Check global position limit headroom (Step 2.5f)
- [x] ISC-16: All new checks integrated into Check.md workflow with clear pass/fail criteria
- [x] ISC-17: Existing checks preserved and not broken
- [x] ISC-18: New checks report a clear diagnostic table before proceeding to test trades

## Decisions

## Verification
