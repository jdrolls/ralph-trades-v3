# Winner Refinement Phase (V3.4.4)

**Version:** 3.4.4  
**Created:** 2026-01-24  
**Updated:** 2026-01-25

---

## Overview

The refinement phase is a **two-stage optimization model** that improves upon discovered winners by performing dense local parameter searches.

### The Problem

Discovery phase uses sparse grids (~80 combinations) to find promising strategies. Due to market microstructure (stop clusters, institutional levels, volatility patterns), the true optimum often lies between grid points.

**Example:** ORB strategy scores well at tp=100, but tp=67 might be 15% better due to avoiding stop clusters at round numbers.

### The Solution

1. **Discovery Phase** (Current) - Sparse grid finds promising strategy/instrument/regime combinations
2. **Refinement Phase** (New) - Dense ±30% search around winners finds true optima
3. **Sensitivity Analysis** - Track which parameters are robust vs fragile

---

## Dashboard Control (V3.4.4)

The main dashboard now includes a **Robustness Validation** panel that allows you to:

1. **Start Refinement Mode** - Reduces discovery workers to 2, adds 2 refinement workers
2. **Stop Refinement Mode** - Returns to full discovery mode (5 workers)
3. **Monitor Progress** - Shows pending/in-progress/completed counts with progress bar

### How It Works

1. Dashboard writes to `engine/state/mode.json` via API
2. Coordinator monitors this file every 10 seconds
3. Workers are dynamically spawned/terminated based on mode
4. No manual SSH required

### Mode File Format

```json
{
  "mode": "refinement",
  "discovery_workers": 2,
  "refinement_workers": 2,
  "started_at": "2026-01-25T14:12:49.149Z",
  "last_update": "2026-01-25T14:12:49.149Z",
  "requested_by": "dashboard"
}
```

### API Endpoints (V3.4.4)

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/api/engine/mode` | GET | Get current mode (discovery/refinement) |
| `/api/refinement/start` | POST | Switch to refinement mode |
| `/api/refinement/stop` | POST | Return to discovery mode |

---

## How Refinement Works

### 1. Winner Triggers Refinement

When a strategy achieves `optimization_score >= 60`:
- Winner is saved to database with `refinement_status = 'pending'`
- Appears in refinement queue

### 2. Refinement Execution

The `RefinementOptimizer` generates a dense grid:

```python
# For a winner with tp_ticks=100, sl_ticks=200
# Grid is ±30% with 7 points per dimension:

tp_grid = [70, 77, 85, 92, 100, 107, 115, 122, 130]
sl_grid = [140, 154, 168, 182, 200, 218, 236, 254, 268]

