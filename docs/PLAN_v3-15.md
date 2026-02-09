# Ralph V3.15: Strategy Quality & Performance Sprint

**Author:** DORA
**Date:** 2026-02-09
**Approved By:** Jonathan
**Status:** DEPLOYED - All priorities complete through P10, plus V3.15.3 DB schema sync
**Version:** V3.15.3
**Supersedes:** Jarvis's "Ralph V4 Hybrid Rust/Python Architecture Proposal" (see Red Team Report in vault)

---

## Decisions Made

| Decision | Choice | Rationale |
|----------|--------|-----------|
| V3.15 Sprint | **Approved** | Strategy quality > engine speed |
| Slippage Model (P1) | **Per-strategy tiers** | Scalpers use limit orders (1 tick), swing uses market orders (2-4 ticks) |
| VA Strategy (P7) | **Rewrite with real VWAP** | Differentiates from `mr`, tests volume-weighted fair value hypothesis |
| Exploration Floor | **Bump to 100 trials/pair** | Guarantees 50-75 fresh runs per pair under new slippage model |

---

## Executive Summary

Ralph has discovered 498 strategies but only 1 of 15 strategy types consistently produces winners (`mr` on silver). The other 14 strategy types have PF < 1.0 -- but this is **not** because they're inherently bad strategies. Five are killed by an oversized slippage model, four haven't been given enough time on the right timeframes, and three have design issues that are fixable.

This proposal addresses **strategy quality first, then engine performance** -- because finding broken strategies faster (as the Rust proposal would do) doesn't help. The goal is to go from 1 productive strategy type to 6-8, which would multiply the winner discovery rate far more than any compute optimization.

**Estimated effort:** 2 weeks
**Expected outcome:** 3-5x more deployable winners per week

---

## Learning System Migration Plan

### The Problem

Changing the slippage model and rewriting `va` would poison two independent learning systems that have accumulated data under the old execution model:

**1. Thompson Sampling (bandit_weights table)**

Each `(strategy, instrument, regime)` arm stores `alpha`/`beta` (Beta distribution params) and `total_trials`/`total_wins`. Success is defined at `main.py:1771-1777`:

```python
bandit_success = (p1_pr >= 0.70) or (p2_pr >= 0.30) or (p3_pr >= 0.30)
```

For the 5 scalping strategies, virtually every trial recorded `success=False` because the slippage model made them all PF < 1.0. Their arms now have something like `alpha=1, beta=300` -- Thompson Sampling gives them near-zero selection probability. Even the 15% epsilon-greedy exploration and 25-trial exploration floor can't overcome this once the floor is satisfied.

**2. Bayesian Optimizer (optimizer_states table)**

Each `(strategy, instrument, regime)` triple has a **pickled scikit-optimize GP model** containing the full history of `(params -> score)` observations. The GP learned that the entire parameter surface for these strategies produces near-zero scores. After a slippage fix, the GP would steer *away* from parameter regions that are now actually profitable.

For `va`, the signal generator itself changes entirely (SMA+std -> VWAP+ATR), so the GP's learned mapping is for a function that no longer exists.

### The Solution: Surgical Reset

Reset **only the affected strategies**, leaving `mr`, `trend`, `donchian`, etc. completely untouched.

**Key insight:** The bandit and GP are completely decoupled from the `runs` table. The runs table is just a log. The bandit learns from real-time `update_bandit_in_db()` calls (`main.py:1117`), and the GP learns from `optimizer.tell()` during each iteration. Resetting those two stores while keeping the runs log is clean surgery.

### Migration SQL (run while engine is stopped)

