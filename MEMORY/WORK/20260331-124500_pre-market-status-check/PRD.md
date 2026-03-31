---
task: Pre-market status check for NY open
slug: 20260331-124500_pre-market-status-check
effort: standard
phase: complete
progress: 8/8
mode: algorithm
started: 2026-03-31T12:45:00Z
updated: 2026-03-31T12:50:00Z
---

## Context

Jonathan asked to check backtesting engine status, live executor status, and validate readiness for NY market open (9:30 AM ET). Current VPS time: 8:44 AM ET — 46 minutes before open.

### Risks
- IBKR "Read-Only mode" warning on reconnect — benign for data-only usage
- No trade signals generated today — normal, strategies waiting for entry conditions

## Criteria

- [x] ISC-1: Engine service running with 16 workers
- [x] ISC-2: Engine throughput healthy (runs in last hour)
- [x] ISC-3: Live executor process running and responsive
- [x] ISC-4: IB Gateway connected and loading bars
- [x] ISC-5: IBKR bars loaded for all 3 instruments (ES, NG, YM)
- [x] ISC-6: CrossTrade API accessible and authenticated
- [x] ISC-7: All 4 enabled strategies loaded and flat
- [x] ISC-8: API and dashboard services running

## Decisions

No action needed — all systems operational.

## Verification

- ISC-1: `systemctl --user status ralph-engine` → active since Mar 27, 16 workers + 1 coordinator
- ISC-2: 98 runs in last hour, 2,319 in last 24h (308,925 total)
- ISC-3: PID 859034, uptime 18h, 0.8% CPU, 300MB RSS — healthy
- ISC-4: IBKR reconnected at 09:01 UTC, server_version=178, farm connections OK
- ISC-5: ES.v.0 (2000 bars), NG.v.0 (2000 bars), YM.v.0 (2000 bars) loaded
- ISC-6: `curl` with Bearer auth → `{"positions": [], "count": 0, "success": true}`
- ISC-7: 4 strategies enabled, all current_position=0
- ISC-8: ralph-api active since Mar 29, ralph-dashboard active since Mar 29
