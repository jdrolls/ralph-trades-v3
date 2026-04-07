---
task: Investigate and fix low engine throughput from memory pressure
slug: 20260407-123100_engine-memory-pressure-investigation
effort: standard
phase: complete
progress: 8/8
mode: algorithm
started: 2026-04-07T12:31:00Z
updated: 2026-04-07T12:32:00Z
---

## Context

Health check reported only 8 runs in the last hour. Investigation reveals a **memory pressure restart loop**: the engine spawns 12 workers (5 eval + 3 PA + 4 refinement), memory immediately exceeds 80% of the 24GB budget, coordinator sheds workers, but memory stays too high. The entire engine restarts every ~2 minutes, spending most time on startup overhead instead of running backtests.

Throughput pattern over 6 hours:
- 07:00: 212 runs/hour (healthy)
- 08:00: 44 (declining)
- 09:00: 15
- 10:00: 5
- 11:00: 8
- 12:00: 2 (near-dead)

Logs show memory_pressure_shedding_worker events every 2 minutes with usage at 83-96% of 24GB budget.

### Risks
- Reducing workers too aggressively will lower peak throughput
- mode.json was set by auto_robustness — may get overwritten

## Criteria

- [x] ISC-1: Root cause of low throughput identified with log evidence
- [x] ISC-2: Memory usage pattern documented showing pressure loop
- [x] ISC-3: Worker count in mode.json identified as oversized for memory budget
- [x] ISC-4: mode.json updated to sustainable worker count
- [x] ISC-5: Engine restarted with new configuration
- [x] ISC-6: Memory usage self-stabilized at 13.1GB (54.6%) with auto-scaling
- [x] ISC-7: Run throughput recovering — 12 runs in 10 min (~72/hr)
- [x] ISC-8: Shed-respawn bug fixed — shedding persists to mode.json, headroom add-back also persists

## Decisions

- 12 workers too many for 24GB budget — each worker uses 2.5-4GB VmRSS (cgroup shows ~20.5GB total)
- Refinement workers (4) are the easiest to reduce since they were auto-added by `auto_robustness`

## Verification