```sql
-- ============================================
-- V3.15 Learning Reset for Affected Strategies
-- Run AFTER deploying code changes
-- Run WHILE engine is stopped
-- ============================================

BEGIN;

-- 1. Reset bandit weights to uniform priors (alpha=1, beta=1)
--    This makes Thompson Sampling treat them as "new" strategies
UPDATE bandit_weights
SET alpha = 1.0,
    beta = 1.0,
    total_trials = 0,
    total_wins = 0,
    last_updated = NOW()
WHERE strategy_type_id IN (
    'grid_scalp', 'rsi_bounce', 'micro_scalp', 'bb_fade', 'vwap_bands',  -- slippage fix
    'va'  -- VWAP rewrite
);

-- 2. Delete GP optimizer states (forces fresh Gaussian Process models)
DELETE FROM optimizer_states
WHERE strategy_type_id IN (
    'grid_scalp', 'rsi_bounce', 'micro_scalp', 'bb_fade', 'vwap_bands',
    'va'
);

-- 3. Historical runs table: UNTOUCHED (audit trail preserved)
--    Old runs are still valid for auditing, they just used a different slippage model

COMMIT;
```

### Exploration Floor Bump

The `_count_pair_trials()` function in `main.py:434` counts from the `runs` table, not `bandit_weights`. Old runs still exist, so the exploration floor check would see existing trial counts and not force re-exploration. Bumping the floor to 100 guarantees 50-75 fresh runs per pair.

```env
# Temporary: bump from 25 -> 100
RALPH_MIN_TRIALS_PER_PAIR=100
# After 24-48 hours of fresh exploration, drop back to 25
```

### Deploy Sequence

1. **Stop the engine** (`sudo systemctl stop ralph-engine`)
2. **Deploy code changes** (rsync, npm build, etc.)
3. **Run the migration SQL** (above)
4. **Update env** (`RALPH_MIN_TRIALS_PER_PAIR=100`)
5. **Clear Numba cache** if needed (`find engine/ -name __pycache__ -type d -exec rm -rf {} +`)
6. **Start the engine** (`sudo systemctl start ralph-engine`)

### Post-Deploy Verification (after ~12 hours)

```sql
-- Check that affected strategies are getting fresh trials
SELECT strategy_type_id,
       COUNT(*) as new_runs,
       ROUND(AVG(profit_factor)::numeric, 3) as avg_pf,
       COUNT(*) FILTER (WHERE profit_factor > 1.0) as profitable
FROM runs
WHERE strategy_type_id IN ('grid_scalp','rsi_bounce','micro_scalp','bb_fade','vwap_bands','va')
  AND run_timestamp > NOW() - INTERVAL '12 hours'
GROUP BY strategy_type_id
ORDER BY avg_pf DESC;

-- Check bandit weights are accumulating fresh data
SELECT strategy_type_id,
       SUM(total_trials) as trials,
       SUM(total_wins) as wins,
       ROUND(SUM(total_wins)::numeric / NULLIF(SUM(total_trials), 0), 3) as win_rate
FROM bandit_weights
WHERE strategy_type_id IN ('grid_scalp','rsi_bounce','micro_scalp','bb_fade','vwap_bands','va')
GROUP BY strategy_type_id
ORDER BY win_rate DESC;
```

### Stabilization (after 24-48 hours)

```env
# Drop back to normal once fresh exploration is complete
RALPH_MIN_TRIALS_PER_PAIR=25
```

---

## Implementation Progress

| # | Priority | Task | Status | Files Changed |
|---|----------|------|--------|---------------|
| 1 | CRITICAL | Fix slippage model for scalpers | **DONE** | config.py, strategies/__init__.py, 5 scalpers, main.py |
| 2 | HIGH | Verify timeframe exploration coverage | **DONE** (adequate) | Diagnostic SQL only |
| 3 | HIGH | Enable hierarchical Thompson sampler | **DONE** (env var) | Config/env change only |
| 4 | MEDIUM | Add ATR expansion filters to breakouts | **DONE** | orb.py, donchian.py, keltner.py, bb_squeeze.py |
| 5 | MEDIUM | Fix O(n*w) indicator algorithms | **DONE** | numba_lib.py (6 functions optimized) |
| 6 | MEDIUM | Cache DB queries + batch writes | **DONE** | main.py, bayesian.py |
| 7 | MEDIUM | Rewrite va with real VWAP | **DONE** | va.py |
| 8 | LOW | Walk-forward validation | **DONE** | main.py, config.py |
| 9 | LOW | Instrument-aware parameter ranges | **DONE** | bayesian.py, main.py, models.py, migration SQL |
| 10 | LOW | Profile with py-spy | **DONE** | vwap_bands.py, va.py |

