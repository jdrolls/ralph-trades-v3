# Ralph Trades V3 - API Reference

**Version:** 3.5  
**Base URL:** `http://localhost:4000` (VPS) or `http://69.30.247.103:4000` (External)  
**Last Updated:** 2026-01-25

---

## Overview

The Ralph API is built with Bun + Hono and provides REST endpoints for the dashboard, monitoring, and external integrations.

**Source File:** `api/src/index.ts`

---

## Table of Contents

1. [Health & Stats](#health--stats)
2. [Engine Control](#engine-control)
3. [Leaderboard](#leaderboard) (Primary endpoint)
4. [Winners](#winners)
5. [Refinement](#refinement)
6. [Heatmap](#heatmap)
7. [Apex Phases](#apex-phases)
8. [Learning Analytics](#learning-analytics)
9. [Reference Data](#reference-data)

---

## Health & Stats

### GET /health
Basic health check.

**Response:**
```json
{ "status": "ok", "version": "3.0.0" }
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
Get current engine mode (discovery vs refinement).

**Response:**
```json
{
  "mode": "discovery",
  "discovery_workers": 5,
  "refinement_workers": 0,
  "last_update": "2026-01-25T10:30:00Z"
}
```

---

## Leaderboard

### GET /api/leaderboard
**Primary endpoint for the dashboard leaderboard.** Returns winners with advanced filtering and sorting.

**Query Parameters:**

| Param | Type | Default | Description |
|-------|------|---------|-------------|
| `limit` | int | 25 | Results per page |
| `offset` | int | 0 | Pagination offset |
| `strategy` | string | - | Filter by strategy_type_id (e.g., "ORB", "Trend") |
| `instrument` | string | - | Filter by instrument_id (e.g., "MNQ", "GC") |
| `phase` | int/string | - | Filter by apex_phase (1, 2, 3, or "all") |
| `status` | string | - | Filter by refinement_status (pending, refining, refined) |
| `sort` | string | optimization_score | Sort column (see valid columns below) |
| `order` | string | desc | Sort order (asc, desc) |
| `profit_period` | string | 90 | Profit period (30, 90, 365) |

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

## Winners

### GET /api/winners
List all winners with optional status filter.

**Query Parameters:**
| Param | Type | Description |
|-------|------|-------------|
| `status` | string | Filter by winner status |

**Note:** This endpoint does NOT filter by `status != 'disqualified'`. For filtered results, use `/api/leaderboard`.

---

### GET /api/winners/:id
Get single winner by ID with parameters and raw_results.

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
  "discovery_workers": 2,
  "refinement_workers": 2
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
Score distribution histogram with percentages.

**Query Parameters:**
| Param | Type | Default | Description |
|-------|------|---------|-------------|
| `period` | string | all | Time filter (7d, 30d, 90d, all) |

---

### GET /api/learning/regime-performance
Strategy performance broken down by market regime.

---

### GET /api/learning/activity
Recent activity feed (latest runs).

**Query Parameters:**
| Param | Type | Default | Description |
|-------|------|---------|-------------|
| `limit` | int | 20 | Number of results |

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

**Version:** 3.5  
**Last Updated:** 2026-01-25
