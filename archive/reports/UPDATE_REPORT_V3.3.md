# Update Report V3.3 - Apex Potential Score & Dashboard Fix

**Date:** January 23-24, 2026  
**Status:** Deployed

## Executive Summary

This update transforms Ralph from a "blind searcher" into a "guided missile" by implementing continuous optimization scores, fixing regime detection, and resolving dashboard deployment issues.

## Key Changes

### 1. Apex Potential Score (The Gradient)

**Problem:** Optimizer received `0.0` for any run that failed pass criteria, even if it made $2,900 profit. This created a "flat surface" where learning was impossible.

**Solution:** Implemented continuous `apex_potential_score` (0-300):
```
apex_potential_score = phase1_pr90*100 + phase2_pr90*100 + phase3_pr365*100
```

**Result:** The optimizer now sees a gradient and can climb toward winners.

### 2. Phase 3 Updated to Mini-Cycles

**Old Behavior:** Phase 3 tested $3,200 survival mode (too strict, few passes)

**New Behavior:** Phase 3 tests $800 mini-cycles with 8-day minimum and 30% consistency rule. This represents realistic withdrawal cycles in the income phase.

### 3. Regime Detection Enabled

**Old Behavior:** Hardcoded to `LowVol_Trending`

**New Behavior:** Active K-Means clustering (or rule-based fallback). Strategies are now context-aware.

### 4. Data Lake Implementation

**New Feature:** All trades saved to Parquet files at `data/results/{YYYY}/{MM}/{DD}/{run_id}.parquet`

**Benefit:** Enables future re-scoring and meta-learning without re-running backtests.

### 5. Dashboard 400 Errors Fixed

**Problem:** Dashboard at http://69.30.247.103:3000 showed "Loading..." with 400 errors on JavaScript chunk files.

**Root Cause:** 
1. Stale `.next` build on VPS
2. All 4,453 runs had NULL `apex_potential_score`
3. API filtered on `apex_potential_score IS NOT NULL`, returning 0 rows

**Solution:**
1. Rebuilt dashboard with production build (`bun run build && bun run start`)
2. Backfilled `apex_potential_score` for all 4,453 runs via SQL
3. Documented that non-login SSH shells need full bun path (`~/.bun/bin/bun`)

## Code Changes

| File | Change |
|------|--------|
| `engine/src/core/apex.py` | Added `calculate_potential_score()` method |
| `engine/src/database/models.py` | Added `apex_potential_score` field to Run model |
| `engine/src/main.py` | Fixed Python 3.9 compatibility (`Optional[str]` syntax) |
| `dashboard/src/app/page.tsx` | Fixed parseInt for string stats from API |
| `api/src/index.ts` | Added `apex_potential_score` filters to stats query |

## Database Changes

```sql
-- New column
ALTER TABLE runs ADD COLUMN apex_potential_score DOUBLE PRECISION;

-- Backfill command
UPDATE runs SET apex_potential_score = 
  COALESCE(apex_phase1_pr90, 0) * 100 + 
  COALESCE(apex_phase2_pr90, 0) * 100 + 
  COALESCE(apex_phase3_pr365, 0) * 100
WHERE apex_potential_score IS NULL;
```

## Deployment Notes

### VPS Bun Path Issue
Non-login SSH shells don't have `~/.bun/bin` in PATH. Always use full path:
```bash
~/.bun/bin/bun run build
~/.bun/bin/bun run start
```

### Dashboard Production Build
Running `bun run dev` in production causes 400 errors on JS chunks. Always use:
```bash
rm -rf .next
~/.bun/bin/bun run build
nohup ~/.bun/bin/bun run start > dashboard.log 2>&1 &
```

## Current Stats

| Metric | Value |
|--------|-------|
| Total Runs | 4,453 |
| Apex Winners (score >= 200) | 196 |
| DSR-Validated Winners | 246 |
| Winners in winners table | 2 |

## Next Steps

1. Monitor apex_potential_score distribution
2. Update dashboard to show "Near Misses" (high score but failed)
3. Add Telegram notifications (V4)
4. Integrate real backtest data via DataBento
