# Ralph Trades V5.1.1 Documentation Index

See [CHANGELOG.md](../CHANGELOG.md) for version history.

---

## Quick Start

| Document | Purpose |
|----------|---------|
| [../AGENTS.md](../AGENTS.md) | **AI Agent entry point - START HERE** |
| [QUICKSTART.md](QUICKSTART.md) | Local development setup |
| [GIT_WORKFLOW.md](GIT_WORKFLOW.md) | Parallel-agent git rules + pre-flight worktree detection |
| [BACKTEST_EXECUTION_CONTRACT.md](BACKTEST_EXECUTION_CONTRACT.md) | Versioned transaction-cost units, fill profiles, provenance, and offline comparison |
| [VPS_VERIFICATION.md](VPS_VERIFICATION.md) | Render-proof pattern for verifying dashboard changes against real VPS data |
| [PA_CASH_LIFECYCLE.md](PA_CASH_LIFECYCLE.md) | Versioned funded-account cash, payout debit, receipts, costs, and rollout boundary |
| [INVENTORY_CUTOVER.md](INVENTORY_CUTOVER.md) | Resumable corrected-economics inventory manifest, coverage, and activation gate |
| [OPERATOR_ACTIVATION.md](OPERATOR_ACTIVATION.md) | Attended direct strategy activation CLI, result contract, and rollback |

---

## V5.1.1 Features (Dual-Mode Engine — 2026-03-15)

V5.1.1 decouples eval and PA optimization into independent loops with separate Thompson Sampling bandits, Bayesian optimizers, and winner criteria. 50K accounts. Dashboard worker allocation control. Includes V5.1.1 fixes for leaderboard scoring, NG contract size, legacy filter, and expandable sections.

| Feature | Description |
|---------|-------------|
| **Dual-Mode Engine** | 6 eval workers + 10 PA workers, each with independent TS bandits and Bayesian optimizers |
| **50K Accounts** | Switched from 100K to 50K (better $3K target / $2K drawdown ratio) |
| **Eval Winners** | Optimized for fast, reliable eval pass. Score: pass_rate × speed (0-100) |
| **PA Winners** | Optimized for dollar extraction. Score: survival_rate × avg_extraction ($ EV) |
| **Worker Control** | Dashboard sliders to reallocate eval/PA/refinement workers in real-time |
| **Safety Net Fix** | Fixed sign bug: floor was $3,100 ABOVE start balance, now correctly BELOW |
| **Burn-in** | 30 runs per strategy-instrument pair per mode (10 random + 20 Bayesian-guided) |

**Migration:** `scripts/migrate_v5-1.sql`

---

## V5.0 Features (Apex 4.0 Engine Overhaul — 2026-03-12)

V5.0 adapted Ralph to Apex Trader Funding's V4.0 rules. Superseded by V5.1's dual-mode architecture.

| Feature | Description |
|---------|-------------|
| **Apex 4.0 Simulator** | 2-mode system (Eval + PA). Eval: no consistency, no min days. PA: contract scaling, safety net, 50% consistency. |
| **EOD Drawdown** | End-of-Day trailing drawdown option (threshold updates at session close only) |
| **Legacy Archive** | 3,050 pre-V5 winners archived. Accessible via "Show Legacy" toggle or `?include_legacy=true` API param. |
| **Metals Suspended** | GC, SI, SIL, MGC, HG, PL inactive per Apex rules. 32 active instruments. |

**PRD:** [RALPH_5.0_PRD.md](RALPH_5.0_PRD.md) — V5 specification and Apex 4.0 rule details.

---

## V4.1 Features (CrossTrade Integration — 2026-03-30)

V4.1 replaces Tradovate with CrossTrade for multi-account order execution via cloud-routed webhooks.

| Feature | Description |
|---------|-------------|
| **CrossTrade Webhooks** | Semicolon-delimited key=value signal format, static Bearer auth, cloud-routed from any network |
| **Multi-Account Execution** | 5 sim accounts (SimRalph-1 through SimRalph-5), SimRalph-1 copy-trades to Apex PA |
| **Hot-Reload** | Executor polls DB every 60s for strategy changes — no restart needed |
| **Base TF Resampling** | Single-TF strategies with `base_timeframe != "1m"` get proper resampling from IBKR 1m bars |
| **Monthly Contract Roll** | Correct roll dates for quarterly vs monthly expiry cycles |
| **Position Reconciliation** | Startup + periodic DB vs NinjaTrader state comparison, orphan cleanup |

