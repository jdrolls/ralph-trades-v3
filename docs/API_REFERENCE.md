# Ralph Trades V3 - API Reference

**Base URL:** `http://localhost:4000` (VPS) or `http://38.247.148.8:4000` (External)  
**Current Version:** 5.1

---

## Overview

The Ralph API is built with Bun + Hono and provides REST endpoints for the dashboard, monitoring, and external integrations.

**Source File:** `api/src/index.ts`

---

## Table of Contents

1. [Health & Stats](#health--stats)
2. [Engine Control](#engine-control)
3. [Leaderboard](#leaderboard) (Primary endpoint)
4. [Category Leaderboard](#category-leaderboard) (V3.6)
5. [Winners](#winners) (V3.8: includes timeframe fields, V3.14: includes contract_size)
6. [Exports](#exports) (V3.5.1)
7. [Refinement](#refinement) (V3.14.5: correct worker counts, V3.14.6: atomic claims)
8. [Heatmap](#heatmap)
9. [Apex Phases](#apex-phases)
10. [Learning Analytics](#learning-analytics)
11. [Reference Data](#reference-data)
12. [Live Trading](#live-trading) (V4.0)
13. [Performance Monitoring](#performance-monitoring) (V4.0)
14. [Opportunity Contract](#opportunity-contract) (Issue #1902)

---

## Health & Stats

### GET /health
### GET /api/health
Basic health check. Both paths return the same payload — `/api/health` is an alias added so audit/probe tools that assume an `/api` prefix don't 404.

**Response:**
```json
{ "status": "ok", "version": "5.1.1" }
```

---

### GET /api/stats
Basic statistics for the engine.

**Response:**
```json
{
  "total_runs": 5000,
  "apex_phase1_pass_rate": 0.85,
  "apex_phase2_pass_rate": 0.72,
  "apex_phase3_pass_rate": 0.45,
  "apex_winners": 196,
  "total_winners": 450,
  "runs_today": 120
}
```

**Note:** V3.5 filters to only include runs with `tradeable_days_in_backtest IS NOT NULL`.

---

### GET /api/stats/enhanced
Enhanced statistics with score distribution and top performers.

**Query Parameters:**
| Param | Type | Default | Description |
|-------|------|---------|-------------|
| (none) | - | - | No parameters |

**Response:**
```json
{
  "total_runs": 5000,
  "avg_score": 125.5,
  "max_score": 285.0,
  "median_score": 110.0,
  "score_distribution": [
    { "bucket": 0, "count": 150, "percentage": 3.0 },
    { "bucket": 10, "count": 200, "percentage": 4.0 }
  ],
  "score_metadata": {
    "median_score": 110.0,
    "avg_30d": 130.5,
    "avg_all_time": 125.5,
    "improvement_pct": 4.0,
    "period": "30d"
  },
  "top_performers": [...]
}
```

---

## Engine Control

### GET /api/engine/status
Get current engine status from `engine/state/status.json`.

**Response:**
```json
{
  "running": true,
  "current_task": "Discovery: ORB on MNQ",
  "last_update": "2026-01-25T10:30:00Z"
}
```

---

### POST /api/engine/start
Signal engine to start (sets `running: true` in status file).

---

### POST /api/engine/stop
Signal engine to stop (sets `running: false` in status file).

---

### GET /api/engine/mode
Get current engine worker allocation (V5.1: eval/PA/refinement).

**Response:**
```json
{
  "eval_workers": 6,
  "pa_workers": 10,
  "refinement_workers": 0,
  "auto_robustness": true,
  "last_update": "2026-03-15T00:00:00Z"
}
```

---

### POST /api/engine/mode
**V5.1 - NEW:** Set worker allocation for eval/PA/refinement.

**Request Body:**
```json
{
  "eval_workers": 6,
  "pa_workers": 10,
  "refinement_workers": 0
}
```

**Response:**
```json
{
  "success": true,
  "message": "Worker allocation updated: 6 eval, 10 PA, 0 refinement.",
  "mode": { "eval_workers": 6, "pa_workers": 10, "refinement_workers": 0 }
}
```

**Note:** Coordinator polls `mode.json` every 10 seconds and adjusts workers dynamically.

---

## Leaderboard

### GET /api/leaderboard
**Primary endpoint for the dashboard leaderboard.** Returns winners with advanced filtering and sorting.

**Query Parameters:**

| Param | Type | Default | Description |
|-------|------|---------|-------------|
| `limit` | int | 25 | Results per page. Clamped to 1–100. |
| `offset` | int | 0 | Pagination offset. Clamped to 0–10000. |
| `strategy` | string | - | Filter by strategy_type_id (e.g., "ORB", "Trend") |
| `instrument` | string | - | Filter by instrument_id (e.g., "MNQ", "GC") |
| `phase` | int/string | - | Filter by apex_phase (1, 2, 3, or "all") |
| `status` | string | - | Filter by refinement_status (pending, refining, refined) |
| `mode` | string | - | **V5.1:** Filter by winner_mode (`eval` or `pa`). Invalid values return 400. |
| `sort` | string | optimization_score | Sort column (see valid columns below). Unknown keys fall back to the default. |
| `order` | string | desc | Sort order (asc, desc) |
| `profit_period` | string | 90 | Profit period (`30`, `90`, or `365`). Invalid values return 400. |

**Advanced Filter Parameters:**

| Param | Type | Description |
|-------|------|-------------|
| `min_pass_rate` / `max_pass_rate` | float | Filter by apex_pass_rate |
| `min_trades_per_day` / `max_trades_per_day` | float | Filter by trades/day |
| `min_score` / `max_score` | float | Filter by apex_potential_score |
| `min_profit` / `max_profit` | float | Filter by net_profit |
| `min_drawdown` / `max_drawdown` | float | Filter by max_drawdown |
| `min_profit_factor` / `max_profit_factor` | float | Filter by profit_factor |
| `min_avg_days` / `max_avg_days` | float | Filter by avg_days_to_pass |

**Valid Sort Columns:**
- `optimization_score` (default)
- `phase1_score`, `phase2_score`, `phase3_score`
- `net_profit`, `apex_pass_rate`, `profit_factor`
- `max_drawdown`, `trades_per_day`, `avg_days_to_pass`
- `name`, `strategy_type_id`, `instrument_id`
- `created_at`, `refinement_status`

**Response:**
```json
{
  "winners": [
    {
      "id": "uuid",
      "run_id": "uuid",
      "strategy_type_id": "ORB",
      "instrument_id": "MNQ",
      "name": "ORB_MNQ_v42",
      "net_profit": 15000.50,
      "sharpe_ratio": 2.1,
      "apex_phase": 2,
      "apex_pass_rate": 0.72,
      "refinement_status": "pending",
      "trades_per_day": 2.5,
      "optimization_score": 185.0,
      "phase1_score": 185.0,
      "phase2_score": 166.5,
      "phase3_score": 148.0,
      "avg_days_to_pass": 12.5,
      "base_timeframe": "5m",
      "required_timeframes": ["5m"],
      "created_at": "2026-01-25T10:30:00Z"
    }
  ],
  "pagination": {
    "limit": 25,
    "offset": 0,
    "total": 196,
    "page": 1,
    "totalPages": 8,
    "hasMore": true
  }
}
```

**SQL Dependencies:**
- Main query joins `winners w` and `runs r` on `r.id = w.run_id`
- **Critical filter:** `w.status != 'disqualified'` (excludes disqualified winners)
- Uses `COALESCE(w.trades_per_tradeable_day, ...)` for trades_per_day
- Dynamic ORDER BY uses CTE column names (no table prefixes)

**Example Requests:**
```bash
# Top 10 by score
curl 'http://localhost:4000/api/leaderboard?limit=10&sort=optimization_score'

# ORB strategies only
curl 'http://localhost:4000/api/leaderboard?strategy=ORB'

# High trades per day (>2)
curl 'http://localhost:4000/api/leaderboard?min_trades_per_day=2'

# Phase 2+ winners sorted by pass rate
curl 'http://localhost:4000/api/leaderboard?phase=2&sort=apex_pass_rate'
```

---

### GET /api/leaderboard/phase1
### GET /api/leaderboard/phase2
### GET /api/leaderboard/phase3
### GET /api/leaderboard/overall

Phase-specific leaderboards using database views.

**Query Parameters:**
| Param | Type | Default | Description |
|-------|------|---------|-------------|
| `limit` | int | 25 | Results per page |
| `offset` | int | 0 | Pagination offset |

---

## Category Leaderboard

**V3.6 - NEW:** Group strategies by (strategy_type, instrument, timeframe) to reduce clutter from near-identical parameter variants.

**IMPORTANT (V3.8+):** Ralph supports **7 timeframes** (1m, 2m, 5m, 10m, 15m, 30m, 60m) via on-the-fly resampling from 1-minute source data. The Bayesian optimizer explores `base_timeframe` as a categorical hyperparameter. When running in NinjaTrader, use the timeframe shown in the winner's `base_timeframe` field.

### GET /api/categories
Get strategy categories with aggregated metrics.

**Query Parameters:**

| Param | Type | Default | Description |
|-------|------|---------|-------------|
| `limit` | int | 25 | Results per page |
| `offset` | int | 0 | Pagination offset |
| `strategy` | string | - | Filter by strategy_type_id |
| `instrument` | string | - | Filter by instrument_id |
| `min_variants` | int | - | Minimum variant count |
| `min_score` | float | - | Minimum score threshold |
| `sort` | string | score | Sort column (see below) |
| `order` | string | desc | Sort order (asc, desc) |
| `phase` | string | combined | Phase filter (combined, 1, 2, 3) |

**Valid Sort Columns:**
- `score` - Best score for selected phase
- `variants` - Number of parameter variants
- `newest` - Most recently discovered
- `name` - Strategy/instrument name
- `pass_rate` - Phase-specific pass rate
- `avg_days` - Phase-specific average days to pass

**Response:**
```json
{
  "categories": [
    {
      "category_key": "donchian|SIL.v.0|15",
      "strategy_type_id": "donchian",
      "instrument_id": "SIL.v.0",
      "timeframe": "15",
      "variant_count": 121,
      "best_score": 187.2,
      "best_winner_id": "uuid",
      "best_winner_name": "Stealth Wolf",
      "phase1_score": 100.0,
      "phase1_pass_rate": 100.0,
      "phase1_avg_days": 1.9,
      "phase2_score": 75.0,
      "phase2_pass_rate": 75.0,
      "phase2_avg_days": 8.5,
      "phase3_score": 28.5,
      "phase3_pass_rate": 28.5,
      "phase3_avg_days": 45.2,
      "confidence_tier": "converged",
      "parameter_ranges": {
        "period": { "min": 10, "max": 55, "avg": 32, "best": 20 },
        "tp_ticks": { "min": 20, "max": 100, "avg": 60, "best": 60 }
      },
      "first_discovered": "2026-01-15T10:00:00Z",
      "last_discovered": "2026-01-27T14:30:00Z"
    }
  ],
  "pagination": {
    "limit": 25,
    "offset": 0,
    "total": 45,
    "page": 1,
    "totalPages": 2,
    "hasMore": true
  }
}
```

**Confidence Tiers:**
| Tier | Variant Count | Description |
|------|---------------|-------------|
| emerging | 1-2 | Early discovery, needs more exploration |
| validated | 3-4 | Some consistency observed |
| confident | 5-9 | Strong pattern, reliable |
| converged | 10+ | Highly explored, stable performance |

**Example Requests:**
```bash
# Top categories by Phase 1 score
curl 'http://localhost:4000/api/categories?phase=1&sort=score'

# Categories with >10 variants, sorted by pass rate
curl 'http://localhost:4000/api/categories?min_variants=10&sort=pass_rate'

# Fastest strategies (lowest avg days to pass Phase 1)
curl 'http://localhost:4000/api/categories?phase=1&sort=avg_days&order=asc'
```

---

### GET /api/categories/:strategy/:instrument/:timeframe/variants
Get all variants within a specific category.

**Path Parameters:**
| Param | Type | Description |
|-------|------|-------------|
| `strategy` | string | Strategy type ID (e.g., "donchian") |
| `instrument` | string | Instrument ID (e.g., "SIL.v.0") |
| `timeframe` | string | Bar size (e.g., "15") |

**Query Parameters:**
| Param | Type | Default | Description |
|-------|------|---------|-------------|
| `limit` | int | 50 | Maximum variants to return |

**Response:**
```json
{
  "variants": [
    {
      "id": "uuid",
      "name": "Stealth Wolf",
      "parameters": { "period": 20, "tp_ticks": 60, "sl_ticks": 30 },
      "apex_pass_rate": 1.0,
      "apex_phase": 1,
      "refinement_status": "pending",
      "apex_potential_score": 187.2,
      "profit_factor": 2.1,
      "max_drawdown": -1500,
      "created_at": "2026-01-25T10:30:00Z"
    }
  ]
}
```

**Example:**
```bash
curl 'http://localhost:4000/api/categories/donchian/SIL.v.0/15/variants'
```

---

## Winners

### GET /api/winners
List all winners with optional status and mode filter.

**Query Parameters:**
| Param | Type | Description |
|-------|------|-------------|
| `status` | string | Filter by winner status |
| `mode` | string | **V5.1:** Filter by winner_mode ('eval' or 'pa') |

**Note:** This endpoint does NOT filter by `status != 'disqualified'`. For filtered results, use `/api/leaderboard`.

---

### GET /api/winners/:id
Get single winner by ID with enriched data for the strategy detail page.

**V3.5.1 Enhancement:** Now returns additional metrics for the enhanced strategy page.

**Response includes:**
```json
{
  "id": "uuid",
  "name": "Phantom Sorcerer",
  "strategy_type_id": "donchian",
  "instrument_id": "SI.v.0",
  
  // Phase scores (computed from runs table)
  "phase1_score": 100,
  "phase2_score": 75,
  "phase3_score": 28.57,
  "optimization_score": 129.64,
  
  // Performance metrics
  "net_profit": 5431.44,
  "sharpe_ratio": 5.99,
  "deflated_sharpe": 1.2,
  "profit_factor": 1.19,
  "win_rate": 0.65,
  "total_trades": 40,
  "max_drawdown": -13932.01,
  
  // Strategy context
  "strategy_name": "Donchian Breakout",
  "parameter_schema": { "period": { "min": 10, "max": 55 }, ... },
  
  // Instrument context
  "instrument_symbol": "SI",
  "instrument_family": "metals",
  "tick_size": 0.005,
  "tick_value": 25.0,
  
  // Phase details
  "apex_phase1_avg_days": 1,
  "apex_phase2_avg_days": 15,
  "apex_phase3_avg_days": null
}
```

---

## Exports

**V3.5.1 - NEW:** Export endpoints for strategy reports and NinjaScript code.

### GET /api/export/report/:id
Export comprehensive strategy report as downloadable JSON.

**Response:** JSON file download with Content-Disposition header.

**Report structure:**
```json
{
  "id": "uuid",
  "name": "Phantom Sorcerer",
  "strategy_type": "donchian",
  "instrument": "SI",
  "parameters": { "period": 20, "tp_ticks": 60, "sl_ticks": 30 },
  "performance": {
    "net_profit": 5431.44,
    "sharpe_ratio": 5.99,
    "profit_factor": 1.19,
    ...
  },
  "apex": {
    "potential_score": 129.64,
    "phase1": { "pass_rate_90d": 1.0, "avg_days": 1 },
    "phase2": { "pass_rate_90d": 0.25, "avg_days": 15 },
    "phase3": { "pass_rate_365d": 0.29, "avg_days": null }
  },
  "validation": {
    "dsr_confidence": 0.95,
    "robustness_score": 0.84
  },
  "export_metadata": {
    "exported_at": "2026-01-25T12:00:00Z",
    "ralph_version": "3.5.1"
  }
}
```

---

### GET /api/export/ninjascript/:id
Generate NinjaTrader 8 C# strategy code.

**Response:** C# file download with Content-Disposition header.

**Supported strategy types (10 of 15 have NinjaScript export):**
| Strategy | Logic |
|----------|-------|
| `donchian` | Donchian Channel Breakout (MAX/MIN) |
| `trend` | EMA Crossover (fast/slow) |
| `mr` | RSI Mean Reversion |
| `orb` | Opening Range Breakout (template) |
| `keltner` | Keltner Channel Breakout (EMA + ATR) |
| `bb_squeeze` | Bollinger Band Squeeze Release |
| `stochastic_pop` | Stochastic Pop (oversold/overbought) |
| `session_momentum` | Session High/Low + Momentum |
| `trend_mtf` | EMA Crossover with 15m trend confirmation |
| `va` | Session VWAP + ATR band reversion |

**Note:** The 5 V3.13 scalping strategies (`rsi_bounce`, `vwap_bands`, `micro_scalp`, `bb_fade`, `grid_scalp`) do not yet have NinjaScript exports. The engine uses `stoch_pop` internally but the NinjaScript generator maps it to `stochastic_pop`.

**Generated code includes:**
- Complete NinjaScript structure with 20 required using declarations
- Strategy-specific signal logic
- Configurable parameters (TpTicks, SlTicks, Period, Contracts)
- SetProfitTarget/SetStopLoss in State.Configure (best practice)
- **Apex Guardrails:** Daily loss limit, drawdown alerts, auto-exit on limit breach

**Apex Guardrails (V3.5.2):**
```csharp
[NinjaScriptProperty]
[Range(0, int.MaxValue)]
[Display(Name="Apex Daily Loss Limit ($)", Order=5, GroupName="Apex Rules")]
public int ApexDailyLossLimit { get; set; }  // Default: $1000

[NinjaScriptProperty]
[Display(Name="Apex Drawdown Alert", Order=6, GroupName="Apex Rules")]
public bool ApexDrawdownAlert { get; set; }  // Default: true
```

**Source:** `api/src/index.ts` - `generateNinjaScript()` function (lines 312-480)

**Testing Workflow:**
1. Export from dashboard or API
2. Save .cs file to NinjaTrader strategies folder
3. Open NinjaScript Editor → Compile
4. Apply to chart or Strategy Analyzer

**Example:**
```bash
curl -O 'http://localhost:4000/api/export/ninjascript/890aae5d-8fd6-42f7-a51b-a00cc632099e'
# Downloads: StealthWolf.cs
```

---

### GET /api/export/trades/:id
Export backtest trades as CSV for comparison with NinjaTrader.

**Response:** CSV file download with trade-by-trade details.

**CSV columns:** Varies based on backtest output, typically includes:
- `entry_time`, `exit_time`
- `direction` (long/short)
- `entry_price`, `exit_price`
- `pnl`, `cumulative_pnl`

**Behavior:**
1. Looks up the winner's `run_id`
2. Checks for pre-saved CSV files in engine directories
3. Falls back to extracting from `raw_results->trades` JSONB
4. Returns 404 with helpful message if trades unavailable

**Example:**
```bash
curl -O 'http://localhost:4000/api/export/trades/890aae5d-8fd6-42f7-a51b-a00cc632099e'
# Downloads: StealthWolf_trades.csv
```

---

### GET /api/trades/:runId
Download trade history as CSV.

**V3.5.1 Enhancement:** Now tries multiple file locations and can generate from raw_results.

**Behavior:**
1. Checks `engine/data/trades/{runId}.csv`
2. Checks `engine/trades/{runId}.csv`
3. Falls back to extracting from `raw_results` JSONB
4. Returns helpful error if unavailable

**Response:** CSV file download or error JSON.

---

## Refinement

### POST /api/winners/:id/refine
Queue a winner for refinement (sets `refinement_status = 'pending'`).

---

### GET /api/winners/:id/refinement
Get refinement details for a winner including refinement runs.

---

### GET /api/refinement/queue
Get all winners pending refinement.

---

### GET /api/refinement/stats
Get refinement statistics (pending, in_progress, completed, skipped counts).

---

### POST /api/refinement/start
Start refinement mode (adjusts worker allocation).

**Request Body:**
```json
{
  "discovery_workers": 4,
  "refinement_workers": 12
}
```

---

### POST /api/refinement/stop
Stop refinement mode (return to full discovery).

---

## Heatmap

### GET /api/heatmap
Strategy x Instrument performance matrix using `heatmap_data` view.

---

### GET /api/heatmap/phase1
### GET /api/heatmap/phase2
### GET /api/heatmap/phase3

Phase-specific heatmaps using `apex_heatmap_phase*` views.

---

## Apex Phases

### GET /api/apex/phase1
### GET /api/apex/phase2
### GET /api/apex/phase3

Get Apex winners by phase with flattened metrics.

---

## Learning Analytics

### GET /api/learning/score-distribution
Mode-scoped score distribution histogram with percentages. Eval scores are 0–100; PA scores are dollar extraction EV. Missing or invalid `mode` returns 400.

**Query Parameters:**
| Param | Type | Default | Description |
|-------|------|---------|-------------|
| `mode` | string | **required** | `eval` or `pa`. Filters `runs.optimization_mode`. |
| `period` | string | all | Time filter (`7d`, `30d`, `90d`, `all`). Unknown values return 400 (they do not silently run the all-time query). |
| `metric_version` | string | (none) | Optional exact `runs.metric_version` filter. Not used as a cache key. |

**Caching:** 60s in-memory cache keyed by `mode:period` (8 keys). Concurrent identical misses share one SQL query. Aggregation failure returns HTTP 500, or HTTP 200 with `metadata.stale: true` when a previous payload exists. Empty `distribution: []` is only a real zero-observation result.

**Response metadata** includes `mode`, `score_units` (`eval_score` or `pa_extraction_ev`), `metric_version`, `bin_width`, and `max_bucket`. Bucket counts sum to `metadata.total_count`.

---

### GET /api/learning/regime-performance
Strategy performance broken down by market regime, scoped to one optimization mode.

**Query Parameters:**
| Param | Type | Default | Description |
|-------|------|---------|-------------|
| `mode` | string | **required** | `eval` or `pa`. Missing/invalid returns 400. |
| `metric_version` | string | (none) | Optional exact `runs.metric_version` filter |

---

### GET /api/learning/activity
Recent activity feed (latest runs).

**Query Parameters:**
| Param | Type | Default | Description |
|-------|------|---------|-------------|
| `limit` | int | 20 | Number of results. Clamped to 1–100. |
| `mode` | string | (none) | Optional `eval` or `pa`. Invalid values return 400. When omitted, rows still include `optimization_mode`. |

Query failure returns HTTP 500 `{ error }` rather than an empty array.

---

## Reference Data

### GET /api/instruments
List all active instruments.

---

### GET /api/strategies
List all active strategy types.

---

### GET /api/bandits
Get bandit weights (Thompson Sampling state).

**Query Parameters:**
| Param | Type | Description |
|-------|------|-------------|
| `mode` | string | **V5.1:** Filter by mode ('eval' or 'pa'). Without filter, returns all modes combined. |

---

### GET /api/regimes
List all regime definitions.

---

### GET /api/regimes/current
Get current regime for each instrument.

---

### GET /api/runs/:id
Get single run by ID.

---

### GET /api/trades/:runId
Download trades CSV for a run.

---

## Live Trading

**V4.0 - NEW:** Complete live trading system via Tradovate REST API.

### GET /api/live/status
Get current live trading system status.

**Response:**
```json
{
  "live_trading_enabled": false,
  "active_strategies": 0,
  "open_positions": 0,
  "daily_pnl": 0,
  "environment": "demo"
}
```

---

### GET /api/live/winners-available
Get all winners eligible for live trading enablement.

**Filter (V4.0.4):** Returns winners where `status IN ('discovered', 'validated')`. Both statuses represent viable strategies. Excludes `disqualified` and `invalid_contract_size`.

**Response:** Array of winners with their live-enabled status. Includes `apex_potential_score` (preferred for display) and `optimization_score` (pre-refinement fallback).

---

### GET /api/live/strategies
Get all live-enabled strategies with their configuration and state.

---

### POST /api/live/strategies/:winnerId/enable
Enable a winner for live trading.

**Request Body:**
```json
{
  "sim_account_id": 1,
  "contract_size": 1.0,
  "max_positions": null,
  "daily_loss_limit": null,
  "max_drawdown": 2000
}
```

**Notes (V4.0.4):**
- `max_positions` and `daily_loss_limit` are nullable — set to `null` for faithful execution (no additional risk limits beyond what the strategy backtested with)
- `contract_size` defaults to the winner's backtest contract size
- `max_drawdown` defaults to the winner's backtest max drawdown

---

### POST /api/live/strategies/:id/disable
Disable a live strategy.

**Behavior (V4.0.4):** Sets `live_strategies.is_enabled = FALSE` AND clears `winners.live_enabled = FALSE` for the associated winner. This ensures the explorer page shows the correct button state.

---

### GET /api/live/diversification-check
Diversification analysis at deploy time. Surfaces overlap between a winner about to be enabled and currently-enabled live strategies, plus the chosen account's existing exposure. Backs the warning banner in `EnableLiveModal`.

**Query parameters:**
- `winner_id` (uuid, required) — the winner being considered
- `account_id` (int, required) — the sim account being chosen in the modal

**Response:**
```json
{
  "winner": { "id": "...", "name": "...", "strategy_type": "donchian", "instrument": "CL.v.0" },
  "similarity": {
    "level": "exact" | "high" | "medium" | "none",
    "matches": [
      {
        "live_strategy_id": 61,
        "sim_account_id": 3,
        "winner_id": "...",
        "winner_name": "Silent Dragon",
        "strategy_type": "donchian",
        "instrument": "CL.v.0",
        "account_name": "SimRalph-5",
        "match_type": "exact" | "instrument" | "strategy_type"
      }
    ]
  },
  "account_exposure": {
    "account_id": 4,
    "account_name": "SimRalph-1",
    "enabled_count": 1,
    "instruments": ["RTY.v.0"],
    "strategy_types": ["orb"]
  },
  "warnings": [
    { "severity": "critical" | "warning" | "info", "message": "...", "reference": "feedback_no_winner_concentration_across_pa.md" }
  ]
}
```

**Match levels:**
- `exact` — same `strategy_type` AND same `instrument` as an enabled strategy
- `high` — same `instrument` only
- `medium` — same `strategy_type` only
- `none` — no overlap

**Known-blowout warnings:** the endpoint maintains a `KNOWN_BLOWOUTS` list in `api/src/index.ts`. Append a new entry whenever an incident matches a `(strategy_type, instrument)` pattern — the dashboard immediately reflects it via this endpoint without a code change elsewhere. Initial entry: `donchian` + `CL.v.0` (Golden Eagle 2026-04-16, Alpha Monk 2026-04-23).

**Read-only.** Does NOT mutate state. The actual /enable still has the per-account instrument conflict check (409) for hard blocking.

**Errors:**
- `400` — missing params, non-uuid `winner_id`, non-integer `account_id`
- `404` — `winner_id` is a valid uuid but not found

---

### GET /api/live/positions
Get all currently open positions across all live strategies.

---

### POST /api/live/positions/:id/flatten
Flatten (close) a specific position at market.

---

### GET /api/live/orders
Get recent order history for all live strategies.

**Query Parameters:**
| Param | Type | Default | Description |
|-------|------|---------|-------------|
| `limit` | int | 50 | Maximum orders to return |
| `strategy_id` | int | - | Filter by live strategy ID |

---

### GET /api/live/strategies/:id/stats
Get detailed performance stats for a live strategy, including trade history from closed positions.

**V5.1.1 - NEW:** Powers the strategy detail page. Stats computed from `live_positions` (authoritative P&L source). Excludes pre-V4.0.6 positions (before 2026-03-25).

**Response:**
```json
{
  "strategy": { "id": 5, "winner_name": "Golden Eagle", "...": "..." },
  "stats": {
    "total_trades": 19,
    "wins": 14,
    "losses": 5,
    "win_rate": 0.7368,
    "wl_ratio": "14:5",
    "total_pnl": 1212.5,
    "daily_pnl": 12.5,
    "avg_win": 100.0,
    "avg_loss": -182.5,
    "profit_factor": 1.53,
    "best_trade": 100.0,
    "worst_trade": -243.75,
    "expectancy": 63.82
  },
  "daily_breakdown": [
    { "trade_date": "2026-03-27", "trades": 7, "pnl": 12.5, "wins": 5, "losses": 2 }
  ],
  "trades": [
    { "id": 45, "contract_symbol": "MES.v.0", "quantity": 5, "entry_price": 6428.25, "exit_price": 6424.25, "pnl": 100, "opened_at": "...", "closed_at": "..." }
  ]
}
```

---

### GET /api/live/accounts
List all SIM accounts.

---

### POST /api/live/accounts
Add a new SIM account.

**Request Body:**
```json
{
  "name": "Demo Account",
  "tradovateAccountId": "DEMO6688205",
  "environment": "demo"
}
```

---

### GET /api/live/pnl
Get daily P&L summary for live trading.

---

## Performance Monitoring

**V4.0 - NEW:** Automated strategy performance tracking and degradation detection.

### GET /api/performance/:winnerId
Get performance history for a specific winner.

**Response:** Array of performance snapshots showing metrics over time.

---

### GET /api/performance/degraded
Get all winners flagged as degraded.

**Response:** Array of winners where current performance has significantly declined from discovery metrics.

---

## Opportunity Contract

### GET /api/opportunities

Authenticated, read-only ranking for a new evaluation attempt or a newly
created PA. It consumes exact-version immutable economic evaluations. Evaluation
requests rank positive target-pass probability; PA requests rank positive
unconditional `net_received_cash`, with documented account-specific tie-breakers.
It never ranks a continuing account or falls back to legacy firm scores.

The request must pin `as_of`, source snapshot ID/hash, ranking and strategy-scope
versions, firm/product/plan/account size/stage/currency/horizon, economic/cost/
fill/rule versions, evidence tier, and maximum data age. The first request for a
known source scope may use any syntactically valid fingerprint as a discovery
probe: a `409 strategy_scope_fingerprint_mismatch` response returns the
server-computed `snapshot.strategy_scope_fingerprint`. Retry with that value and
the identical as-of/source identity. This explicit two-step handshake prevents a
caller from claiming an unverified candidate scope.

Pagination cursors bind the as-of, source identity, scope fingerprint, and full
result-set hash. A changed result returns `409 snapshot_changed_during_pagination`
instead of mixing pages. Other `409` responses are complete diagnostic contract
envelopes, not empty successful rankings. `objective_ranked` means the row fits
the requested account and has a positive lifecycle objective. Freshness, sample,
historical validation, and execution-certification fields are diagnostics and
do not add approval gates; callers must display `stale_market_data` and the exact
data cutoff rather than implying an aged result is current.

Legacy candidate, best-firm, scaling, and provisional-bench endpoints remain
available as analytics, but their response metadata sets
`recommendation_allowed: false` and points here.

### GET /api/opportunities/catalog

Authenticated, read-only discovery of the exact immutable request identities
currently available to `GET /api/opportunities`. Each `options` entry is
grouped by firm, product, plan, account size, stage, horizon, currency, source
snapshot ID/hash, and all economic/cost/fill/rule versions. It includes the
server-computed `strategy_scope_fingerprint`, a safe `as_of` cutoff, source
revision(s), and the latest publication/data timestamps. Pass those values
unchanged to the canonical endpoint (and choose an evidence tier and
`max_data_age_days`) so a client does not guess an identity or claim a scope
that was not published.

The catalog is ordered deterministically by latest publication time (newest
first), then latest data cutoff and identity fields, and is restricted to the
active economic model epoch. It only advertises product identities accepted by
the canonical endpoint; malformed or contradictory source rows fail the whole
catalog closed with `503`. A `409` response with
`availability.status = "no_available_identities"` is an explicit unavailable
state, not a healthy empty ranking. A source failure returns `503`.

**Response (abbreviated):**
```json
{
  "contract_version": "opportunity-contract/v1",
  "ranking_policy_version": "net-received-cash/v1",
  "strategy_scope_version": "published-strategy-session-sizing/v1",
  "generated_at": "2026-09-14T20:00:00.000Z",
  "availability": {
    "healthy": true,
    "status": "available",
    "source_available": true,
    "identity_count": 1
  },
  "options": [{
    "firm": "apex",
    "product": "performance-account",
    "plan": "50k-eod-trailing",
    "account_size": 50000,
    "stage": "fresh_pa_conditional",
    "horizon_days": 90,
    "currency": "USD",
    "snapshot_id": "firm-score-corrected-economics-v1:dataset-golden",
    "snapshot_hash": "<sha256>",
    "model_version": "firm-economic-evaluation-v1",
    "cost_model_version": "transaction-costs-v2",
    "fill_model_version": "bar-range-fill-v2",
    "rule_version": "apex-eod-pa-25k-150k-verified-2026-09-14-v1",
    "as_of": "2026-09-14T20:00:00.000Z",
    "strategy_scope_fingerprint": "<sha256>",
    "candidate_count": 3,
    "source_revisions": ["revision-golden"],
    "latest_available_at": "2026-09-14T01:01:00.000Z",
    "latest_data_as_of": "2026-09-14T00:00:00.000Z",
    "latest_evaluated_at": "2026-09-14T01:00:00.000Z"
  }]
}
```

---

## Error Handling

All endpoints return JSON errors:

```json
{
  "error": "Winner not found"
}
```

Common HTTP status codes:
- `200` - Success
- `404` - Resource not found
- `500` - Server error

---

## Testing the API

```bash
# From VPS
curl -s 'http://localhost:4000/health' | jq

# Check leaderboard
curl -s 'http://localhost:4000/api/leaderboard?limit=3' | jq '.winners[] | {name, trades_per_day, optimization_score}'

# Check stats
curl -s 'http://localhost:4000/api/stats' | jq

# Check winner counts by status
PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -c "SELECT status, COUNT(*) FROM winners GROUP BY status;"
```

---
