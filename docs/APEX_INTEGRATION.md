# Ralph V3 - Apex Integration Complete

**Status:** ✅ READY FOR DEPLOYMENT  
**Date:** 2026-01-22  
**Version:** 3.1.0 (Apex Edition)

---

## What Changed

Ralph V3 now evaluates **every strategy** against Apex Trader Funding evaluation criteria, not just generic Sharpe ratios.

### Before (Generic Metrics)
- **Filter:** Sharpe > 1.5, Profit Factor > 1.5
- **Problem:** No idea if strategies can actually pass Apex evaluations
- **Result:** 150 "winners" that might fail in real Apex accounts

### After (Apex Metrics)
- **Filter:** Apex Pass Rate > 50% in at least one phase
- **Benefit:** Every winner is **immediately deployable** to Apex accounts
- **Result:** Fewer winners, but all are Apex-validated

---

## How It Works

### 1. Trade-Level Evaluation

Every backtest now returns trade-by-trade data:
```python
{
    "CloseTime": datetime,
    "Profit": float,
    "MAE": float  # Maximum Adverse Excursion (intra-trade drawdown)
}
```

### 2. Apex Phase Simulation

For each strategy, Ralph runs the **ApexPhaseSimulator** which:

1. **Tests multiple contract sizes** (0.1, 0.2, 0.5, 1.0, 1.5, 2.0, 3.0, 5.0)
2. **Simulates Apex rules** for each phase:
   - **Phase 1:** $3,000 profit, 1 day min, no consistency rule
   - **Phase 2:** $3,000 profit, 8 days min, 30% consistency rule
   - **Phase 3:** $3,200 profit, 8 days min, 30% consistency rule
3. **Calculates pass rates** over 30, 90, and 365-day lookbacks
4. **Optimizes contract size** for each phase
5. **Determines best phase** and stores metrics

### 3. New Passing Criteria

```python
# OLD
passed = (sharpe >= 1.5 and profit_factor >= 1.5)

# NEW
passed = (apex_best_pr >= 0.50)  # At least 50% pass rate in best phase
```

### 4. Database Schema

**New columns in `runs` table:**
- `apex_phase1_pr90` - Phase 1 pass rate (90-day)
- `apex_phase1_contracts` - Optimal contract size for Phase 1
- `apex_phase1_avg_days` - Average days to pass Phase 1
- `apex_phase2_pr90` - Phase 2 pass rate (90-day)
- `apex_phase2_contracts` - Optimal contract size for Phase 2
- `apex_phase2_avg_days` - Average days to pass Phase 2
- `apex_phase3_pr365` - Phase 3 pass rate (365-day)
- `apex_phase3_contracts` - Optimal contract size for Phase 3
- `apex_phase3_avg_days` - Average days to pass Phase 3
- `apex_best_phase` - Which phase (1, 2, or 3) has highest pass rate
- `apex_best_pr` - Pass rate for best phase

**New columns in `winners` table:**
- `apex_phase` - Best phase for this strategy
- `apex_pass_rate` - Pass rate for that phase
- `apex_contracts` - Recommended contract size
- `apex_avg_days` - Average days to pass

---

## Deployment Instructions

### Step 1: Run Database Migration

SSH to VPS and run the migration:

```bash
ssh dora
cd ~/live/ralph-trades-v3
PGPASSWORD='ralph_v3_secret' psql -h localhost -U ralph -d ralph -f scripts/migrate_apex_columns.sql
```

**Expected output:**
```
ALTER TABLE
ALTER TABLE
CREATE INDEX
CREATE INDEX
...
CREATE VIEW
```

### Step 2: Verify Migration

```bash
PGPASSWORD='ralph_v3_secret' psql -h localhost -U ralph -d ralph -c "
SELECT column_name, data_type 
FROM information_schema.columns 
WHERE table_name = 'runs' AND column_name LIKE 'apex%'
ORDER BY column_name;
"
```

**Expected:** 11 rows showing apex_* columns

### Step 3: Restart Engine

```bash
ssh dora
bash ~/live/ralph-trades-v3/scripts/restart_all.sh
```

### Step 4: Monitor Logs

```bash
ssh dora
tail -f /tmp/ralph-engine.log | grep -E '(apex|WINNER)'
```

**Expected output:**
```
apex_evaluated strategy=trend instrument=NQ best_phase=1 best_pr=0.673
WINNER_FOUND strategy=trend instrument=NQ sharpe=2.1 apex_phase=1 apex_pr=0.673
```

### Step 5: Verify Data

After 10-20 runs, check that Apex metrics are being saved:

```bash
PGPASSWORD='ralph_v3_secret' psql -h localhost -U ralph -d ralph -c "
SELECT 
    COUNT(*) as total_runs,
    COUNT(*) FILTER (WHERE apex_best_pr IS NOT NULL) as runs_with_apex,
    COUNT(*) FILTER (WHERE apex_best_pr > 0.50) as apex_passable,
    ROUND(AVG(apex_best_pr) * 100, 1) as avg_apex_pr_pct
FROM runs
WHERE run_timestamp > NOW() - INTERVAL '1 hour';
"
```

**Expected:**
```
 total_runs | runs_with_apex | apex_passable | avg_apex_pr_pct 
------------+----------------+---------------+-----------------
         20 |             20 |             3 |            34.2
```

---

## New Queries

### Top Apex Winners by Phase

