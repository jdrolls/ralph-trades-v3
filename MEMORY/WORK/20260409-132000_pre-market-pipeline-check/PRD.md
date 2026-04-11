---
task: Pre-market live executor pipeline check and test trades
slug: 20260409-132000_pre-market-pipeline-check
effort: standard
phase: complete
progress: 10/10
mode: algorithm
started: 2026-04-09T13:20:00
updated: 2026-04-09T13:20:00
---

## Context

Markets open in 10 minutes. Jonathan needs full pipeline verification: services up, IBKR data flowing, CrossTrade executing, and test trades on all 15 actively traded instruments via SimRalph-Test.

### Risks
- NinjaTrader may not have data subscriptions active for all instruments on SimRalph-Test
- NG is prone to dropping data subscription
- Test trades must be flattened immediately to avoid interfering with live session

## Criteria

- [x] ISC-1: ralph-live executor process running with healthy heartbeat
- [x] ISC-2: IBKR Gateway Docker container up and port 4001 listening
- [x] ISC-3: CrossTrade API responding with all accounts enabled
- [x] ISC-4: Test trade executes and fills on ES 06-26 via SimRalph-Test
- [x] ISC-5: Test trade executes and fills on NQ 06-26 via SimRalph-Test
- [x] ISC-6: Test trade executes and fills on YM 06-26 via SimRalph-Test
- [x] ISC-7: Test trade executes and fills on CL 05-26 via SimRalph-Test
- [x] ISC-8: Test trade executes and fills on NG 05-26 via SimRalph-Test
- [x] ISC-9: Test trades execute on remaining 10 instruments (MES, MNQ, MYM, QM, UB, ZB, ZN, ZT, 6B, 6C)
- [x] ISC-10: All test positions flattened on SimRalph-Test after verification
- [x] ISC-A1: No trades placed on production SimRalph-1 through SimRalph-20

## Decisions

## Verification
