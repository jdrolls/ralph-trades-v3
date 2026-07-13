# Ralph Trades V5.1 - AI Agent Entry Point

**AGENTS.md** - The authoritative entry point for AI agents working on this codebase.

> **Version:** 5.1.4 / V4.1.27 live executor (Persisted nt_executions.classification)
> **Updated:** 2026-05-03
> **Status:** DEPLOYED - Engine: dual-mode (eval + PA workers), 50K accounts, 32 active instruments. Live executor: CrossTrade execution, sibling-fill reconciler (V4.1.26), bar-range SL-proximity guard (V4.1.24), pre-session test fill classification (V4.1.24), persisted nt_executions.classification (V4.1.27).

---

## Quick Start (Read This First)

1. **Current Version:** See header above for current version
2. **Full Docs:** [`docs/INDEX.md`](./docs/INDEX.md) - Complete documentation index
3. **Codebase map:** [`docs/ONBOARDING.md`](./docs/ONBOARDING.md) - Auto-generated architecture/onboarding guide (9 layers, 13-step guided tour, complexity hotspots). Regenerate with the `/understand-onboard` command (Understand-Anything plugin); the underlying graph lives in the git-ignored `.understand-anything/`.
4. **Parallel work:** When sibling agents are running on this repo, spawn agents with `isolation: "worktree"` — see [`docs/GIT_WORKFLOW.md`](./docs/GIT_WORKFLOW.md)

---

## Review guidelines

> **Placement matters.** OpenAI Codex reads the first **32 KiB** of AGENTS.md (root + nested combined) and its automatic PR-review feature applies the guidelines in *this* section. This file currently exceeds 32 KiB, so this section is kept near the top to stay inside Codex's read window. Do not push it past the 32 KiB boundary. Operator setup for Codex cloud review lives in [`docs/REMOTE_DEV.md`](./docs/REMOTE_DEV.md) ("Codex cloud environment").

**Ralph is real-money trading code. Review with money-path failure as the default risk.** Prioritize findings in this order:

1. **Money-path correctness** — order execution, risk gates, and any write to `live_strategies` or `prop_farm_accounts`. A wrong fill, a skipped risk check, or a mis-scoped `live_strategies` update can blow a funded account. Flag any unfiltered or role/seat-wide write to these tables.
2. **Silent-failure patterns** — flag `set -e` shells that capture an exit code on a separate line (`cmd; EXIT=$?` aborts before the capture — use `EXIT=0; cmd || EXIT=$?`; gotcha #81), and any `catch`/fallback that proceeds on degraded or empty data instead of failing loud. Fail-open on missing market data or a degraded feed is a defect, not resilience.
3. **Mode-filtering on DB queries** — every query touching `runs`, `bandit_weights`, or `optimizer_state` MUST filter by `optimization_mode`/`mode` (gotcha #12). A missing filter loops workers or breaks exploration floors.
4. **SQL schema drift** — a referenced column must both **exist AND be populated**. New/renamed columns need a migration; a column that exists but is always NULL silently breaks the consumer. Presence is not population.
5. **Secrets / credential leakage** — no production credential, hostname secret, `.env` value, or API token in source, logs, comments, test fixtures, or committed config.

**Always explicitly flag:**
- Any **new unattended write path to the production DB** (a cron/job/script that writes prod without a human in the loop).
- Any change to a **deploy trigger** (deploy tags, `autodeploy.sh`, deploy workflows/scripts, launchd/systemd deploy units).

Codex review is **additive** — it never replaces the human review chain (`/security-review` → `/code-review` → post-merge audit), which stays mandatory on every non-trivial PR.

---

## What is Ralph Trades?

Ralph is a **self-learning strategy discovery engine** for futures trading. It:

1. **Discovers** profitable trading strategies via dual-mode Thompson Sampling + Bayesian Optimization
2. **Validates** against Apex Trader Funding's V4.0 rules (simplified eval + PA sustainability gauntlet)
3. **Ranks** two independent winner categories: Eval Winners (pass rate × speed) and PA Winners (dollar extraction EV)
4. **Executes** winning strategies live via CrossTrade webhooks (V4.1, primary) with IBKR market data. Tradovate kept as fallback.

---

## V5.1.1 — Leaderboard Fixes + Strategy Detail Page (2026-03-27)

Fixes to ensure the dashboard shows accurate, tradeable data. Added strategy detail page with trade history and performance reports.

### Strategy Detail Page (NEW)

Click any strategy name on `/live` overview to navigate to `/live/strategy/[id]`. Shows:
- **8 KPI stat cards**: Total P&L, Daily P&L, Win Rate, W:L Ratio, Avg Win, Avg Loss, Profit Factor, Expectancy
- **Trade history**: Grouped by day with collapsible sections. Each trade shows entry/exit price, P&L, win/loss badge
- **Filters**: By result (Win/Loss) and action (Buy/Sell)
- **API endpoint**: `GET /api/live/strategies/:id/stats` — computes stats from `live_positions` (authoritative P&L source, not fragile order-matching)
- **Date filter**: Excludes pre-V4.0.6 positions (before 2026-03-25) to avoid buggy TP/SL data

### Changes

| Fix | Details |
|-----|---------|
| **Category leaderboard scoring** | Uses `optimization_score` (V5.1) instead of `apex_potential_score` (legacy). Eval scores now 0-100, PA scores are dollar EV. |
| **Legacy toggle** | `category_leaderboard` excludes `archived` + `winner_mode IS NULL` winners. `category_leaderboard_all` includes them. Toggle actually works now. |
| **NG contract fix** | Removed NG from `HAS_MINI_INSTRUMENTS` — MNG not available on Tradovate/Apex. 2,140 fractional NG winners archived. Top 50 re-simulated at 1.0 contracts. |
| **Refinement selection** | Uses `optimization_score` (was `apex_pass_rate` for eval, `apex_potential_score` for PA). Joins `runs` table for score access. |
| **Variants endpoint** | Excludes `archived` winners. Timeframe matching uses `extract_timeframe()` fallback. |
| **Explorer sections** | Strategy/Instrument expandable sections work for all strategy types (not just those with tooltip definitions). |

### NG Contract Size (CRITICAL)

MNG (Micro Natural Gas) is **not available on Tradovate for Apex accounts**. NG now only explores `[1.0, 2.0]` contract sizes. All other micros (MES, MNQ, MYM, M2K, MCL) ARE available.

- `HAS_MINI_INSTRUMENTS`: ES, NQ, YM, RTY, CL (NG removed)
- `MINI_INSTRUMENT_MAP`: NG→MNG mapping removed
- Bandit weights preserved (strategy-level learning valid)
- Optimizer state cleared (fresh Bayesian exploration at 1.0+)

### Migrations

```bash
# Run in order on VPS:
PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -f scripts/migrate_v5-1_fix_score_column.sql
PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -f scripts/migrate_v5-1_fix_ng_contracts.sql
# Re-sim script (seeds optimizer with warm observations at tradeable sizes):
cd engine && python ../scripts/resim_ng_at_full_contract.py --limit 50
```

---

## V5.1 — Dual-Mode Engine (2026-03-15)

V5.1 decouples eval and PA optimization into independent loops. Key insight: in real Apex trading, you can use completely different strategies for eval vs PA — so each gets its own Thompson Sampling bandits, Bayesian optimizers, and winner criteria.

### Core Changes from V5.0

| Change | V5.0 | V5.1 |
|--------|------|------|
| **Optimization** | Single combined objective | Two independent modes (eval + PA) |
| **Account size** | 100K | **50K** (better target/drawdown ratio) |
| **Workers** | 16 discovery + N refinement | **6 eval + 10 PA + N refinement** (configurable) |
| **Scoring (eval)** | Combined 60/30/10 composite | `pass_rate × 80 + speed_bonus` (0-100) |
| **Scoring (PA)** | Combined 60/30/10 composite | `survival_rate × avg_extraction` (dollar EV) |
| **Winner criteria (eval)** | All: eval + PA + sharpe | `pass_rate >= 70% AND sharpe >= 1.0` |
| **Winner criteria (PA)** | All: eval + PA + sharpe | `extraction_ev >= $500 AND survival >= 5% AND payouts >= 0.5` |
| **TS/Bayesian** | One set of bandits + optimizers | **Separate per mode** (keyed by `mode` column) |
| **Burn-in** | 25 per pair | **30 per pair per mode** (10 random + 20 Bayesian-guided) |
| **mode.json** | `{discovery_workers, refinement_workers}` | `{eval_workers, pa_workers, refinement_workers}` |
| **Dashboard** | RefinementControl only | **WorkerControl** (3 sliders + presets) + RefinementControl |
| **Safety net** | `account + drawdown + buffer` (BUG: floor above start) | `account - drawdown + buffer` (FIXED) |

### V5.1 DB Schema Additions

| Table | New Column | Purpose |
|-------|-----------|---------|
| `bandit_weights` | `mode VARCHAR(10)` | Filter TS bandits by 'eval' or 'pa' |
| `optimizer_state` | `mode VARCHAR(10)` | Filter Bayesian state by mode |
| `runs` | `optimization_mode VARCHAR(10)` | Which mode produced this run |
| `winners` | `winner_mode VARCHAR(10)` | 'eval' or 'pa' winner |

### V5.1 Reset

On 2026-03-15 13:46 UTC, the engine was reset for V5.1:
- `bandit_weights` and `optimizer_state` truncated (fresh dual-mode learning)
- Stats/leaderboard queries filter to `run_timestamp >= '2026-03-15 13:46:00'`
- mode.json updated to `{eval_workers: 6, pa_workers: 10, refinement_workers: 0}`

### API Changes (V5.1)

| Endpoint | Change |
|----------|--------|
| `GET /api/engine/mode` | Returns `{eval_workers, pa_workers, refinement_workers}` |
| `POST /api/engine/mode` | Accepts `{eval_workers, pa_workers, refinement_workers}` |
| `GET /api/winners?mode=eval\|pa` | Filter by winner mode |
| `GET /api/leaderboard?mode=eval\|pa` | Filter by winner mode |
| `GET /api/bandits?mode=eval\|pa` | Filter TS bandits by mode |

### Migration

```bash
# Run migration
PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -f scripts/migrate_v5-1.sql
```

---

## V5.0 — Apex 4.0 Engine Overhaul (2026-03-12)

V5.0 is the most significant engine overhaul since V3.0. It adapts Ralph to Apex Trader Funding's "Version 4.0" rules (effective March 1, 2026) and inverts the optimization objective.

### Core Changes

| Change | V4.x (Old) | V5.0 (New) |
|--------|-----------|------------|
| **Optimization target** | Apex 3-phase pass rate (0-300) | Market edge first, Apex as filter |
| **Scoring** | `apex_potential_score` (0-300, phase sum) | `optimization_score` (0-100, composite) |
| **Score formula** | P1×100 + P2×100 + P3×100 | 60% edge + 30% PA + 10% eval |
| **Apex phases** | 3 phases (Sprint, PA Builder, Income) | 2 modes (Eval + PA) |
| **Eval rules** | Consistency rule, min days | No consistency, no min days |
| **PA rules** | $800 mini-cycles, 30% consistency | Contract scaling, safety net, 50% consistency |
| **Drawdown** | Intraday trailing only | Intraday OR End-of-Day option |
| **Metals** | Active | Active — GC/SI/MGC/HG/PL tradable again (per-firm: [matrix](docs/prop-farming/16-INSTRUMENT-AVAILABILITY-MATRIX.md)) |

### V5 Score Field Mapping (DB Column Reuse)

| DB Column | V4.x Meaning | V5.0 Meaning | Scale |
|-----------|-------------|-------------|-------|
| `optimization_score` | Pre-refinement discovery score | **V5 Composite Score** (primary display) | 0-100 |
| `phase1_score` | Phase 1 Sprint pass rate | **Eval Pass Rate** × 100 | 0-100 |
| `phase2_score` | Phase 2 PA Builder pass rate | **PA Sustainability** × 100 | 0-100 |
| `phase3_score` | Phase 3 Income pass rate | **Payout Cycles** × 10 | 0-100 |
| `apex_potential_score` | Weighted phase sum (0-300) | Legacy — still populated for backward compat | 0-300 |

**IMPORTANT:** For V5.1 display, `optimization_score` is mode-specific: eval mode stores pass_rate × speed (0-100), PA mode stores dollar extraction EV. Check `optimization_mode` or `winner_mode` to interpret the score correctly.

### V5.0 Reset (Superseded by V5.1)

On 2026-03-12 17:26 UTC, the engine was reset for V5.0. On 2026-03-15 13:46 UTC, it was reset again for V5.1 (dual-mode). Current stats filter to `run_timestamp >= '2026-03-15 13:46:00'`.
- Legacy V5.0 winners are accessible via `?include_legacy=true`

### Apex 4.0 Rules Summary

**Eval (replaces Phase 1):** Hit profit target ($3K on 50K), no min days, no consistency rule, 30-day expiration. Two drawdown types: Intraday Trailing (TDD) or End-of-Day (EOD).

**PA (replaces Phase 2+3):** Contract scaling (start at half), safety net floor (permanent), 50% consistency rule, 5 qualifying trading days per payout ($250+ profit each on 100K), payout ladder caps.

**Instrument availability (updated #698):** Availability is **DB-driven via `instruments.active`** (the #440 doctrine — no hardcoded suspended set). As of 2026-06-20, **32 instruments are active, 8 inactive** (`SIL, 6E, SR3, ZL, ZM, ZW, MBT, MET`). **Metals are NOT suspended** — GC, SI, MGC, HG, PL are all active again; only SIL remains inactive. The earlier "all metals banned on Apex" claim is stale. Per-firm tradable/payout availability lives in the [per-firm instrument matrix](docs/prop-farming/16-INSTRUMENT-AVAILABILITY-MATRIX.md) (`engine/src/core/firm_instrument_matrix.py`).

---

## V3.15.0 New Features (Strategy Quality & Performance Sprint)

V3.15 addresses strategy quality -- most strategy types were structurally unprofitable due to execution model issues, not bad strategy logic.

### Changes

| Feature | Description |
|---------|-------------|
| **Per-Strategy Slippage Tiers** | `aggressive` (eta=0.02) for scalpers, `standard` (eta=0.05) default, `pessimistic` (eta=0.10) for breakouts |
| **ATR Expansion Filters** | `atr_ratio_threshold` (0.8-1.5) Bayesian hyperparameter for `orb`, `donchian`, `keltner`, `bb_squeeze` |
| **VA Rewrite** | Complete rewrite from SMA+std to session-resetting VWAP + ATR bands |
| **O(n) Indicators** | 6 Numba functions optimized from O(n*w) to O(n) using sliding sums and monotonic deques |
| **DB Pair Trial Cache** | `_count_pair_trials()` bulk-loaded at startup, incremented in-memory |
| **Hierarchical Thompson Sampler** | Enabled via `RALPH_USE_HIERARCHICAL_BANDIT=true` |
| **Learning Reset** | Bandit weights + optimizer states reset for 10 strategies after slippage/VA changes |
| **Walk-Forward Validation** | OOS gate on winners: 75/25 train/test split, requires PF >= 0.8 and profit > 0 on OOS data |
| **Tick-Scaled Parameter Ranges** | `tp_ticks`/`sl_ticks` ranges scaled by instrument tick_value to target consistent dollar exposure |

### Configuration

```env
# V3.15: Hierarchical bandit + exploration
RALPH_USE_HIERARCHICAL_BANDIT=true
RALPH_HIERARCHICAL_PRIOR_WEIGHT=0.3
RALPH_MIN_TRIALS_PER_PAIR=100

# V3.15.1: Walk-forward validation
RALPH_WFV_ENABLED=true
RALPH_WFV_TRAIN_PCT=0.75
RALPH_WFV_OOS_MIN_PF=0.8
```

### Technical Changes

| File | Change |
|------|--------|
| `engine/src/config.py` | `SLIPPAGE_TIERS` dict, WFV settings |
| `engine/src/strategies/__init__.py` | `slippage_tier` attribute on BaseStrategy |
| `engine/src/strategies/va.py` | Complete VWAP rewrite |
| `engine/src/strategies/orb.py` | ATR expansion filter |
| `engine/src/strategies/donchian.py` | ATR expansion filter |
| `engine/src/strategies/keltner.py` | ATR expansion filter |
| `engine/src/strategies/bb_squeeze.py` | ATR expansion filter |
| `engine/src/indicators/numba_lib.py` | 6 O(n) optimized functions |
| `engine/src/main.py` | Slippage tier wiring, pair trial cache, WFV gate, tick_value passthrough |
| `engine/src/learning/bayesian.py` | Dimension mismatch safety guard, tick-scaled tp/sl ranges |
| `engine/src/database/models.py` | `family` column on Instrument |
| `scripts/migrate_v3-15_learning_reset.sql` | Reset bandit + optimizer for 10 strategies |
| `scripts/migrate_v3-15-1_instrument_families.sql` | Family column + optimizer state reset |

---

## V4.1 — CrossTrade Integration (2026-03-30)

V4.1 replaces Tradovate with CrossTrade as the primary broker for multi-account live execution. Tradovate modules are kept as fallback. Orders are placed via cloud-routed webhooks to NinjaTrader, enabling execution from any network without direct API credentials.

### Changes

| Feature | Description |
|---------|-------------|
| **CrossTrade webhooks** | Semicolon-delimited key=value signal format. TP/SL in ticks natively (no conversion needed). NinjaTrader instrument format: `{BASE} {MM-YY}`. |
| **Multi-account execution** | 5 sim accounts (SimRalph-1 through SimRalph-5). SimRalph-1 copy-trades to Apex PA. |
| **Hot-reload** | Executor polls DB every 60s for strategy changes. New strategies and IBKR subscriptions added without restart. |
| **Position reconciliation** | Startup + periodic DB vs NinjaTrader state comparison, orphan cleanup. |
| **Base TF resampling** | Single-TF strategies with `base_timeframe != "1m"` get proper resampling from IBKR 1m bars. |
| **Monthly contract roll** | Correct roll dates for quarterly (14th of delivery month) vs monthly (25th of prior month) expiry cycles. |
| **Failure pause** | 3 consecutive webhook rejections trigger 30 min pause per strategy (prevents spam when NinjaTrader data unavailable). Bug fix deployed 2026-03-31: moved failure counter increment before `_record_order` to prevent counter reset on DB errors. |
| **Telegram trade notifications** | Entry/exit notifications now include account name and human-readable strategy name (e.g., "SimRalph-1 | trend on ES 15m" instead of raw winner ID). |

### Health Check (V4.1)

`scripts/live-trading-check.sh` runs every 30 min (Mon-Fri + Sunday evening) via cron. Updated for V4.1:

- CrossTrade API connectivity and position state checks
- NinjaTrader data rejection detection (consecutive failures)
- IB Gateway status (Docker container + port connectivity)
- Engine, API, and Dashboard service monitoring (`systemctl --user`)
- `ralph-live` service status (`sudo systemctl`)
- Daily report at 9 AM ET (13:00 UTC) via Telegram with throughput and alerts
- V4.1.30 pre-market gate semantics: NULL live-strategy sessions are NOTE-only because executor defaults them to RTH `09:30–16:00 ET`; Gate 3 requires stale `last_signal_time` plus zero recent live orders; Gate 4 uses date-bounded `ralph-live` journal restarts and treats newer daily-bar exports as recovery evidence.

### Configuration

```env
# V4.1: CrossTrade (primary broker)
RALPH_LIVE_BROKER=crosstrade
CROSSTRADE_SECRET_KEY=your_key
CROSSTRADE_WEBHOOK_URL=https://your-webhook-url
```

### Key Files

| File | Purpose |
|------|---------|
| `engine/src/crosstrade/` | CrossTrade client (auth, client, trading) |
| `engine/src/live/executor.py` | Live executor (uses CrossTrade for orders, IBKR for data) |
| `scripts/live-trading-check.sh` | Health check cron script |

---

## V4.0 New Features (Live Trading + Performance Monitoring)

V4.0 adds a complete live trading system via Tradovate's REST API, automated performance monitoring, and data refresh capabilities.

### Changes

| Feature | Description |
|---------|-------------|
| **Tradovate API Client** | Full REST client for authentication, order placement, position tracking |
| **Live Trading Dashboard** | 4 new pages: overview, strategy management (search/pagination for 2,192+ winners), accounts, position monitor. "Add to Live" button on explorer detail pages for seamless promote-to-live flow. |
| **Performance Monitoring** | Automated winner re-evaluation detects strategy degradation |
| **Data Refresh** | Nightly systemd timer fetches fresh market data |
| **Winner Re-evaluation** | Nightly timer re-runs Apex simulation on all winners |
| **SIM Account Management** | Add/manage Tradovate demo accounts from dashboard |
| **Position Monitor** | Real-time position tracking with flatten (close) controls |

### Configuration

```env
# V4.0: Tradovate API
TRADOVATE_ENVIRONMENT=demo
TRADOVATE_USERNAME=your_username
TRADOVATE_CID=your_cid
TRADOVATE_SECRET=your_secret

# V4.0: Feature flags
RALPH_LIVE_TRADING_ENABLED=false
RALPH_DATA_REFRESH_ENABLED=true
RALPH_WINNER_REEVAL_ENABLED=true
RALPH_LIVE_GLOBAL_DAILY_LOSS_LIMIT=5000
```

### Technical Changes

| File | Change |
|------|--------|
| `engine/src/tradovate/` | Tradovate REST API client (auth, orders, positions) |
| `engine/src/live/` | Live trading engine (signal generation, order management) |
| `engine/src/jobs/` | Scheduled jobs (data refresh, winner re-evaluation) |
| `engine/src/monitoring/` | Performance monitoring and degradation detection |
| `api/src/index.ts` | 13 new `/api/live/*` and `/api/performance/*` endpoints |
| `dashboard/src/app/live/` | 4 new live trading pages |
| `scripts/migrate_v4-0_all.sql` | 6 new tables + column additions |

### New Database Tables

| Table | Purpose |
|-------|---------|
| `winner_performance` | Performance tracking over time with degradation flags |
| `sim_accounts` | Tradovate SIM account configuration |
| `live_strategies` | Per-winner live trading configuration and state |
| `live_orders` | Complete order history |
| `live_positions` | Position tracking (open and closed) |
| `live_fills` | Individual fill details |

### V4.0.6 Faithful Execution Fixes (2026-03-24)

Three critical bugs caused live trading to diverge from backtest behavior:

- **TP/SL units:** `place_bracket()` now converts ticks→points (`tp_ticks * tick_size`) before passing to Tradovate API. Was sending raw tick counts as points (4x wider TP/SL on ES/MES).
- **Multi-timeframe signals:** Executor now resamples 1m IBKR bars to higher timeframes for MTF strategies (e.g., `trend_mtf` gets `{"1m": df, "15m": df_15m}` dict). Was passing bare DataFrame, silently disabling the 15m HTF filter.
- **Flat-position gate:** `generate_signal()` returns `None` when `current_position != 0`, matching backtester's one-position-at-a-time model. Was stacking entries on rapid signals.

### V4.0.4 Live Trading Fixes (2026-02-16)

- **Winner status filter:** `winners-available` endpoint now includes `validated` winners (was `discovered` only, missing 425+ refined strategies)
- **Score display:** Dashboard live page uses `apex_potential_score` instead of `optimization_score` (fixes 70.6 vs 219.5 discrepancy)
- **live_enabled cleanup:** Disable endpoint clears `winners.live_enabled` flag (prevents stale button state in explorer)
- **Live executor deployed:** `ralph-live.service` (system-level, `sudo systemctl`) running with Tradovate demo, faithful execution using original discovery parameters
- **Deploy scripts:** `deploy-api.sh` and `deploy-dashboard.sh` for quick service restarts after rsync

### V4.0.1 Fixes (2026-02-15)

| Fix | Details |
|-----|---------|
| **Duplicate instruments resolved** | 11 instrument pairs (e.g., `YM` + `YM.v.0`) merged. Canonical format: `.v.0` suffix. 38 active instruments. |
| **Service paths fixed** | Nightly timers now use `/home/administrator/` (was `/home/ralph/`). Both timers verified working. |
| **Logging crashes fixed** | 37 structlog-style calls converted to stdlib format across `tradovate/`, `live/`, `jobs/` modules. |
| **Contract symbols fixed** | `get_front_month_symbol()` strips `.v.0` before generating Tradovate symbols (e.g., `RTYH6` not `RTY.v.0H6`). |

**Important:** Instrument IDs use `.v.0` suffix (e.g., `YM.v.0`, `SIL.v.0`). This is the canonical format throughout the DB.

### V4.0.3 Stale Refinement Cleanup (2026-02-15)

**Problem:** Robustness validation showed 194 "In Progress" winners but only 14 refinement workers. When workers are SIGKILL'd during engine restarts, the Python `except` block never runs, leaving winners stuck in `in_progress` forever. Accumulated over ~13 days of restarts.

**Fix:** Added two cleanup mechanisms to `coordinator.py`:

| Change | Details |
|--------|---------|
| `coordinator.py` | Startup cleanup: resets ALL `in_progress` → `pending` (orphans from previous run) |
| `coordinator.py` | Periodic watchdog (every 30 min): resets records stuck `in_progress` for >4 hours |

### V4.0.2 Per-Instrument Exploration Floor (2026-02-15)

**Problem:** 7 new V4.0 instruments (ZC, ZS, ZW, ZM, ZL, MET, 6S) had only ~42-44 total runs vs 3,000-8,000+ for established instruments. `select_instrument()` used uniform `random.choice()` across 38 instruments (~2.6% each), giving no preference to underexplored instruments.

**Fix:** Added per-instrument exploration floor (mirrors existing `_select_strategy_with_exploration_floor` pattern):

| Change | Details |
|--------|---------|
| `config.py` | `RALPH_MIN_TRIALS_PER_INSTRUMENT=375` (25 per-pair × 15 strategies) |
| `main.py` | `_instrument_trial_cache` dict (bulk-loaded from pair cache at startup, incremented in `save_run()`) |
| `main.py` | `select_instrument()` prefers underexplored instruments until they reach 375 runs |

```env
RALPH_MIN_TRIALS_PER_INSTRUMENT=375  # Default: 375
```

---

## V3.14.0 New Features (Fractional Contract Sizing)

V3.14 addresses strategy diversity by adding contract size as a Bayesian hyperparameter.

### The Problem

- 104/106 winners from `mr` (mean reversion) - 98% concentration
- Other strategies have massive drawdowns ($350K-$417K)
- Apex max drawdown is $2,500 - instant failure for high-DD strategies

### The Solution

Trade smaller contract sizes (micros) to reduce drawdowns proportionally:

| Contract Size | Interpretation | Fee/Trade | DD Reduction |
|---------------|----------------|-----------|--------------|
| 0.1 | 1 micro | $0.52 | 10x |
| 0.2 | 2 micros | $1.04 | 5x |
| 0.5 | 5 micros | $2.60 | 2x |
| 1.0 | 1 full | $1.55 | 1x |
| 2.0 | 2 full | $3.10 | 0.5x |

### Configuration

```env
# V3.14: Contract Size Exploration
RALPH_CONTRACT_SIZE_EXPLORATION=true
RALPH_CONTRACT_SIZES=0.1,0.2,0.5,1.0,2.0
```

**Per-instrument filtering:** Only instruments in `HAS_MINI_INSTRUMENTS` (ES, NQ, YM, RTY, CL) get the full fractional range. All other instruments only explore `[1.0, 2.0]`. NG was removed in V5.1.1 because MNG is not available on Tradovate for Apex.

### Technical Changes

| File | Change |
|------|--------|
| `engine/src/config.py` | `ralph_contract_size_exploration`, `ralph_contract_sizes` |
| `engine/src/learning/bayesian.py` | `contract_size` as categorical hyperparameter |
| `engine/src/core/apex.py` | `calculate_fee_for_contract_size()`, `scale_trades_for_contract_size()` |
| `engine/src/database/models.py` | `contract_size` column on runs/winners |
| `scripts/migrate_v3-14_contract_size.sql` | DB migration |
| `scripts/retrospective_contract_sizing.py` | Parallel analysis of existing runs |

### Retrospective Analysis Results

Found 20 new diverse winners from existing runs at fractional sizes:

| Strategy | Count | Avg Contract Size |
|----------|-------|-------------------|
| mr | 8 | 0.43 |
| donchian | 5 | 0.50 |
| trend | 4 | 0.43 |
| orb | 3 | 0.50 |

---

## V3.11.0 New Features (Exploration/Exploitation Rebalancing)

V3.11 addresses strategy diversity bias where 104 of 104 winners came from a single strategy type (`mr` - Mean Reversion). The root cause was rich-get-richer feedback loops in Thompson Sampling combined with no exploration floor.

### The Problem

| Issue | Effect |
|-------|--------|
| 1,000 independent arms | No information sharing across instruments |
| No exploration floor | Early lucky strategies dominate forever |
| EI acquisition function | Exploits known peaks, avoids exploration |
| Additive phase scoring | Phase 1 gaming viable (P1=100, P2=50 = winner) |
| Binary success signal | 49% winner treated same as total failure |

### The Solution Stack

```
V3.11 Exploration Stack:
┌────────────────────────────────────────┐
│ 1. Exploration Floor (200 trials min)  │ ← Forces diversity
├────────────────────────────────────────┤
│ 2. Epsilon-Greedy (15% random)         │ ← Breaks feedback loop
├────────────────────────────────────────┤
│ 3. UCB Acquisition (κ=2.576)           │ ← Bayesian exploration
├────────────────────────────────────────┤
│ 4. Phase Gate (P2/P3 ≥ 30%)            │ ← Blocks P1-only winners
├────────────────────────────────────────┤
│ 5. Consistency Penalty                 │ ← Penalizes non-deployable
└────────────────────────────────────────┘
```

### Configuration (Environment Variables)

```env
# V3.11 Exploration Settings
RALPH_EXPLORATION_EPSILON=0.15        # 15% random exploration
RALPH_MIN_TRIALS_PER_STRATEGY=200     # Minimum trials before TS dominates
RALPH_PHASE_GATE_THRESHOLD=0.30       # P2/P3 must achieve 30% for full score
RALPH_CONSISTENCY_PENALTY_ENABLED=true
RALPH_USE_UCB_ACQUISITION=true        # UCB instead of EI
RALPH_UCB_KAPPA=2.576                 # UCB exploration parameter (99% CI)
```

### Technical Changes

| File | Change |
|------|--------|
| `engine/src/config.py` | 6 new config settings for exploration |
| `engine/src/learning/bandit.py` | Epsilon-greedy + `HierarchicalThompsonSampler` |
| `engine/src/learning/bayesian.py` | UCB/LCB acquisition function |
| `engine/src/core/apex.py` | Multiplicative phase gating + consistency penalty |
| `engine/src/main.py` | Exploration floor logic + strategy selection |

### Expected Outcomes

- **Before:** 104/104 winners from `mr` (100%)
- **After:** More uniform distribution across all 10 strategy types
- **Metric:** Shannon entropy of strategy distribution should increase

---

## V3.10.0 New Features (Triple Bottleneck Optimization)

V3.10 addresses the three remaining bottlenecks after V3.9:

| Bottleneck | Before | After | Improvement |
|------------|--------|-------|-------------|
| Data Loading | 300-500ms | ~1ms | 300x faster |
| Signal Generation | 300-500ms | 30-50ms | 10x faster |
| Apex Evaluation | 2-8s | 100ms (early exit) / 500ms (full) | 20x-80x faster |

### 1. Numba Indicator Library
All technical indicators now use Numba JIT-compiled implementations:
- `engine/src/indicators/numba_lib.py` - Core indicator library
- EMA, SMA, RSI, ATR, Stochastic, Bollinger Bands, Donchian, Keltner, Z-Score, Momentum
- Complete signal generators for each strategy type
- All 10 strategies migrated to use Numba path with pandas fallback
- **V3.15:** 6 indicators further optimized from O(n*w) to O(n) using sliding sums and monotonic deques

### 2. Data Preloading + In-Memory Cache
Class-level singleton cache shared across all DataLoader instances:
- `DataLoader(preload=True)` - Preloads all 27 instruments at startup
- ~10 seconds startup cost, then instant data access
- `get_cache_stats()` and `clear_cache()` class methods for monitoring

### 3. Apex Early-Exit Optimization
New `evaluate_strategy_for_apex_v310()` function with fast Phase 1 viability check:
- `quick_phase1_check()` - 30-day Phase 1 simulation (50-100ms)
- If Phase 1 PR < 10%, skip full evaluation (saves 60-70% of Apex time)
- Reduced contract size options: `[0.5, 1.0, 2.0]` (was 5 options)

### Actual Throughput (Measured)
| Metric | V3.9.0 | V3.10.0 (Actual) | Notes |
|--------|--------|------------------|-------|
| Fast runs (<1s) | N/A | 41% | Early-exit losers |
| Medium runs (1-10s) | N/A | 24% | Partial evaluation |
| Full Apex runs (>10s) | N/A | 35% | Winners, full eval |
| Average run time | ~4.6s | ~15s | Includes 35s Apex runs |
| Runs/minute (6 workers) | ~11 | ~14 | 27% improvement |
| **Runs/hour (6 workers)** | **~660** | **~864** | **31% improvement** |

**Note:** Preloading is disabled due to multiprocessing conflict. Once fixed, expect 2-3x additional improvement.

### Technical Changes
- `engine/src/indicators/numba_lib.py` (NEW): Numba indicator library
- `engine/src/indicators/__init__.py` (NEW): Module exports
- `engine/src/data/loader.py`: Class-level cache + preload support
- `engine/src/core/apex.py`: `quick_phase1_check()` and `evaluate_strategy_for_apex_v310()`
- `engine/src/main.py`: Uses preloading and v310 Apex evaluation
- All strategy files: Migrated to Numba indicators with fallback

---

## V3.9.0 Features (Numba JIT Optimization)

### 40x Faster Backtests via Numba JIT
The core backtest loop is now compiled to native machine code:
- **Before V3.9:** ~4.6s per backtest (Python while loop)
- **After V3.9:** ~0.11s per backtest (Numba JIT)
- **Speedup:** 40.9x

### Pre-computed Session Close Flags
Session close detection moved from backtest time to data load time:
- **Before:** 8000ms per backtest (TZ conversion)
- **After:** 26ms per backtest (read from parquet)
- Flags stored in parquet cache as `is_session_close` column

### Signal Pre-filtering
When flat, jump directly to bars with signals:
- Reduces iterations by 90-95%
- Combined with Numba: ~50-100x loop speedup

### Batched Apex Simulation
All starting dates run in single Numba call:
- Reduced Python→Numba call overhead
- ~2x faster Apex evaluation

### Updated Throughput
| Metric | V3.8.2 | V3.9.0 | Improvement |
|--------|--------|--------|-------------|
| Backtest time | ~4.6s | ~0.11s | 40x faster |
| Full run (w/Apex) | ~80s | ~0.5s | 160x faster |
| Runs/minute (1 worker) | ~0.75 | ~117 | 156x more |
| Est. runs/hour (6 workers) | ~160 | ~7000 | 43x more |

### Technical Changes
- `engine/src/backtest/vectorized.py`: Added `run_backtest_numba()` JIT function
- `engine/src/core/apex.py`: Added `run_sim_batch_numba()` for batched eval
- `engine/src/data/loader.py`: Pre-computes `is_session_close` in parquet cache
- Cache invalidation: Delete `engine/data/nt_exports/cache/*.parquet` to rebuild

---

## V3.8.1 Features (Phase Weight Configuration)

### Configurable Phase Prioritization
Most winning strategies are good in Phase 1 but not Phase 2 or 3. V3.8.1 adds environment variables to prioritize specific phases:

```env
# Default (equal weights)
RALPH_PHASE1_WEIGHT=0.33
RALPH_PHASE2_WEIGHT=0.33
RALPH_PHASE3_WEIGHT=0.34

# Prioritize Phase 2 (PA Builder)
RALPH_PHASE1_WEIGHT=0.2
RALPH_PHASE2_WEIGHT=0.6
RALPH_PHASE3_WEIGHT=0.2
```

### Dashboard Fix
- **Fixed:** NaN% and NaNd in leaderboard Pass Rate and Avg Days columns
- **Fixed:** P1/P2/P3 tabs now show filtered results correctly
- **Migration:** `scripts/migrate_v3-8-1_fix_category_view.sql`

---

## V3.8.0 Features (Timeframe Exploration)

### Timeframe as Bayesian Hyperparameter
- **Automatic exploration:** Engine discovers optimal timeframes (1m, 5m, 15m) per strategy
- **Config control:** `RALPH_TIMEFRAME_EXPLORATION=true/false` to enable/disable
- **Dashboard visibility:** TF displayed in leaderboard, explorer, and detail pages
- **Database storage:** `base_timeframe` and `required_timeframes` columns added

### Dashboard Enhancements
- **Leaderboard:** TF column showing base timeframe or multi-TF badge
- **Explorer cards:** TF badge on each winner card
- **Strategy detail:** TF badge in header next to family badge

### Technical Changes
- `BayesianParamOptimizer` includes `base_timeframe` as categorical hyperparameter
- `run_backtest()` respects optimizer-suggested timeframe
- Database migration: `scripts/migrate_v3-8_timeframe.sql`
- API endpoints return `base_timeframe` and `required_timeframes`

---

## V3.7.0 Features (Multi-Timeframe)

### Multi-Timeframe Support
- **On-the-fly resampling:** 1m data aggregated to 2m, 5m, 10m, 15m, 30m, 60m
- **Zero storage overhead:** Single source of truth (1m bars), higher timeframes computed at runtime
- **Strategy declaration:** Strategies declare `required_timeframes = ["1m", "15m"]`
- **Backward compatible:** All 9 existing strategies work unchanged

### New Strategy
- **trend_mtf:** EMA crossover with 15-minute trend confirmation (example multi-timeframe strategy)

### Technical Changes
- `DataLoader.get_multi_timeframe_data()` - Loads and resamples to multiple timeframes
- `resample_to_timeframe()` - OHLCV aggregation with proper Open/High/Low/Close/Volume handling
- `BaseStrategy.required_timeframes` - Declares what timeframes a strategy needs
- `extract_df()` helper - Backward-compatible data extraction

---

## Current Capabilities

### Data
- **40 Instruments** (32 active / 8 inactive as of 2026-06-20) across 7 families (Indices, Metals, Energy, Currencies, Rates, Agriculture, Crypto) — availability is DB-driven via `instruments.active`; see the [per-firm matrix](docs/prop-farming/16-INSTRUMENT-AVAILABILITY-MATRIX.md)
- **7 Timeframes:** 1m, 2m, 5m, 10m, 15m, 30m, 60m (all derived from 1m)
- **Data Source:** NinjaTrader exports (primary) with Tradovate API refresh (nightly) and DataBento parquet fallback

### Strategies (15 total)

#### Original Strategies (10)
| Strategy | Type | Timeframes | Description |
|----------|------|------------|-------------|
| `orb` | breakout | 1m | Opening Range Breakout |
| `trend` | trend_following | 1m | EMA Crossover |
| `trend_mtf` | trend_following | 1m, 15m | EMA with HTF confirmation |
| `mr` | mean_reversion | 1m | RSI/Z-Score Mean Reversion |
| `donchian` | breakout | 1m | Donchian Channel Breakout |
| `va` | mean_reversion | 1m | VWAP + ATR Band Reversion (V3.15 rewrite) |
| `keltner` | volatility | 1m | Keltner Channel Breakout |
| `bb_squeeze` | volatility | 1m | Bollinger Squeeze Breakout |
| `stoch_pop` | momentum | 1m | Stochastic Pop |
| `session_mom` | time_based | 1m | Asian/London Session Momentum |

#### V3.13 Scalping Suite (5) - For Phase 2/3 Consistency
| Strategy | Type | Trades/Day | Description |
|----------|------|------------|-------------|
| `rsi_bounce` | mean_reversion | 20-40 | RSI extremes + ATR bands + rejection |
| `vwap_bands` | mean_reversion | 10-20 | VWAP deviation + RSI confirmation |
| `micro_scalp` | trend_following | 15-30 | EMA trend + RSI pullback |
| `bb_fade` | mean_reversion | 15-25 | Bollinger Band touch fade |
| `grid_scalp` | mean_reversion | 30-50+ | Range grid trading |

### Learning
- **Thompson Sampling:** Family-aware strategy selection
- **Bayesian Optimization:** Gaussian Process parameter search
- **Regime Detection:** 4 market states (LowVol/HighVol × Ranging/Trending)
- **Deflated Sharpe Ratio:** Multiple testing correction

---

## Architecture Overview

```
ralph-trades-v3/
├── engine/                    # Python 3.12 - Strategy discovery + backtesting
│   ├── src/main.py            # Main discovery loop
│   ├── src/coordinator.py     # Parallel worker management
│   ├── src/core/apex.py       # Apex Phase Simulator
│   ├── src/data/loader.py     # Multi-timeframe data loading (V3.7)
│   ├── src/strategies/        # Modular strategy registry (15 strategies)
│   │   ├── __init__.py        # BaseStrategy + registry
│   │   ├── trend.py           # Single-timeframe example
│   │   └── trend_mtf.py       # Multi-timeframe example (V3.7)
│   ├── src/tradovate/        # V4.0: Tradovate API client
│   ├── src/live/             # V4.0: Live trading engine
│   ├── src/jobs/             # V4.0: Scheduled jobs
│   └── src/monitoring/       # V4.0: Performance monitoring
├── api/                       # TypeScript (Bun + Hono) - REST API
├── dashboard/                 # TypeScript (Next.js 14) - Real-time UI
├── scripts/                   # Deployment & migration scripts
└── docs/                      # All documentation (see INDEX.md)
```

---

## Key Files for AI Agents

| Purpose | File | Notes |
|---------|------|-------|
| This entry point | `AGENTS.md` | Start here |
| V3.11 plan | `docs/archive/plans/PLAN_v3-11.md` | Exploration/exploitation rebalancing |
| V3.8 plan | `docs/archive/plans/PLAN_v3-8.md` | Timeframe exploration implementation |
| V3.7 plan | `docs/archive/plans/PLAN_v3-7.md` | Multi-timeframe implementation |
| Doc index | `docs/INDEX.md` | Navigation hub |
| Add strategies | `docs/EXTENDING.md` | **Includes multi-timeframe guide** |
| Operations | `docs/RUNBOOK.md` | VPS management |
| Database | `docs/DATABASE_REFERENCE.md` | Schema reference |
| V4.0 migration | `scripts/migrate_v4-0_all.sql` | 6 new tables for live trading |

---

## Multi-Timeframe Development Guide

### Creating a Multi-Timeframe Strategy

```python
# engine/src/strategies/your_mtf_strategy.py

from typing import Dict, Union
import pandas as pd
from . import BaseStrategy

class YourMTFStrategy(BaseStrategy):
    name = "your_mtf"
    category = "trend_following"
    
    # Declare required timeframes
    required_timeframes = ["1m", "5m", "15m"]
    
    parameter_schema = {
        "fast_period": {"type": "int", "min": 5, "max": 20, "default": 9},
        # ...
    }
    
    def generate_signals(
        self, data: Union[pd.DataFrame, Dict[str, pd.DataFrame]], params: dict
    ) -> pd.DataFrame:
        # Extract timeframes from data dict
        df_1m = data["1m"]
        df_5m = data["5m"]
        df_15m = data["15m"]
        
        # Use higher timeframes for trend filter
        # Generate signals on 1m index
        # Return DataFrame indexed on 1m bars
```

### Register the Strategy

```python
# In engine/src/strategies/__init__.py

from .your_mtf import YourMTFStrategy

STRATEGY_REGISTRY = {
    # ... existing strategies
    "your_mtf": YourMTFStrategy(),
}
```

### Using the Data Loader

```python
from src.data.loader import DataLoader

loader = DataLoader()

# Single timeframe (backward compatible)
df = loader.get_data("NQ")

# Multi-timeframe
data = loader.get_multi_timeframe_data("NQ", ["1m", "5m", "15m", "60m"])
# Returns: {"1m": df_755k, "5m": df_151k, "15m": df_51k, "60m": df_13k}
```

---

## Infrastructure

| Component | Location | Port |
|-----------|----------|------|
| Engine | VPS: `~/live/ralph-trades-v3/engine/` | N/A |
| API | VPS: `~/live/ralph-trades-v3/api/` | 4000 |
| Dashboard | VPS: `~/live/ralph-trades-v3/dashboard/` | 3000 |
| PostgreSQL | VPS: localhost | 5432 |
| Data | VPS: `engine/data/nt_exports/` | N/A |

**SSH Access:**
- `ssh ralph-live` — Linux VPS (money path): ralph-api / ralph-dashboard / ralph-live / IBKR / webhook / Postgres
- `ssh ralph-discovery` — Linux VPS (research): ralph-engine discovery coordinator + 16 workers
- `ssh nt-windows` — Windows NinjaTrader 8 host (Tailscale: `ninjatrader-jdr` 100.70.48.95). PowerShell 5.1 shell. Used for NT addon/runtime inspection, scheduled-task management, Syncthing config queries. See CLAUDE.md "Windows NinjaTrader Host" section and GOTCHAS.md #89 for paths and gotchas.

**DB Connection:** `postgresql://ralph:ralph@localhost:5432/ralph`  
**Dashboard:** http://38.247.148.8:3000  
**API:** http://38.247.148.8:4000

---

## Apex Trader Funding Rules (V4.0 — March 2026)

| Mode | Goal | Rules |
|------|------|-------|
| **Eval** | Hit profit target ($3K on 50K) | No min days, no consistency, 30-day expiration, TDD or EOD drawdown |
| **PA** | Sustained profitability | Contract scaling (start half), safety net floor, 50% consistency, 5 qualifying days/payout |

**Note:** The old 3-phase system (Sprint / PA Builder / Income) is replaced by the 2-mode system above. See `docs/RALPH_5.0_PRD.md` for full rule details.

---

## Common Tasks

### Closing a Post-Market (PMC) issue — apply exactly one `fix:*` label (issue #983)

When you CLOSE a PMC-chain issue (one carrying `execution-fidelity` or `audit-degraded`) with a fix, tag it with **exactly one** `fix:*` label at merge time so the weekly loop-efficacy metric can tell whether the loop improved the live system or just the measuring stick:

- `fix:live-execution` — the fix changed live trading behavior (executor, risk, copier, order path).
- `fix:audit-classifier` — the fix changed detection/classification/reconstruction in the audit layer.
- `fix:infra` — the fix changed delivery/scheduling/plumbing (bridges, launchd, cron, ssh).

Exactly one label per closed-by-fix issue. A mixed fix takes the **most-downstream** label (live > classifier > infra) with a comment noting the secondary. Closed-as-duplicate / no-action closes get none. This is a convention (not hook-enforced) — mislabeled weeks self-correct at the next weekly review. The RalphUpgrade weekly audit consumes these labels; closing guidance also lives in the PostMarketCheck `Audit.md` §4e.

### Check Engine Status
```bash
ssh ralph-discovery "cd ~/live/ralph-trades-v3 && cat engine/state/status.json | jq"
```

### View Recent Winners
```bash
ssh ralph-live "PGPASSWORD=ralph psql -h 127.0.0.1 -U ralph -d ralph -c \"SELECT name, strategy_type_id, apex_potential_score FROM winners ORDER BY created_at DESC LIMIT 5;\""
```

### Deploy Changes
```bash
# Deploy = git-only (issue #743): merge to main first, then pull + restart on the target box.
# Syncthing is NOT in the ralph code path; never rsync the working tree to prod.
# Money-path services live on ralph-live; the discovery engine lives on ralph-discovery.
ssh ralph-live "cd ~/live/ralph-trades-v3 && git fetch origin main -q && git pull --ff-only origin main"
ssh ralph-discovery "cd ~/live/ralph-trades-v3 && git fetch origin main -q && git pull --ff-only origin main"
ssh ralph-live "bash ~/live/ralph-trades-v3/scripts/deploy.sh all"   # restart money-path services (engine restart in it now targets ralph-discovery)
```
See the `deploy` skill and `docs/GIT_WORKFLOW.md` for the full procedure + verification.

### Test Multi-Timeframe Locally
```bash
cd engine && .venv/bin/python3 -c "
from src.data.loader import DataLoader
loader = DataLoader()
data = loader.get_multi_timeframe_data('NQ', ['1m', '5m', '15m'])
for tf, df in data.items():
    print(f'{tf}: {len(df)} bars')
"
```

---

## Version History

| Version | Date | Focus |
|---------|------|-------|
| **V5.0.0** | 2026-03-12 | Apex 4.0 engine overhaul: edge-first scoring (0-100 composite), 2-mode Apex sim (Eval+PA), EOD drawdown, legacy archive, metals suspension (later reversed — see #698 / instrument matrix), fresh learning reset |
| **V4.1** | 2026-03-30 | CrossTrade integration: replaces Tradovate as primary broker, multi-account webhooks, hot-reload, position reconciliation, health check V4.1, failure pause fix, Telegram trade notifications with account/strategy names |
| **V4.0.6** | 2026-03-24 | Faithful execution fixes: TP/SL ticks→points conversion, multi-timeframe signal generation for MTF strategies, flat-position gate to prevent stacking |
| **V4.0.4** | 2026-02-16 | Live trading fixes: winner status filter, score display, live_enabled cleanup, live executor deployment, deploy scripts |
| **V4.0.3** | 2026-02-15 | Stale refinement cleanup: automatic reset of orphaned in_progress records on startup + periodic watchdog |
| **V4.0** | 2026-02-14 | Live Trading via Tradovate API, performance monitoring, data refresh timers, 4 new dashboard pages, 6 new DB tables, 13 new API endpoints |
| **V3.15.3** | 2026-02-09 | DB Schema Sync - 9/15 strategies had stale DB parameter_schema causing silent failures; keltner/bb_squeeze/stoch_pop/session_mom completely broken, va/mr/orb/donchian degraded, trend_mtf missing |
| V3.15.2 | 2026-02-09 | O(n²) Perf Fix - py-spy profiling found vwap_bands at 85s/run, fixed with Welford's O(n) algorithm, vectorized va.py |
| V3.15.1 | 2026-02-09 | WFV + Tick-Scaled Params - Walk-forward validation gate, instrument-aware tp/sl ranges |
| V3.15.0 | 2026-02-09 | **Strategy Quality & Performance Sprint** - Per-strategy slippage, ATR filters, VA rewrite, O(n) indicators |
| V3.14.7 | 2026-02-07 | Dashboard Worker Count Fix - Dashboard sends `{}` to API, uses correct defaults (16/4+12) |
| V3.14.6 | 2026-02-05 | Refinement Race Condition Fix - Atomic row locking ensures 12 workers claim unique winners |
| V3.14.5 | 2026-02-04 | API Worker Count Fix - Dashboard refinement controls now use correct 4+12 workers |
| V3.14.4 | 2026-02-03 | Per-Pair Exploration Floor - 25 trials per strategy-instrument pair before Thompson Sampling |
| V3.14.3 | 2026-02-03 | Bandit & Optimizer Fixes - Fixed dimension mismatch errors, aligned bandit success criteria |
| V3.14.0 | 2026-02-03 | Fractional Contract Sizing - contract_size as Bayesian hyperparameter |
| V3.13.0 | 2026-02-02 | Scalping Suite - 5 high-frequency strategies for P2/P3 consistency |
| V3.12.0 | 2026-02-01 | Timeframe Bug Fix - All 9 strategies now respect base_timeframe parameter |
| V3.11.2 | 2026-02-01 | Profit Factor Threshold Fix (PF ≥ 1.05 for high phase-pass-rate strategies) |
| V3.11.1 | 2026-02-01 | Refinement queue fix, balanced phase selection |
| V3.11.0 | 2026-02-01 | Exploration/Exploitation Rebalancing (fixes 104/104 mr bias) |
| V3.10.0 | 2026-02-01 | Triple Bottleneck Optimization (Numba indicators, preloading, Apex early-exit) |
| V3.9.0 | 2026-02-01 | Numba JIT backtest optimization |
| V3.8.2 | 2026-02-01 | Performance optimization (parquet cache, vectorized TZ) |
| V3.8.1 | 2026-01-31 | Phase weight config, dashboard fixes |
| V3.8.0 | 2026-01-31 | Timeframe exploration |
| V3.7.0 | 2026-01-31 | Multi-timeframe support |
| V3.6.1 | 2026-01-28 | Category leaderboard fix |
| V3.6.0 | 2026-01-27 | Category leaderboard |
| V3.5.0 | 2026-01-25 | 9 strategies, 5 families |

---

## Documentation Map

```
docs/
├── INDEX.md              # Start here for navigation
├── QUICKSTART.md         # Local dev setup
├── EXTENDING.md          # Adding strategies (includes multi-TF)
├── PROJECT_OVERVIEW.md   # Full architecture
├── APEX_INTEGRATION.md   # Phase simulation details
├── DATABASE_REFERENCE.md # Schema & migrations
├── INFRASTRUCTURE.md     # VPS setup
├── RUNBOOK.md            # Operations guide
├── API_REFERENCE.md      # Full API docs
├── KNOWN_ISSUES.md       # Current bugs
├── V4_ROADMAP.md         # Future plans
└── archive/              # Historical docs
```

---

**End of AGENTS.md** - For detailed docs, see [`docs/INDEX.md`](./docs/INDEX.md)
