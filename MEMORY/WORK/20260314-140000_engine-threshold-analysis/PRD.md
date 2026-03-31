---
task: Analyze V5 engine winner drought and threshold adjustment
slug: 20260314-140000_engine-threshold-analysis
effort: standard
phase: verify
progress: 8/8
mode: algorithm
started: 2026-03-14T14:00:00
updated: 2026-03-14T14:05:00
---

## Context

Jonathan asked to check engine status and whether V5 winner thresholds should be lowered. Engine has been running V5 scoring for ~45 hours with zero winners. The PA sustainability simulation is the bottleneck — best survival rate is 6.35% vs a 40% threshold (6.3x gap).

### Risks
- Lowering too aggressively produces winners that blow accounts in PA
- Keeping current thresholds means indefinite zero-winner drought
- Only MBT+trend_mtf has shown any PA viability — may indicate structural issue

## Criteria

- [x] ISC-1: Engine service status verified (running, healthy)
- [x] ISC-2: V5 run count and throughput measured
- [x] ISC-3: V5 winner count confirmed (zero)
- [x] ISC-4: Score distribution analyzed across all phases
- [x] ISC-5: Winner criteria thresholds identified in code
- [x] ISC-6: PA survival gap quantified (best vs threshold)
- [x] ISC-7: Near-miss analysis completed (which criteria block winners)
- [x] ISC-8: Threshold adjustment recommendation with rationale provided

## Decisions

- Investigation only — no code changes without Jonathan's approval

## Verification

- ISC-1: `systemctl --user status ralph-engine` → active (running) 1d 2h, 16 workers
- ISC-2: 30,698 V5 runs at 689/hour
- ISC-3: 0 V5 winners confirmed from DB query
- ISC-4: Max optimization_score=75.37, but all top runs have p2=0, p3=0
- ISC-5: Winner requires: passes_eval + survival>=0.40 + payouts>=1.0 + sharpe>=1.5
- ISC-6: Best survival=0.0635 (6.35%), threshold=0.40 — 6.3x gap
- ISC-7: 989 pass eval, only 20 have ANY nonzero PA, all on MBT
- ISC-8: Recommendation presented with 3 options
