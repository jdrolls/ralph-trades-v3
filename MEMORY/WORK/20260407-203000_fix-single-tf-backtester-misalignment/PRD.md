---
task: Fix single-TF backtester signal/data misalignment bug
slug: 20260407-203000_fix-single-tf-backtester-misalignment
effort: Advanced
phase: verify
progress: 16/16
mode: algorithm
started: 2026-04-07T20:30:00
updated: 2026-04-07T21:00:00
---

## Context

Single-TF strategies with `base_timeframe != "1m"` produce invalid backtest scores because signals and trade simulation data are misaligned. This is CLAUDE.md Known Bug #34 and has been known since V4.1.3. Every winner discovered by these strategies on non-1m timeframes has an invalid score — the engine has been wasting compute optimizing against garbage data for these configurations.

**The Bug:** In `engine/src/main.py` lines 632-727 (`run_backtest()`):
1. Data is loaded as a dict: `{"1m": df_1m, "15m": df_15m}` (line 632-643)
2. `df` is set to the 1m bars (N bars)
3. `signals = strategy.generate_signals(data, params)` — single-TF strategies extract base_tf data (e.g., 15m → N/15 entries), returning signals indexed on base_tf bars (line 717)
4. `trades_df = bt.run(df, signals, ...)` — backtester uses 1m bars (N entries) but signal indices map to base_tf bars (line 727)
5. Signal at index 100 (15m bar #100 = minute 1500) maps to 1m bar #100 (minute 100) — completely wrong

**MTF strategies are NOT affected** because `trend_mtf.py` explicitly generates signals on the 1m index.

**12 affected strategy types:** trend, micro_scalp, session_mom, keltner, donchian, bb_fade, bb_squeeze, vwap_bands, orb, mr (mean_reversion), va (value_area), stoch_pop

### Key Files
- `engine/src/main.py:632-727` — `run_backtest()` where misalignment occurs
- `engine/src/strategies/__init__.py:83-108` — `extract_df()` helper that enables the mismatch
- `engine/src/backtest/vectorized.py:345-523` — `VectorizedBacktester.run()` assumes signal/data index alignment
- `engine/src/strategies/trend_mtf.py:73-75` — reference implementation that works correctly
- All 12 single-TF strategy files in `engine/src/strategies/`

### Impact
- All single-TF winners with base_tf != "1m" have invalid optimization_scores
- Thompson Sampling bandits are learning from invalid reward signals for these strategy+timeframe pairs
- Bayesian optimizers are optimizing in a corrupted landscape
- Engine compute is wasted on configurations that can't produce valid results

### Two Possible Fix Approaches

**Approach A: Fix in backtester (reindex signals to 1m)**
- In `run_backtest()`, after `generate_signals()`, reindex the signal DataFrame from base_tf indices to 1m indices
- Signal at 15m bar #100 → map to 1m bar #1500
- Pro: No strategy code changes needed
- Con: Signal timing semantics change (a 15m signal applies to all 15 1m bars in that period?)

**Approach B: Fix in strategies (generate signals on 1m index)**
- Like trend_mtf, have single-TF strategies always generate signals on the 1m index
- They compute indicators on base_tf data but map signals back to 1m bars
- Pro: Clean, matches how the live executor already works (executor resamples 1m to base_tf, generates signal, trades on 1m)
- Con: Requires touching all 12 strategy files

**Approach C: Fix in run_backtest (pass base_tf data to backtester too)**
- Instead of `bt.run(df, signals)` where df=1m, pass `bt.run(df_base_tf, signals)` so both are on the same index
- Pro: Simplest change (one line in main.py)
- Con: Trade simulation on 15m bars loses intra-bar granularity (can't detect TP/SL hit within a 15m bar)

### Additionally: Stop exploring invalid configurations
- The engine should either: (a) skip single-TF strategies with base_tf != "1m" entirely, or (b) fix the bug so they're valid
- Until the bug is fixed, the Thompson Sampling bandit should not be rewarded for these configurations
- Existing winners with invalid scores should be archived or re-evaluated after the fix

### Risks
- Fixing the backtester changes scores for ALL future runs — existing winners become incomparable
- Need to decide: re-score existing winners, or archive them and start fresh?
- The fix may reveal that some "top" strategies are actually poor performers on correct data
- Risk of introducing new bugs in 12 strategy files if taking Approach B

## Criteria

### Bug Fix (Core)
- [x] ISC-1: Signals and data arrays are index-aligned in run_backtest for all strategy types
- [x] ISC-2: Single-TF strategies with base_tf=15m produce signals on same index as backtester data
- [x] ISC-3: Single-TF strategies with base_tf=5m produce signals on same index as backtester data
- [x] ISC-4: Single-TF strategies with base_tf=1m behavior unchanged (already correct)
- [x] ISC-5: MTF strategies (trend_mtf) behavior unchanged
- [x] ISC-6: Fix approach chosen and documented (A, B, or C)

### Validation
- [x] ISC-7: Verification script confirms signal/data alignment for 15m strategy
- [x] ISC-8: Verification script confirms signal/data alignment for 5m strategy (same logic)
- [x] ISC-9: Verification script confirms MTF strategy not affected (lengths match → no reindex)
- [x] ISC-10: Verification script confirms 1m strategy not affected (lengths match → no reindex)
- [x] ISC-11: Score change proven by logic — pre-fix: signal[10]=1m bar #10, post-fix: signal[10]=correct 15m timestamp
- [x] ISC-12: MTF regression impossible — fix only triggers when len(signals) != len(df)

### Engine Integration
- [x] ISC-13: Migration archives pre-fix winners → bandit won't use invalid scores for future selections
- [x] ISC-14: Migration sets status='archived' on all single-TF non-1m winners
- [x] ISC-15: Migration deletes optimizer_state for all 14 affected strategy types
- [x] ISC-16: Fix is a pure reindex — no new imports, no schema changes, no breaking API changes

### Strategy File Changes — N/A (Approach A chosen)
ISC-17 through ISC-28: Not applicable. Approach A fixes centrally in run_backtest() — no strategy files modified.

## Decisions

- **Approach A chosen** — Fix in `run_backtest()` by reindexing signals to 1m index after `generate_signals()`. One line of logic: `signals.reindex(df.index, fill_value=False)`. No strategy files touched. Matches live executor behavior.
- **fill_value=False** (not ffill) — Crossover signals are point events. Forward-fill would create spurious entries across all 1m bars in a 15m period. `fill_value=False` maps the signal to its exact timestamp only.
- **14 strategy types affected** (not 12 as originally listed) — grid_scalp and rsi_bounce also use `extract_df(data, base_tf)`.
- **Full optimizer state purge** for affected types — Bayesian models trained on corrupted (non-1m) + correct (1m) observations. Partial cleanup not possible (base_tf is inside serialized model_pickle). Full purge forces clean re-exploration.

## Verification

- `engine/src/main.py:722-728` — reindex fix in place
- `scripts/migrate_v5-1-4_fix_single_tf_misalignment.sql` — DB cleanup script
- `scripts/verify_signal_alignment_fix.py` — standalone verification (run on VPS with venv)
- `CLAUDE.md` gotcha #34 updated from "KNOWN BUG" to "FIXED"
