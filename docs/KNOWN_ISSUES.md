# Ralph Trades V3 - Known Issues


This document tracks known issues, their root causes, and fixes. Reference this before debugging to avoid re-discovering solved problems.

---

## Current Issues

### Optimizer Dimension Mismatch After Parameter Schema Changes (V3.14.3)

**Status:** FIXED in V3.14.3 (2026-02-03)

**Symptom:**
- ~50% of runs fail with "Dimensions of point ... and space ... do not match"
- `loop_error` entries in engine logs
- Bandit weights table stays at 0 rows (no learning happening)

**Root Cause:**
When parameter schemas change (V3.8 added `base_timeframe`, V3.14 added `contract_size`), the pickled optimizer states in `optimizer_state` table contain stale scikit-optimize models with incompatible parameter space dimensions.

**Fix:**
```bash
# Stop engine, clear stale optimizer states, restart
ssh dora "systemctl --user stop ralph-engine && \
  PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -c 'TRUNCATE optimizer_state;' && \
  systemctl --user start ralph-engine"
```

**Prevention:**
After ANY changes to strategy parameter schemas, you MUST:
1. Truncate `optimizer_state` table
2. Restart engine

**Verification:**
```bash
# Check for dimension errors (should be 0)
ssh dora "journalctl --user -u ralph-engine --since '5 minutes ago' | grep -i 'dimension' | wc -l"

# Check optimizer states loaded (should be 0 right after truncate)
ssh dora "journalctl --user -u ralph-engine --since '2 minutes ago' | grep 'loaded_optimizer_states'"
```

---

### Understanding Thompson Sampler vs Winners Table (V3.14.4 - NEW)

**Status:** BY DESIGN - Documented for clarity

**Symptom:**
- Dashboard shows 9 strategies with winners in the Winners table
- Thompson Sampler heatmap only shows 3 strategies with non-zero weights
- User confusion: "Why don't all my winners show up in the heatmap?"

**Explanation:**
The Thompson Sampler (`bandit_weights` table) and Winners table track **different things**:

| Table | Tracks | Purpose |
|-------|--------|---------|
| `winners` | All-time winning strategies | Historical record |
| `bandit_weights` | Wins since last reset | Future strategy selection |

When the bandit is reset (via `TRUNCATE bandit_weights`), the Thompson Sampler starts fresh with uniform priors. Historical winners don't affect future selection because:

1. Old winners may have been found with biased exploration
2. A clean slate allows fair evaluation of all strategies
3. The learning algorithm needs fresh data to adapt to any code changes

**When Bandits Get Reset:**
- After fixing bandit success criteria (V3.14.3)
- After exploration/exploitation rebalancing changes (V3.11)
- When strategy parameter schemas change significantly
- Manual reset via `TRUNCATE bandit_weights`

**Checking Reset History:**
```sql
-- Find when bandit was last reset (first entry after truncate)
SELECT MIN(last_updated) as reset_time FROM bandit_weights;

-- Compare winners before/after
SELECT 
    CASE WHEN created_at > (SELECT MIN(last_updated) FROM bandit_weights)
         THEN 'After reset' ELSE 'Before reset' END as period,
    strategy_type_id, COUNT(*) as winners
FROM winners
GROUP BY 1, 2 ORDER BY 1, 3 DESC;
```

**This is Normal:** After a reset, the heatmap will be mostly 0% until new winners are discovered. This typically takes a few hours of running.

---

### Bandit Success Criteria Mismatch (V3.14.3)

**Status:** FIXED in V3.14.3 (2026-02-03)

**Symptom:**
- `mr` strategy gets 75%+ of all runs despite V3.11 exploration features
- Bandit weights show 104 wins for `mr`, 0-1 for all others
- After 32k+ runs, strategy distribution still heavily skewed

**Root Cause:**
Thompson Sampling bandit used **AND** logic for success:
```python
# OLD (wrong) - main.py line 1751
bandit_success = p1_viable and (p2_viable or p3_viable)
# Where: p1_viable = pr >= 0.50, p2/p3_viable = pr >= 0.40
```

But winner viability (V3.14.2) uses **OR** logic:
```python
# Winner criteria
is_apex_viable = p1_viable or p2_viable or p3_viable
# Where: p1_viable = pr >= 0.70, p2/p3_viable = pr >= 0.30
```

