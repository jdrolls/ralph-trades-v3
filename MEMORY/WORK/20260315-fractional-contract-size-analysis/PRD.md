---
task: Analyze fractional contract size search strategy for optimization issues
slug: 20260315-fractional-contract-size-analysis
effort: extended
phase: complete
progress: 16/16
mode: algorithm
started: 2026-03-15T12:00:00
updated: 2026-03-15T12:00:00
---

## Context

Jonathan suspects the engine is wasting compute and corrupting Thompson Sampling / Bayesian optimization by searching both regular instruments with fractional contract sizes AND their micro equivalents as separate instruments. For example, NQ.v.0 at 0.2 contracts (= 2 MNQ) is essentially the same trade as MNQ.v.0 at 2.0 contracts, but they get separate bandit weights and optimizer states.

Key question: is fractional search only in refinement or also in main discovery loop? And is this the optimal approach?

### Risks
- Doubling compute on overlapping search space
- Thompson Sampling treating NQ and MNQ as independent when they share price action
- Bayesian optimizer learning the same parameter space twice
- Winners on NQ-fractional and MNQ-full not reinforcing each other

## Criteria

- [x] ISC-1: Both regular (NQ.v.0) and micros (MNQ.v.0) are active instruments
- [x] ISC-2: Fractional contract sizes explored in MAIN discovery loop via Bayesian
- [x] ISC-3: Refinement does NOT vary contract_size — stays at winner value
- [x] ISC-4: Micros have separate bandit weights — zero sharing at instrument level
- [x] ISC-5: NQ@0.2 = 2 MNQ@1.0 — identical exposure, fee, and trade
- [x] ISC-6: Thompson Sampling shares only 30% strategy-level prior, not instrument
- [x] ISC-7: Bayesian optimizer has fully separate state per (strategy, instrument, regime)
- [x] ISC-8: Non-micro instruments correctly get only [1.0, 2.0] — no false fractions
- [x] ISC-9: BONUS: contract_size has ZERO effect on optimization score (backtest at 1.0, eval at 1.0)
- [x] ISC-9: BONUS: contract_size has ZERO effect on optimization score (backtest at 1.0, eval at 1.0)
- [x] ISC-10: First-principles: contract_size is position sizing, not signal discovery
- [x] ISC-11: Red-team current: wasted compute, noisy Bayesian, diluted TS
- [x] ISC-12: Red-team Option A: best risk/reward, simple migration
- [x] ISC-13: Red-team Option B: worse — breaks strategy parameterization
- [x] ISC-14: Red-team Options C/D: C over-engineered, D loses sizing info
- [x] ISC-15: Recommended: Option A + remove contract_size from Bayesian
- [x] ISC-16: Migration: merge MNQ bandit weights into NQ, remap MNQ winners

## Decisions

## Verification