**Key files:** `engine/src/crosstrade/` (auth, client, trading), `engine/src/live/executor.py`

**Operational capability boundary:** [PRODUCTION_OPERATION_CAPABILITIES.md](PRODUCTION_OPERATION_CAPABILITIES.md) — typed, audited agent-operation handoff; the shipped executor remains unavailable until a separately reviewed adapter is installed.

**Safety doctrine:** [#860 retry-amplification cross-check](forward-testing/860-retry-amplification-cross-check.md) — named failure class + propose/validate/approve/enforce map for the live executor path.

---

## V4.0 Features (Live Trading + Performance Monitoring)

V4.0 adds live trading via Tradovate API, automated performance monitoring, and data refresh capabilities.

| Feature | Description |
|---------|-------------|
| **Tradovate Integration** | REST API client for order placement, position tracking, and account management on Tradovate demo/live |
| **Live Trading Dashboard** | 4 new pages: Live overview, Strategy Management (with search/pagination), Accounts, Position Monitor |
| **Performance Monitoring** | Automated winner re-evaluation detects strategy degradation over time |
| **Data Refresh** | Nightly systemd timer fetches fresh market data via Tradovate API |
| **Winner Re-evaluation** | Nightly systemd timer re-runs Apex simulation on all winners with current data |

**New Dashboard Pages:**
- `/live` - Live trading overview with system status
- `/live/strategies` - Enable/disable winners for live trading (2,192+ searchable)
- `/live/accounts` - Manage Tradovate SIM accounts
- `/live/positions` - Real-time position monitor with flatten controls

**New API Endpoints:** 13 endpoints under `/api/live/*` and `/api/performance/*`

**New Database Tables:** 6 tables (`winner_performance`, `sim_accounts`, `live_strategies`, `live_orders`, `live_positions`, `live_fills`)

**Migration:** `scripts/migrate_v4-0_all.sql`

---

## V4.0.4 Live Trading Fixes (2026-02-16)

Critical fixes for live trading deployment and dashboard accuracy.

| Fix | Description |
|-----|-------------|
| **Winner Status Filter** | `winners-available` endpoint now includes `validated` winners (was only `discovered`, excluding 425+ refined strategies) |
| **Score Display Fix** | Dashboard live page uses `apex_potential_score` (correct, 219.5) instead of `optimization_score` (pre-refinement, 70.6) |
| **live_enabled Cleanup** | Disable endpoint now clears `winners.live_enabled` flag (previously left stale, showing wrong button in explorer) |
| **Live Executor Service** | `ralph-live.service` is a **system-level** service (requires `sudo`), unlike other ralph services which are user-level |

**Key files changed:** `api/src/index.ts`, `dashboard/src/app/live/strategies/page.tsx`

**New service:** `ralph-live.service` — system-level systemd service for live strategy execution via Tradovate API. See RUNBOOK.md for operations.

---

## V4.0.3 Stale Refinement Cleanup (2026-02-15)

Refinement workers killed by SIGKILL during engine restarts leave winners stuck in `in_progress` forever (194 orphaned records over ~13 days).

| Feature | Description |
|---------|-------------|
| **Startup cleanup** | Coordinator resets ALL `in_progress` → `pending` on startup (guaranteed orphans) |
| **Periodic watchdog** | Every 30 min, resets records stuck `in_progress` for >4 hours |

**Key file:** `engine/src/coordinator.py` — `_reset_stale_refinements()` method

---

## V4.0.2 Per-Instrument Exploration Floor (2026-02-15)

7 new V4.0 instruments (ZC, ZS, ZW, ZM, ZL, MET, 6S) had only ~42-44 total runs vs 3,000-8,000+ for established instruments. `select_instrument()` used uniform `random.choice()` giving no preference to underexplored instruments.

| Feature | Description |
|---------|-------------|
| **Exploration floor** | Instruments below `RALPH_MIN_TRIALS_PER_INSTRUMENT` (375) are prioritized in selection |
| **In-memory cache** | `_instrument_trial_cache` derived from existing pair cache — no new DB queries |
| **Automatic catchup** | New instruments get priority until they reach 375 runs, then uniform random resumes |

**Configuration:** `RALPH_MIN_TRIALS_PER_INSTRUMENT=375` (default: 25 per-pair × 15 strategies)

---

## V4.0.1 Fixes (Duplicate Instruments, Service Paths, Logging)

V4.0.1 fixes four bugs introduced by the V4.0 migration.

| Fix | Description |
|-----|-------------|
| **Duplicate Instruments** | V4.0 migration created 11 instruments with short IDs alongside existing `.v.0` IDs. Merged data and removed duplicates. |
| **Service File Paths** | `ralph-data-refresh.service` and `ralph-winner-reeval.service` referenced `/home/ralph/` instead of `/home/administrator/`. Timers were firing but services immediately crashed. |
| **structlog Logging Crashes** | 37 logging calls across 7 files used structlog-style keyword args with stdlib logging. Converted to `%s` format strings. |
| **Contract Symbol Generation** | `get_front_month_symbol()` produced invalid symbols like `RTY.v.0H6` for `.v.0` instruments. Added `.v.0` stripping. |

**Migration:** `scripts/migrate_fix_duplicate_instruments.sql`

**Result:** 38 active instruments, all with `tradovate_symbol` set. Both nightly timers verified working (2026-02-15).

---

## V3.15.3 Features (DB Schema Sync)

9 of 15 strategies had stale DB `parameter_schema`, causing the Bayesian optimizer to build wrong search spaces. 4 strategies were completely broken (0 runs), 4 were degraded (wrong param ranges), and 1 was missing from the DB entirely.

| Fix | Description |
|-----|-------------|
| **Schema Sync** | Updated DB `parameter_schema` for 8 strategies to match Python code |
| **trend_mtf Added** | Inserted missing strategy into `strategy_types` table |
| **Optimizer Reset** | Deleted 40 stale optimizer_state rows with dimension mismatches |

**Migration:** `scripts/migrate_v3-15-3_schema_sync.sql`

---

## V3.15.0-V3.15.2 Features (Strategy Quality & Performance Sprint)

V3.15 addresses strategy quality -- most strategy types were structurally unprofitable due to execution model issues, not bad strategy logic.

| Feature | Version | Description |
|---------|---------|-------------|
| **Per-Strategy Slippage Tiers** | V3.15.0 | `aggressive` (eta=0.02) for scalpers, `standard` (eta=0.05) default, `pessimistic` (eta=0.10) for breakouts |
| **ATR Expansion Filters** | V3.15.0 | `atr_ratio_threshold` Bayesian hyperparameter (0.8-1.5) for `orb`, `donchian`, `keltner`, `bb_squeeze` |
| **VA Rewrite** | V3.15.0 | `va.py` rewritten from SMA+std (duplicate of `mr`) to session-resetting VWAP + ATR bands |
| **O(n) Indicators** | V3.15.0 | 6 Numba functions optimized from O(n*w) to O(n): std, bollinger, stochastic, donchian, rolling_high/low |
| **DB Pair Trial Cache** | V3.15.0 | `_count_pair_trials()` bulk-loaded at startup, incremented in-memory |
| **Hierarchical Thompson Sampler** | V3.15.0 | Enabled via `RALPH_USE_HIERARCHICAL_BANDIT=true` |
| **Learning Reset** | V3.15.0 | Bandit weights + optimizer states reset for 10 strategies after slippage/VA changes |
| **Walk-Forward Validation** | V3.15.1 | OOS gate: 75/25 train/test split, PF >= 0.8, profit > 0 on test data |
| **Tick-Scaled Params** | V3.15.1 | tp_ticks/sl_ticks ranges scaled by instrument tick_value |
| **O(n^2) Perf Fix** | V3.15.2 | Welford's online variance for vwap_bands (85s -> sub-second) |

**Plan doc:** [archive/plans/PLAN_v3-15.md](archive/plans/PLAN_v3-15.md)

---

## V3.14.7 Features (Dashboard Worker Count Fix)

**FIXED:** Dashboard hardcoded old worker counts (5 for discovery, 2+2 for refinement), overriding the API's correct defaults (16 and 4+12).

| Issue | Before | After |
|-------|--------|-------|
| **Stop refinement** | Dashboard sent `discovery_workers: 5` | Sends `{}`, API defaults to 16 |
| **Start refinement** | Dashboard sent `2+2=4` workers | Sends `{}`, API defaults to `4+12=16` |
| **Config/service file** | Defaults still said 5 workers | Updated to 16 everywhere |

**Files changed:** `dashboard/src/components/RefinementControl.tsx`, `engine/src/config.py`, `engine/src/coordinator.py`, `scripts/ralph-engine.service`, `engine/state/mode.json`

---

## V3.14.6 Features (Refinement Race Condition Fix)

**FIXED:** Refinement workers now claim unique winners via atomic row-level locking.

| Issue | Before | After |
|-------|--------|-------|
| **In-progress count** | 3 (workers fighting over same winners) | 12 (each worker has unique winner) |
| **Refinement throughput** | ~25% of expected | 100% - 12 winners refined in parallel |
| **Root cause** | SELECT + UPDATE race condition | `FOR UPDATE SKIP LOCKED` atomic claim |

**Key file:** `engine/src/main.py` - `run_refinement_loop()` method

**See:** [KNOWN_ISSUES.md](KNOWN_ISSUES.md) for full technical details.

---

## V3.14.4 Features (Per-Pair Exploration Floor)

**NEW:** Exploration now ensures every strategy-instrument pair gets 25 trials before Thompson Sampling takes over.

| Feature | Description |
|---------|-------------|
| **Per-pair minimum** | 25 trials per strategy × instrument pair (was 200 global per strategy) |
| **Auto-exploration** | New strategies/instruments automatically prioritized |
| **Better coverage** | 15 strategies × 38 instruments = 570 pairs, each fully explored |

**Also in V3.14.4:**
- Fixed duplicate systemd service causing zombie workers
- Updated RUNBOOK.md: user-level systemd only, 16 workers
- Added Thompson Sampler vs Winners explanation to KNOWN_ISSUES.md

---

## V3.14.3 Features (Bandit & Optimizer Fixes)

**FIXED:** Two critical bugs preventing proper Thompson Sampling learning.

| Issue | Fix |
|-------|-----|
| **Optimizer dimension mismatch** | Old pickled optimizer states had incompatible parameter schemas. Solution: `TRUNCATE optimizer_state` after schema changes |
| **Bandit success criteria mismatch** | Bandit used AND logic, winners used OR logic. Now aligned: `p1>=70% OR p2>=30% OR p3>=30%` |

**Also in V3.14.3:**
- Strategy distribution now balanced across all 15 types
- Bandit weights recording correctly
- Zero dimension errors in engine logs

**See:** [KNOWN_ISSUES.md](KNOWN_ISSUES.md) for full root cause analysis.

---

## V3.14.0 Features (Fractional Contract Sizing)

**NEW:** Contract size is now a Bayesian hyperparameter, enabling diverse strategies to pass Apex drawdown limits.

| Contract Size | Interpretation | DD Reduction |
|---------------|----------------|--------------|
| 0.1 | 1 micro | 10x |
| 0.5 | 5 micros | 2x |
| 1.0 | 1 full | 1x |
| 2.0 | 2 full | 0.5x |

---

## V3.13.0 Features (Scalping Suite for Phase 2/3)

**NEW:** 5 high-frequency scalping strategies designed to pass the 30% consistency rule.

| Strategy | Category | Trades/Day | Description |
|----------|----------|------------|-------------|
| `rsi_bounce` | mean_reversion | 20-40 | RSI extremes + ATR bands + rejection |
| `vwap_bands` | mean_reversion | 10-20 | VWAP deviation + RSI confirmation |
| `micro_scalp` | trend_following | 15-30 | EMA trend + RSI pullback |
| `bb_fade` | mean_reversion | 15-25 | Bollinger Band touch fade |
| `grid_scalp` | mean_reversion | 30-50+ | Range grid trading |

**Also in V3.13:**
- P2/P3 viability threshold lowered from 40% to 30%
- Total strategies: 10 → 15

---

## V3.12.0 Features (CRITICAL Timeframe Bug Fix)

**FIXED:** All 9 strategies had `extract_df(data, "1m")` hardcoded, completely breaking V3.8 timeframe exploration. Strategies now respect `base_timeframe` parameter.

| Issue | Before | After |
|-------|--------|-------|
| **5m trades** | 6,526 (MORE than 1m!) | ~0.42x of 1m trades ✅ |
| **15m trades** | 6,100 (MORE than 1m!) | ~0.23x of 1m trades ✅ |
| **1m trades** | 4,512 | 13,311 (baseline) |

**Files Fixed:** All 9 strategy files in `engine/src/strategies/`

---

## V3.11.2 Features (Profit Factor Threshold Fix)

Lowered `winner_min_profit_factor` from 1.2 to 1.05 to allow high phase-pass-rate strategies.

| Feature | Description |
|---------|-------------|
| **Lower PF Threshold** | Winners now require PF ≥ 1.05 (was 1.2) |
| **Rationale** | Strategies with 94% P1, 90% P2, 74% P3 pass rates were blocked at PF=1.10 |
| **Phase Pass Rates > PF** | For Apex trading, phase pass rates matter more than raw profit factor |

---

## V3.11.1 Features (Refinement Queue Fix)

Fixes orphaned in_progress refinement items and adds balanced phase selection.

| Feature | Description |
|---------|-------------|
| **Orphan Cleanup** | Refinement start/stop now resets stranded in_progress items |
| **Balanced Queue** | Refinement now takes top 4 from each phase (P1, P2, P3) |
| **API Version** | Health endpoint returns 3.11.1 |

---

## V3.11.0 Features (Exploration/Exploitation Rebalancing)

**NEW:** Fixes strategy diversity bias where 104/104 winners came from `mr` (Mean Reversion).

| Feature | Description |
|---------|-------------|
| **Exploration Floor** | Minimum 200 trials per strategy before Thompson Sampling dominates |
| **Epsilon-Greedy** | 15% random exploration to break rich-get-richer feedback loops |
| **UCB Acquisition** | Upper Confidence Bound instead of Expected Improvement for more exploration |
| **Phase Gating** | P2/P3 must hit 30% for full score (blocks P1-only winners) |
| **Consistency Penalty** | Penalizes strategies where single day dominates profits |

### V3.11 Configuration
```bash
# Environment variables (all have sensible defaults)
RALPH_EXPLORATION_EPSILON=0.15
RALPH_MIN_TRIALS_PER_STRATEGY=200
RALPH_PHASE_GATE_THRESHOLD=0.30
RALPH_CONSISTENCY_PENALTY_ENABLED=true
RALPH_USE_UCB_ACQUISITION=true
RALPH_UCB_KAPPA=2.576
```

---

## V3.10.2 Features (Systemd Services)

**NEW:** Production services now managed via systemd for auto-restart and boot persistence.

| Feature | Description |
|---------|-------------|
| **User-level engine service** | `~/.config/systemd/user/ralph-engine.service` |
| **User-level API/Dashboard** | `~/.config/systemd/user/ralph-*.service` |
| **16 Workers** | 16 workers on 32GB RAM server |
| **Auto-restart** | Services restart on crash automatically |

### V3.10.2 Key Commands
```bash
# Engine (user-level - NO sudo)
systemctl --user status ralph-engine
systemctl --user restart ralph-engine
journalctl --user -u ralph-engine -f

# API (user-level)
systemctl --user status ralph-api
systemctl --user restart ralph-api
```

---

## V3.10.0 Features (Triple Bottleneck Optimization)

**NEW:** Addresses three remaining bottlenecks after V3.9 Numba JIT optimization.

| Feature | Description |
|---------|-------------|
| **Numba Indicator Library** | All indicators (EMA, RSI, ATR, etc.) now JIT-compiled |
| **Apex Early-Exit** | Losing strategies exit in <1s (vs 35s full eval) |
| **Data Preloading** | Disabled due to multiprocessing conflict (see KNOWN_ISSUES) |
| **Run Distribution** | 41% fast (<1s), 24% medium (1-10s), 35% full Apex (>10s) |
| **~14 runs/minute** | With 16 workers (~2,500+/hour) |

### V3.10 Deployment Notes
- **Preloading disabled:** Each worker tried to load 26 instruments causing OOM
- **Clean restart required:** Use `pkill -f coordinator && sleep 3` before restart
- **See:** [RUNBOOK.md](RUNBOOK.md) for V3.10 deployment procedure

---

## V3.9.0 Features (Numba JIT Optimization)

**NEW:** 40x faster backtests via Numba JIT compilation. Core backtest loop compiled to native machine code.

| Feature | Description |
|---------|-------------|
| **Numba JIT Backtest** | Core loop: 4.6s → ~0.11s per backtest (40x faster) |
| **Signal Pre-filtering** | Skip 90-95% of bars when flat |
| **Pre-computed Session Close** | Flags stored in parquet cache (8000ms → 26ms) |
| **Batched Apex Simulation** | All starting dates in single Numba call |

### V3.9 Deployment Notes
- **Cache rebuild required:** Delete `engine/data/nt_exports/cache/*.parquet` after deploy
- **First load is slow:** ~12s per instrument to compute session close flags (one-time)
- **Numba warmup:** First run takes ~1.4s for JIT compilation (cached thereafter)

---

## V3.8.1 Features (Phase Weight Configuration)

**NEW:** Configurable phase weights for optimization prioritization. Most strategies excel at Phase 1 but struggle with Phase 2/3. Now you can focus discovery on specific phases.

| Feature | Description |
|---------|-------------|
| **Phase Weight Environment Variables** | `RALPH_PHASE1/2/3_WEIGHT` to prioritize phases |
| **Dashboard Fixes** | Fixed NaN% in pass rates, empty P1/P2/P3 tabs, variants dropdown |
| **Migration** | `scripts/migrate_v3-8-1_fix_category_view.sql` |

---

## V3.8.0 Features (Timeframe Exploration)

**NEW:** Timeframe is now a Bayesian hyperparameter. The engine automatically discovers optimal base timeframes (1m, 5m, 15m) for each strategy-instrument combination.

| Feature | Description |
|---------|-------------|
| **Timeframe as Hyperparameter** | Bayesian optimizer includes `base_timeframe` as categorical variable |
| **Automatic Discovery** | Engine explores 1m, 5m, 15m timeframes during optimization |
| **Database Storage** | `base_timeframe` and `required_timeframes` columns on runs/winners |
| **Dashboard Visibility** | TF column in leaderboard, badges on explorer cards and detail pages |
| **Config Control** | `RALPH_TIMEFRAME_EXPLORATION=true/false` to enable/disable |

---

## V3.7 Features (Multi-Timeframe - Inherited)

| Feature | Description |
|---------|-------------|
| **On-the-fly Resampling** | 1m data aggregated to 2m, 5m, 10m, 15m, 30m, 60m at runtime |
| **Zero Storage Overhead** | Single source of truth (1m bars), no duplicate data |
| **Strategy Timeframe Declaration** | Strategies declare `required_timeframes = ["1m", "15m"]` |
| **10 Total Strategies** | orb, trend, trend_mtf, mr, donchian, va, keltner, bb_squeeze, stoch_pop, session_mom |

---

## Documentation by Topic

### Getting Started
| Document | Purpose |
|----------|---------|
| [QUICKSTART.md](QUICKSTART.md) | Local development setup, first run |
| [PROJECT_OVERVIEW.md](PROJECT_OVERVIEW.md) | Full architecture and components |

### Operations
| Document | Purpose |
|----------|---------|
| [RUNBOOK.md](RUNBOOK.md) | **Operations playbook** - start/stop/monitor/troubleshoot |
| [INFRASTRUCTURE.md](INFRASTRUCTURE.md) | VPS setup, Cloudflare tunnel, services |
| [CLOUDFLARE_RATE_LIMITING.md](CLOUDFLARE_RATE_LIMITING.md) | CF rate-limit + Bot Fight Mode runbook for `ralph.rhds.dev` (issue #28) |
| [NT_ADDON_DEPLOY.md](NT_ADDON_DEPLOY.md) | NinjaTrader AddOn deploy — the one money-path component git does not reach; procedure + `nt_addon_loaded_check.sh` (issues #1360, #1534) |
| [NT_ENTRY_FINALITY.md](NT_ENTRY_FINALITY.md) | #1660 persisted-evidence entry finality, correlation limits, and additive migration rollout |
| [KNOWN_ISSUES.md](KNOWN_ISSUES.md) | Bug tracker with fixes and workarounds |

### Development
| Document | Purpose |
|----------|---------|
| [EXTENDING.md](EXTENDING.md) | **Adding strategies** - includes single-TF, multi-TF, and timeframe exploration |
| [DATABASE_REFERENCE.md](DATABASE_REFERENCE.md) | Schema reference, common queries, views |
| [API_REFERENCE.md](API_REFERENCE.md) | Full API endpoint documentation |
| [WINNER_MODEL.md](WINNER_MODEL.md) | Winner field definitions (status vs refinement_status) |
| [GIT_WORKFLOW.md](GIT_WORKFLOW.md) | **Git best practices** — worktrees for parallel agents, pre-merge checklist, push hygiene |

### Dashboard
| Document | Purpose |
|----------|---------|
| [STRATEGY_PAGE.md](STRATEGY_PAGE.md) | Strategy detail page documentation |

### Apex Integration
| Document | Purpose |
|----------|---------|
| [RALPH_5.0_PRD.md](RALPH_5.0_PRD.md) | **V5.0 PRD** — Apex 4.0 rules, scoring, architecture changes |
| [APEX_INTEGRATION.md](archive/legacy/APEX_INTEGRATION.md) | Legacy Apex 3-phase simulation details (pre-V5, archived) |

### Live Trading (V4.0 / V4.1)
| Document | Purpose |
|----------|---------|
| [RUNBOOK.md](RUNBOOK.md) | **V4.0+ operations** - live trading safety, deployment |
| [INFRASTRUCTURE.md](INFRASTRUCTURE.md) | CrossTrade integration architecture, VPS services |

### Current Analysis Artifacts
| Document | Purpose |
|----------|---------|
| [#1376 fleet match-rate denominator](analysis/1376-fleet-match-rate-denominator-contamination.md) | Production evidence for verdict-bearing-seat L3 aggregation and the all-deferred fail-closed case |
| [#1388 session-entry parity panel](analysis/1388-session-entry-parity-panel.md) | 15-cell old/new session-mask comparison; explains why `RALPH_TRADING_DAY_ENTRIES` remains default-off |

### Planning & Roadmap
| Document | Purpose |
|----------|---------|
| [PRD_V4.md](archive/plans/PRD_V4.md) | V4.0 product requirements (implemented, archived) |
| [V4_ROADMAP.md](archive/plans/V4_ROADMAP.md) | Historical enhancements beyond V4.0 (archived) |

---

## Strategy Registry (15 Strategies)

### Original Strategies (10)
| Strategy | Category | Timeframes | Description |
|----------|----------|------------|-------------|
| `orb` | breakout | 1m* | Opening Range Breakout |
| `trend` | trend_following | 1m* | EMA Crossover |
| `trend_mtf` | trend_following | 1m, 15m | EMA with 15m trend confirmation |
| `mr` | mean_reversion | 1m* | RSI/Z-Score Mean Reversion |
| `donchian` | breakout | 1m* | Donchian Channel Breakout |
| `va` | mean_reversion | 1m* | VWAP + ATR Band Reversion (V3.15) |
| `keltner` | volatility | 1m* | Keltner Channel Breakout |
| `bb_squeeze` | volatility | 1m* | Bollinger Squeeze Breakout |
| `stoch_pop` | momentum | 1m* | Stochastic Pop |
| `session_mom` | time_based | 1m* | Asian/London Session Momentum |

### V3.13 Scalping Suite (5) - For Phase 2/3 Consistency
| Strategy | Category | Trades/Day | Description |
|----------|----------|------------|-------------|
| `rsi_bounce` | mean_reversion | 20-40 | RSI extremes + ATR bands + rejection |
| `vwap_bands` | mean_reversion | 10-20 | VWAP deviation + RSI confirmation |
| `micro_scalp` | trend_following | 15-30 | EMA trend + RSI pullback |
| `bb_fade` | mean_reversion | 15-25 | Bollinger Band touch fade |
| `grid_scalp` | mean_reversion | 30-50+ | Range grid trading |

*With V3.8 timeframe exploration enabled, Bayesian optimizer may test these strategies on 5m or 15m instead.

---

## Quick Links

| Resource | Location |
|----------|----------|
| **Dashboard** | http://38.247.148.8:3000 or https://ralph.rhds.dev |
| **API** | http://38.247.148.8:4000 |
| **VPS SSH** | `ssh ralph-live` (money path) · `ssh ralph-discovery` (discovery engine) |
| **GitHub** | https://github.com/jdrolls/ralph-trades-v3 |
| **Database** | `postgresql://ralph:ralph@localhost:5432/ralph` |

---

## Archive

Historical documents organized by type:

### Plans (Completed Versions)
| Document | Version |
|----------|---------|
| [archive/plans/PLAN_v3-15.md](archive/plans/PLAN_v3-15.md) | V3.15 Strategy Quality Sprint |
| [archive/plans/PLAN_v3-11.md](archive/plans/PLAN_v3-11.md) | V3.11 Exploration/Exploitation Rebalancing |
| [archive/plans/PLAN_v3-10.md](archive/plans/PLAN_v3-10.md) | V3.10 Triple Bottleneck Optimization |
| [archive/plans/PLAN_v3-8.md](archive/plans/PLAN_v3-8.md) | V3.8 Timeframe Exploration |
| [archive/plans/PLAN_v3-7.md](archive/plans/PLAN_v3-7.md) | V3.7 Multi-Timeframe |
| [archive/plans/PLAN_v3-5.md](archive/plans/PLAN_v3-5.md) | V3.5 Full Spectrum |
| [archive/plans/PLAN_V3-4.md](archive/plans/PLAN_V3-4.md) | V3.4 Continuous Scoring |

### Reports
| Document | Description |
|----------|-------------|
| [archive/reports/CHANGELOG_V3-4-5.md](archive/reports/CHANGELOG_V3-4-5.md) | V3.4.5 Histogram |
| [archive/reports/SESSION_RETROSPECTIVE_20260126.md](archive/reports/SESSION_RETROSPECTIVE_20260126.md) | Session report |

### Legacy (Superseded)
| Document | Reason |
|----------|--------|
| [archive/legacy/AI_AGENT_ONBOARDING.md](archive/legacy/AI_AGENT_ONBOARDING.md) | Replaced by AGENTS.md |
| [archive/legacy/DEPLOYMENT_STATUS.md](archive/legacy/DEPLOYMENT_STATUS.md) | Merged into RUNBOOK.md |
| [archive/legacy/APEX_INTEGRATION.md](archive/legacy/APEX_INTEGRATION.md) | Superseded by V5.0 PRD |

---

## Directory Structure

```
docs/
├── INDEX.md                 # This file - documentation hub
├── QUICKSTART.md            # Getting started guide
├── PROJECT_OVERVIEW.md      # Full architecture
├── RUNBOOK.md               # Operations playbook
├── BACKUP_RESTORE.md        # Money-path dump, off-host copy, isolated restore (#1707)
├── API_REFERENCE.md         # API documentation
├── DATABASE_REFERENCE.md    # Schema reference
├── WINNER_MODEL.md          # Winner field definitions
├── INFRASTRUCTURE.md        # VPS/Deployment
├── (APEX_INTEGRATION.md)    # Moved to archive/legacy/
├── EXTENDING.md             # Adding strategies
├── KNOWN_ISSUES.md          # Bugs and fixes
├── PRD_V4.md                # V4.0 product requirements (implemented)
├── V4_ROADMAP.md            # Future plans
└── archive/
    ├── plans/               # Completed version plans
    ├── reports/             # Session/changelog reports
    └── legacy/              # Superseded documents
```

---

## Document Standards

1. **Keep documents current** - Update when features change
2. **Use clear headings** - Enable quick scanning
3. **Include code examples** - Show, don't just tell
4. **Archive, don't delete** - Historical context is valuable
5. **Version headers** - Every doc should have version and last-updated date
