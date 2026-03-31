---
task: Fix worker crash on reallocation + smart refinement ordering
slug: 20260318-062000_fix-worker-crash-refinement-ordering
effort: standard
phase: complete
progress: 9/9
mode: algorithm
started: 2026-03-18T06:20:00Z
updated: 2026-03-18T06:20:00Z
---

## Context

Engine crashed overnight when Jonathan adjusted worker allocation via dashboard (mode.json). Root cause: `_adjust_workers` has a bug where newly spawned workers are immediately lost from tracking (fork bomb). Also, refinement ordering only sorts by apex_phase + apex_potential_score without cycling between eval and PA winners.

### Risks
- Fix must not break the existing scale-down path which works correctly
- Refinement cycling must use atomic SQL claim to prevent race conditions

## Criteria

- [x] ISC-1: `_adjust_workers` preserves newly spawned workers in worker list after scaling up
- [x] ISC-2: No orphaned processes when scaling from 0→N refinement workers
- [x] ISC-3: No orphaned processes when scaling from N→M (M>N) for any worker type
- [x] ISC-4: Scale-down path still terminates excess workers correctly
- [x] ISC-5: Refinement claim query cycles between eval and PA winner modes
- [x] ISC-6: Within each mode, refinement orders by best score descending
- [x] ISC-7: Eval winners ordered by apex_pass_rate (eval score)
- [x] ISC-8: PA winners ordered by apex_potential_score (dollar EV)
- [x] ISC-9: Engine restarts successfully with 17 processes after fix deployed

## Decisions

## Verification
