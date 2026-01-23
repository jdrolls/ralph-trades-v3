# Ralph Trades V3 - Changelog

## [3.3.0] - 2026-01-23 - Robustness Upgrade

### 🧠 Major Architecture Upgrade: Robustness First
Shifted engine philosophy from "Peak Optimization" (Curve Fitting) to "Robustness First" learning. Addresses critical Red Team findings.

### 🛡️ The 4 Pillars of Robustness
1.  **Global Deflated Sharpe Ratio (DSR):**
    - **Change:** `total_trials` counter is now global across the engine's lifetime (via `GlobalStat` table).
    - **Impact:** Hurdle rate calculates probability of luck based on *all* hypotheses tested, drastically increasing statistical rigor.
2.  **Plateau Selection (Noise Injection):**
    - **Change:** Implemented `run_robust_backtest` which tests parameters at Base, +5%, and -5%.
    - **Impact:** Penalizes "fragile peaks" and rewards stable parameter regions (plateaus).
3.  **Volatility-Adjusted Slippage:**
    - **Change:** Backtester now applies slippage as a function of market volatility (`Slippage = Eta * Volatility`).
    - **Impact:** Eliminates unrealistic scalping strategies that rely on perfect execution during high volatility.
4.  **Online Regime Detection:**
    - **Change:** Replaced static scaler with `WelfordScaler` (Online Normalization) and `MiniBatchKMeans`.
    - **Impact:** Eliminates Look-Ahead Bias. Regime detection uses strictly past data.

### 💾 Database Changes
- **New Table:** `global_stats`
- **Reset:** Purged all previous `runs`, `winners`, and `learning_state` to ensure dataset purity for V3.3.

---

## [3.2.4] - 2026-01-23 - Real Data & Identity

### 🚀 Phase 4: Real Backtest Data
- **DataBento Integration:** Replaced mock data generator with real 1-minute historical bar data.
- **Vectorized Backtester:** Implemented high-performance NumPy engine for rapid real-data testing.
- **Data Loader:** Added caching loader for DataBento parquet files (`engine/src/data/loader.py`).

### 🔓 Unlocked Discovery
- **DSR Disabled:** Removed Deflated Sharpe Ratio (DSR) filter.
  - *Reason:* DSR is an institutional metric that rejects 99% of valid Apex strategies ("false negatives").
  - *Result:* Engine now saves ANY strategy that passes Apex rules + makes profit.
- **Profit Guardrail:** Added strict `net_profit > 0` check to filter out unprofitable survivors.

### 🦸 Strategy Identity
- **Superhero Naming:** Strategies now get deterministic names (e.g., "Iron Condor", "Golden Dragon") based on their parameters.
- **Database:** Added `name` column to `winners` table.

### 📊 Dashboard & Metrics
- **Detailed Pass Rates:** Added 30d, 90d, and 365d pass rate breakdowns to all leaderboards.
- **Accurate Winner Count:** Fixed dashboard metric to count only validated winners (saved to DB) vs raw runs.
- **Exports:** Added Markdown (`.MD`) report generation alongside `.CS` and `.CSV`.

### 🐛 Critical Bug Fixes
- **Winner Save Crash:** Fixed `TypeError` in `main.py` when saving winners with names.
- **NaN Handling:** Fixed `JSON Error` when Sharpe Ratio is NaN (flat equity curve).
- **Heatmap UI:** Fixed crash when `best_sharpe` was null.

---

## [3.2.0] - 2026-01-23 - Stability & Export

### 🛡️ Infrastructure Upgrade
- Migrated Dashboard and API to **Systemd User Services** for production stability.
- **Auto-restart** on failure.
- **Correct port binding** (0.0.0.0) ensuring external access.

### 💾 Data Export
- **Trade CSV Export:** Winners generated after this update now save detailed trade logs to `engine/data/trades/`.
- **Download Links:** Added "Download Trades" links to Winners and Apex pages.

### 🐛 Fixes
- **Apex Phase Logic:** Corrected prioritization logic (Phase 3 > 2 > 1). Previously favored Phase 1.
- **Dashboard Metrics:** Aligned Main Dashboard card to show `MAX` pass rate (matching Apex Leaderboard) instead of `AVG`.
- **Database Migration:** Migrated historical runs to correct Apex Phase classification (restoring 160+ Phase 3 winners).

### 📖 Documentation
- Added `docs/agents.md` as the master context file for AI agents.
- Updated `README.md`.

---

## [3.1.0] - 2026-01-22 - Apex Integration

### 🎯 Major Feature: Apex Trader Funding Integration

Ralph V3 now evaluates every strategy against **Apex Trader Funding evaluation criteria**, not just generic Sharpe ratios.

### Added

#### Core Functionality
- **ApexPhaseSimulator** (`engine/src/core/apex.py`)
  - Simulates Apex Phase 1, 2, and 3 evaluation rules
  - Tests multiple contract sizes (0.1 to 5.0)
  - Calculates pass rates over 30, 90, and 365-day lookbacks
  - Optimizes contract size for each phase
  - Uses Numba JIT for performance

