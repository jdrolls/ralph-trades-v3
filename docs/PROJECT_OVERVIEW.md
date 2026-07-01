# Ralph Trades V3 - Project Overview

**Status:** Production Ready
**Version:** V5.1.0 (Dual-Mode Engine — Independent Eval + PA Optimization)

---

## What is Ralph Trades V3?

Ralph V3 is a **self-learning strategy discovery engine** for futures trading that uses machine learning to find profitable strategies and validates them against **Apex Trader Funding** evaluation criteria.

### Key Innovation

Unlike traditional backtesting systems that test strategies against generic metrics (Sharpe ratio, profit factor), Ralph V5.1 runs two independent optimization modes — Eval (fast eval pass) and PA (dollar extraction) — with separate Thompson Sampling and Bayesian optimization per mode, ensuring strategies are specifically optimized for each phase of Apex funded account trading.

---

## Current Version Features

### V4.0 - Live Trading + Performance Monitoring (Current)

| Feature | Description |
|---------|-------------|
| **Tradovate Integration** | REST API client for demo/live order placement via Tradovate |
| **Live Trading Dashboard** | 4 new pages: overview, strategy management, accounts, positions |
| **Performance Monitoring** | Nightly winner re-evaluation detects degradation |
| **Data Refresh Timer** | Nightly systemd timer for market data updates |
| **SIM Account Management** | Add/manage Tradovate demo accounts from dashboard |
| **Position Monitor** | Real-time position tracking with flatten controls |

### V3.15.0 - Strategy Quality & Performance Sprint

| Feature | Description |
|---------|-------------|
| **Per-Strategy Slippage** | Aggressive/Standard/Pessimistic tiers based on order type |
| **ATR Expansion Filters** | False breakout rejection via ATR(14)/ATR(50) ratio |
| **VA VWAP Rewrite** | Session-resetting VWAP + ATR bands (replaces SMA+std) |
| **O(n) Indicators** | 6 Numba functions using sliding sums + monotonic deques |
| **DB Pair Trial Cache** | Bulk-loaded counts, in-memory increments |
| **Hierarchical Thompson** | Strategy-level prior sharing across instruments |

### V3.14.7 - Dashboard Worker Count Fix

| Feature | Description |
|---------|-------------|
| **Dashboard Fix** | Dashboard sends `{}` to API for mode changes, uses API defaults (16 discovery / 4+12 refinement) |
| **Engine Default** | Default workers changed from 5 to 16 in config and coordinator |
| **Service Update** | systemd service updated to `--workers 16`, `MemoryMax=20G` |

### V3.14.6 - Refinement Race Condition Fix

| Feature | Description |
|---------|-------------|
| **Atomic Winner Claiming** | Refinement workers now use `FOR UPDATE SKIP LOCKED` to claim unique winners |
| **12 Parallel Refinements** | All 12 refinement workers now process different winners simultaneously |
| **4x Throughput** | Was 3 in_progress (race condition), now 12 in_progress |

### V3.14.0 - Fractional Contract Sizing (Inherited)

| Feature | Description |
|---------|-------------|
| **Contract Size Exploration** | Bayesian optimizer includes `contract_size` as hyperparameter |
| **Micro Contract Support** | 0.1, 0.2, 0.5 contract sizes for reduced drawdown |
| **Strategy Diversity** | Enables high-DD strategies to pass Apex limits |

### V3.13.0 - Scalping Suite (Inherited)

| Feature | Description |
|---------|-------------|
| **5 New Scalping Strategies** | High-frequency strategies for Phase 2/3 consistency |
| **Lower P2/P3 Threshold** | Viability threshold reduced from 40% to 30% |
| **Total Strategies** | 15 (was 10) |
| **Target Trades/Day** | 10-50+ for new strategies |

New Strategies: `rsi_bounce`, `vwap_bands`, `micro_scalp`, `bb_fade`, `grid_scalp`

### V3.12.0 - Timeframe Bug Fix (Inherited)

| Feature | Description |
|---------|-------------|
| **Fixed Timeframe Handling** | All strategies now respect `base_timeframe` parameter |
| **5m/15m Now Work** | Previously all strategies used 1m regardless of setting |

### V3.11.2 - Profit Factor Threshold Fix (Inherited)

