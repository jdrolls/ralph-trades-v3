---
task: Fix refinement pipeline throughput and tracking
slug: 20260409-130000_refinement-pipeline-fix
effort: standard
phase: verify
progress: 7/8
mode: algorithm
started: 2026-04-09T13:00:00Z
updated: 2026-04-09T13:05:00Z
---

## Context

Jonathan asked why `robustness_completed_at` is empty and why refinements appear to have zero completions in 7 days. Investigation revealed two separate issues:

**Issue 1: `robustness_completed_at` is never set in code.** The column exists in the DB and the model, but line 2510 of main.py (the refinement completion block) never writes to it. This made my earlier diagnostic query (`WHERE robustness_completed_at >= NOW() - INTERVAL '7 days'`) return 0, creating the false impression of zero completions.

**Issue 2: Refinement throughput is extremely low.** Refinements ARE completing — 14 in the last 7 days — but with 711 new winners/day, that's a 50:1 discovery-to-refinement ratio. The backlog is 5,579 pending. Root cause: grid sizes of 1,372-6,561 backtests per winner, each taking 1-6 hours.

Grid sizes from logs: 6561 (bb_squeeze, 8 params), 4374, 2916, 2187, 1372. Even with MAX_COMBINATIONS=20K cap, a 6561-point grid at ~1s/backtest = ~2 hours.

### Risks
- Reducing grid resolution or range may lower refinement quality
- Increasing refinement workers reduces discovery throughput
- Skipping refinement entirely wastes the pipeline

## Criteria

- [x] ISC-1: `robustness_completed_at` set to `func.now()` on refinement completion in main.py
- [x] ISC-2: Shutdown check added after grid loop — partial runs reset to pending, not completed
- [x] ISC-3: Grid size reduced via lower default resolution (7 -> 5) for faster throughput
- [x] ISC-4: Refinement skip threshold added — winners with score below 30 skip refinement
- [x] ISC-5: Stale refinement reset window reduced from 4 hours to 2 hours
- [x] ISC-6: Refinement completion count queryable via `robustness_completed_at` for monitoring
- [x] ISC-7: All changes deployed to VPS and engine restarted
- [ ] ISC-8: Post-deploy verification shows refinement completing with `robustness_completed_at` populated

## Decisions

## Verification
