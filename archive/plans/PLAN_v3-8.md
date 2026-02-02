# Ralph Trades V3.8 "Timeframe Exploration" - Implementation Plan

**Version:** 3.8  
**Status:** COMPLETED  
**Started:** 2026-01-31  
**Completed:** 2026-01-31

---

## Overview

V3.8 "Timeframe Exploration" builds on V3.7's multi-timeframe infrastructure by making **base timeframe a Bayesian hyperparameter**. The engine now automatically explores different base timeframes (1m, 5m, 15m) during strategy discovery, finding optimal timeframe-parameter combinations for each strategy-instrument pair.

---

## Problem Statement

V3.7 added multi-timeframe support with fixed, strategy-declared timeframes. However:

1. **Strategies were locked to their declared timeframes** - A strategy optimized for 1m might perform better on 5m
2. **No visibility into timeframe in dashboard** - Users couldn't see which timeframe a winner used
3. **No database storage** - Timeframe wasn't persisted with runs/winners

V3.8 solves these by:
- Making `base_timeframe` a categorical hyperparameter in Bayesian optimization
- Storing timeframe in database columns
- Displaying timeframe throughout the dashboard

---

## Completed Features

### Database Enhancements

| Feature | Description | Status |
|---------|-------------|--------|
| **`base_timeframe` Column** | VARCHAR(10) on runs and winners tables | Done |
| **`required_timeframes` Column** | TEXT[] array on runs and winners tables | Done |
| **Migration Script** | `scripts/migrate_v3-8_timeframe.sql` | Done |
| **Indexes** | Optimized indexes for category grouping | Done |
| **Updated `category_leaderboard` View** | Includes timeframe in category key | Done |

### Engine Enhancements

| Feature | Description | Status |
|---------|-------------|--------|
| **Timeframe as Hyperparameter** | Bayesian optimizer includes `base_timeframe` categorical | Done |
| **Config Settings** | `ralph_timeframe_exploration`, `ralph_exploration_timeframes` | Done |
| **Variable Timeframe Backtesting** | `run_backtest()` respects optimizer's timeframe suggestion | Done |
| **Database Persistence** | Runs and winners save `base_timeframe`, `required_timeframes` | Done |

### API Enhancements

| Feature | Description | Status |
|---------|-------------|--------|
| **`/api/leaderboard`** | Returns `base_timeframe`, `required_timeframes` | Done |
| **`/api/winners`** | Returns `base_timeframe`, `required_timeframes` | Done |
| **`/api/winners/:id`** | Returns `base_timeframe`, `required_timeframes` | Done |

### Dashboard Enhancements

| Feature | Description | Status |
|---------|-------------|--------|
| **TypeScript Types** | `Winner` and `LeaderboardEntry` include timeframe fields | Done |
| **Leaderboard Table** | TF column with styled badges | Done |
| **Explorer Cards** | Timeframe badge on each winner card | Done |
| **Strategy Detail Page** | Timeframe badge in header | Done |

---

## Technical Implementation

### Database Migration

```sql
-- scripts/migrate_v3-8_timeframe.sql

-- Add columns
ALTER TABLE runs ADD COLUMN IF NOT EXISTS base_timeframe VARCHAR(10) DEFAULT '1m';
ALTER TABLE runs ADD COLUMN IF NOT EXISTS required_timeframes TEXT[] DEFAULT ARRAY['1m'];
ALTER TABLE winners ADD COLUMN IF NOT EXISTS base_timeframe VARCHAR(10) DEFAULT '1m';
ALTER TABLE winners ADD COLUMN IF NOT EXISTS required_timeframes TEXT[] DEFAULT ARRAY['1m'];

-- Create indexes
CREATE INDEX IF NOT EXISTS idx_runs_base_timeframe ON runs(base_timeframe);
CREATE INDEX IF NOT EXISTS idx_winners_base_timeframe ON winners(base_timeframe);
CREATE INDEX IF NOT EXISTS idx_runs_category_tf ON runs(strategy_type_id, instrument_id, base_timeframe);
CREATE INDEX IF NOT EXISTS idx_winners_category_tf ON winners(strategy_type_id, instrument_id, base_timeframe);

-- Constraint for valid timeframes
ALTER TABLE runs ADD CONSTRAINT runs_base_timeframe_check 
    CHECK (base_timeframe IN ('1m', '2m', '5m', '10m', '15m', '30m', '60m'));
```