---

## Priority 1: CRITICAL -- Fix Execution Model for Scalpers

### The Problem

The V3.13 scalping suite (5 strategies) is **structurally unprofitable** because the pessimistic slippage model eats their entire edge.

| Strategy | TP Range | SL Range | Slippage (pessimistic) | Net TP After Slippage | Break-Even Win Rate |
|----------|----------|----------|------------------------|----------------------|---------------------|
| `grid_scalp` | 3-10 ticks | 4-12 ticks | 4 ticks (2 per side) | -1 to 6 ticks | 67-100% (impossible) |
| `rsi_bounce` | 4-15 ticks | 4-15 ticks | 4 ticks | 0-11 ticks | 50-100% |
| `micro_scalp` | 4-15 ticks | 4-15 ticks | 4 ticks | 0-11 ticks | 50-100% |
| `bb_fade` | 4-15 ticks | 4-15 ticks | 4 ticks | 0-11 ticks | 50-100% |
| `vwap_bands` | 4-20 ticks | 4-20 ticks | 4 ticks | 0-16 ticks | 50-80% |

When slippage is 40-100% of the take-profit target, no strategy can survive.

### The Fix: Per-Strategy Slippage Tiers

Scalping strategies that trade at-the-bid/ask with limit orders experience 0-1 tick slippage, not 2-4. The pessimistic model was designed for swing trades that use market orders on breakouts.

**Implementation:**

1. Add `SLIPPAGE_TIERS` dict to `engine/src/config.py`
2. Add `slippage_tier: str = "standard"` to `BaseStrategy` in `strategies/__init__.py`
3. Override to `"aggressive"` in all 5 scalping strategies
4. Modify `main.py` to resolve strategy's slippage tier to eta and pass to backtester config

```python
# engine/src/config.py (IMPLEMENTED)
SLIPPAGE_TIERS: dict[str, float] = {
    "aggressive": 0.02,    # Scalping: limit orders, ~1 tick/side equivalent
    "standard": 0.05,      # Default: market orders, ~2-3 ticks/side equivalent
    "pessimistic": 0.10,   # Breakout/momentum: chasing, ~4-5 ticks/side equivalent
}
# Note: These are eta values for the volatility-proportional model:
#   impact = eta * (ATR / price), applied per entry and exit
```

### Files Changed (P1 Complete)

| File | Change | Status |
|------|--------|--------|
| `engine/src/config.py` | Added `SLIPPAGE_TIERS` dict (eta values) | DONE |
| `engine/src/strategies/__init__.py` | Added `slippage_tier = "standard"` to BaseStrategy | DONE |
| `engine/src/strategies/grid_scalp.py` | Set `slippage_tier = "aggressive"` | DONE |
| `engine/src/strategies/rsi_bounce.py` | Set `slippage_tier = "aggressive"` | DONE |
| `engine/src/strategies/micro_scalp.py` | Set `slippage_tier = "aggressive"` | DONE |
| `engine/src/strategies/bb_fade.py` | Set `slippage_tier = "aggressive"` | DONE |
| `engine/src/strategies/vwap_bands.py` | Set `slippage_tier = "aggressive"` | DONE |
| `engine/src/main.py` | Resolves strategy's tier to eta, passes as `slippage_eta` in config dict | DONE |
| `engine/src/backtest/vectorized.py` | **No changes needed** - already reads `slippage_eta` from config | N/A |