```sql
-- Phase 1 Leaderboard
SELECT * FROM apex_leaderboard WHERE apex_phase = 1 LIMIT 10;

-- Phase 2 Leaderboard
SELECT * FROM apex_leaderboard WHERE apex_phase = 2 LIMIT 10;

-- Phase 3 Leaderboard
SELECT * FROM apex_leaderboard WHERE apex_phase = 3 LIMIT 10;
```

### Apex Heatmaps

```sql
-- Phase 1 Heatmap
SELECT * FROM apex_heatmap_phase1 ORDER BY avg_pr90_pct DESC;

-- Phase 2 Heatmap
SELECT * FROM apex_heatmap_phase2 ORDER BY avg_pr90_pct DESC;

-- Phase 3 Heatmap
SELECT * FROM apex_heatmap_phase3 ORDER BY avg_pr365_pct DESC;
```

### Best Strategies for Each Instrument

```sql
SELECT 
    instrument_id,
    strategy_type_id,
    apex_phase,
    apex_pass_rate,
    apex_contracts,
    apex_avg_days,
    created_at
FROM winners
WHERE apex_pass_rate > 0.60
ORDER BY instrument_id, apex_pass_rate DESC;
```

---

## Expected Outcomes

### Immediate (First Hour)
- ✅ All runs have Apex metrics
- ✅ Fewer strategies pass (stricter filter)
- ✅ Winners show phase and pass rate

### Short-Term (First Day)
- ✅ 5-10% of runs pass Apex filter (vs 17% with old filter)
- ✅ Winners are concentrated in Phase 1 (easiest to pass)
- ✅ Contract sizes optimized per strategy

### Long-Term (First Week)
- ✅ Leaderboard shows deployable strategies
- ✅ Can export winners directly to Apex accounts
- ✅ No more "looks good but fails Apex" surprises

---

## Troubleshooting

### Issue: No Apex metrics in database

**Check:**
```bash
tail -100 /tmp/ralph-engine.log | grep apex
```

**Possible causes:**
1. Migration didn't run → Re-run migration script
2. Engine not restarted → Run `restart_all.sh`
3. Backtest not returning trades → Check `run_backtest()` returns `trades` key

### Issue: All strategies failing Apex filter

**Check:**
```sql
SELECT 
    MAX(apex_best_pr) as best_pr,
    AVG(apex_best_pr) as avg_pr
FROM runs
WHERE apex_best_pr IS NOT NULL;
```

**If avg_pr < 0.20:**
- Mock data might be too random
- Adjust contract size options in `apex.py`
- Lower threshold temporarily to 0.30 for testing

### Issue: Apex evaluation taking too long

**Check execution time:**
```sql
SELECT AVG(execution_time_ms) FROM runs WHERE run_timestamp > NOW() - INTERVAL '1 hour';
```

**If > 5000ms:**
- Reduce contract_options in `ApexPhaseSimulator.optimize_for_phase()`
- Reduce lookback_days (currently 30, 90, 365)

---

## Next Steps (V4 Roadmap)

1. **Dashboard Redesign** - Show Phase 1/2/3 metrics instead of Sharpe
2. **Telegram Notifications** - Alert when Apex-passable strategy found
3. **Google Sheets Integration** - Auto-populate leaderboard
4. **NinjaScript Generator** - Auto-generate code for winners
5. **Live Deployment** - One-click deploy to Apex account

---

## Files Changed

### New Files
- `engine/src/core/__init__.py` - Core module exports
- `engine/src/core/apex.py` - ApexPhaseSimulator implementation
- `scripts/migrate_apex_columns.sql` - Database migration
- `docs/APEX_INTEGRATION.md` - This file

### Modified Files
- `engine/src/main.py` - Integrated Apex evaluation into main loop
- `engine/src/database/models.py` - Added Apex columns to Run and Winner models

### Database Changes
- 11 new columns in `runs` table
- 4 new columns in `winners` table
- 4 new views: `apex_leaderboard`, `apex_heatmap_phase1/2/3`
- Updated `heatmap_data` view with Apex metrics

---

## Performance Impact

**Before Apex Integration:**
- ~4.5 backtests/second
- ~100ms per backtest

**After Apex Integration:**
- ~3.5 backtests/second (estimated)
- ~150-200ms per backtest (due to Apex simulation)

**Mitigation:**
- Apex simulation is highly optimized (Numba JIT)
- Only runs on strategies that pass quick hurdle
- Can be disabled by setting `apex_enabled=False` in config

---

## Success Metrics

Track these to measure Apex integration success:

```sql
-- Daily Apex Stats
SELECT 
    DATE(run_timestamp) as date,
    COUNT(*) as total_runs,
    COUNT(*) FILTER (WHERE apex_best_pr > 0.50) as apex_passable,
    ROUND(AVG(apex_best_pr) * 100, 1) as avg_pr_pct,
    COUNT(DISTINCT strategy_type_id || instrument_id) as unique_combos_tested
FROM runs
WHERE run_timestamp > NOW() - INTERVAL '7 days'
GROUP BY DATE(run_timestamp)
ORDER BY date DESC;
```

**Target Metrics:**
- Apex passable rate: 5-10% of all runs
- Average PR: 30-40% across all runs
- Winners per day: 2-5 Apex-validated strategies

---

**Status:** ✅ READY FOR DEPLOYMENT  
**Next Action:** Run migration on VPS and restart engine
