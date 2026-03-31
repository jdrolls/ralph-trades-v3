---
task: Investigate why strategies 7/8/9 didn't trade yesterday
slug: 20260331-130000_investigate-missing-trades
effort: standard
phase: complete
progress: 8/8
mode: algorithm
started: 2026-03-31T13:00:00Z
updated: 2026-03-31T13:10:00Z
---

## Context

Jonathan asked why strategies 7 (Grid Scalp NG), 8 (Trend Crossover YM), and 9 (Trend MTF YM) never executed trades despite being enabled since 3/30.

### Root Cause
NinjaTrader sim accounts require open charts per instrument for market data. NG, YM, and MYM have no active data subscription in NinjaTrader.

### Risks
- Failure pause mechanism appears broken — 105 rejections with 0 pause activations
- Strategy 9 spammed ~12 webhooks per second during signal bursts

## Criteria

- [x] ISC-1: Strategy 7 signal generation verified
- [x] ISC-2: Strategy 8 signal generation verified
- [x] ISC-3: Strategy 9 signal generation verified
- [x] ISC-4: Rejection root cause identified
- [x] ISC-5: Failure pause mechanism analyzed
- [x] ISC-6: Strategy 8 no-signal cause identified
- [x] ISC-7: NinjaTrader data subscription confirmed as blocker
- [x] ISC-8: Fix path identified

## Decisions

- NinjaTrader needs open charts for: NG MAY26, YM JUN26, MYM JUN26
- Failure pause bug needs investigation (possible exception in _record_order swallowing the counter)

## Verification

- ISC-1: 77 signals generated, all rejected (confirmed via executor log)
- ISC-2: 0 signals generated (16/42 EMA crossover on 15m didn't fire)
- ISC-3: 28 signals generated, all rejected (confirmed via executor log)
- ISC-4: All rejections: "Market data unavailable for {instrument}" from NinjaTrader
- ISC-5: 0 failure_pause_activated entries despite 105 total rejections
- ISC-6: Trend Crossover 16/42 on 15m is slow-moving; no crossover in the data window
- ISC-7: Documented in CLAUDE.md gotcha #21
- ISC-8: Open charts in NinjaTrader + fix failure pause bug
