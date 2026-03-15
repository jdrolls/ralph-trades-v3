# Winner Model - Field Reference


## Status Fields (IMPORTANT: Two Different Fields!)

### `status` (Winner qualification status)
The **primary** field for filtering winners in/out of the system.

| Value | Meaning |
|-------|---------|
| `discovered` | Newly found, passed initial filters |
| `validated` | Passed robustness/refinement testing |
| `invalid_contract_size` | Contract size incompatible with instrument |
| `disqualified` | Failed V3.5.1 criteria, excluded from leaderboard |
| `deployed` | Exported to NinjaTrader |

**Live trading filter (V4.0.4):** The `/api/live/winners-available` endpoint returns winners with `status IN ('discovered', 'validated')`. Both statuses represent viable strategies.

**Use this field to exclude bad winners from queries.**

### `refinement_status` (Robustness testing status)
Tracks the refinement pipeline progress.

| Value | Meaning |
|-------|---------|
| `pending` | Not yet refined |
| `in_progress` | Currently being refined |
| `completed` | Refinement finished |
| `failed` | Refinement encountered error |

**Use this field to show UI status badges.**

---

## V5.1 Dual-Mode Winners

### `winner_mode` (NEW — V5.1)
Indicates which optimization mode produced this winner.

| Value | Meaning | Winner Criteria |
|-------|---------|----------------|
| `eval` | Eval discovery worker | pass_rate_90d >= 70% AND sharpe >= 1.0 |
| `pa` | PA discovery worker | extraction_ev >= $500 AND survival >= 5% AND payouts >= 0.5 |
| `NULL` | Pre-V5.1 winner | Legacy criteria |

**Eval winners** are strategies optimized for fast, reliable evaluation passes. Use them to pass Apex evals.

**PA winners** are strategies optimized for maximum dollar extraction from funded accounts. Use them to trade PA accounts.

**These can be completely different strategies on different instruments.** The operational workflow: pass eval with an eval winner, then switch to a PA winner for the funded account.

---

## Key Metrics

### `trades_per_tradeable_day`
- **Source**: Calculated at winner discovery time in `save_winner()`
- **Formula**: `total_trades / tradeable_days` (excludes weekends/holidays)
- **V3.5.1 Requirement**: Must be >= 0.5
- **IMPORTANT**: Use this field, NOT the runs table calculation!

### `profit_factor`
- **Source**: Stored at winner discovery time
- **V3.11.2 Requirement**: Must be >= 1.05 (lowered from 1.2 to allow strategies with high Apex phase pass rates)

### `apex_potential_score`
- **Source**: Calculated from phase simulation results
- **Used for**: Leaderboard ranking, robustness queue ordering

---

## Robustness Fields

| Field | Type | Description |
|-------|------|-------------|
| `robustness_score` | float | 0.0-1.0, percentage of grid tests that passed |
| `robustness_validated` | bool | True if robustness testing completed successfully |
| `robustness_queued_at` | datetime | When queued for refinement |
| `robustness_completed_at` | datetime | When refinement finished |
| `critical_params` | array | Parameters with high sensitivity |
| `sensitivity_scores` | json | Per-parameter sensitivity analysis |

---

## API Query Guidelines

When building leaderboard/winner queries:

```sql
-- ALWAYS include this filter to exclude disqualified winners:
WHERE w.status != 'disqualified'

-- Use the winner's stored value, not calculated:
w.trades_per_tradeable_day  -- CORRECT
r.total_trades / (r.backtest_end - r.backtest_start)  -- WRONG (calendar days)

-- For UI status display, use refinement_status:
COALESCE(w.refinement_status, 'pending') as refinement_status
```

---

## Schema Sync Checklist

When adding new columns to the database:

1. [ ] Add column to `engine/src/database/models.py` (Winner class)
2. [ ] Create migration script in `scripts/`
3. [ ] Run migration on VPS
4. [ ] Update this document
5. [ ] Restart coordinator (to reload ORM)

**Current schema columns** (as of V4.0):
- id, run_id, name, strategy_type_id, instrument_id, parameters
- net_profit, sharpe_ratio, deflated_sharpe, trials_at_discovery
- apex_phase, apex_pass_rate, apex_contracts, apex_avg_days, apex_potential_score
- profit_factor, trades_per_tradeable_day
- **base_timeframe** (V3.8), **required_timeframes** (V3.8)
- **contract_size** (V3.14) - Contract size used during discovery (0.1-2.0)
- **live_enabled** (V4.0) - Whether this winner is enabled for live trading
- status, refinement_status, refined_run_id, refined_improvement_pct
- robustness_score, robustness_validated, robustness_queued_at, robustness_completed_at
- critical_params, sensitivity_scores
- ninja_script
- notified_telegram, notified_sheets, sheets_row_id
- created_at, validated_at, deployed_at

---

## V3.8 Timeframe Fields

| Field | Type | Description |
|-------|------|-------------|
| `base_timeframe` | varchar(10) | Primary timeframe used (1m, 5m, 15m) |
| `required_timeframes` | text[] | Array of all timeframes (e.g., ['1m'] or ['1m', '15m']) |

**Usage in queries:**
```sql
-- Winners by timeframe
SELECT base_timeframe, COUNT(*) FROM winners GROUP BY base_timeframe;

-- Multi-TF strategies
SELECT name, required_timeframes FROM winners 
WHERE array_length(required_timeframes, 1) > 1;
```