| Feature | Description |
|---------|-------------|
| **Lower PF Threshold** | Winners now require PF ≥ 1.05 (was 1.2) |
| **Rationale** | Strategies with excellent Apex phase pass rates (94% P1, 90% P2, 74% P3) were blocked at PF=1.10 |
| **Phase Pass Rates > PF** | For Apex trading, phase pass rates matter more than raw profit factor |

### V3.11.1 - Refinement Queue Fix (Inherited)

| Feature | Description |
|---------|-------------|
| **Orphan Cleanup** | Refinement start/stop now resets stranded in_progress items |
| **Balanced Queue** | Refinement takes top 4 from each phase (P1, P2, P3) |

### V3.11.0 - Exploration/Exploitation Rebalancing (Inherited)

| Feature | Description |
|---------|-------------|
| **Exploration Floor** | Min 200 trials per strategy before TS dominates |
| **Epsilon-Greedy** | 15% random exploration to break feedback loops |
| **UCB Acquisition** | Upper Confidence Bound for more Bayesian exploration |
| **Phase Gating** | P2/P3 must hit 30% for full score |
| **Consistency Penalty** | Penalizes single-day profit strategies |

### V3.10.0 - Triple Bottleneck Optimization (Inherited)

| Feature | Description |
|---------|-------------|
| **Numba Indicator Library** | All indicators JIT-compiled (10x faster signal generation) |
| **Apex Early-Exit** | Losing strategies exit in <1s (vs 35s full eval) |
| **Run Distribution** | 41% fast (<1s), 24% medium (1-10s), 35% full Apex |
| **~14 runs/minute** | With 16 workers (~2,500+/hour) |
| **Contract Sizes** | Bayesian hyperparameter: `[0.1, 0.2, 0.5, 1.0, 2.0]` (V3.14) |

### V3.9.0 - Numba JIT Optimization (Inherited)

| Feature | Description |
|---------|-------------|
| **Numba JIT Backtest** | Core loop: 4.6s → ~0.11s per backtest (40x faster) |
| **Signal Pre-filtering** | Skip 90-95% of bars when flat |
| **Pre-computed Session Close** | Flags in parquet cache (8000ms → 26ms) |
| **Batched Apex Simulation** | All starting dates in single Numba call |

### V3.8.2 - Performance Optimization (Inherited)

| Feature | Description |
|---------|-------------|
| **Parquet Cache** | 40x faster data loading (~12s → ~0.3s per instrument) |
| **Vectorized TZ** | Session close detection moved from O(n) per-bar to O(n) one-time |
| **In-Memory Cache** | DataLoader caches loaded data between runs |
| **16 Workers** | 16 workers after server upgrade to 32GB RAM |
| **~80s/run** | V3.8.2 avg time (now ~0.5s avg with V3.9+ Numba JIT, full Apex ~2-15s) |

### V3.8.1 - Phase Weight Configuration (Inherited)

| Feature | Description |
|---------|-------------|
| **Phase Weight Config** | Environment variables to prioritize Phase 1, 2, or 3 optimization |
| **Dashboard Fixes** | Fixed NaN% in category leaderboard phase tabs |
| **Engine Bug Fixes** | Fixed strategy lookup (ID vs name) and timeframe preservation bugs |
| **Data Caching** | In-memory data caching to reduce disk reads |

**Environment Variables:**
```env
RALPH_PHASE1_WEIGHT=0.2   # De-prioritize Phase 1
RALPH_PHASE2_WEIGHT=0.6   # Prioritize Phase 2 (PA Builder)
RALPH_PHASE3_WEIGHT=0.2   # Standard Phase 3
```

### V3.8.0 - Timeframe Exploration (Inherited)

| Feature | Description |
|---------|-------------|
| **Timeframe as Hyperparameter** | Bayesian optimizer includes `base_timeframe` as categorical variable |
| **Automatic Discovery** | Engine explores 1m, 5m, 15m timeframes during optimization |
| **Database Storage** | `base_timeframe` and `required_timeframes` columns on runs/winners |
| **Dashboard Visibility** | TF column in leaderboard, badges on explorer cards and detail pages |
| **Config Control** | `RALPH_TIMEFRAME_EXPLORATION=true/false` environment variable |

### V3.7.0 - Multi-Timeframe (Inherited)

