# Ralph Trades V3 - Known Issues

**Version:** 3.8.1  
**Last Updated:** 2026-01-31

This document tracks known issues, their root causes, and fixes. Reference this before debugging to avoid re-discovering solved problems.

---

## Fixed Issues

### 0. V3.8.1 Engine Bugs - Strategy Lookup & Timeframe Preservation (V3.8.1)

**Status:** FIXED in V3.8.1 (2026-01-31, commit `567e511`)

**Symptoms:**
1. Engine loop errors: `KeyError: 'Opening Range Breakout'` (or other full strategy names)
2. Optimizer fails to record timeframe: `TypeError: unhashable type: 'NoneType'`
3. Corrupted optimizer states with `base_timeframe: null` or `base_timeframe: undefined`

**Root Causes:**

1. **Strategy lookup bug:** `main.py` line 362 used `strategy_type["name"]` (full name like "Opening Range Breakout") to look up strategy in `STRATEGY_REGISTRY`, but registry uses short IDs (like "orb").

2. **Timeframe preservation bug:** After extracting `base_timeframe` from params via `pop()`, the value was lost and not available for `optimizer.record()`.

3. **Corrupted optimizer states:** 279 optimizer states had invalid `base_timeframe` values (None, undefined, or invalid strings) from earlier runs.

**Fix:**
```python
# 1. Use strategy_type_id instead of name
strategy_type_id = strategy_type["id"]  # "orb", not "Opening Range Breakout"
strat = STRATEGY_REGISTRY.get(strategy_type_id.lower())

# 2. Preserve timeframe after extraction
base_timeframe = params.pop("base_timeframe", "1m")
params["base_timeframe"] = base_timeframe  # Put it back!

# 3. Validate timeframe before use
if not base_timeframe or not isinstance(base_timeframe, str) or base_timeframe not in valid_timeframes:
    base_timeframe = "1m"  # Safe fallback
```

**Database Cleanup (if needed):**
```sql
-- Clear corrupted optimizer states
UPDATE optimizer_state SET best_params = NULL, observations = '[]', version = 0
WHERE best_params::text LIKE '%"base_timeframe": null%' 
   OR best_params::text LIKE '%"base_timeframe": "undefined"%';
```

**Prevention:**
- Always use `strategy_type["id"]` for registry lookups
- When using `pop()` to extract values needed later, put them back
- Validate all values from optimizer state before use

---

### 0. Category Leaderboard Phase Tabs NaN Display (V3.8.1)

**Status:** FIXED in V3.8.1 (2026-01-31)

**Symptom:**
- P1/P2/P3 tabs show NaN% for Pass Rate and NaNd for Avg Days
- Combined tab works correctly

**Root Cause:**
The `category_leaderboard` SQL view computed `phase{N}_pass_rate` and `phase{N}_avg_days` correctly, but the API endpoint for phase-specific queries was using a different code path that didn't handle the view correctly.

**Fix:**
Migration script: `scripts/migrate_v3-8-1_fix_category_view.sql`

---

### 0. Thompson Sampling Bandit Over-Convergence (V3.6.2)

**Status:** FIXED in V3.6.2 (2026-01-30)

**Symptom:**
- Leaderboard shows all winners are the same strategy type (e.g., 100% Mean Reversion)
- Only 1-3 instruments being tested despite 20+ available
- Engine appears to be "stuck" on one strategy/instrument combination

**Root Cause:**
Thompson Sampling naturally converges on winning arms. When one strategy type (e.g., `mr` on Silver) finds early success, its Beta distribution's `alpha` parameter grows rapidly (e.g., `alpha=110, beta=54`), making it overwhelmingly likely to be sampled. Other strategies with `alpha=1` never get tested.

This is "exploitation" working as designed, but without sufficient "exploration" to discover other winning strategies.

**Diagnostic:**
```bash
# Check bandit weight distribution
ssh dora "PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -c \"
SELECT strategy_type_id, instrument_id, alpha, beta, total_trials, total_wins 
FROM bandit_weights ORDER BY alpha DESC LIMIT 10;\""

# If one arm has alpha >> 10 while others have alpha=1, bandit has over-converged
```

**Fix:**
Reset bandit weights to uniform priors:
```bash
# 1. Stop engine
ssh dora "pkill -9 -f 'python.*src'"

# 2. Backup and reset bandit weights
ssh dora "PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -c \"
CREATE TABLE IF NOT EXISTS bandit_weights_backup_\$(date +%Y%m%d) AS SELECT * FROM bandit_weights;
UPDATE bandit_weights SET alpha = 1.0, beta = 1.0, total_trials = 0, total_wins = 0, last_updated = NOW();\""

# 3. Mark pending winners as validated (prevents auto-refinement mode)
ssh dora "PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -c \"
UPDATE winners SET robustness_validated = TRUE WHERE robustness_validated = FALSE;\""

# 4. Set discovery mode with auto_robustness disabled temporarily
ssh dora "cat > ~/live/ralph-trades-v3/engine/state/mode.json << 'EOF'
{
  \"mode\": \"discovery\",
  \"discovery_workers\": 4,
  \"refinement_workers\": 0,
  \"auto_robustness\": false
}
EOF"

# 5. Restart engine
ssh dora "cd ~/live/ralph-trades-v3/engine && source .venv/bin/activate && nohup python -m src.coordinator --workers 4 > /tmp/ralph-coordinator.log 2>&1 &"
```

