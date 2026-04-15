---
task: Audit live executor trades vs backtest fidelity for 2026-04-13
slug: 20260413-214600_live-vs-backtest-audit
effort: Extended
phase: complete
progress: 16/16
mode: algorithm
started: 2026-04-13T21:46:00Z
updated: 2026-04-13T22:15:00Z
---

## Context

Jonathan wants to verify that today's (2026-04-13) live executor trades match what the backtester would have produced for the same strategies on the same day's data. 79 trades executed across 30 strategies.

### Risks
- Parquet cache ends April 10 — had to concatenate cache + daily bar export for comparison
- Daily bar export missing last ~1 hour of session (ends ~15:00 ET vs 16:00 ET close)
- Risk gates suppress many signals, masking some divergences

## Criteria

- [x] ISC-1: All 34 enabled strategies identified with parameters
- [x] ISC-2: All 79 live positions from today cataloged with entry/exit times
- [x] ISC-3: Risk blocking patterns documented (which strategies were blocked and why)
- [x] ISC-4: Strategy 53 (orb CL Tradeify) rejection root cause identified
- [x] ISC-5: Emergency disabled strategy identified
- [x] ISC-6: Max drawdown circuit breaker strategy identified
- [x] ISC-7: Backtest run for all 34 strategies using combined cache + daily bar data
- [x] ISC-8: Signal count comparison (backtest vs live) for each tested strategy
- [x] ISC-9: Signal direction comparison (buy vs sell) for each tested strategy
- [x] ISC-10: Signal timing comparison for each tested strategy
- [x] ISC-11: Strategy 17 (trend_mtf CL) rapid entry/exit pattern explained
- [x] ISC-12: Session flatten behavior verified (all positions closed by 20:00 UTC)
- [x] ISC-13: Exit price computation accuracy assessed (computed vs actual)
- [x] ISC-14: Risk gate impact quantified (how many signals suppressed)
- [x] ISC-15: Root causes of any divergence documented
- [x] ISC-16: System improvement recommendations provided

## Decisions

- Used combined parquet cache + daily bar export for signal comparison
- Compared raw signal counts AND directions, not just trade counts
- Identified 4 distinct root causes of divergence

## Verification

All criteria verified via VPS execution and log analysis.