| Feature | Description |
|---------|-------------|
| **On-the-fly Resampling** | 1m data aggregated to 2m, 5m, 10m, 15m, 30m, 60m at runtime |
| **Zero Storage Overhead** | Single source of truth (1m bars), no duplicate data |
| **Strategy Timeframe Declaration** | Strategies declare `required_timeframes = ["1m", "15m"]` |
| **New Strategy (trend_mtf)** | EMA crossover with 15-minute trend confirmation |
| **10 Total Strategies** | All 9 existing strategies work unchanged |

### V3.6.x - Dashboard Enhancements (Inherited)

| Feature | Description |
|---------|-------------|
| **Category Leaderboard** | Group strategies by (type, instrument, timeframe) |
| **Phase Toggle** | Combined/P1/P2/P3 segmented control |
| **Confidence Tiers** | Heat bars showing variant count |
| **Sortable Columns** | Click to sort by any metric |

### V3.4.x - Parallel Processing (Inherited)

| Feature | Description |
|---------|-------------|
| **Parallel Workers** | Multi-process execution (16 workers) |
| **Tiered Evaluation** | Quick backtest first, robust only if Sharpe > 0.5 |
| **Coordinator Process** | Manages worker lifecycle, graceful shutdown |
| **Dashboard Refinement Control** | Start/stop refinement from UI |

---

## Architecture

### Three-Tier System

```
+-------------------------------------------------------------+
|                    RALPH TRADES V4.0                          |
+-------------------------------------------------------------+
|                                                             |
|  +--------------+  +--------------+  +--------------+       |
|  |   ENGINE     |  |     API      |  |  DASHBOARD   |       |
|  |   (Python)   |  |    (Bun)     |  |  (Next.js)   |       |
|  |              |  |              |  |              |       |
|  | - ML Loop    |  | - REST API   |  | - Real-time  |       |
|  | - Apex Sim   |  | - 35+ routes |  | - Category   |       |
|  | - Bayesian   |  | - Hono       |  |   Leaderboard|       |
|  | - Thompson   |  | - Live API   |  | - Live Dash  |       |
|  +------+-------+  +------+-------+  +------+-------+       |
|         |                 |                 |               |
|         +-----------------+-----------------+               |
|                           |                                 |
|                  +--------v--------+    +---------------+   |
|                  |   PostgreSQL    |    |  Tradovate    |   |
|                  |   18 Tables     |    |  REST API     |   |
|                  |   4+ Views      |    | (demo/live)   |   |
|                  +-----------------+    +---------------+   |
|                                                             |
+-------------------------------------------------------------+
```

### Component Details

#### 1. Engine (Python)
**Location:** `engine/`

**Purpose:** Core ML-powered strategy discovery loop

**Key Features:**
- Thompson Sampling for strategy selection
- Bayesian Optimization for parameter search
- **V3.8:** Timeframe exploration as hyperparameter
- Regime detection (4 market states)
- Apex Phase Simulator (Phase 1, 2, 3)
- Apex Potential Score (0-300) continuous optimization
- Deflated Sharpe Ratio validation
- Data Lake (Parquet storage for all trades)
- Refinement Optimizer - dense local search for winners
- **V3.7:** Multi-timeframe data loading and resampling

**Performance:**
- **16 parallel workers:** Throughput via user-level systemd service
- **~0.5s average per run** (V3.9+ Numba JIT), with full Apex evaluation ~2-15s
- **Data loading:** ~0.3s per instrument (from parquet cache, 40x faster than CSV)
- Runs continuously 24/7

**Tech Stack:**
- Python 3.12+
- NumPy, Pandas, SciPy
- Numba (JIT compilation)
- scikit-optimize (Bayesian optimization)
- SQLAlchemy (ORM)
- Structlog (logging)

#### 2. API (Bun + Hono)
**Location:** `api/`

**Purpose:** REST API for dashboard and external integrations

**Key Endpoints:**
- `GET /api/stats` - Overall system statistics
- `GET /api/leaderboard` - Winners with filtering/sorting + timeframe fields
- `GET /api/categories` - Category leaderboard (V3.6)
- `GET /api/winners/:id` - Winner details with timeframe
- `GET /api/export/ninjascript/:id` - Generate NinjaTrader code
- `GET /api/engine/status` - Engine running state
- `POST /api/engine/start|stop` - Engine control
- ... and 15+ more