**Prevention:**
Consider implementing:
1. Periodic decay of bandit weights (`decay_all(factor=0.95)`)
2. Epsilon-greedy overlay (10% random arm selection)
3. Upper Confidence Bound (UCB) instead of pure Thompson Sampling

**Backup Tables Created:**
- `bandit_weights_backup_20260131` - Pre-reset bandit state

---

### 0. Category Leaderboard NaN Values (V3.6.1)

**Status:** FIXED in V3.6.1 (2026-01-28)

**Symptom:**
- Pass Rate column showing "NaN%"
- Avg Days column showing "NaNd"
- Zero-score strategies appearing in leaderboard

**Root Cause:**
The `category_leaderboard` SQL view was missing 9 phase-specific columns that the frontend expected:
- `phase1_score`, `phase2_score`, `phase3_score`
- `phase1_pass_rate`, `phase2_pass_rate`, `phase3_pass_rate`
- `phase1_avg_days`, `phase2_avg_days`, `phase3_avg_days`

The frontend (`CategoryRow.tsx`) called `getPhaseMetrics()` which accessed these undefined fields, resulting in `Number(undefined)` = NaN.

**Fix:**
- Updated `scripts/migrate_category_leaderboard.sql` to compute all 9 phase fields
- Added `WHERE best_score > 0` to filter zero-score categories
- Re-ran migration on VPS

**If you see this:** Run the migration:
```bash
ssh dora "PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -f ~/live/ralph-trades-v3/scripts/migrate_category_leaderboard.sql"
```

---

### 1. NinjaScript Export Compilation Errors (V3.5.2)

**Status:** FIXED in V3.5.2 (2026-01-26)

**Symptom:**
```
CS0246: The type or namespace name 'RangeAttribute' could not be found
CS0246: The type or namespace name 'DisplayAttribute' could not be found
```
Exported .cs files fail to compile in NinjaTrader.

**Root Cause:**
NinjaScript generator (`api/src/index.ts`) was missing required using declarations. The `[Range]` and `[Display]` attributes require `System.ComponentModel.DataAnnotations`.

**Fix:**
- Added 20 required using declarations to `generateNinjaScript()` function
- Added `System.ComponentModel.DataAnnotations` (critical)
- Added `NinjaTrader.NinjaScript.Indicators` for EMA, RSI, etc.
- Moved SetProfitTarget/SetStopLoss to State.Configure (best practice)
- Added Apex guardrails (daily loss limit, drawdown alert)

**If you see this:** Pull latest API code and redeploy.

---

### 2. Dual NinjaScript Generators (V3.5.2)

**Status:** FIXED - Python generator archived

**Symptom:**
Two generators existed with different bugs:
- `api/src/index.ts` - TypeScript (in production, missing usings)
- `engine/src/tools/generate_ninjascript.py` - Python (unused, different bugs)

**Root Cause:**
Python generator was a prototype that was superseded by TypeScript API endpoint. Never cleaned up.

**Fix:**
- Archived Python generator to `engine/src/tools/archive/generate_ninjascript.py.deprecated`
- TypeScript is now the single source of truth
- All NinjaScript generation goes through `/api/export/ninjascript/:id`

---

### 3. numpy int64 JSON Serialization Error

**Status:** FIXED in V3.4.3 (commit `21f1d34`)

**Symptom:**
```
sqlalchemy.exc.PendingRollbackError: Object of type int64 is not JSON serializable
```
Coordinator crashes when saving optimizer states.

**Root Cause:**
scikit-optimize returns numpy types (`np.int64`, `np.float64`) in `best_params`. PostgreSQL JSONB column can't serialize numpy types.

**Fix:**
Added `convert_numpy_types()` wrapper before saving `best_params` in `main.py:934`.

**If you see this:** Pull latest code and restart.

---

### 2. Tiered Evaluation Skipping save_run()

**Status:** FIXED in V3.4.3 (commit `3125110`)

**Symptom:**
Runs with no trades aren't saved to database. Appears as if runs are happening but database count isn't increasing.

**Root Cause:**
In tiered evaluation, when `run_backtest()` returned empty (no trades), code hit `continue` statement before calling `save_run()`.

**Fix:**
Added `save_run()` with `passed=False` and `failure_reason="No trades generated"` before each `continue` in tiered evaluation sections.

---

### 3. Parameter Key Mismatch (tp vs tp_ticks)

**Status:** FIXED in V3.4.3 (commit `ddaab29`)

**Symptom:**
Backtests always use default TP/SL values (40/20) regardless of optimizer suggestions.

**Root Cause:**
Code used `params.get("tp", 40)` but Bayesian optimizer sends `tp_ticks`. Keys didn't match.