# Total combinations: 9 × 9 = 81 backtests
```

### 3. Sensitivity Analysis

After refinement, we calculate:

- **Parameter Sensitivity:** How much does score change when varying this parameter?
- **Robustness Score:** 0-1 scale, higher = works across parameter ranges
- **Critical Parameters:** List of highly sensitive (fragile) parameters

### 4. Results Stored

Refinement runs are linked to parent via `refinement_parent_id`. Best result updates:
- `winners.refined_run_id`
- `winners.refined_improvement_pct`
- `winners.sensitivity_scores`
- `winners.robustness_score`

---

## API Endpoints

### Queue for Refinement
```
POST /api/winners/:id/refine
```
Sets `refinement_status = 'pending'` for manual trigger.

### Get Refinement Status
```
GET /api/winners/:id/refinement
```
Returns refinement status, sensitivity scores, and refinement run list.

### View Refinement Queue
```
GET /api/refinement/queue
```
Returns all winners pending refinement.

### Refinement Statistics
```
GET /api/refinement/stats
```
Returns aggregate stats: pending, in_progress, completed, avg_improvement.

---

## Dashboard

The Winners page now includes:

1. **Refine Button** - Queue a winner for refinement
2. **Robustness Column** - Shows robustness score (color-coded)
3. **Status Indicator** - Shows refinement status (pending/in_progress/completed)

---

## Strategy Presets

Refinement presets are available in `strategy_presets_v2.json`:

| Preset | Strategy | Grid Size |
|--------|----------|-----------|
| `Refine_ORB` | Opening Range Breakout | 9×8×7 = 504 |
| `Refine_Trend` | Trend Crossover | 5×7×5×5 = 875 |
| `Refine_MR` | Mean Reversion | 5×5×5×5 = 625 |
| `Refine_Donchian` | Donchian Breakout | 7×5×5 = 175 |
| `Refine_VA` | Value Area Reversion | 7×5×5 = 175 |

---

## Sensitivity Interpretation

| Robustness Score | Interpretation |
|------------------|----------------|
| ≥ 0.8 | **Highly robust** - Works across wide parameter ranges |
| 0.6 - 0.8 | **Moderately robust** - Some sensitivity but stable |
| 0.4 - 0.6 | **Sensitive** - Requires careful parameter tuning |
| < 0.4 | **Fragile** - High overfitting risk, knife-edge parameters |

### Critical Parameters

Parameters with sensitivity > 0.5 are flagged as "critical". These are:
- More likely to be overfit
- Require exact values to work
- May fail in live trading if market conditions shift

---

## Database Schema

### runs table (new columns)

| Column | Type | Description |
|--------|------|-------------|
| `refinement_parent_id` | UUID | Links to discovery run |
| `is_refinement` | BOOLEAN | True for refinement runs |

### winners table (new columns)

| Column | Type | Description |
|--------|------|-------------|
| `sensitivity_scores` | JSONB | Per-parameter sensitivity |
| `refinement_status` | VARCHAR | pending/in_progress/completed/skipped |
| `refined_run_id` | UUID | Best refinement result |
| `refined_improvement_pct` | FLOAT | Improvement from refinement |
| `robustness_score` | FLOAT | 0-1 robustness metric |
| `critical_params` | TEXT[] | List of fragile parameters |

---

## Usage Examples

### Python: Create Refinement Grid

```python
from src.learning import RefinementOptimizer

optimizer = RefinementOptimizer(
    base_params={"orb_min": 15, "tp_ticks": 100, "sl_ticks": 200},
    parameter_schema=strategy_type["parameter_schema"],
    range_pct=0.30,
    resolution=7
)

# Generate all combinations to test
grid = optimizer.generate_grid()
print(f"Testing {len(grid)} combinations")

# Run backtests and collect results...
results = [{"params": p, "score": backtest(p)} for p in grid]

# Analyze
analysis = optimizer.analyze_results(results, original_score=65.0)
print(f"Improvement: {analysis.improvement_pct:.1f}%")
print(f"Robustness: {analysis.robustness_score:.2f}")
print(f"Critical params: {analysis.critical_params}")
```

### API: Queue Refinement

```bash
curl -X POST http://localhost:4000/api/winners/abc123/refine
```

### SQL: Find Fragile Strategies

```sql
SELECT name, strategy_type_id, robustness_score, critical_params
FROM winners
WHERE robustness_score < 0.4
ORDER BY robustness_score;
```

---

## Best Practices

1. **Refine High-Scorers First** - Focus on winners with optimization_score >= 60
2. **Trust Robustness** - Prefer robust strategies over fragile high-scorers
3. **Monitor Critical Params** - Be skeptical of strategies with many critical params
4. **Don't Over-Refine** - One refinement pass is usually enough
5. **Live Validation** - Even refined strategies need live testing

---

## Migration

Run the migration script to add required columns:

```bash
PGPASSWORD='ralph' psql -h localhost -U ralph -d ralph < scripts/migrate_v3_4_1.sql
```

To rollback:

```bash
PGPASSWORD='ralph' psql -h localhost -U ralph -d ralph < scripts/rollback_v3_4_1.sql
```

---

**See Also:**
- [PLAN_V3-4-1.md](../plans/PLAN_V3-4-1.md) - Full implementation plan
- [PROJECT_OVERVIEW.md](../../PROJECT_OVERVIEW.md) - System architecture
- [APEX_INTEGRATION.md](APEX_INTEGRATION.md) - Apex phase scoring