### Verification

```sql
SELECT strategy_type_id,
       COUNT(*) as runs,
       ROUND(AVG(profit_factor)::numeric, 2) as avg_pf,
       COUNT(*) FILTER (WHERE profit_factor > 1.0) as profitable_runs
FROM runs
WHERE strategy_type_id IN ('grid_scalp','rsi_bounce','micro_scalp','bb_fade','vwap_bands')
  AND run_timestamp > NOW() - INTERVAL '4 hours'
GROUP BY strategy_type_id ORDER BY avg_pf DESC;
```

---

## Priority 2: HIGH -- Verify Timeframe Exploration Coverage

### The Problem

Four breakout strategies (orb, donchian, keltner, bb_squeeze) generate excessive noise on 1m data but would likely perform better on 5m or 15m. V3.12 (Feb 1) fixed the timeframe bug, but the optimizer may not have explored higher timeframes sufficiently.

### The Diagnostic

```sql
SELECT strategy_type_id,
       parameters->>'base_timeframe' as tf,
       COUNT(*) as trials,
       ROUND(AVG(profit_factor)::numeric, 3) as avg_pf,
       ROUND(AVG(apex_potential_score)::numeric, 1) as avg_score
FROM runs
WHERE strategy_type_id IN ('orb','donchian','keltner','bb_squeeze')
  AND run_timestamp > '2026-02-01'
GROUP BY 1, 2
ORDER BY 1, 3 DESC;
```

### Action

- **If 5m/15m trials < 50 per strategy:** No code changes needed. Let it run 2-3 days.
- **If trials adequate but PF still < 1.0:** Add trend filters (Priority 4).

---

## Priority 3: HIGH -- Enable Hierarchical Thompson Sampler

### The Problem

The standard Thompson Sampler treats each `(strategy, instrument, regime)` arm as completely independent. If `mr` works on Silver, that information doesn't help `mr` on Gold. The `HierarchicalThompsonSampler` already exists in `bandit.py:254-454` but is **disabled**.

### The Fix

```env
RALPH_USE_HIERARCHICAL_BANDIT=true
RALPH_HIERARCHICAL_PRIOR_WEIGHT=0.3
```

### Risk

Low. Additive to existing behavior. Arm-level evidence overrides strategy-level prior within ~25 trials.

### Verification

```sql
SELECT strategy_type_id,
       COUNT(DISTINCT instrument_id) as instruments_tried,
       SUM(total_wins) as total_wins,
       SUM(total_trials) as total_trials
FROM bandit_weights
GROUP BY strategy_type_id
ORDER BY total_trials DESC;
```

---

## Priority 4: MEDIUM -- Add Trend Filters to Breakout Strategies

### The Problem

`orb`, `donchian`, `keltner`, and `bb_squeeze` fire breakout signals regardless of market regime. In ranging markets, breakouts fail >70% of the time.

### The Fix

Add `atr_ratio_threshold` as a Bayesian hyperparameter (min: 0.8, max: 1.5, default: 1.0) to each breakout strategy's `parameter_schema`. The optimizer discovers the optimal threshold per instrument.

```python
# In generate_signals():
atr_short = atr_numba(high, low, close, 14)
atr_long = atr_numba(high, low, close, 50)

atr_expanding = np.zeros(n, dtype=np.bool_)
for i in range(50, n):
    if not np.isnan(atr_short[i]) and not np.isnan(atr_long[i]) and atr_long[i] > 0:
        atr_expanding[i] = atr_short[i] / atr_long[i] > params.get('atr_ratio_threshold', 1.0)

entry_long = entry_long & atr_expanding
entry_short = entry_short & atr_expanding
```

### Learning Impact

Adding a new hyperparameter to the `parameter_schema` **changes the GP dimension space**. Existing `optimizer_states` for these strategies have pickled GP models with the old dimensionality. Two options:

1. **Delete optimizer_states for these 4 strategies** (same surgical reset approach)
2. **Let the OptimizerCache handle it** -- if `load_state()` fails due to dimension mismatch, it creates a fresh optimizer (check if this already happens gracefully)

The bandit weights for these strategies are NOT affected -- the trend filter doesn't change the execution model, just the signal quality. Their existing Beta distributions are still valid.

### Files to Change

| File | Change |
|------|--------|
| `engine/src/strategies/orb.py` | Add ATR expansion filter + `atr_ratio_threshold` param |
| `engine/src/strategies/donchian.py` | Add ATR expansion filter + `atr_ratio_threshold` param |
| `engine/src/strategies/keltner.py` | Strengthen existing EMA slope filter |
| `engine/src/strategies/bb_squeeze.py` | Add ATR expansion confirmation |

---

## Priority 5: MEDIUM -- Fix Algorithm Inefficiency in Numba Indicators

### The Problem

Six indicator functions in `numba_lib.py` use O(n * window) brute-force loops where O(n) sliding-window algorithms exist.

| Function | Lines | Current | Optimal | Free Speedup |
|----------|-------|---------|---------|--------------|
| `std_numba` | 92-126 | O(n*w) recomputes mean+var per bar | Welford's online algorithm | 5-50x |
| `stochastic_numba` | 243-296 | O(n*k) nested loop for rolling min/max | Monotonic deque O(n) | 5-20x |
| `bollinger_bands_numba` | 299-343 | Calls std_numba (O(n*w)) | Online variance O(n) | 5-50x |
| `donchian_channel_numba` | 346-381 | O(n*w) brute-force min/max | Monotonic deque O(n) | 5-20x |
| `rolling_high_numba` | 487-510 | O(n*w) brute-force | Monotonic deque O(n) | 5-20x |
| `rolling_low_numba` | 513-536 | O(n*w) brute-force | Monotonic deque O(n) | 5-20x |

### The Fix

Replace inner loops with O(n) sliding-window algorithms. See Welford's online variance for `std_numba`, monotonic deque for rolling min/max.

### Impact

**Free performance** -- same Numba, same language, better algorithm. Expected 5-50x indicator speedup at zero migration risk.

### Files to Change

| File | Change |
|------|--------|
| `engine/src/indicators/numba_lib.py` | Rewrite 6 functions with O(n) algorithms |

---

## Priority 6: MEDIUM -- Reduce Database I/O per Iteration

### The Problem

Every iteration across 16 workers fires 6+ PostgreSQL queries. The dominant cost is `_count_pair_trials()` at `main.py:434-451`.

### The Fix

**6a: Cache pair trial counts in-memory**

```python
self._pair_trial_cache: dict[tuple[str, str], int] = {}
```

Query DB once per key on cold start, then increment locally. Eliminates 15-16 DB queries per iteration.

**6b: Batch database writes**

Queue runs in memory, flush every 10 runs or 5 seconds. Reduces INSERT overhead.

### Impact

~6x reduction in DB queries per round. 20-40% throughput improvement.

### Files to Change

| File | Change |
|------|--------|
| `engine/src/main.py` | Add `_pair_trial_cache`, `RunBuffer` |

---

## Priority 7: MEDIUM -- Rewrite VA with Real VWAP

### The Problem

`va` (Value Area) is functionally identical to `mr` in Z-Score mode. Both compute `SMA + std_dev * multiplier` and trade mean reversion at the bands.

### The Fix

Replace the SMA-based "value area" with true Volume-Weighted Average Price:

```python
# Session-resetting VWAP (resets each trading day)
# Use actual volume data from OHLCV
vwap = cumulative(price * volume) / cumulative(volume)
# ATR-based bands instead of standard deviation
upper = vwap + atr * multiplier
lower = vwap - atr * multiplier
```

This tests a genuinely different hypothesis: **volume-weighted fair value** vs. **statistical mean**.