**Fix:**
```python
tp = int(params.get("tp_ticks", params.get("tp", 40)))
sl = int(params.get("sl_ticks", params.get("sl", 20)))
```

---

### 4. Parameter Schema Ranges Too Large

**Status:** FIXED in V3.4.3 (commit `2e81378`)

**Symptom:**
89% of runs fail with "No trades generated". Optimizer suggests values like `tp_ticks: 1500`.

**Root Cause:**
Strategy schemas allowed `tp_ticks: max=3000` (750 points on ES = $37,500 move). Bayesian optimizer explored this unrealistic space, suggesting values that would never trigger.

**Fix:**
Updated all strategy_types:
- `tp_ticks`: max 3000 → 200, min 0 → 4
- `sl_ticks`: max 3000 → 100, min 0 → 4

Also truncated `optimizer_state` to force fresh learning.

---

### 5. Workers Not Picking Up Database Changes

**Status:** BY DESIGN - Documented

**Symptom:**
Changed `instruments.active = false` but disabled instruments still appear in runs.

**Root Cause:**
Workers cache instruments, strategies, and parameter schemas at startup for performance. They don't re-query on every run.

**Fix:**
After ANY change to `instruments` or `strategy_types` tables:
1. Kill coordinator: `pkill -f coordinator`
2. If schema change: `TRUNCATE optimizer_state`
3. Restart: `python3 -m src.coordinator --workers 5`

---

## Current Issues

### 1. Currency Futures 100% No-Trades Rate

**Status:** WORKAROUND (disabled instruments)

**Symptom:**
6E, 6J, 6A, M6E instruments have 100% "No trades generated" failure rate.

**Root Cause:**
tp_ticks/sl_ticks ranges (4-200, 4-100) are calibrated for index futures tick sizes. Currency futures have very different tick dynamics:
- ES: tick_size = 0.25, so 200 ticks = 50 points
- 6E: tick_size = 0.00005, so 200 ticks = 0.01 (10 pips)

200 ticks on 6E is too small for any meaningful TP target.

**Workaround:**
Disabled these instruments: `UPDATE instruments SET active = false WHERE id IN ('6E.v.0', '6J.v.0', '6A.v.0', 'M6E.v.0');`

**Proper Fix (TODO):**
Implement instrument-specific parameter ranges or convert to points instead of ticks.

---

### 2. High No-Trades Rate on Certain Combos

**Status:** MONITORING

**Symptom:**
- donchian + ZN: ~90% no-trades
- va + ZB/CL: ~60-70% no-trades

**Root Cause:**
Different instruments have different volatility patterns. Parameter ranges that work for ES/NQ don't work for bonds/commodities.

**Potential Fixes:**
1. Disable problematic instruments
2. Create instrument-family-specific parameter ranges
3. Let Bayesian optimizer learn (it will naturally avoid these)

---

### 3. No-Trades Rate Above 20% Target

**Status:** ACCEPTABLE (29%)

**Symptom:**
Overall no-trades rate is 29%, above the 20% target.

**Root Cause:**
Combination of:
- donchian strategy (56% no-trades)
- va strategy on non-index instruments (47% no-trades)

**Mitigation:**
Winners per hour (1,180) exceeds target (36) by 32x, so this is acceptable. The Bayesian optimizer will learn to avoid unproductive parameter regions over time.

---

## Debugging Checklist

When something goes wrong, check in order:

1. **Are workers running?**
   ```bash
   ps aux | grep coordinator | grep -v grep
   ```

2. **Any errors in logs?**
   ```bash
   tail -100 /tmp/ralph-coordinator.log | grep -iE 'error|exception|fail'
   ```

3. **Is the database accessible?**
   ```bash
   PGPASSWORD='ralph' psql -h localhost -U ralph -d ralph -c "SELECT 1;"
   ```

4. **Are runs being saved?**
   ```bash
   PGPASSWORD='ralph' psql -h localhost -U ralph -d ralph -c \
     "SELECT COUNT(*) FROM runs WHERE run_timestamp > NOW() - INTERVAL '1 minute';"
   ```

5. **What's the failure distribution?**
   ```bash
   PGPASSWORD='ralph' psql -h localhost -U ralph -d ralph -c \
     "SELECT failure_reason, COUNT(*) FROM runs 
      WHERE run_timestamp > NOW() - INTERVAL '5 minutes' 
      GROUP BY 1 ORDER BY 2 DESC;"
   ```

6. **Did you restart after DB changes?**
   Workers cache instruments and schemas. Always restart after changes.

---

## Reporting New Issues

When documenting a new issue, include:

1. **Symptom:** What you observed
2. **Root Cause:** Why it happened
3. **Fix:** How to resolve it
4. **Prevention:** How to avoid in future

Add to this document and commit.

---

## When Fixing Bugs

**IMPORTANT:** When you fix a bug, immediately:

1. Add it to the **Fixed Issues** section above (most recent first)
2. Update `CHANGELOG.md` with the fix
3. Bump version in `docs/INDEX.md` and `AGENTS.md` if doing a release
4. Commit both docs and code changes together

This prevents knowledge loss and helps future debugging.