**Tech Stack:**
- Bun 1.0+
- Hono (web framework)
- postgres.js (database client)
- TypeScript

#### 3. Dashboard (Next.js)
**Location:** `dashboard/`

**Purpose:** Real-time monitoring and visualization

**Pages:**
- `/` - Main dashboard (stats, recent activity)
- `/leaderboard` - Winner leaderboard with category view
- `/explorer` - Winner cards with TF badges (V3.8)
- `/explorer/[id]` - Strategy detail page with TF display
- `/heatmap` - Strategy x Instrument heatmap
- `/regimes` - Regime timeline
- `/apex` - Apex-specific leaderboards

**V4.0 Live Trading Pages:**
- `/live` - Live trading overview and system status
- `/live/strategies` - Enable/disable winners for live trading (search + pagination)
- `/live/accounts` - Manage Tradovate SIM accounts
- `/live/positions` - Real-time position monitor with flatten controls

**V3.8 Dashboard Features:**
- Timeframe column in leaderboard table
- TF badges on explorer cards (1m, 5m, 15m, or 1m+15m for MTF)
- TF badge in strategy detail header
- Purple styling for multi-timeframe strategies

**Tech Stack:**
- Next.js 14+
- React 18+
- TailwindCSS
- Recharts (visualization)

#### 4. Database (PostgreSQL)
**Location:** VPS (ralph-live - 38.247.148.8)

**Schema:**
- 18 tables (runs, winners, instruments, strategies, etc.)
- 4+ views (heatmaps, leaderboards, category_leaderboard)
- Apex-specific columns including `apex_potential_score`
- **V3.8:** `base_timeframe`, `required_timeframes` columns
- ~4,000 runs/day storage capacity

---

## Machine Learning Components

### 1. Thompson Sampling (Strategy Selection)

**Purpose:** Decides which strategy type to test next

**How it works:**
- Maintains Beta distribution for each strategy x instrument x regime combo
- Samples from distributions to balance exploration vs exploitation
- Updates distributions based on success/failure

**Location:** `engine/src/learning/bandit.py`

### 2. Bayesian Optimization (Parameter Search)

**Purpose:** Suggests optimal parameters for each strategy

**How it works:**
- Uses Gaussian Process to model parameter space
- Suggests parameters that maximize expected improvement
- **V3.8:** Includes `base_timeframe` as categorical hyperparameter
- Learns from all previous tests in same regime

**Location:** `engine/src/learning/optimizer.py`

### 3. Regime Detection

**Purpose:** Classifies market conditions

**Current Regimes:**
- LowVol_Ranging
- LowVol_Trending
- HighVol_Ranging
- HighVol_Trending

**Location:** `engine/src/learning/regime.py`

### 4. Deflated Sharpe Ratio (Validation)

**Purpose:** Prevents false positives from multiple testing

**How it works:**
- Adjusts Sharpe ratio based on number of trials
- Accounts for selection bias
- Only strategies with DSR > hurdle become winners

**Location:** `engine/src/learning/dsr.py`

### 5. Apex Phase Simulator

**Purpose:** Evaluates strategies against Apex Trader Funding criteria

**How it works:**
- Tests `contract_size` as Bayesian hyperparameter: `[0.1, 0.2, 0.5, 1.0, 2.0]` (V3.14)
- Simulates Phase 1, 2, and 3 rules
- Calculates pass rates over 30, 90, 365-day lookbacks
- Optimizes contract size for each phase
- Uses Numba JIT for performance
- Calculates continuous apex_potential_score (0-300)

**Apex Rules:**
- **Phase 1 (Sprint):** $3,000 profit, 1 day min, no consistency rule
- **Phase 2 (PA Builder):** $3,000 profit, 8 days min, 30% consistency rule
- **Phase 3 (Income):** $800 mini-cycle, 8 days min, 30% consistency rule

**Location:** `engine/src/core/apex.py`

---

## Data Flow

### Discovery Loop (Every ~200ms)

