# Ralph Trades V3 - Project Overview

**Version:** 3.7.0 (Multi-Timeframe)  
**Status:** Production Ready  
**Last Updated:** 2026-01-31

---

## What is Ralph Trades V3?

Ralph V3 is a **self-learning strategy discovery engine** for futures trading that uses machine learning to find profitable strategies and validates them against **Apex Trader Funding** evaluation criteria.

### Key Innovation

Unlike traditional backtesting systems that test strategies against generic metrics (Sharpe ratio, profit factor), Ralph V3 evaluates every strategy against **real Apex Trader Funding Phase 1, 2, and 3 requirements**, ensuring that discovered strategies are immediately deployable to funded accounts.

### V3.7.0 Features (NEW - Multi-Timeframe)

- **On-the-fly Resampling:** 1m data aggregated to 2m, 5m, 10m, 15m, 30m, 60m at runtime
- **Zero Storage Overhead:** Single source of truth (1m bars), no duplicate data
- **Strategy Timeframe Declaration:** Strategies declare `required_timeframes = ["1m", "15m"]`
- **New Strategy (trend_mtf):** EMA crossover with 15-minute trend confirmation
- **10 Total Strategies:** All 9 existing strategies work unchanged

### V3.4.4 Features (Inherited)

- **Dashboard Refinement Control:** Start/stop refinement from the UI
- **Dynamic Worker Rebalancing:** Coordinator adjusts workers based on mode.json
- **Mode File Monitoring:** Checks every 10 seconds for mode changes
- **No SSH Required:** Full refinement control from dashboard

### V3.4.3 Features (Inherited)

- **Parallel Workers:** Multi-process execution (5 workers = 9x throughput)
- **Tiered Evaluation:** Quick backtest first, robust only if promising (Sharpe > 0.5)
- **Reduced Latency:** Sleep reduced from 100ms to 10ms
- **Coordinator Process:** Manages worker lifecycle, graceful shutdown

### V3.4.1 Features (Inherited)

- **Two-Phase Optimization:** Sparse discovery + dense refinement
- **Winner Refinement:** ±30% local search around high-scoring strategies
- **Sensitivity Analysis:** Track parameter robustness vs fragility
- **Session Variants:** Test London (3am), NY (9am), Noon (12pm) sessions
- **Extended Parameters:** Wider ranges for fine-tuning

---

## Architecture

### Three-Tier System

