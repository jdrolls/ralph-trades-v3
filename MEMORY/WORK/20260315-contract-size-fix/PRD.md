---
task: Fix contract_size optimization — wire sizing to scoring, remove micro instrument duplication
slug: 20260315-contract-size-fix
effort: advanced
phase: complete
progress: 23/28
mode: algorithm
started: 2026-03-15T12:30:00
updated: 2026-03-15T12:30:00
---

## Context

The Bayesian optimizer explores `contract_size` as a hyperparameter [0.1, 0.2, 0.5, 1.0, 2.0], but the value never reaches the scoring function — `evaluate_strategy_v5()` hardcodes `base_contracts=1.0` and trades aren't scaled. The optimizer is blind to the effect of its own sizing decisions.

Additionally, both regular instruments (NQ.v.0) and their micro equivalents (MNQ.v.0) are in the active instrument list. Since they have identical price action, this wastes ~24% of search compute and dilutes Thompson Sampling / Bayesian learning.

### Root Cause
- `main.py:1862` — `base_contracts=1.0` hardcoded, ignoring `params["contract_size"]`
- `main.py:1856` — trades_df not scaled by contract_size before evaluation
- `config.py:246-262` — micro instruments active alongside their parents

### What This Fix Does
1. Wire `contract_size` from Bayesian params through to `evaluate_strategy_v5()`
2. Scale trades P&L by contract_size before Apex evaluation
3. Remove micro instruments from active search (NQ at 0.2 = MNQ at 2.0, same trade)
4. Merge micro bandit weights/winners into parent instruments
5. Truncate optimizer_state to reset with corrected scoring

### What This Fix Does NOT Do
- Does not remove `contract_size` from the Bayesian search — it stays as a meaningful parameter
- Does not change the live executor translation logic (NQ 0.2 → 2 MNQ still works)
- Does not change the fee calculation functions (already correct)
- Does not touch refinement (contract_size stays fixed at winner's value)

### Risks
- Existing winners were scored without contract_size affecting score — new scores will differ
- Truncating optimizer_state loses accumulated Bayesian priors (known operation, recovers in ~24h)
- Merging micro bandit weights may over-count trials if NQ and MNQ had overlapping strategy/regime combos
- PA scoring will change behavior: smaller contract_size = more scaling headroom = potentially higher PA scores

### Plan

#### Phase 1: Wire contract_size to scoring (engine/src/main.py)
- Extract `contract_size` from `params` before calling `evaluate_strategy_v5()`
- Call `scale_trades_for_contract_size()` on trades_df when contract_size != 1.0
- Pass actual `contract_size` as `base_contracts` to `evaluate_strategy_v5()`

#### Phase 2: Remove micro instruments (DB migration)
- SQL migration script to:
  - Merge MNQ bandit_weights into NQ (add alpha/beta/trials/wins)
  - Remap MNQ winners to NQ with adjusted contract_size (MNQ cs * 0.1)
  - Remap MNQ runs to NQ (for historical tracking)
  - Deactivate micro instruments (MNQ, MES, MYM, M2K, MCL, MNG)
  - Truncate optimizer_state (clean reset with corrected scoring)

#### Phase 3: Config cleanup (engine/src/config.py)
- Remove micro instruments from `HAS_MINI_INSTRUMENTS` consideration for search
- Keep `MINI_INSTRUMENT_MAP` intact (still needed by live executor for NQ→MNQ translation)
- Keep `calculate_fee_for_contract_size()` intact (correctly handles micro fees for fractional sizes)

#### Phase 4: Deploy
- rsync engine/ to VPS (exclude .env)
- Run migration SQL
- Restart ralph-engine (systemctl --user)
- NO dashboard or API changes needed

## Criteria

### Phase 1: Wire contract_size to scoring
- [x] ISC-1: `params["contract_size"]` extracted before `evaluate_strategy_v5()` call
- [x] ISC-2: `scale_trades_for_contract_size()` called when contract_size != 1.0
- [x] ISC-3: Scaled trades_df passed to `evaluate_strategy_v5()`
- [x] ISC-4: `base_contracts` parameter receives actual contract_size value
- [x] ISC-5: contract_size=1.0 path unchanged (no scaling, base_contracts=1.0)
- [x] ISC-6: contract_size=0.2 on NQ produces different PA score than contract_size=1.0
- [x] ISC-7: Eval scoring also reflects contract_size impact (drawdown scales with size)

### Phase 2: Remove micro instruments
- [x] ISC-8: Migration script merges MNQ.v.0 bandit_weights into NQ.v.0
- [x] ISC-9: Migration script merges MES.v.0 bandit_weights into ES.v.0
- [x] ISC-10: Migration script merges MYM.v.0 bandit_weights into YM.v.0
- [x] ISC-11: Migration script merges M2K.v.0 bandit_weights into RTY.v.0
- [x] ISC-12: Migration script merges MCL.v.0 bandit_weights into CL.v.0
- [x] ISC-13: Migration script merges MNG.v.0 bandit_weights into NG.v.0
- [x] ISC-14: MNQ/MES/MYM/M2K/MCL/MNG winners remapped to parent instrument
- [x] ISC-15: Winner contract_size adjusted (micro_cs * 0.1 for parent scale)
- [x] ISC-16: MNQ/MES/MYM/M2K/MCL/MNG runs remapped to parent instrument
- [x] ISC-17: Micro instruments set to active=FALSE
- [x] ISC-18: optimizer_state truncated
- [x] ISC-19: Migration wrapped in transaction with rollback safety

### Phase 3: Config cleanup
- [x] ISC-20: Per-instrument contract_sizes no longer assigns micro instruments
- [x] ISC-21: `MINI_INSTRUMENT_MAP` preserved for live executor
- [x] ISC-22: `calculate_fee_for_contract_size()` unchanged
- [x] ISC-23: `HAS_MINI_INSTRUMENTS` still used for fee branching (not search filtering)

### Phase 4: Verification (post-deploy)
- [ ] ISC-24: Engine starts without errors after migration
- [ ] ISC-25: Workers select only parent instruments (no MNQ/MES/etc in logs)
- [ ] ISC-26: Bayesian optimizer suggests contract_size AND it affects optimization_score
- [ ] ISC-27: Health check shows 17 processes (1 coordinator + 16 workers)
- [ ] ISC-28: No duplicate instrument pairs in bandit_weights table

## Decisions

- Keep `contract_size` in Bayesian search — it's a meaningful parameter once wired to scoring
- Keep `MINI_INSTRUMENT_MAP` and fee functions — still needed for live execution translation
- Truncate optimizer_state rather than migrate — clean reset is faster and safer, recovers in ~24h
- Merge (not delete) micro bandit weights — preserves learning signal

## Verification

### Phase 1 (code)
- Import added: `scale_trades_for_contract_size` at main.py:58
- contract_size extracted from `params` at main.py:1867
- Trades scaled when contract_size != 1.0 at main.py:1868-1871
- base_contracts receives actual contract_size at main.py:1877
- Simplify review: 3 agents found no actionable issues (one false positive on double-scaling)

### Phase 2 (migration)
- SQL script at `scripts/migrate_remove_micro_instruments.sql`
- Handles V5.1 mode column in bandit_weights merge
- Transaction-wrapped with verification queries

### Phase 3 (config)
- No changes needed — `HAS_MINI_INSTRUMENTS` only contains parents, micros excluded by DB deactivation

### Phase 4 (post-deploy — ISC-24 through ISC-28)
- Pending deployment by Jonathan