```
1. SELECT INSTRUMENT (exploration floor, then random)
   |
2. DETECT REGIME (market state classification)
   |
3. SELECT STRATEGY (Thompson Sampling)
   |
4. SUGGEST PARAMETERS (Bayesian Optimization)
   |   - V3.8: Includes base_timeframe suggestion
   |
5. CHECK DUPLICATE (parameter hash)
   |
6. LOAD DATA (1m bars, resample if needed)
   |   - V3.7: Multi-timeframe loading
   |   - V3.8: Use Bayesian-suggested timeframe
   |
7. RUN BACKTEST (pessimistic execution)
   |
8. EVALUATE APEX (Phase 1, 2, 3 simulation)
   |
9. CALCULATE POTENTIAL SCORE (0-300)
   |
10. APPLY FILTERS (score >= 200 OR pass_rate > 50%)
    |
11. VALIDATE DSR (if passed filters)
    |
12. SAVE TO DATABASE (runs, winners)
    |   - V3.8: Includes base_timeframe, required_timeframes
    |
13. UPDATE LEARNING (bandit, optimizer)
    |
    REPEAT
```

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
| `va` | mean_reversion | 1m* | Session VWAP + ATR Band Reversion (V3.15 rewrite) |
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

*With V3.8 timeframe exploration, Bayesian optimizer may test on 5m or 15m.

---

## File Structure

```
ralph-trades-v3/
├── engine/                 # Python ML engine
│   ├── src/
│   │   ├── main.py         # Worker main loop (V3.14.6: atomic refinement claims)
│   │   ├── coordinator.py  # Multi-worker coordinator
│   │   ├── config.py       # Settings
│   │   ├── core/
│   │   │   └── apex.py     # Apex simulator
│   │   ├── data/
│   │   │   └── loader.py   # V3.7: Multi-timeframe loading
│   │   ├── learning/       # ML components
│   │   │   ├── bandit.py   # Thompson Sampling
│   │   │   ├── bayesian.py # Gaussian Process optimizer
│   │   │   ├── regime.py   # Market regime detection
│   │   │   └── dsr.py      # Deflated Sharpe Ratio
│   │   ├── strategies/     # Strategy registry (15 strategies)
│   │   │   ├── __init__.py
│   │   │   ├── trend.py
│   │   │   ├── trend_mtf.py  # V3.7: Multi-TF example
│   │   │   ├── rsi_bounce.py # V3.13: Scalping
│   │   │   └── ...
│   │   ├── tradovate/     # V4.0: Tradovate API client
│   │   ├── live/          # V4.0: Live trading engine
│   │   ├── jobs/          # V4.0: Scheduled jobs (data refresh, winner reeval)
│   │   ├── monitoring/    # V4.0: Performance monitoring
│   │   └── database/
│   │       ├── models.py   # V3.14: contract_size column
│   │       └── connection.py
│   ├── state/              # Runtime state files
│   │   ├── mode.json       # Discovery/refinement mode
│   │   └── status.json     # Engine status
│   ├── data/               # Market data
│   │   └── nt_exports/     # NinjaTrader 1m exports
│   └── requirements.txt
│
├── api/                    # Bun REST API
│   └── src/
│       └── index.ts        # All routes
│
├── dashboard/              # Next.js frontend
│   ├── src/
│   │   ├── app/
│   │   │   ├── page.tsx
│   │   │   ├── leaderboard/
│   │   │   ├── explorer/   # V3.8: TF badges
│   │   │   ├── live/          # V4.0: Live trading pages
│   │   │   │   ├── page.tsx           # Live overview
│   │   │   │   ├── strategies/        # Strategy management
│   │   │   │   ├── accounts/          # SIM account management
│   │   │   │   └── positions/         # Position monitor
│   │   │   └── ...
│   │   ├── components/     # V3.8: TF display components
│   │   └── lib/
│   │       └── api.ts      # V3.8: TF types
│   └── next.config.js      # Rewrites for API proxy
│
├── scripts/                # Deployment & migrations
│   ├── deploy.sh
│   ├── migrate_v3-8_timeframe.sql
│   └── migrate_category_leaderboard.sql
│
├── docs/                   # Documentation
│   ├── INDEX.md            # Start here
│   └── ...
│
├── AGENTS.md               # AI Agent entry point
├── docs/archive/plans/     # Version plans (PLAN_v3-8.md, etc.)
└── .claude/                # Project-specific Claude Code memory (gitignored)
```

---

## Configuration

### Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `POSTGRES_PASSWORD` | ralph | Database password |
| `RALPH_TIMEFRAME_EXPLORATION` | true | Enable TF as Bayesian hyperparameter (V3.8) |
| `RALPH_EXPLORATION_TIMEFRAMES` | 1m,5m,15m | Timeframes to explore (V3.8) |
| `RALPH_EXPLORATION_EPSILON` | 0.15 | Random exploration rate (V3.11) |
| `RALPH_MIN_TRIALS_PER_STRATEGY` | 200 | Exploration floor per strategy (V3.11) |
| `RALPH_USE_UCB_ACQUISITION` | true | UCB instead of EI (V3.11) |
| `RALPH_UCB_KAPPA` | 2.576 | UCB exploration parameter (V3.11) |
| `RALPH_PHASE_GATE_THRESHOLD` | 0.30 | P2/P3 minimum for full score (V3.11) |
| `RALPH_CONSISTENCY_PENALTY_ENABLED` | true | Penalize single-day profits (V3.11) |
| `RALPH_USE_HIERARCHICAL_BANDIT` | true | Strategy-level prior sharing (V3.15) |
| `RALPH_CONTRACT_SIZE_EXPLORATION` | true | Contract size as hyperparameter (V3.14) |
| `RALPH_CONTRACT_SIZES` | 0.1,0.2,0.5,1.0,2.0 | Available contract sizes (V3.14) |
| `RALPH_WFV_ENABLED` | true | Walk-forward validation gate (V3.15.1) |
| `RALPH_WFV_TRAIN_PCT` | 0.75 | WFV train/test split (V3.15.1) |
| `RALPH_WFV_OOS_MIN_PF` | 0.8 | WFV out-of-sample min profit factor (V3.15.1) |
| `TRADOVATE_ENVIRONMENT` | demo | Tradovate API environment (demo/live) (V4.0) |
| `RALPH_LIVE_TRADING_ENABLED` | false | Enable live trading engine (V4.0) |
| `RALPH_DATA_REFRESH_ENABLED` | true | Enable nightly data refresh (V4.0) |
| `RALPH_WINNER_REEVAL_ENABLED` | true | Enable nightly winner re-evaluation (V4.0) |
| `RALPH_MIN_TRIALS_PER_INSTRUMENT` | 375 | Per-instrument exploration floor before uniform random (V4.0.2) |
| `RALPH_LIVE_GLOBAL_DAILY_LOSS_LIMIT` | 5000 | Global daily loss limit across all strategies (V4.0) |

### Running the Engine (V3.10.2+)

**Production uses systemd services** - NOT manual nohup commands.

**Engine (user-level systemd):**
```bash
# Status/control
systemctl --user status ralph-engine
systemctl --user restart ralph-engine
journalctl --user -u ralph-engine -f  # View logs

# Change worker count (THREE places must match!)
nano ~/.config/systemd/user/ralph-engine.service
systemctl --user daemon-reload
# Also update: api/src/index.ts defaults and engine/state/mode.json
systemctl --user restart ralph-engine
```

**API (user-level):**
```bash
systemctl --user status ralph-api
systemctl --user restart ralph-api
journalctl --user -u ralph-api -f
```

**Local Development Only:**
```bash
cd engine && source .venv/bin/activate
POSTGRES_PASSWORD='ralph' python3 -m src.coordinator --workers 16
```

### Deployment Commands

```bash
# Full deployment (money-path services on ralph-live; engine restart targets ralph-discovery)
ssh ralph-live "bash ~/live/ralph-trades-v3/scripts/deploy.sh all"

# Individual services (deprecated - use systemctl)
ssh ralph-discovery "systemctl --user restart ralph-engine"
ssh ralph-live "systemctl --user restart ralph-api"
```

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

## Troubleshooting

### Dashboard shows "Loading..."
1. Check API is running: `curl http://38.247.148.8:4000/api/stats`
2. Rebuild dashboard if needed: `bun run build && bun run start`

### API returns 0 runs
1. Check `apex_potential_score` column exists and is populated
2. Backfill if needed - see DATABASE_REFERENCE.md

### Engine not saving timeframe data (V3.8)
1. Check `base_timeframe` column exists: run migration
2. Verify `RALPH_TIMEFRAME_EXPLORATION=true`
3. Check `required_timeframes` column is TEXT[]

---

**Status:** Production Ready (V5.1.1)