```
+-------------------------------------------------------------+
|                    RALPH TRADES V3.3                        |
+-------------------------------------------------------------+
|                                                             |
|  +--------------+  +--------------+  +--------------+       |
|  |   ENGINE     |  |     API      |  |  DASHBOARD   |       |
|  |   (Python)   |  |    (Bun)     |  |  (Next.js)   |       |
|  |              |  |              |  |              |       |
|  | - ML Loop    |  | - REST API   |  | - Real-time  |       |
|  | - Apex Sim   |  | - 15 routes  |  | - Heatmaps   |       |
|  | - Bayesian   |  | - Hono       |  | - Winners    |       |
|  | - Thompson   |  |              |  |              |       |
|  +------+-------+  +------+-------+  +------+-------+       |
|         |                 |                 |               |
|         +-----------------+-----------------+               |
|                           |                                 |
|                  +--------v--------+                        |
|                  |   PostgreSQL    |                        |
|                  |   12 Tables     |                        |
|                  |   4 Views       |                        |
|                  +-----------------+                        |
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
- Regime detection (4 market states)
- Apex Phase Simulator (Phase 1, 2, 3)
- **Apex Potential Score (0-300)** - continuous optimization target
- Deflated Sharpe Ratio validation
- Deduplication via parameter hashing
- Data Lake (Parquet storage for all trades)
- **Refinement Optimizer (V3.4.1)** - dense local search for winners
- **Sensitivity Analysis (V3.4.1)** - parameter robustness tracking

**Performance (V3.4.3):**
- **Single worker:** 3.5-4.5 backtests/second
- **5 parallel workers:** ~30 backtests/second (9x throughput)
- 150-200ms per backtest (including Apex simulation)
- Tiered eval skips robust backtest for low-potential strategies
- Runs continuously 24/7

**Tech Stack:**
- Python 3.9+ (3.11 recommended)
- NumPy, Pandas, SciPy
- Numba (JIT compilation)
- SQLAlchemy (ORM)
- Structlog (logging)

#### 2. API (Bun + Hono)
**Location:** `api/`

**Purpose:** REST API for dashboard and external integrations

**Endpoints:**
- `GET /api/stats` - Overall system statistics
- `GET /api/runs` - Recent backtest runs
- `GET /api/winners` - Winning strategies
- `GET /api/heatmap` - Strategy x Instrument success rates
- `GET /api/regimes` - Regime history
- `GET /api/apex/leaderboard` - Apex-validated winners
- `GET /api/engine/status` - Engine running state
- `POST /api/engine/start` - Start engine
- `POST /api/engine/stop` - Stop engine
- ... and more

**Tech Stack:**
- Bun 1.0+
- Hono (web framework)
- PostgreSQL client (postgres.js)
- TypeScript

#### 3. Dashboard (Next.js)
**Location:** `dashboard/`

**Purpose:** Real-time monitoring and visualization

**Pages:**
- `/` - Main dashboard (stats, recent runs)
- `/runs` - Run history with filters
- `/winners` - Leaderboard of winning strategies
- `/heatmap` - Strategy x Instrument heatmap
- `/regimes` - Regime timeline
- `/apex` - Apex-specific leaderboards

**Tech Stack:**
- Next.js 14+
- React 18+
- TailwindCSS
- Recharts (visualization)

#### 4. Database (PostgreSQL)
**Location:** VPS (dora - 69.30.247.103)

**Schema:**
- 12 tables (runs, winners, instruments, strategies, etc.)
- 4 views (heatmaps, leaderboards)
- 15+ Apex-specific columns including `apex_potential_score`
- ~4,000 runs/day storage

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
- Tests 10 contract sizes (0.1 to 5.0)
- Simulates Phase 1, 2, and 3 rules
- Calculates pass rates over 30, 90, 365-day lookbacks
- Optimizes contract size for each phase
- Uses Numba JIT for performance
- **Calculates continuous apex_potential_score (0-300)**

**Apex Rules (V3.3 Updated):**
- **Phase 1 (Sprint):** $3,000 profit, 1 day min, no consistency rule
- **Phase 2 (PA Builder):** $3,000 profit, 8 days min, 30% consistency rule
- **Phase 3 (Income):** $800 profit mini-cycle, 8 days min, 30% consistency rule

**Location:** `engine/src/core/apex.py`

### 6. Apex Potential Score (NEW in V3.3)

**Purpose:** Provides continuous gradient for optimizer instead of binary pass/fail

**Formula:**
```
apex_potential_score = (phase1_pr90 * 100) + (phase2_pr90 * 100) + (phase3_pr365 * 100)
```

**Score Interpretation:**
- 0-100: Poor - fails most phases
- 100-200: Moderate - passes some phases
- 200-300: Excellent - passes all phases consistently (Apex Winner)

**Location:** `engine/src/core/apex.py` - `calculate_potential_score()` method

---

## Data Flow

### Discovery Loop (Every ~250ms)

```
1. SELECT INSTRUMENT (random)
   |
2. DETECT REGIME (market state)
   |
3. SELECT STRATEGY (Thompson Sampling)
   |
4. SUGGEST PARAMETERS (Bayesian Optimization)
   |
5. CHECK DUPLICATE (parameter hash)
   |
6. RUN BACKTEST (pessimistic execution)
   |
7. EVALUATE APEX (Phase 1, 2, 3 simulation)
   |
8. CALCULATE POTENTIAL SCORE (0-300)
   |
9. APPLY FILTERS (Apex PR > 50% OR score >= 200)
   |
10. VALIDATE DSR (if passed)
    |
11. SAVE TO DATABASE (runs, winners)
    |
12. SAVE TO DATA LAKE (Parquet files)
    |
13. UPDATE LEARNING (bandit, optimizer)
    |
    REPEAT