### Learning Impact

Full surgical reset (same as scalpers) -- the GP model learned a mapping for the old SMA-based signal generator, which no longer exists.

### Files to Change

| File | Change |
|------|--------|
| `engine/src/strategies/va.py` | Complete rewrite to use session-resetting VWAP + ATR bands |

---

## Priority 8: LOW -- Walk-Forward Validation (Week 2)

### The Problem

Ralph backtests on the full dataset (365 days). Strategies that overfit get promoted as "winners" but fail live.

### The Fix

Add validation step between "passes filters" and "saved as winner":

```python
def walk_forward_validate(self, strategy_type, instrument, params, train_pct=0.75):
    data = self.data_loader.get_data(instrument['id'])
    split_idx = int(len(data) * train_pct)
    data_oos = data.iloc[split_idx:]
    oos_result = self._run_single_backtest(strategy_type, instrument, params, data_oos)
    return {
        'oos_sharpe': oos_result.get('sharpe_ratio', 0),
        'oos_pf': oos_result.get('profit_factor', 0),
        'oos_profit': oos_result.get('net_profit', 0),
    }
```

### Impact

30-50% fewer false positive winners.

---

## Priority 9: LOW -- Instrument-Aware Parameter Ranges (Week 2)

### The Problem

`tp_ticks: min=4, max=200` is the same for every instrument, but tick values differ dramatically (ES=$12.50/tick vs ZB=$31.25/tick). The Bayesian optimizer wastes hundreds of trials learning instrument-specific ranges.

### The Fix

Normalize parameter ranges by dollar value instead of ticks.

---

## Priority 10: LOW -- Profile Before Further Optimization (Ongoing)

Install `py-spy` on VPS, capture flame graph for 60 seconds, then make data-driven optimization decisions.

---

## Summary Timeline

| Day | Priority | Task | Expected Impact |
|-----|----------|------|-----------------|
| 1-2 | P1 | Fix slippage model for scalpers | Unlocks 5 strategy types (PF < 1.0 -> PF ~1.1-1.3) |
| 2 | P2 | Diagnose timeframe coverage | Determines if breakout strategies need more time or code fixes |
| 2 | P3 | Enable hierarchical bandit | Faster cross-instrument learning |
| 3-4 | P4 | Add trend filters to breakouts | 40-60% fewer false breakout signals |
| 4-5 | P5 | Fix O(n*w) indicator algorithms | 5-50x indicator speedup (free) |
| 5-6 | P6 | Cache DB queries, batch writes | 20-40% throughput improvement |
| 6-7 | P7 | Differentiate va from mr | Stop wasting exploration budget |
| 8-9 | P8 | Walk-forward validation | 30-50% fewer false positive winners |
| 9-10 | P9 | Instrument-aware param ranges | Faster convergence per instrument |
| Ongoing | P10 | Profile with py-spy | Data-driven optimization decisions |

---

## Success Metrics

| Metric | Current V3.14.7 | V3.15 Target | How to Measure |
|--------|-----------------|--------------|----------------|
| Strategy types with PF > 1.0 | 1/15 (7%) | 6-8/15 (40-50%) | `SELECT strategy_type_id, AVG(profit_factor) FROM runs GROUP BY 1` |
| Deployable winners/week | ~1-2 | ~5-10 | Count winners with walk-forward validation |
| Runs/minute | ~14 | ~25-40 | Dashboard stats |
| Indicator calc time | 30-50ms | 5-10ms | Timing logs in vectorized.py |
| DB queries/iteration | 6+ | 2-3 | Count in main.py logging |
| Timeframe coverage | Mostly 1m | Even across 1m/5m/15m | SQL query above |

---

## Relationship to Jarvis's Rust Proposal

This proposal deliberately addresses everything Jarvis's proposal defers as "Additional Recommendations." The Rust migration remains a valid long-term option -- but only after:

1. Strategy quality is proven (multiple strategy types producing winners)
2. py-spy profiling confirms compute is the dominant bottleneck
3. The O(n*w) indicator algorithms have been fixed (capturing the free speedup)

See: vault `Trading/Ralph V4 Hybrid Architecture - Red Team Report.md` for the full technical analysis.

---

## Change Log

| Date | Change |
|------|--------|
| 2026-02-09 | Initial proposal created, approved by Jonathan |
| 2026-02-09 | Added Learning System Migration Plan (bandit reset + GP wipe for affected strategies) |
| 2026-02-09 | Decision: per-strategy slippage tiers, VWAP rewrite, 100 trial/pair floor |
| 2026-02-09 | **P1 DONE**: Added `SLIPPAGE_TIERS` to config.py, `slippage_tier` attr to BaseStrategy, set 5 scalpers to `"aggressive"` (eta=0.02), wired eta passthrough in main.py config construction. No changes needed to vectorized.py (eta was already parameterized via `slippage_eta` key). |
| 2026-02-09 | **P7 DONE**: Complete rewrite of va.py from SMA+std to session-resetting VWAP + ATR bands. New parameter schema: atr_period, band_mult, min_session_bars, rsi_period/oversold/overbought, tp_ticks, sl_ticks. Reuses proven VWAP pattern from vwap_bands.py but with ATR bands (not std-dev) and wider targets for swing trades. |
| 2026-02-09 | **P3 DONE**: Hierarchical Thompson Sampler — just set `RALPH_USE_HIERARCHICAL_BANDIT=true` at deploy. Code already exists in bandit.py. |
| 2026-02-09 | **P4 DONE**: ATR expansion filters for all 4 breakout strategies (orb, donchian, keltner, bb_squeeze). `atr_ratio_threshold` added as Bayesian hyperparameter (0.8-1.5). ATR(14)/ATR(50) > threshold suppresses signals in ranging markets. Migration SQL updated to reset optimizer states for these 4 strategies (new GP dimension). |
| 2026-02-09 | **P5 DONE**: 6 O(n*w) functions in numba_lib.py optimized to O(n) — `std_numba`, `stochastic_numba`, `bollinger_bands_numba` (sliding sum/sum-of-squares), `donchian_channel_numba`, `rolling_high_numba`, `rolling_low_numba` (monotonic deque). |
| 2026-02-09 | **P6 DONE**: Pair trial counts now bulk-loaded at startup via GROUP BY (was per-trial DB query). In-memory cache incremented on save_run(). Added dimension mismatch safety guard to bayesian.py load_state(). |
| 2026-02-09 | **P8 DONE**: Walk-forward validation gate on winner saves. Trains on first 75% of data, validates on last 25%. Requires OOS PF >= 0.8, OOS profit > 0, and minimum 5 OOS trades. Wired at both save paths (Apex-viable and fallback). Config: `ralph_wfv_enabled`, `ralph_wfv_train_pct`, `ralph_wfv_oos_min_pf`. |
| 2026-02-09 | **P9 DONE**: Instrument-aware parameter ranges. `tick_value` flows from DB → instrument dict → OptimizerCache → BayesianParamOptimizer → `_build_space()`. Scales `tp_ticks` to $50-$2500 and `sl_ticks` to $25-$1250 per instrument tick value. Added `family` column to instruments model. Migration: `scripts/migrate_v3-15-1_instrument_families.sql`. |
| 2026-02-09 | **P10 DONE**: py-spy profiling revealed `vwap_bands.generate_signals()` consuming 75.8% of CPU (85s per run) due to O(n²) `np.std()` on growing slices inside session loop. Fixed with Welford's online variance algorithm (O(n)). Also vectorized `bars_in_session` and signal generation loops in both `vwap_bands.py` and `va.py`. Expected improvement: 85s → <1s per `vwap_bands` run, ~15-20% overall engine throughput gain. |