Only `mr` consistently hit BOTH criteria, so it accumulated wins while others stayed at 0.

**Fix:**
Aligned bandit success with winner viability (OR logic, same thresholds):
```python
# NEW (correct)
p1_viable = p1_pr >= 0.70
p2_viable = p2_pr >= 0.30
p3_viable = p3_pr >= 0.30
bandit_success = p1_viable or p2_viable or p3_viable
```

After code fix, reset bandit weights:
```bash
ssh dora "PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -c 'TRUNCATE bandit_weights;'"
```

**Monitoring:**
```sql
-- Check strategy distribution in bandit (should be more even)
SELECT strategy_type_id, SUM(total_wins) as wins, SUM(total_trials) as trials,
       ROUND(100.0 * SUM(total_wins) / NULLIF(SUM(total_trials), 0), 1) as win_pct
FROM bandit_weights
GROUP BY strategy_type_id ORDER BY trials DESC;
```

---

### Phase 2/3 Winners Too Rare - Strategies Not Consistency-Compliant (V3.13.0)

**Status:** ADDRESSED in V3.13.0 (2026-02-01)

**Symptom:**
- Of 49 runs that passed basic filters in 24 hours, only 1 had P2 ≥ 40%
- 83/105 winners came from `mr` on `SIL.v.0` - extreme concentration
- Breakout strategies structurally cannot pass 30% consistency rule (single big day dominates)

**Root Cause:**
The 30% consistency rule in Apex Phases 2/3 requires no single day to exceed 30% of total profits. Breakout strategies (7 of 9 original strategies) produce large sporadic wins that violate this rule.

**Fix (V3.13.0):**
1. Lowered P2/P3 viability threshold from 40% to 30%
2. Added 5 high-frequency "grinder" strategies with small targets:
   - `rsi_bounce` (20-40 trades/day)
   - `vwap_bands` (10-20 trades/day)
   - `micro_scalp` (15-30 trades/day)
   - `bb_fade` (15-25 trades/day)
   - `grid_scalp` (30-50+ trades/day)

**Monitoring:**
```sql
-- Check new strategy performance
SELECT strategy_type_id, COUNT(*) as runs,
       ROUND(AVG(apex_phase2_pr90)::numeric, 2) as avg_p2,
       ROUND(AVG(apex_phase3_pr365)::numeric, 2) as avg_p3
FROM runs 
WHERE strategy_type_id IN ('rsi_bounce', 'vwap_bands', 'micro_scalp', 'bb_fade', 'grid_scalp')
  AND run_timestamp > NOW() - INTERVAL '24 hours'
GROUP BY strategy_type_id;
```

---

### Timeframe Exploration Broken - All Strategies Hardcoded to 1m (V3.12.0)

**Status:** FIXED in V3.12.0 (2026-02-01)

**Symptom:**
- All winners are 1m timeframe despite V3.8 timeframe exploration being "enabled"
- 5m and 15m runs have MORE trades than 1m (impossible!)
- Bayesian optimizer's timeframe suggestions have no effect

**Evidence Before Fix:**
| Timeframe | Avg Trades | Expected |
|-----------|------------|----------|
| 5m | 6,526 | ~900 |
| 15m | 6,100 | ~300 |
| 1m | 4,512 | 4,500 |

5m/15m trades were HIGHER than 1m - the strategies were ignoring the timeframe!

**Root Cause:**
All 9 strategies had `extract_df(data, "1m")` HARDCODED. The `base_timeframe` parameter from the optimizer was completely ignored.

```python
# BROKEN - all strategies had this:
df = extract_df(data, "1m")  # Ignores params["base_timeframe"]
```

**Fix (V3.12.0):**
Updated all 9 strategy files to read timeframe from params:
```python
base_tf = params.get("base_timeframe", "1m")
df = extract_df(data, base_tf)
```

**Verification After Fix:**
| Timeframe | Avg Trades | Ratio to 1m |
|-----------|------------|-------------|
| 1m | 13,311 | 1.0x |
| 5m | 5,639 | 0.42x ✅ |
| 15m | 3,111 | 0.23x ✅ |