```

---

## Database Schema

### Core Tables

#### runs
**Purpose:** Every backtest execution

**Key Columns:**
- `id` (UUID) - Unique run identifier
- `strategy_type_id` - Which strategy was tested
- `instrument_id` - Which instrument
- `parameters` (JSONB) - Strategy parameters
- `parameter_hash` - Deduplication key
- `regime_id` - Market regime at time of test
- `sharpe_ratio`, `profit_factor`, etc. - Traditional metrics
- `apex_phase1_pr90`, `apex_phase2_pr90`, `apex_phase3_pr365` - Apex pass rates
- `apex_best_phase`, `apex_best_pr` - Best Apex result
- `apex_potential_score` - Continuous score (0-300)
- `passed_filter` - Did it pass Apex criteria?

#### winners
**Purpose:** Strategies that passed all filters

**Key Columns:**
- `id` (UUID) - Unique winner identifier
- `run_id` - Reference to original run
- `strategy_type_id`, `instrument_id`, `parameters`
- `sharpe_ratio`, `deflated_sharpe` - Traditional validation
- `apex_phase` - Best Apex phase (1, 2, or 3)
- `apex_pass_rate` - Pass rate for that phase
- `apex_contracts` - Recommended contract size
- `apex_avg_days` - Average days to pass
- `status` - discovered, validated, deployed

---

## Configuration

### Environment Variables

**Engine (Single Worker - Legacy):**
```bash
cd engine
source .venv/bin/activate
POSTGRES_PASSWORD='ralph' python3 -m src.main
```

**Engine (Parallel Workers - V3.4.3 Recommended):**
```bash
cd engine
source .venv/bin/activate
POSTGRES_PASSWORD='ralph' python3 -m src.coordinator --workers 5
```

4. **Restart API (if backend changed):**
   ```bash
   ssh dora
   pkill -f 'bun run src/index.ts' || true
   cd ~/live/ralph-trades-v3/api
   nohup ~/.bun/bin/bun run src/index.ts > api.log 2>&1 &
   ```

5. **Restart Engine (if engine changed):**
   ```bash
   ssh dora
   pkill -f 'python3 -m src' || true   # Kills both main and coordinator
   cd ~/live/ralph-trades-v3/engine
   source .venv/bin/activate
   # Parallel mode (recommended):
   POSTGRES_PASSWORD='ralph' nohup python3 -m src.coordinator --workers 5 > engine.log 2>&1 &
   # Or single-worker legacy mode:
   # POSTGRES_PASSWORD='ralph' nohup python3 -m src.main > engine.log 2>&1 &
   ```

**Note:** Non-login SSH shells require full path to bun: `~/.bun/bin/bun`

---

## Current Stats (as of 2026-01-24)

| Metric | Value |
|--------|-------|
| Total Runs | 4,453 |
| Apex Winners (score >= 200) | 196 |
| DSR-Validated Winners | 246 |
| Winners in winners table | 2 |
| Engine Status | Running (~71% CPU) |

---

## File Structure

```
ralph-trades-v3/
|-- engine/                 # Python ML engine
|   |-- src/
|   |   |-- main.py        # Main loop
|   |   |-- config.py      # Settings
|   |   |-- core/
|   |   |   +-- apex.py    # Apex simulator + potential score
|   |   |-- learning/      # ML components
|   |   |   |-- bandit.py
|   |   |   |-- optimizer.py
|   |   |   |-- regime.py
|   |   |   +-- dsr.py
|   |   |-- database/      # ORM models
|   |   |   |-- models.py
|   |   |   +-- connection.py
|   |   +-- utils/         # Utilities
|   |-- requirements.txt
|   +-- .venv/
|
|-- api/                   # Bun REST API
|   |-- src/
|   |   +-- index.ts       # API routes
|   |-- package.json
|   +-- node_modules/
|
|-- dashboard/             # Next.js frontend
|   |-- src/
|   |   +-- app/
|   |       |-- page.tsx   # Main dashboard
|   |       |-- apex/
|   |       |-- runs/
|   |       |-- winners/
|   |       |-- heatmap/
|   |       +-- regimes/
|   |-- package.json
|   +-- .env.local         # NEXT_PUBLIC_API_URL
|
|-- data/                  # Data Lake (Parquet files)
|   +-- results/
|       +-- {YYYY}/{MM}/{DD}/{run_id}.parquet
|
|-- scripts/               # Deployment scripts
|   |-- upgrade_v3_3.sql
|   |-- migrate_v3_4_3.sql  # Parallel mode indexes
|   |-- start_parallel.sh   # Launch parallel workers
|   +-- restart_all.sh
|
|-- docs/                  # Documentation
|   |-- PROJECT_OVERVIEW.md (this file)
|   |-- DEPLOYMENT_STATUS.md
|   |-- INFRASTRUCTURE.md
|   +-- QUICKSTART.md
|
+-- README.md
```

---

## Troubleshooting

### Dashboard shows "Loading..."
1. Check API is running: `curl http://69.30.247.103:4000/api/stats`
2. Check for JS chunk 400 errors: Rebuild dashboard
3. Verify `NEXT_PUBLIC_API_URL` in `.env.local`

### API returns 0 runs
1. Check `apex_potential_score` column: most queries filter on it
2. Backfill if needed:
   ```sql
   UPDATE runs SET apex_potential_score = 
     COALESCE(apex_phase1_pr90, 0) * 100 + 
     COALESCE(apex_phase2_pr90, 0) * 100 + 
     COALESCE(apex_phase3_pr365, 0) * 100
   WHERE apex_potential_score IS NULL;
   ```

### Engine not saving apex scores
1. Check `calculate_potential_score()` is being called in main loop
2. Verify `apex_potential_score` column exists in `runs` table

---

**Version:** 3.7.0 (Multi-Timeframe Edition)  
**Last Updated:** 2026-01-31  
**Status:** Production Ready