### Config Settings

```python
# engine/src/config.py

class Settings(BaseSettings):
    # V3.8: Timeframe exploration
    ralph_timeframe_exploration: bool = Field(default=True)
    ralph_exploration_timeframes: str = Field(default="1m,5m,15m")
```

### Bayesian Optimizer Enhancement

```python
# engine/src/learning/bayesian.py

class BayesianParamOptimizer:
    def __init__(
        self, 
        ...,
        enable_timeframe_exploration: bool = False,
        exploration_timeframes: Optional[List[str]] = None
    ):
        self.enable_timeframe_exploration = enable_timeframe_exploration
        self.exploration_timeframes = exploration_timeframes or ["1m", "5m", "15m"]
        
        # Build dimensions list from parameter schema
        dimensions = [...]
        
        # V3.8: Add base_timeframe as categorical hyperparameter
        if self.enable_timeframe_exploration:
            dimensions.append(
                Categorical(categories=self.exploration_timeframes, name="base_timeframe")
            )
```

### run_backtest() Variable Timeframe Flow

```python
# engine/src/main.py

def run_backtest(strategy_id, instrument_id, params, ...)
    # V3.8: Extract base_timeframe from params (if present from Bayesian optimizer)
    base_tf = params.pop("base_timeframe", None)
    
    if base_tf is None:
        # Use strategy's declared default
        base_tf = strategy.required_timeframes[0] if strategy.required_timeframes else "1m"
    
    # Load data for the selected timeframe
    if len(strategy.required_timeframes) > 1:
        # Multi-timeframe strategy
        data = loader.get_multi_timeframe_data(instrument_id, strategy.required_timeframes)
    else:
        # Single timeframe - use Bayesian-suggested or default
        df_base = loader.get_data(instrument_id)
        if base_tf != "1m":
            df_base = resample_to_timeframe(df_base, base_tf)
        data = {base_tf: df_base}
    
    # Run strategy signals and backtest
    signals = strategy.generate_signals(data, params)
    # ... backtest logic
    
    return {
        "base_timeframe": base_tf,
        "required_timeframes": [base_tf] if len(strategy.required_timeframes) == 1 else strategy.required_timeframes,
        # ... other metrics
    }
```

### Dashboard Types

```typescript
// dashboard/src/lib/api.ts

export interface Winner {
  // ... existing fields
  
  // V3.8 Timeframe exploration
  base_timeframe?: string;
  required_timeframes?: string[];
}

export interface LeaderboardEntry extends Winner {
  // ... existing fields
  
  // V3.8 Timeframe exploration
  base_timeframe: string;
  required_timeframes: string[];
}
```

### Dashboard Display

```tsx
// Timeframe badge component pattern used across dashboard

<span className={`font-mono text-xs px-1.5 py-0.5 rounded ${
  row.required_timeframes?.length > 1 
    ? 'bg-purple-500/20 text-purple-400'  // Multi-TF strategies
    : 'bg-ralph-bg text-ralph-muted'       // Single-TF strategies
}`}>
  {row.required_timeframes?.length > 1 
    ? row.required_timeframes.join('+') 
    : row.base_timeframe || '1m'}
</span>
```

---

## File Changes

### New Files

| File | Description |
|------|-------------|
| `scripts/migrate_v3-8_timeframe.sql` | Database migration for timeframe columns |
| `PLAN_v3-8.md` | This implementation plan |

### Modified Files - Engine

| File | Changes |
|------|---------|
| `engine/src/config.py` | Added `ralph_timeframe_exploration`, `ralph_exploration_timeframes` |
| `engine/src/learning/bayesian.py` | Added TF as categorical hyperparameter, updated OptimizerCache |
| `engine/src/main.py` | Updated `run_backtest()`, `save_run()`, `save_winner()` for variable TF |
| `engine/src/database/models.py` | Added `base_timeframe`, `required_timeframes` to Run and Winner models |

### Modified Files - API

| File | Changes |
|------|---------|
| `api/src/index.ts` | Updated `/api/winners`, `/api/winners/:id`, `/api/leaderboard` to return TF fields |

