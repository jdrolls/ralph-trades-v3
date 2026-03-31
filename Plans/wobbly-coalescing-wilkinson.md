# Plan: Fix NG Fractional Contract Size Problem

## Context

NG (Natural Gas) strategies explore fractional contract sizes (0.1, 0.2, 0.5) which map to MNG (Micro Natural Gas). However, **MNG is not available on Tradovate for Apex accounts**. This means 2,140 of 2,212 NG winners are untradeable — the minimum tradeable NG size is 1.0 full contract.

All other micros (MES, MNQ, MYM, M2K, MCL) ARE available on Apex/Tradovate, so this fix is **NG-only**.

## Changes

### Step 1: Remove NG from HAS_MINI_INSTRUMENTS
**File:** `engine/src/config.py` (line 246-250)

Remove `"NG.v.0"` from `HAS_MINI_INSTRUMENTS`. This makes NG only explore `[1.0, 2.0]` contract sizes going forward.

### Step 2: DB Migration
**File:** New `scripts/migrate_v5-1_fix_ng_contracts.sql`

```sql
-- 1. Archive sub-1.0 NG winners (2,140 winners)
UPDATE winners SET status = 'archived'
WHERE instrument_id = 'NG.v.0'
  AND (parameters->>'contract_size')::float < 1.0;

-- 2. Reset NG optimizer state (force fresh Bayesian exploration at 1.0+)
DELETE FROM optimizer_state WHERE instrument_id = 'NG.v.0';

-- 3. Keep bandit_weights intact (strategy-level learning is still valid)
```

### Step 3: Re-simulate top NG winners at 1.0 contracts (seed optimizer)
**File:** New `scripts/resim_ng_at_full_contract.py`

Python script that:
1. Queries top 50 NG PA winners (by optimization_score) that have `contract_size < 1.0`
2. For each: loads their trades, calls `scale_trades_for_contract_size()` to scale to 1.0
3. Runs `evaluate_strategy_v5()` at `base_contracts=1.0`
4. Inserts new runs with the re-simulated scores (as `optimization_mode='pa'`)
5. Creates new winner records at `contract_size=1.0` for any that still pass winner threshold
6. This seeds the Bayesian optimizer with warm observations at tradeable sizes

**Existing functions to reuse:**
- `scale_trades_for_contract_size()` — `engine/src/core/apex.py:657-705`
- `evaluate_strategy_v5()` — `engine/src/core/apex.py:2083+`
- `calculate_fee_for_contract_size()` — `engine/src/core/apex.py:601-654`

### Step 4: Also remove NG from MINI_INSTRUMENT_MAP (cleanup)
**File:** `engine/src/config.py` (line 261)

Remove `"NG.v.0": "MNG.v.0"` from `MINI_INSTRUMENT_MAP` since NG can no longer produce fractional winners. Keep the map entry only if the live executor might need it for existing live strategies (check first).

## Files Modified

| File | Change |
|------|--------|
| `engine/src/config.py` | Remove NG from `HAS_MINI_INSTRUMENTS` |
| `scripts/migrate_v5-1_fix_ng_contracts.sql` | New: archive fractional winners, reset optimizer |
| `scripts/resim_ng_at_full_contract.py` | New: re-simulate top 50 at 1.0 contracts |

## Verification

1. After migration: `SELECT COUNT(*) FROM winners WHERE instrument_id = 'NG.v.0' AND status != 'archived' AND (parameters->>'contract_size')::float < 1.0` → should be 0
2. After migration: `SELECT COUNT(*) FROM optimizer_state WHERE instrument_id = 'NG.v.0'` → should be 0
3. After re-sim script: check new winners exist at contract_size=1.0 with valid optimization_scores
4. After engine restart: verify NG only gets `[1.0, 2.0]` contract sizes (check logs for first NG run)
5. Leaderboard: NG categories should show updated scores based on 1.0-contract performance
