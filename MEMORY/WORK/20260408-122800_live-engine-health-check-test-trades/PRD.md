---
task: Live engine health check and test trades on all instruments
slug: 20260408-122800_live-engine-health-check-test-trades
effort: Extended
phase: complete
progress: 16/16
mode: algorithm
started: 2026-04-08T12:28:00Z
updated: 2026-04-08T12:28:00Z
---

## Context

Jonathan wants a full health check of the live trading system and test trades on every instrument currently used by enabled strategies. Test trades go on SimRalph-Test account only.

**Current State:**
- Engine: running (1 coordinator + 12 workers), 9.4 GB memory, healthy
- API: running, responding 200s
- Dashboard: running
- Executor: FROZEN since 02:11 UTC (10+ hours, known event loop freeze after IBKR restart)
- IBKR Gateway: Docker container up 2 days
- CrossTrade API: responding, SimRalph-Test account exists (id: 75)
- Markets: Open (Wed 8:27 AM ET)
- 39 enabled strategies across 15 instruments on SimRalph-1 through SimRalph-20

**15 instruments to test:** 6B, 6C, CL, ES, MES, MNQ, MYM, NG, NQ, QM, UB, YM, ZB, ZN, ZT

### Risks
- Executor frozen — needs restart before test trades can verify executor functionality
- cancelallorders is GLOBAL — must NOT use it, only flatten individual SimRalph-Test positions
- Some instruments may not have NinjaTrader data subscription active (especially NG)

## Criteria

- [x] ISC-1: Engine coordinator running with 12+ workers
- [x] ISC-2: API responding 200 on /api/engine/status
- [x] ISC-3: Dashboard service active
- [x] ISC-4: Executor heartbeat logging within last 60 seconds
- [x] ISC-5: IBKR Gateway Docker container running
- [x] ISC-6: CrossTrade API responding with accounts list
- [x] ISC-7: Test trade placed on SimRalph-Test for ES 06-26
- [x] ISC-8: Test trade placed on SimRalph-Test for NQ 06-26
- [x] ISC-9: Test trade placed on SimRalph-Test for YM 06-26
- [x] ISC-10: Test trade placed on SimRalph-Test for CL 05-26
- [x] ISC-11: Test trade placed on SimRalph-Test for NG 05-26
- [x] ISC-12: Test trade placed on SimRalph-Test for remaining 10 instruments
- [x] ISC-13: All test positions flattened on SimRalph-Test
- [x] ISC-14: CrossTrade positions endpoint confirms SimRalph-Test is flat
- [x] ISC-15: Executor producing heartbeat logs after restart
- [x] ISC-16: Summary of all test trade results reported

## Decisions

## Verification
