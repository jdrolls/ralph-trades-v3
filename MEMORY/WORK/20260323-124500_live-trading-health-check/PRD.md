---
task: Verify live trading system health and readiness
slug: 20260323-124500_live-trading-health-check
effort: standard
phase: complete
progress: 6/8
mode: algorithm
started: 2026-03-23T12:45:00
updated: 2026-03-23T12:48:00
---

## Context

Jonathan enabled a live strategy (Golden Eagle — trend_mtf on ES, id=5) this morning and wants to confirm the full pipeline is healthy for when trades trigger.

### Risks
- Executor service is dead (last log entry March 18) — no trades will execute
- System-level service requires sudo to restart, can't do remotely without password

## Criteria

- [x] ISC-1: Engine service running with expected worker count
- [x] ISC-2: API service running and responding to requests
- [x] ISC-3: Dashboard service running
- [x] ISC-4: IB Gateway Docker container running and healthy
- [x] ISC-5: Golden Eagle strategy is_enabled=true in live_strategies
- [ ] ISC-6: Live executor process is running and polling for signals
- [x] ISC-7: Tradovate API auth working (recent successful HTTP calls in log)
- [ ] ISC-8: Contract size of 0.5 validated as intentional (can't trade half a futures contract)

## Decisions

- Executor is a system-level service requiring sudo — Jonathan must restart it manually on VPS

## Verification

- ISC-1: ralph-engine active (running) since Mar 18, 17 processes (1 coordinator + 16 workers) confirmed
- ISC-2: ralph-api active (running) since Mar 17, log shows GET /api/live/status requests today
- ISC-3: ralph-dashboard confirmed running (part of systemctl --user output)
- ISC-4: ib-gateway Docker container Up 4 hours
- ISC-5: DB query confirms id=5 Golden Eagle is_enabled=true
- ISC-6: FAILED — no executor process found via `ps aux`, log stops at 2026-03-18 12:35 UTC
- ISC-7: Last Tradovate API calls were 200 OK on March 18 (before executor died)
- ISC-8: UNVERIFIED — contract_size=0.5 may be intentional or a config issue
