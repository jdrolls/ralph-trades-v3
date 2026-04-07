---
task: Pre-market health check and test trades on SimRalph-5
slug: 20260407-130000_pre-market-health-check
effort: standard
phase: complete
progress: 8/8
mode: algorithm
started: 2026-04-07T13:00:00
updated: 2026-04-07T13:05:00
---

## Context

Pre-market systems verification before Sunday evening market open. Checked all live trading infrastructure (engine, executor, IBKR, CrossTrade) and ran test trades on SimRalph-5 for all instruments with active strategies (ES, NQ, NG).

### Risks
- NinjaTrader sim data subscriptions may not be active for all instruments
- NG data historically intermittent

## Criteria

- [x] ISC-1: Engine coordinator running with expected worker count
- [x] ISC-2: Live executor process running and heartbeating
- [x] ISC-3: IB Gateway Docker container up and healthy
- [x] ISC-4: CrossTrade webhook connectivity verified (200 OK)
- [x] ISC-5: MES test trade fills on SimRalph-5 account
- [x] ISC-6: MNQ test trade fills on SimRalph-5 account
- [x] ISC-7: NG test trade fills on SimRalph-5 account
- [x] ISC-8: All SimRalph-5 test positions flattened (0 open)

## Decisions

- Used MES/MNQ (micros) for ES/NQ test trades to minimize margin impact
- Sent market orders without brackets for simplicity (test connectivity, not strategy logic)
- Flattened immediately after fill verification

## Verification

- ISC-1: 1 coordinator + 10 workers visible via `ps aux` (memory-aware scaling active)
- ISC-2: Heartbeat logs every 30s with `strategies=4` — confirmed via `tail -30 live-executor.log`
- ISC-3: `docker ps` shows `ib-gateway Up 39 hours`
- ISC-4: Webhook returned `{"success": true}` for all 3 instruments
- ISC-5: MES filled Long 1 @ 6623.50, unrealized P&L +$5.00
- ISC-6: MNQ filled Long 1 @ 24217.25, unrealized P&L +$2.00
- ISC-7: NG filled Long 1 @ 2.844, unrealized P&L +$40.00
- ISC-8: REST API `/positions` shows 0 SimRalph-5 positions after flatten
