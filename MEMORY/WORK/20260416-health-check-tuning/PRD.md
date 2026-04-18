---
task: Fix health check frequency and remove stale strategy alert
slug: 20260416-health-check-tuning
effort: Standard
phase: complete
progress: 8/8
mode: ALGORITHM
started: 2026-04-16T20:31:00Z
updated: 2026-04-16T20:31:00Z
---

## Context

Jonathan wants two changes to the live trading health check system:

1. Remove the "strategies with trades >5 days ago (may be stuck)" alert - it's noisy and not useful
2. Reduce check frequency from every 30 min Mon-Fri to only a couple times outside market hours

The health check runs from VPS crontab. The script is `scripts/live-trading-check.sh`.
Market hours are 9:30 AM - 4:30 PM ET. Outside = pre-market and post-market windows.

### Risks
- VPS crontab change requires SSH - must verify the edit took effect
- Script change must not break other checks in the same block

## Criteria

- [ ] ISC-1: Stale strategy check block removed from live-trading-check.sh lines 254-274
- [ ] ISC-2: No other check is accidentally removed alongside the stale block
- [ ] ISC-3: Script still compiles (bash -n syntax check passes)
- [ ] ISC-4: VPS crontab every-30-min Mon-Fri line removed
- [ ] ISC-5: VPS crontab Sunday 1,31 * line removed
- [ ] ISC-6: VPS crontab has pre-market check (12:30 UTC Mon-Fri)
- [ ] ISC-7: VPS crontab has post-market check (22:00 UTC Mon-Fri)
- [ ] ISC-8: VPS crontab morning --report (13:00 UTC Mon-Fri) retained

## Decisions

## Verification