### Modified Files - Dashboard

| File | Changes |
|------|---------|
| `dashboard/src/lib/api.ts` | Added `base_timeframe`, `required_timeframes` to types |
| `dashboard/src/app/leaderboard/page.tsx` | Added TF column to individual view table |
| `dashboard/src/app/explorer/page.tsx` | Added TF badge on winner cards |
| `dashboard/src/app/explorer/[id]/page.tsx` | Added TF badge in strategy header |

---

## Deployment

### Pre-Deployment Checklist

1. **Sync code to VPS**
   ```bash
   rsync -avz --exclude 'node_modules' --exclude '.venv' --exclude '.next' --exclude '.git' \
     ~/live/ralph-trades-v3/ dora:~/live/ralph-trades-v3/
   ```

2. **Run database migration**
   ```bash
   ssh dora "PGPASSWORD='ralph' psql -h localhost -U ralph -d ralph \
     -f ~/live/ralph-trades-v3/scripts/migrate_v3-8_timeframe.sql"
   ```

3. **Verify migration**
   ```bash
   ssh dora "PGPASSWORD='ralph' psql -h localhost -U ralph -d ralph -c \
     \"SELECT column_name, data_type FROM information_schema.columns \
       WHERE table_name = 'winners' AND column_name LIKE '%timeframe%';\""
   ```

4. **Restart services**
   ```bash
   ssh dora "bash ~/live/ralph-trades-v3/scripts/deploy.sh all"
   ```

### Post-Deployment Verification

```bash
# Check engine is exploring timeframes
ssh dora "tail -f ~/live/ralph-trades-v3/engine/engine.log | grep -i timeframe"

# Check API returns timeframe fields
curl http://69.30.247.103:4000/api/leaderboard?limit=1 | jq '.winners[0] | {base_timeframe, required_timeframes}'
```

---

## Configuration

### Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `RALPH_TIMEFRAME_EXPLORATION` | `true` | Enable timeframe as Bayesian hyperparameter |
| `RALPH_EXPLORATION_TIMEFRAMES` | `1m,5m,15m` | Comma-separated list of timeframes to explore |

### Disabling Timeframe Exploration

To revert to V3.7 behavior (fixed timeframes):

```bash
export RALPH_TIMEFRAME_EXPLORATION=false
```

---

## Expected Behavior

### Discovery Flow

1. **Thompson Sampling** selects strategy-instrument pair
2. **Bayesian Optimizer** suggests parameters including `base_timeframe` (e.g., `"5m"`)
3. **`run_backtest()`** loads data at suggested timeframe
4. **Results** include timeframe in metrics
5. **Database** stores `base_timeframe` and `required_timeframes`

### Dashboard Display

| Location | Display |
|----------|---------|
| **Leaderboard (Individual)** | TF column with badges: `1m`, `5m`, `15m`, or `1m+15m` for MTF |
| **Explorer Cards** | Small TF badge next to strategy/instrument name |
| **Strategy Detail** | TF badge in header next to family badge |

### Timeframe Badge Styling

| Type | Style |
|------|-------|
| Single TF (1m, 5m, etc.) | Gray background, muted text |
| Multi-TF (1m+15m) | Purple background, purple text |

---

## Future Work

### Potential V3.9+ Enhancements

1. **Per-Strategy TF Preferences** - Weight certain timeframes for specific strategy types
2. **Dynamic TF List** - Allow adding/removing exploration timeframes via API
3. **TF Performance Analytics** - Dashboard page showing performance by timeframe
4. **Higher Timeframes** - Add 2h, 4h, D for swing trading strategies

---

## Post-Completion Notes

### Current State (2026-01-31)

- Database migration created and ready
- Engine timeframe exploration implemented
- API returns timeframe fields
- Dashboard displays timeframe everywhere
- Full build verification passed

### What's New for Users

1. **Automatic Exploration** - Engine discovers optimal timeframes automatically
2. **Visibility** - See which timeframe each strategy uses in dashboard
3. **Multi-TF Support** - MTF strategies show combined timeframes (e.g., `1m+15m`)
4. **Filtering Coming Soon** - Future version will add TF filter to leaderboard

---

**End of V3.8 Plan**