**Monitoring:**
```sql
-- Check for 5m/15m winners (should start appearing now)
SELECT base_timeframe, COUNT(*) as winners
FROM winners
WHERE created_at > '2026-02-02'
GROUP BY base_timeframe;

-- Check trade count by timeframe (should decrease)
SELECT parameters->>'base_timeframe' as tf, 
       ROUND(AVG(total_trades)) as avg_trades
FROM runs 
WHERE run_timestamp > NOW() - INTERVAL '2 hours'
GROUP BY 1 ORDER BY avg_trades DESC;
```

---

### Profit Factor Threshold Too Restrictive (V3.11.2)

**Status:** FIXED in V3.11.2 (2026-02-01)

**Symptom:**
- High-scoring strategies with excellent Apex phase pass rates (94% P1, 90% P2, 74% P3) not being saved as winners
- Runs show `failure_reason = 'Low PF: 1.10 (min 1.2)'`
- Total winners stuck at 104 despite 19k+ runs

**Root Cause:**
The `winner_min_profit_factor = 1.2` filter was too restrictive. For Apex trading, phase pass rates are more predictive of success than raw profit factor. A strategy with PF=1.10 but 90%+ phase pass rates is actually excellent.

**Fix (V3.11.2):**
- Lowered `winner_min_profit_factor` from 1.2 to 1.05 in `engine/src/config.py`
- Created backfill migration `scripts/migrate_v3-11-2_backfill_winners.sql` to promote qualifying runs from history

**Monitoring:**
```sql
-- Check for runs blocked by PF filter
SELECT failure_reason, COUNT(*) 
FROM runs 
WHERE failure_reason LIKE '%Low PF%'
GROUP BY failure_reason 
ORDER BY COUNT(*) DESC;

-- Check if high-scoring runs are passing
SELECT strategy_type_id, instrument_id, 
       ROUND(apex_potential_score::numeric, 1) as score,
       ROUND(profit_factor::numeric, 2) as pf,
       failure_reason
FROM runs 
WHERE apex_potential_score > 100
ORDER BY apex_potential_score DESC LIMIT 10;
```

**Key Learning:**
Config changes require full engine restart. Workers cache settings at startup. Use:
```bash
pkill -9 -f 'src.coordinator' && sleep 2 && \
cd ~/live/ralph-trades-v3/engine && \
nohup .venv/bin/python -m src.coordinator --workers 5 > engine.log 2>&1 &
```

---

### Strategy Diversity Bias (V3.11.0)

**Status:** BEING ADDRESSED in V3.11.0 (2026-02-01)

**Symptom:**
- 104 of 104 winners (100%) are from `mr` (Mean Reversion) strategy type
- Other 9 strategy types have sufficient trials (1,384-3,533 each) but zero winners

**Root Cause:**
Rich-get-richer feedback loop in Thompson Sampling combined with:
1. No exploration floor (early lucky strategies dominate forever)
2. Expected Improvement acquisition exploits known peaks
3. Additive phase scoring allowed Phase 1 gaming
4. No penalty for inconsistent profit distribution

**Fix (V3.11.0):**
- Exploration floor: 200 trials minimum per strategy
- Epsilon-greedy: 15% random exploration
- UCB acquisition instead of EI
- Phase gating: P2/P3 must hit 30% for full score
- Consistency penalty for single-day profit strategies

**Monitoring:**
```sql
-- Check winner distribution
SELECT strategy_type_id, COUNT(*) FROM winners 
GROUP BY strategy_type_id ORDER BY COUNT(*) DESC;

-- Check trial distribution
SELECT strategy_type_id, COUNT(*) FROM runs 
GROUP BY strategy_type_id ORDER BY COUNT(*) DESC;
```

---

### 0. Dual systemd Service Conflict (V3.14.4 - UPDATED)

**Status:** FIXED - System-level service DISABLED

**Original Symptom:**
- Multiple coordinator processes running with different `--workers` counts
- 34 processes instead of 17
- Memory usage spiraling, API OOM kills

**Root Cause:**
Two systemd services were both running the engine:
1. **System-level** (`/etc/systemd/system/ralph-engine.service`) - `--workers 12`, `Restart=always`
2. **User-level** (`~/.config/systemd/user/ralph-engine.service`) - `--workers 16`

The system-level service had `Restart=always`, so killing workers caused instant respawn.

**Fix (V3.14.4):**
Disabled the **system-level** service (not user-level as previously documented):
```bash
sudo systemctl stop ralph-engine
sudo systemctl disable ralph-engine
```