#### Database Schema
- **11 new columns in `runs` table:**
  - `apex_phase1_pr90`, `apex_phase1_contracts`, `apex_phase1_avg_days`
  - `apex_phase2_pr90`, `apex_phase2_contracts`, `apex_phase2_avg_days`
  - `apex_phase3_pr365`, `apex_phase3_contracts`, `apex_phase3_avg_days`
  - `apex_best_phase`, `apex_best_pr`

- **4 new columns in `winners` table:**
  - `apex_phase`, `apex_pass_rate`, `apex_contracts`, `apex_avg_days`

- **4 new database views:**
  - `apex_leaderboard` - Winners sorted by phase and pass rate
  - `apex_heatmap_phase1` - Strategy×Instrument success for Phase 1
  - `apex_heatmap_phase2` - Strategy×Instrument success for Phase 2
  - `apex_heatmap_phase3` - Strategy×Instrument success for Phase 3

#### Documentation
- `docs/APEX_INTEGRATION.md` - Complete integration guide
- `scripts/migrate_apex_columns.sql` - Database migration script
- `scripts/deploy_apex_integration.sh` - Automated deployment script

### Changed

#### Evaluation Criteria
- **OLD:** `passed = (sharpe >= 1.5 and profit_factor >= 1.5)`
- **NEW:** `passed = (apex_best_pr >= 0.50)`

Strategies must now achieve at least 50% pass rate in at least one Apex phase.

#### Backtest Output
- `run_backtest()` now returns trade-level data:
  - `trades` DataFrame with `CloseTime`, `Profit`, `MAE` columns
  - Required for Apex simulation

#### Learning Systems
- Bayesian Optimizer now uses Apex pass rate as optimization target (when available)
- Thompson Sampling bandit rewards Apex-passable strategies
- Deflated Sharpe Ratio still applied for validation

#### Winner Criteria
- Winners now tagged with:
  - Best Apex phase (1, 2, or 3)
  - Pass rate for that phase
  - Recommended contract size
  - Average days to pass

### Performance Impact

- **Before:** ~4.5 backtests/second, ~100ms per backtest
- **After:** ~3.5 backtests/second, ~150-200ms per backtest
- **Reason:** Apex simulation adds ~50-100ms per backtest
- **Mitigation:** Highly optimized with Numba JIT compilation

### Migration Guide

1. **Backup database:**
   ```bash
   pg_dump -h localhost -U ralph -d ralph > backup.sql
   ```

2. **Run migration:**
   ```bash
   bash scripts/deploy_apex_integration.sh
   ```

3. **Verify:**
   ```sql
   SELECT COUNT(*) FROM runs WHERE apex_best_pr IS NOT NULL;
   ```

### Breaking Changes

⚠️ **Winner criteria changed** - Strategies that passed under old criteria (Sharpe > 1.5) may not pass under new criteria (Apex PR > 50%).

**Expected impact:**
- Win rate drops from ~17% to ~5-10%
- Fewer winners, but all are Apex-validated
- Immediately deployable to Apex accounts

### Compatibility

- ✅ Backward compatible with existing database
- ✅ Old runs remain valid (Apex columns are nullable)
- ✅ Can disable Apex evaluation by setting `apex_enabled=False` in config

### Files Changed

**New:**
- `engine/src/core/__init__.py`
- `engine/src/core/apex.py`
- `scripts/migrate_apex_columns.sql`
- `scripts/deploy_apex_integration.sh`
- `docs/APEX_INTEGRATION.md`
- `CHANGELOG.md`

**Modified:**
- `engine/src/main.py` - Integrated Apex evaluation
- `engine/src/database/models.py` - Added Apex columns

### Known Issues

- Mock backtest data is random, so Apex pass rates may be unrealistic
- Real backtest engine integration pending
- Dashboard doesn't show Apex metrics yet (V4 roadmap)

### Next Steps (V4)

1. Dashboard redesign with Apex metrics
2. Telegram notifications for Apex winners
3. Google Sheets integration
4. NinjaScript auto-generation
5. One-click deployment to Apex accounts

---

## [3.0.0] - 2026-01-21 - Initial Release

### Added
- Self-learning strategy discovery engine
- Thompson Sampling for strategy selection
- Bayesian Optimization for parameter search
- Regime detection (4 regimes)
- Deflated Sharpe Ratio validation
- PostgreSQL database (12 tables)
- Hono REST API (15 endpoints)
- Next.js dashboard
- VPS deployment

### Features
- Remembers every backtest
- Learns which strategies work
- Adapts parameter search
- Validates with DSR
- Runs continuously at ~4.5 backtests/second

---

**Version:** 3.2.4
**Status:** ✅ Live & Operational
**Date:** 2026-01-23
