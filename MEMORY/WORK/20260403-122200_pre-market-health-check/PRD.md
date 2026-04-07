---
task: Pre-market live trading systems health check
slug: 20260403-122200_pre-market-health-check
effort: standard
phase: complete
progress: 8/8
mode: algorithm
started: 2026-04-03T12:22:00Z
updated: 2026-04-03T12:25:00Z
---

## Context

Jonathan asked for a pre-market health check with 1.5 hours until market open (~9:30 AM ET equity session). Need to verify all live trading systems are operational across 4 enabled strategies trading 3 instruments (ES, NG, YM).

### Risks
- IBKR daily restart at 09:00 UTC could leave data feed broken
- CrossTrade API connectivity required for order execution
- NinjaTrader sim data subscriptions can drop (especially NG)

## Criteria

- [x] ISC-1: Engine running with 17 processes (1 coordinator + 16 workers)
- [x] ISC-2: Live executor heartbeat active every 30 seconds
- [x] ISC-3: IB Gateway Docker container running and healthy
- [x] ISC-4: IBKR bars loaded for all 3 instruments (ES, NG, YM) after daily restart
- [x] ISC-5: CrossTrade API responding with valid account data
- [x] ISC-6: All 4 enabled strategies registered in executor
- [x] ISC-7: API (port 4000) serving live strategy data
- [x] ISC-8: No critical errors in executor logs since last IBKR reconnect

## Decisions

- IBKR "Read-Only mode" warnings at 09:02 UTC are transient during daily restart — normal behavior, resolved in seconds
- CrossTrade health checked via /api/positions and /api/accounts — both responding

## Verification

- ISC-1: `ps aux | grep coordinator | wc -l` = 17
- ISC-2: Heartbeat logs show consistent 30s intervals through 12:21 UTC
- ISC-3: Docker shows `ib-gateway` up 3 hours
- ISC-4: `ibkr_bars_loaded` at 09:02 UTC: YM=2000, ES=2000, NG=2000 bars each
- ISC-5: CrossTrade /api/accounts returns all SimRalph accounts enabled; /api/positions returns successfully
- ISC-6: Heartbeat shows `strategies=4`; DB confirms 4 enabled strategies
- ISC-7: `/api/live/strategies` returns full JSON with all strategy details
- ISC-8: Last errors were IBKR reconnect at 09:02 UTC — all resolved, followed by successful data load