**Current State:**
- **User-level only:** `systemctl --user restart ralph-engine` (16 workers)
- **System-level:** DISABLED and should stay that way

**Detection:**
```bash
# Check for duplicate processes
ps aux | grep 'src.coordinator' | grep -v grep | wc -l
# Should be 17. If 30+, check:
sudo systemctl status ralph-engine
```

**Prevention:**
- ALWAYS use `systemctl --user` for ralph-engine
- NEVER use `sudo systemctl` for ralph-engine
- See RUNBOOK.md "Starting Engine" for correct procedure

---

### 1. V3.10 Data Preloading Multiprocessing Issue

**Status:** FIXED in V3.10.1 (2026-02-01)

**Original Symptom:**
- SSH connection timeouts during engine startup
- Workers crash with OOM (exitcode=-9)
- Multiple "preloading_all_instruments" log entries
- Errors: "can only join a child process"

**Root Cause:**
`DataLoader(preload=True)` was called in each worker's `RalphEngine.__init__()`. Since the coordinator forks 5 workers, each worker independently tried to preload all 26 instruments (~2-3GB each). This caused:
1. Memory exhaustion (5 workers × 3GB = 15GB+ memory spike)
2. Multiprocessing conflicts when workers try to access shared resources during preload

**Fix:**
Moved preloading to `coordinator.py` BEFORE spawning workers. Workers now inherit the pre-populated `DataLoader._global_cache` via fork's copy-on-write (COW) memory sharing.

```python
# coordinator.py main() - BEFORE WorkerCoordinator
data_loader = DataLoader(preload=True)
# Workers inherit cache via fork's copy-on-write
```

**Deployment:**
```bash
# On VPS (use systemd)
sudo systemctl restart ralph-engine

# Or manual (after syncing files):
rsync -avz engine/src/ dora:~/live/ralph-trades-v3/engine/src/
ssh dora "sudo systemctl restart ralph-engine"
```

---

### 1. V3.9 Parquet Cache Race Condition (V3.9.0)

**Status:** KNOWN - Self-resolving

**Symptom:**
- Same instrument cache built multiple times during first V3.9 deploy
- Logs show `computing_session_close_flags` for same symbol 3+ times
- First 10-15 minutes slower than expected throughput

**Root Cause:**
Multiple workers load the same instrument simultaneously before any cache exists. Each worker computes session close flags and saves the cache. Since they're identical, no corruption occurs, just wasted CPU.

**Workaround:**
Wait ~15 minutes for all caches to build. Subsequent runs will use cached parquet files. If you want to avoid the race:

```bash
# Start with 1 worker first to build caches (debug mode only)
cd ~/live/ralph-trades-v3/engine && source .venv/bin/activate
POSTGRES_PASSWORD='ralph' python3 -m src.coordinator --workers 1 &
sleep 300  # Wait 5 minutes for caches
pkill -f coordinator
# Then restart with 5 workers via systemd
sudo systemctl start ralph-engine
```

**Proper Fix (TODO):**
Add file-level locking in `DataLoader.get_data()` to prevent concurrent cache builds for same instrument.

---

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

## Fixed Issues

### 0. V3.8.1 Engine Bugs - Strategy Lookup & Timeframe Preservation (V3.8.1)

**Status:** FIXED in V3.8.1 (2026-01-31, commit `567e511`)

**Symptoms:**
1. Engine loop errors: `KeyError: 'Opening Range Breakout'` (or other full strategy names)
2. Optimizer fails to record timeframe: `TypeError: unhashable type: 'NoneType'`
3. Corrupted optimizer states with `base_timeframe: null` or `base_timeframe: undefined`

**Fix:**
```python
# 1. Use strategy_type_id instead of name
strategy_type_id = strategy_type["id"]  # "orb", not "Opening Range Breakout"
strat = STRATEGY_REGISTRY.get(strategy_type_id.lower())

# 2. Preserve timeframe after extraction
base_timeframe = params.pop("base_timeframe", "1m")
params["base_timeframe"] = base_timeframe  # Put it back!
```

---

### 0. Thompson Sampling Bandit Over-Convergence (V3.6.2)

**Status:** FIXED in V3.6.2 (2026-01-30)

**Symptom:** Leaderboard shows all winners are the same strategy type.

**Fix:** Reset bandit weights to uniform priors (see RUNBOOK.md Emergency Procedures).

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
