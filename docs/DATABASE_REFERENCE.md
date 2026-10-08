# Ralph Trades V3 - Database Reference

**Version:** V5.1.1 (March 2026)

Quick reference for database schema, common queries, and data patterns.

---

## Connection Details

| Field | Value |
|-------|-------|
| Host | localhost (on VPS) |
| Port | 5432 |
| Database | ralph |
| User | ralph |
| Password | ralph |

```bash
# Connect
PGPASSWORD='ralph' psql -h localhost -U ralph -d ralph

# One-liner query
PGPASSWORD='ralph' psql -h localhost -U ralph -d ralph -c "SELECT ..."
```

---

## Core Tables

### `runs` - All backtest results

The primary table. Every run (pass or fail) is recorded here.

| Column | Type | Description |
|--------|------|-------------|
| `id` | uuid | Primary key |
| `strategy_type_id` | text | FK to strategy_types (e.g., 'orb', 'trend') |
| `instrument_id` | text | FK to instruments (e.g., 'ES.v.0', 'MNQ.v.0') |
| `parameters` | jsonb | Full parameter set including tp_ticks, sl_ticks |
| `parameter_hash` | text | MD5 hash for deduplication |
| `regime_id` | integer | FK to regimes |
| `backtest_start` | date | Start of backtest period |
| `backtest_end` | date | End of backtest period |
| `run_timestamp` | timestamp | When the run was executed |
| `net_profit` | real | Total profit in dollars |
| `sharpe_ratio` | real | Risk-adjusted return |
| `total_trades` | integer | Number of trades |
| `win_rate` | real | Percentage of winning trades |
| `profit_factor` | real | Gross profit / gross loss |
| `max_drawdown` | real | Maximum drawdown in dollars |
| `failure_reason` | text | **NULL = winner**, otherwise failure description |
| `passed_filter` | boolean | Whether it passed all filters |
| `apex_phase1_pr90` | real | Phase 1 pass rate at 90th percentile |
| `apex_phase2_pr90` | real | Phase 2 pass rate |
| `apex_phase3_pr365` | real | Phase 3 pass rate |
| `apex_best_pr` | real | Best pass rate across all phases |
| `apex_best_contracts` | integer | Optimal contract size |
| `base_timeframe` | varchar(10) | **V3.8** Base timeframe used (1m, 5m, 15m) |
| `required_timeframes` | text[] | **V3.8** Array of timeframes used by strategy |
| `contract_size` | real | **V3.14** Contract size multiplier (0.1=1 micro, 1.0=1 full) |
| `optimization_mode` | varchar(10) | **V5.1** 'eval' or 'pa' — which optimization mode produced this run |
| `optimization_score` | real | **V5.1** Mode-specific score: eval = pass_rate x speed (0-100), PA = survival_rate x avg_extraction (dollar EV) |
| `evaluated_start` / `evaluated_end` | timestamptz | **#1686** Exact first/last bar consumed by the objective (not synthetic calendar dates) |
| `train_start` / `train_end` | timestamptz | **#1686** Exact training bounds after WFV holdout exclusion |
| `holdout_boundary` / `holdout_end` | timestamptz | **#1686** WFV boundary and source end; holdout bars are excluded from selection |
| `dataset_hash` | char(64) | **#1686** SHA-256 identity of the complete source-file manifest |
| `dataset_manifest` | jsonb | **#1686** Source contract, files, byte hashes, bounds, row count, and timeframe metadata |
| `source_contract_policy` | varchar(100) | **#1686** Loader contract used to select source data |
| `code_revision` | varchar(128) | **#1686** Git revision that produced the run |
| `metric_version`, `fill_model_version`, `calendar_version`, `rule_version` | varchar | **#1686** Versioned scoring inputs |
| `random_seed` | integer | **#1686** Deterministic seed derived from trial inputs |
| `objective_identity` / `trial_identity` | char(64) | **#1686** Source/objective-aware identities for optimizer compatibility and duplicate suppression |
| `provenance` | jsonb | **#1686** Complete immutable reconstruction document |

**Dual-mode scoring (V5.1):** The `optimization_score` column stores different metrics depending on `optimization_mode`. Eval mode uses `score_for_eval()` (pass_rate x speed, range 0-100). PA mode uses `score_for_pa()` (survival_rate x avg_extraction, dollar expected value). Always filter by `optimization_mode` when comparing scores.

**Key insight:** `failure_reason IS NULL` means a winner. Non-NULL means it failed a filter.

**Trade artifacts (#1704):** Full per-trade series live in `run_trade_artifacts` (gzip-json BYTEA, sha256 of payload, schema `run-trades/v1`). `runs.raw_results` keeps compact metrics/provenance plus a `trade_artifact` pointer. Legacy `raw_results.trades` remains a reader fallback until backfill strips it. Do not treat discovery-host `engine/data/results/*.parquet` as durable.

### `run_trade_artifacts` — durable trade series (#1704)

| Column | Type | Description |
|--------|------|-------------|
| `run_id` | uuid PK/FK | `runs.id` |
| `schema_version` | text | `run-trades/v1` |
| `codec` | text | `gzip-json` |
| `checksum_sha256` | text | SHA-256 of `payload` bytes |
| `byte_size` | bigint | Compressed size |
| `trade_count` | integer | Rows in the decoded array |
| `payload` | bytea | gzip JSON array of trades |
| `source` | text | `save_run` / `backfill-json` / `backfill-parquet` / `rebacktest` |
| `published_at` | timestamptz | When the artifact was written |

Bounded backfill: `scripts/backfill_run_trade_artifacts.py` (`--limit`, `--execute`, `--allow-prod`, `--measure`).

**Research provenance (#1686):** New duplicate and optimizer lookups require a
non-NULL `trial_identity`/`compatibility_key` matching the pinned dataset and
objective contract. Legacy rows and checkpoints remain queryable for audit but
are deliberately not reused for duplicate reconciliation, exploration/DSR
counts, or optimizer checkpoint restoration. The loader pins source bytes for the
worker epoch and raises if they change; call `DataLoader.start_new_epoch()` only
between trials after a complete snapshot refresh. Reporting-only metadata is
excluded from dataset/objective identity. Executable strategy, backtest, and
scoring AST is a separate input to objective identity, so semantic code edits
invalidate compatibility while comments, formatting, and docstrings do not.
The effective runtime scoring, gate, parameter-domain, and optimizer settings
are also stored in the provenance JSON and included in objective identity.

**Migration:** `scripts/migrate_2026-09-08_research_provenance.sql`

**IMPORTANT: Column naming differs between tables:**
- `runs` table uses `run_timestamp` for when the run executed
- `winners` table uses `created_at` for when the winner was saved

When writing queries, check which table you're querying:

### `instruments` - Tradable futures

| Column | Type | Description |
|--------|------|-------------|
| `id` | text | Primary key (e.g., 'ES.v.0') |
| `symbol` | text | Trading symbol (e.g., 'ES') |
| `tick_size` | real | Minimum price movement |
| `tick_value` | real | Dollar value per tick |
| `point_value` | real | Dollar value per point |
| `active` | boolean | **Workers filter by this at startup** |
| `family` | text | **V3.15.1** Instrument family (indices, metals, energy, currencies, rates) |
| `tradovate_symbol` | varchar(20) | **V4.0** Tradovate-specific symbol (e.g., 'MESH6') |

**CRITICAL:** Workers cache instruments at startup. After changing `active` or `tradovate_symbol`, you MUST restart workers.

### `strategy_types` - Strategy definitions

| Column | Type | Description |
|--------|------|-------------|
| `id` | text | Primary key (e.g., 'orb', 'trend', 'va') |
| `name` | text | Display name |
| `parameter_schema` | jsonb | Defines valid parameter ranges |
| `category` | text | Strategy category (breakout, trend, etc.) |
| `required_timeframes` | text[] | **V3.7** Default timeframes for strategy |
| `active` | boolean | Whether to include in discovery |

**Parameter Schema Format:**
```json
{
  "tp_ticks": {"min": 4, "max": 200, "type": "int", "description": "Take profit in ticks"},
  "sl_ticks": {"min": 4, "max": 100, "type": "int", "description": "Stop loss in ticks"},
  "window": {"min": 5, "max": 50, "type": "int", "description": "Lookback period"}
}
```

**CRITICAL:** Workers cache parameter_schema at startup. After changes, truncate `optimizer_state` and restart.

### `optimizer_state` - Bayesian optimizer persistence

| Column | Type | Description |
|--------|------|-------------|
| `id` | serial | Primary key |
| `strategy_type_id` | text | FK to strategy_types |
| `instrument_id` | text | FK to instruments |
| `regime_id` | integer | FK to regimes |
| `mode` | varchar(10) | **V5.1** 'eval' or 'pa' — which optimization mode this state belongs to |
| `compatibility_key` | char(64) | **#1686** Pinned source/objective compatibility identity; always read with the mode filter |
| `model_pickle` | bytea | Serialized scikit-optimize model |
| `observation_count` | integer | Number of observations |
| `best_score` | real | Best score found |
| `best_params` | jsonb | Best parameters found |
| `exhausted` | boolean | Whether space is exhausted |
| `version` | integer | **#1689** Optimistic-concurrency checkpoint version; publishers require `WHERE version = seen` |
| `last_worker_id` | text | **#1689** Worker that last published this checkpoint |
| `seed` | bigint | **#1689** Deterministic per-cell/per-worker skopt seed |

**When to TRUNCATE:** After changing parameter_schema or account size, the Bayesian models have stale bounds. Truncate to reset.

**V5.1 Unique Index:** `(strategy_type_id, instrument_id, regime_id, mode)` — eval and PA modes have separate optimizer states.

### `trial_claims` - Discovery trial reservations (**#1689**)

Durable reservation claiming a trial identity before the expensive backtest so identical concurrent proposals execute once. Completed rows (`run_id` set) are immutable evidence; expired leases are reclaimable only after confirming no completed run exists.

| Column | Type | Description |
|--------|------|-------------|
| `id` | bigserial | Primary key |
| `trial_identity` | varchar(64) | Versioned trial identity (matches `runs.trial_identity`) |
| `strategy_type_id` | text | Strategy under test |
| `instrument_id` | text | Instrument under test |
| `regime_id` | integer | Regime (nullable; keyed with `NULLS NOT DISTINCT`) |
| `mode` | varchar(10) | 'eval' or 'pa' — every claim query is mode-scoped |
| `worker_id` | text | Claimant (e.g. `eval-3`); owner for complete/release |
| `claimed_at` | timestamptz | When the claim was (re)acquired |
| `lease_expires_at` | timestamptz | Claim lease; expired claims may be reclaimed |
| `run_id` | uuid | Backtest result; set atomically on completion |
| `completed_at` | timestamptz | Completion time |

**Unique:** `(trial_identity, regime_id, mode) NULLS NOT DISTINCT` — one claim row per trial identity, ever (PG 15+). Partial index on `lease_expires_at WHERE run_id IS NULL` supports expiry sweeps.

### `regimes` - Market regime definitions

| Column | Type | Description |
|--------|------|-------------|
| `id` | serial | Primary key |
| `name` | text | Regime name (e.g., 'trending_up', 'ranging') |

### `bandit_weights` - Thompson Sampling state

| Column | Type | Description |
|--------|------|-------------|
| `id` | serial | Primary key |
| `strategy_type_id` | text | FK to strategy_types |
| `instrument_id` | text | FK to instruments |
| `regime_id` | integer | FK to regimes |
| `mode` | varchar(10) | **V5.1** 'eval' or 'pa' — which optimization mode this bandit belongs to |
| `alpha` | real | Beta distribution alpha (successes + 1) |
| `beta` | real | Beta distribution beta (failures + 1) |
| `total_trials` | integer | Total runs for this combo |
| `total_wins` | integer | Runs that met bandit success criteria |
| `last_updated` | timestamp | Last update time |

**Key insight:** If `total_trials` is 0 for all strategies, bandit is not recording. Check for dimension mismatch errors.

**V5.1 Unique Index:** `(strategy_type_id, instrument_id, regime_id, mode)` — eval and PA modes have separate bandit arms.

**When to TRUNCATE:** After fixing bandit success criteria bugs or changing account size, truncate to reset learning from scratch.

---

## Common Queries

### Health Check

```sql
-- Total runs
SELECT COUNT(*) FROM runs;

-- Total winners (failure_reason IS NULL)
SELECT COUNT(*) FROM runs WHERE failure_reason IS NULL;

-- Runs in last hour
SELECT COUNT(*) FROM runs WHERE run_timestamp > NOW() - INTERVAL '1 hour';

-- Bandit learning status (should have rows with trials > 0)
SELECT strategy_type_id, SUM(total_wins) as wins, SUM(total_trials) as trials
FROM bandit_weights
GROUP BY strategy_type_id ORDER BY trials DESC;
```

### Failure Analysis

```sql
-- Failure distribution (last 10 min)
SELECT failure_reason, COUNT(*) 
FROM runs 
WHERE run_timestamp > NOW() - INTERVAL '10 minutes' 
GROUP BY 1 ORDER BY 2 DESC 
LIMIT 10;

-- No-trades rate by strategy
SELECT strategy_type_id, 
       COUNT(*) as runs,
       COUNT(*) FILTER (WHERE failure_reason = 'No trades generated') as no_trades,
       ROUND(100.0 * COUNT(*) FILTER (WHERE failure_reason = 'No trades generated') / COUNT(*), 1) as pct
FROM runs 
WHERE run_timestamp > NOW() - INTERVAL '10 minutes' 
GROUP BY 1 ORDER BY 4 DESC;

-- No-trades rate by instrument
SELECT instrument_id, 
       COUNT(*) as runs,
       COUNT(*) FILTER (WHERE failure_reason = 'No trades generated') as no_trades,
       ROUND(100.0 * COUNT(*) FILTER (WHERE failure_reason = 'No trades generated') / COUNT(*), 1) as pct
FROM runs 
WHERE run_timestamp > NOW() - INTERVAL '10 minutes' 
GROUP BY 1 ORDER BY 4 DESC;
```

### Winner Analysis

```sql
-- Recent winners
SELECT strategy_type_id, instrument_id, sharpe_ratio, net_profit, run_timestamp
FROM runs 
WHERE failure_reason IS NULL 
ORDER BY run_timestamp DESC 
LIMIT 10;

-- Winners per hour
SELECT COUNT(*) as winners_per_hour
FROM runs 
WHERE failure_reason IS NULL 
  AND run_timestamp > NOW() - INTERVAL '1 hour';

-- Best Apex pass rates
SELECT strategy_type_id, instrument_id, apex_best_pr, apex_best_contracts
FROM runs 
WHERE failure_reason IS NULL AND apex_best_pr IS NOT NULL
ORDER BY apex_best_pr DESC 
LIMIT 10;

-- V3.8: Winners by timeframe
SELECT base_timeframe, COUNT(*) as count
FROM winners
GROUP BY base_timeframe
ORDER BY count DESC;

-- V3.8: Best strategies per timeframe
SELECT base_timeframe, strategy_type_id, 
       MAX(apex_potential_score) as best_score
FROM winners
GROUP BY base_timeframe, strategy_type_id
ORDER BY base_timeframe, best_score DESC;
```

### Parameter Analysis

```sql
-- Check what tp_ticks values are being tried
SELECT (parameters->>'tp_ticks')::int as tp_ticks, COUNT(*)
FROM runs 
WHERE run_timestamp > NOW() - INTERVAL '10 minutes'
GROUP BY 1 ORDER BY 1;

-- Check max sl_ticks being used
SELECT MAX((parameters->>'sl_ticks')::int) as max_sl,
       MAX((parameters->>'tp_ticks')::int) as max_tp
FROM runs 
WHERE run_timestamp > NOW() - INTERVAL '1 minute';

-- Parameter ranges for winning runs
SELECT 
  MIN((parameters->>'tp_ticks')::int) as tp_min,
  MAX((parameters->>'tp_ticks')::int) as tp_max,
  MIN((parameters->>'sl_ticks')::int) as sl_min,
  MAX((parameters->>'sl_ticks')::int) as sl_max
FROM runs 
WHERE failure_reason IS NULL 
  AND run_timestamp > NOW() - INTERVAL '1 hour';
```

### Instrument Management

```sql
-- List all instruments with status
SELECT id, symbol, active FROM instruments ORDER BY active DESC, id;

-- Disable an instrument
UPDATE instruments SET active = false WHERE id = '6E.v.0';

-- Check tick sizes (important for parameter calibration)
SELECT id, tick_size, tick_value, point_value FROM instruments WHERE active = true;
```

### Strategy Schema Management

```sql
-- View current parameter schemas
SELECT id, 
       parameter_schema->'tp_ticks'->>'max' as tp_max,
       parameter_schema->'sl_ticks'->>'max' as sl_max
FROM strategy_types;

-- Update tp_ticks range
UPDATE strategy_types 
SET parameter_schema = jsonb_set(
  parameter_schema, 
  '{tp_ticks}', 
  '{"max": 200, "min": 4, "type": "int", "description": "Take profit in ticks"}'::jsonb
)
WHERE id = 'orb';
```

### Optimizer State

```sql
-- Count optimizer states
SELECT COUNT(*) FROM optimizer_state;

-- Clear all optimizer states (forces fresh learning)
TRUNCATE optimizer_state;

-- Check observation counts
SELECT strategy_type_id, instrument_id, observation_count, best_score
FROM optimizer_state
ORDER BY observation_count DESC
LIMIT 10;
```

### Backfilling Winners from Historical Runs

When filter criteria change (e.g., lowering `winner_min_profit_factor`), you can retroactively promote qualifying runs to winners. See `scripts/migrate_v3-11-2_backfill_winners.sql` for a complete example.

**Pattern:**
```sql
-- Find qualifying runs that aren't already winners
INSERT INTO winners (run_id, strategy_type_id, instrument_id, ...)
SELECT r.id, r.strategy_type_id, r.instrument_id, ...
FROM runs r
WHERE 
    -- New criteria
    r.profit_factor >= 1.05  -- was 1.20
    AND r.net_profit > 0
    AND r.apex_phase1_pr90 >= 0.50
    AND (r.apex_phase2_pr90 >= 0.30 OR r.apex_phase3_pr365 >= 0.30)
    -- Not already a winner
    AND NOT EXISTS (
        SELECT 1 FROM winners w 
        WHERE w.strategy_type_id = r.strategy_type_id 
        AND w.instrument_id = r.instrument_id
        AND ABS(w.net_profit - r.net_profit) < r.net_profit * 0.001
    );
```

---

## Data Patterns

### Failure Reasons

| Failure Reason | Meaning |
|----------------|---------|
| `NULL` | **Winner** - passed all filters |
| `No trades generated` | Strategy didn't trigger any trades |
| `Low Sharpe: X.XX` | Sharpe ratio below threshold |
| `Negative Profit: $X` | Lost money |
| `Few trades: N` | Not enough trades for statistical significance |
| `Low PF: X.XX` | Profit factor below threshold |
| `Low Apex PR: XX%` | Apex pass rate below threshold |

### Instrument ID Format

Most instruments use the `{SYMBOL}.v.0` format (legacy). V4.0-added instruments that had no pre-existing `.v.0` counterpart use short IDs.

**Indices:**
| ID | Symbol | Description |
|----|--------|-------------|
| ES.v.0 | ES | E-mini S&P 500 |
| MES.v.0 | MES | Micro E-mini S&P |
| NQ.v.0 | NQ | E-mini Nasdaq |
| MNQ.v.0 | MNQ | Micro Nasdaq |
| YM.v.0 | YM | E-mini Dow |
| MYM.v.0 | MYM | Micro Dow |
| RTY.v.0 | RTY | E-mini Russell 2000 |
| M2K.v.0 | M2K | Micro Russell 2000 |

**Metals:**
| ID | Symbol | Description |
|----|--------|-------------|
| GC.v.0 | GC | Gold |
| MGC.v.0 | MGC | Micro Gold |
| SI.v.0 | SI | Silver |
| SIL.v.0 | SIL | Micro Silver |
| HG.v.0 | HG | Copper |

**Energy:**
| ID | Symbol | Description |
|----|--------|-------------|
| CL.v.0 | CL | Crude Oil |
| MCL.v.0 | MCL | Micro Crude |
| NG.v.0 | NG | Natural Gas |
| MNG.v.0 | MNG | Micro Natural Gas |

**Rates:**
| ID | Symbol | Description |
|----|--------|-------------|
| ZN.v.0 | ZN | 10-Year Treasury |
| ZB.v.0 | ZB | 30-Year Treasury |
| UB.v.0 | UB | Ultra Treasury |

**Currencies:**
| ID | Symbol | Description |
|----|--------|-------------|
| 6E.v.0 | 6E | Euro FX |
| 6J.v.0 | 6J | Japanese Yen |
| 6A.v.0 | 6A | Australian Dollar |
| 6B | 6B | British Pound (V4.0) |
| 6C.v.0 | 6C | Canadian Dollar |
| 6S | 6S | Swiss Franc (V4.0) |
| M6E.v.0 | M6E | Micro Euro |

**Agriculture (V4.0):**
| ID | Symbol | Description |
|----|--------|-------------|
| ZC | ZC | Corn |
| ZS | ZS | Soybeans |
| ZW | ZW | Wheat |
| ZM | ZM | Soybean Meal |
| ZL | ZL | Soybean Oil |

**Crypto (V4.0):**
| ID | Symbol | Description |
|----|--------|-------------|
| MBT | MBT | Micro Bitcoin |
| MET | MET | Micro Ether |

**Note:** Some instruments may be disabled (`active = false`). Check `SELECT id, active FROM instruments ORDER BY id;` for current state.

### Strategy Types

| ID | Name | Category | Description |
|----|------|----------|-------------|
| orb | Opening Range Breakout | breakout | Trades breakouts from first N minutes |
| trend | Trend Following | trend_following | Follows momentum with moving averages |
| trend_mtf | Multi-TF Trend | trend_following | EMA crossover with 15m trend confirmation (V3.7) |
| mr | Mean Reversion | mean_reversion | Fades overextended moves using RSI/Z-Score |
| va | Value Area | mean_reversion | Session VWAP + ATR band reversion (V3.15 rewrite) |
| donchian | Donchian Channel | breakout | Channel breakout strategy |
| keltner | Keltner Channel | volatility | EMA ± ATR channel breakout (V3.5) |
| bb_squeeze | Bollinger Squeeze | volatility | BB inside Keltner squeeze release (V3.5) |
| stoch_pop | Stochastic Pop | momentum | Stochastic crossover from oversold/overbought (V3.5) |
| session_mom | Session Momentum | time_based | Asian/London session momentum (V3.5) |

#### V3.13 Scalping Suite (5 strategies)

| ID | Name | Category | Description |
|----|------|----------|-------------|
| rsi_bounce | RSI Bounce | mean_reversion | RSI extremes + ATR bands + rejection candle (V3.13) |
| vwap_bands | VWAP Bands | mean_reversion | VWAP deviation bands + RSI confirmation (V3.13) |
| micro_scalp | Micro Scalp | trend_following | EMA trend + RSI pullback entry (V3.13) |
| bb_fade | Bollinger Fade | mean_reversion | Bollinger Band touch fade (V3.13) |
| grid_scalp | Grid Scalp | mean_reversion | Range grid trading (V3.13) |

**Total: 15 strategies** (10 original + 5 scalping)

**Note:** NinjaScript generator uses `stochastic_pop` but engine uses `stoch_pop`. Handle this mismatch in exports.

---

## Data Relationships & Gotchas

> **CRITICAL:** This section documents non-obvious relationships that have caused bugs. Read before making dashboard/API changes.

### Phase Scores: Where Do They Come From?

The `winners` table has `phase1_score`, `phase2_score`, `phase3_score` columns but **these are often NULL**. The actual phase data lives in two places:

| Data | Location | Format |
|------|----------|--------|
| Pass rates | `runs.apex_phase1_pr90`, `apex_phase2_pr90`, `apex_phase3_pr365` | Decimal (0-1) |
| Avg days | `runs.raw_results->'apex'->'phase1'->>'avg_days'` | JSONB number |
| Contracts | `winners.apex_contracts` | Integer |

**To get phase scores for display (0-100%):**
```sql
SELECT 
    w.id,
    w.name,
    r.apex_phase1_pr90 * 100 as phase1_score,
    r.apex_phase2_pr90 * 100 as phase2_score,
    r.apex_phase3_pr365 * 100 as phase3_score
FROM winners w
JOIN runs r ON w.run_id = r.id;
```

### apex_avg_days: What Does It Store?

`winners.apex_avg_days` stores the **Phase 3 (365-day)** average days to pass, NOT a generic average across phases.

| Column | Meaning | Typical Range |
|--------|---------|---------------|
| `apex_avg_days` | Phase 3 avg days (legacy) | 50-150 days |
| `raw_results->'apex'->'phase1'->>'avg_days'` | Phase 1 avg days | 3-15 days |
| `raw_results->'apex'->'phase2'->>'avg_days'` | Phase 2 avg days | 15-40 days |
| `raw_results->'apex'->'phase3'->>'avg_days'` | Phase 3 avg days | 50-150 days |

**Why leaderboard shows different values:** The leaderboard's period selector (30D/90D/365D) changes which phase's avg_days is displayed. The API dynamically selects `phase1.avg_days` for 30D, `phase2.avg_days` for 90D, etc.

### Multiple Winners with Same Name

Strategy names can repeat across different parameter sets, instruments, or refinement iterations. To get the "best" version:

```sql
-- Get highest-scoring version of a strategy
SELECT * FROM winners 
WHERE name = 'Phantom Sorcerer' 
ORDER BY apex_potential_score DESC 
LIMIT 1;

-- Count how many versions exist
SELECT name, COUNT(*) as versions 
FROM winners 
GROUP BY name 
HAVING COUNT(*) > 1 
ORDER BY versions DESC;
```

### raw_results JSONB Structure

The `runs.raw_results` column contains the full backtest output. Key paths:

```sql
-- Apex simulation results
raw_results->'apex'->'phase1'->>'pass_rate'
raw_results->'apex'->'phase1'->>'avg_days'
raw_results->'apex'->'phase2'->>'pass_rate'
raw_results->'apex'->'phase2'->>'avg_days'
raw_results->'apex'->'phase3'->>'pass_rate'
raw_results->'apex'->'phase3'->>'avg_days'

-- Trade statistics
raw_results->'trades'  -- LEGACY array of individual trades (fallback until #1704 backfill)
raw_results->'trade_artifact'  -- #1704 pointer: schema_version, codec, checksum_sha256, byte_size, trade_count
raw_results->'stats'->'profit_factor'
raw_results->'stats'->'max_drawdown'
raw_results->'stats'->'win_rate'
```

---

## Views

### `category_leaderboard` - V3.6 Category View

Groups winners by (strategy_type_id, instrument_id, base_timeframe) to reduce clutter from near-identical parameter variants. This is the primary data source for the `/api/categories` endpoint.

| Column | Type | Description |
|--------|------|-------------|
| `category_key` | text | Unique key: `strategy_type_id\|instrument_id\|base_timeframe` |
| `strategy_type_id` | text | Strategy type |
| `instrument_id` | text | Instrument |
| `base_timeframe` | text | **V3.8** Base timeframe (1m, 5m, 15m) |

| Column | Type | Description |
|--------|------|-------------|
| `category_key` | text | Unique key: `strategy_type_id|instrument_id|timeframe` |
| `variant_count` | int | Number of winners in this category |
| `best_score` | numeric | Highest `apex_potential_score` in category |
| `phase1_score` | numeric | Phase 1 score (same as best_score) |
| `phase1_pass_rate` | numeric | AVG of `runs.apex_phase1_pr90 * 100` |
| `phase1_avg_days` | numeric | AVG of `raw_results->'apex'->'phase1'->>'avg_days'` |
| `phase2_score` | numeric | `best_score * 0.9` |
| `phase2_pass_rate` | numeric | AVG of `runs.apex_phase2_pr90 * 100` |
| `phase2_avg_days` | numeric | AVG of `raw_results->'apex'->'phase2'->>'avg_days'` |
| `phase3_score` | numeric | `best_score * 0.8` |
| `phase3_pass_rate` | numeric | AVG of `runs.apex_phase3_pr365 * 100` |
| `phase3_avg_days` | numeric | AVG of `raw_results->'apex'->'phase3'->>'avg_days'` |
| `confidence_tier` | text | 'emerging' (1-2), 'validated' (3-4), 'confident' (5-9), 'converged' (10+) |

**CRITICAL:** The frontend (`dashboard/src/lib/api.ts` `Category` interface) expects all 9 phase-specific fields. If any are missing from the SQL view, the dashboard will show "NaN%" and "NaNd".

**Migration file:** `scripts/migrate_category_leaderboard.sql`

**To recreate:**
```bash
ssh ralph-live "PGPASSWORD=ralph psql -h 127.0.0.1 -U ralph -d ralph -f ~/live/ralph-trades-v3/scripts/migrate_category_leaderboard.sql"
```

---

## Indexes

Key indexes for performance:

```sql
-- Runs table
CREATE INDEX idx_runs_timestamp ON runs(run_timestamp DESC);
CREATE INDEX idx_runs_parameter_hash_regime ON runs(parameter_hash, regime_id);
CREATE INDEX idx_runs_strategy_instrument ON runs(strategy_type_id, instrument_id);

-- Instruments
CREATE INDEX idx_instruments_active ON instruments(active) WHERE active = true;
```

Unused exact-duplicate btree indexes `idx_runs_hash_regime` (identical to
`idx_runs_parameter_hash_regime`) and `idx_runs_run_timestamp` (identical to
`idx_runs_timestamp`) were dropped in #1706. The keepers are the names that
were actually scanned in production.

---

## Maintenance

### Vacuum (run weekly)

```sql
VACUUM ANALYZE runs;
VACUUM ANALYZE optimizer_state;
```

### Check table sizes

```sql
SELECT relname, pg_size_pretty(pg_total_relation_size(relid))
FROM pg_catalog.pg_statio_user_tables
ORDER BY pg_total_relation_size(relid) DESC;
```

---

## Workload Observability & Memory Tuning Rationale

### What is enabled

| Instrument | Status | How | Issue |
|------------|--------|-----|-------|
| `track_io_timing = on` | live | reload-only (`pg_reload_conf()`), no restart | #1706 |
| `pg_stat_statements` | gated on flat book | `shared_preload_libraries` + full postgres restart, via `scripts/enable_pg_stat_statements.sh` | #1824 |

`pg_stat_statements` requires `shared_preload_libraries`, which only takes
effect on a full postmaster restart. A restart is forbidden while any
`live_positions` row has `closed_at IS NULL` — a postmaster restart severs
every live executor connection. The enabler script re-checks that gate itself
and refuses (exit 2) until the book is flat; the 21:00–22:00 UTC futures
maintenance halt is the window where the book reliably flattens.

### Collecting evidence

```bash
# Gotcha #99: pipe the file on stdin — the postgres OS user cannot read
# paths under the invoking user's home directory.
sudo -n -u postgres psql -d ralph -X -v ON_ERROR_STOP=1 -f - \
  < scripts/collect_pg_workload_evidence.sql
```

Run as postgres superuser AFTER `pg_stat_statements` is enabled. Re-run
periodically (weekly is enough).
pg_stat_statements statistics reset on every server restart and via
`pg_stat_statements_reset()`, so restarts zero the counters. Collect at least
7 days of snapshots BEFORE proposing any memory change — a single snapshot
says nothing about steady-state load.

### Tuning rationale: why memory knobs stay untouched by default

Current knobs: `shared_buffers=128MB`, `work_mem=4MB`, `max_connections=100`.

A naive global `work_mem` raise multiplies three ways at once — per
connection, per sort/hash node in a query plan, and per parallel worker
(`max_parallel_workers_per_gather`):

- `work_mem=16MB` × 100 connections = a 1.6GB idle-assumption floor.
- A single query sorting across N plan nodes with P workers can hold
  `16MB × N × P` concurrently, so real peak is far above that floor.
- Under concurrent live-executor + research-worker load this can OOM the
  22GiB box that ALSO runs the live executor — an OOM kill there is a
  money-path event, not a research inconvenience.

Standing rule for any future memory change:

1. Change ONE knob at a time, never two.
2. Only with pg_stat_statements evidence in hand: (a) top consumers,
   (b) `temp_blks_written` spills (the only legitimate `work_mem` signal),
   (c) measured latency.
3. Prefer targeted per-role / per-session `SET work_mem` raises over a
   global change.
4. Re-measure with a fresh evidence snapshot after every change.

### Scripts

| Script | Purpose |
|--------|---------|
| `scripts/enable_pg_workload_observability.sql` | `track_io_timing=on`, reload-only (#1706) |
| `scripts/enable_pg_stat_statements.sh` | gated, idempotent pg_stat_statements enablement; exit 2 = flat-book gate refusal (#1824) |
| `scripts/collect_pg_workload_evidence.sql` | evidence snapshot: settings, top statements, work_mem spill candidates, I/O timing |

---

## Backup Tables

These tables are created by operational procedures (see RUNBOOK.md):

| Table | Purpose | Created By |
|-------|---------|------------|
| `bandit_weights_backup_YYYYMMDD` | Pre-reset bandit state | Bandit reset procedure |
| `instruments_active_backup` | Original instrument active states | Instrument restriction procedure |

### List backup tables

```sql
SELECT tablename FROM pg_tables 
WHERE schemaname = 'public' 
AND tablename LIKE '%backup%'
ORDER BY tablename;
```

### Restore from backup

```sql
-- Restore bandit weights
UPDATE bandit_weights bw 
SET alpha = b.alpha, beta = b.beta, total_trials = b.total_trials, total_wins = b.total_wins
FROM bandit_weights_backup_20260131 b 
WHERE bw.id = b.id;

-- Restore instrument active states  
UPDATE instruments i 
SET active = b.active 
FROM instruments_active_backup b 
WHERE i.id = b.id;
```

### Drop old backup tables

```sql
-- After confirming no longer needed
DROP TABLE IF EXISTS bandit_weights_backup_20260131;
DROP TABLE IF EXISTS instruments_active_backup;
```

---

## V4.0 Tables (Live Trading + Performance Monitoring)

### `winner_performance` - Performance tracking over time

| Column | Type | Description |
|--------|------|-------------|
| `id` | serial | Primary key |
| `winner_id` | uuid | FK to winners |
| `eval_date` | date | When this evaluation was run |
| `current_net_profit` | decimal | Re-evaluated net profit |
| `current_sharpe` | decimal | Re-evaluated Sharpe ratio |
| `current_profit_factor` | decimal | Re-evaluated profit factor |
| `current_max_drawdown` | decimal | Re-evaluated max drawdown |
| `current_win_rate` | decimal | Re-evaluated win rate |
| `current_total_trades` | integer | Re-evaluated total trades |
| `current_p1_pass_rate` | decimal | Re-evaluated Phase 1 pass rate |
| `current_p2_pass_rate` | decimal | Re-evaluated Phase 2 pass rate |
| `current_p3_pass_rate` | decimal | Re-evaluated Phase 3 pass rate |
| `current_apex_score` | decimal | Re-evaluated Apex potential score |
| `profit_delta` | decimal | Change from original profit |
| `sharpe_delta` | decimal | Change from original Sharpe |
| `apex_score_delta` | decimal | Change from original Apex score |
| `degradation_flag` | boolean | True if performance has significantly degraded |
| `degradation_reason` | text | Human-readable degradation explanation |
| `created_at` | timestamp | When record was created |

**Key constraint:** UNIQUE(winner_id, eval_date) - one evaluation per winner per day.

### `sim_accounts` - Tradovate SIM accounts

| Column | Type | Description |
|--------|------|-------------|
| `id` | serial | Primary key |
| `name` | varchar(100) | Account display name |
| `tradovate_account_id` | varchar(30) | Tradovate account ID (e.g., 'DEMO6688205') |
| `environment` | varchar(10) | 'demo' or 'live' |
| `is_active` | boolean | Whether account is active |
| `balance` | decimal | Current account balance |
| `created_at` | timestamp | When created |
| `updated_at` | timestamp | Last update |

**Note:** `tradovate_account_id` is VARCHAR, not INTEGER. Tradovate uses string identifiers like "DEMO6688205".

### `live_strategies` - Live trading strategy configuration

| Column | Type | Description |
|--------|------|-------------|
| `id` | serial | Primary key |
| `winner_id` | uuid | FK to winners |
| `sim_account_id` | integer | FK to sim_accounts |
| `is_enabled` | boolean | Whether strategy is actively trading |
| `contract_size` | decimal | Number of contracts to trade |
| `max_positions` | integer | Maximum simultaneous positions |
| `session_start` | time | Trading session start (NULL = default) |
| `session_end` | time | Trading session end (NULL = default) |
| `trading_days` | varchar(20) | Comma-separated days (e.g., 'Mon,Tue,Wed,Thu,Fri') |
| `daily_loss_limit` | decimal | Max daily loss before auto-disable |
| `max_drawdown` | decimal | Max drawdown before auto-disable |
| `current_position` | integer | Current open position size |
| `daily_pnl` | decimal | Today's P&L |
| `total_pnl` | decimal | Lifetime P&L |
| `last_signal_time` | timestamp | When last signal was generated |
| `last_trade_date` | date | Date of last trade |
| `created_at` | timestamp | When created |
| `updated_at` | timestamp | Last update |

**Key constraint:** UNIQUE(winner_id, sim_account_id) - one configuration per winner per account.

### `eval_auto_transitions` - Automatic eval-take provenance (#1580)

Durable workflow ledger for realtime protective eval flattens and settled-cash graduation.
The executor creates `flattening`/`awaiting_settlement` rows before touching the broker;
`eval_threshold_monitor.py` is the only writer allowed to move an account to
`eval_passed`. The ledger records the exact NT snapshot and exact strategy IDs disabled
by the pass, so a later below-target CashValue can be reconciled without enabling seats
that were already disabled for another reason.

States: `flattening`, `awaiting_settlement`, `released_below_target`, `passed`,
`flatten_failed`, `reconciled_below_target`. Partial unique indexes permit only one
pending attempt and one unreconciled automatic pass per account. Manual passes remain
separate in `eval_manual_overrides` and are never automatically reversed.

**Migration:** `scripts/migrate_2026-08-12_1580_eval_auto_transitions.sql`

### `live_orders` - Order history

| Column | Type | Description |
|--------|------|-------------|
| `id` | serial | Primary key |
| `live_strategy_id` | integer | FK to live_strategies |
| `tradovate_order_id` | integer | Tradovate's order ID |
| `contract_symbol` | varchar(20) | Contract traded (e.g., 'MESH5') |
| `action` | varchar(10) | 'Buy' or 'Sell' |
| `order_type` | varchar(20) | 'Market', 'Limit', 'Stop', etc. |
| `quantity` | integer | Number of contracts |
| `price` | decimal | Limit price (if applicable) |
| `stop_price` | decimal | Stop price (if applicable) |
| `status` | varchar(20) | `Pending`, `Filled`, `Unknown`, `Rejected`, or `Cancelled`; `Unknown` means reconciliation must establish the broker outcome and must not trigger a blind retry (#1379) |
| `filled_quantity` | integer | Contracts filled |
| `avg_fill_price` | decimal | Average fill price |
| `signal_reason` | text | Why the signal was generated |
| `error_message` | text | Error details (if rejected) |
| `created_at` | timestamp | When order was submitted |
| `filled_at` | timestamp | When order was filled |
| `cancelled_at` | timestamp | When order was cancelled |

### `live_positions` - Position tracking

| Column | Type | Description |
|--------|------|-------------|
| `id` | serial | Primary key |
| `live_strategy_id` | integer | FK to live_strategies |
| `contract_symbol` | varchar(20) | Contract held |
| `quantity` | integer | Position size (positive=long, negative=short) |
| `avg_entry_price` | decimal | Average entry price |
| `current_price` | decimal | Last known price |
| `unrealized_pnl` | decimal | Unrealized profit/loss |
| `stop_order_id` | integer | Associated stop order |
| `take_profit_order_id` | integer | Associated take-profit order |
| `opened_at` | timestamp | When position was opened |
| `closed_at` | timestamp | When position was closed (NULL = still open) |
| `realized_pnl` | decimal | Realized P&L (when closed) |

### `live_fills` - Fill details

| Column | Type | Description |
|--------|------|-------------|
| `id` | serial | Primary key |
| `live_order_id` | integer | FK to live_orders |
| `tradovate_fill_id` | integer | Tradovate's fill ID |
| `quantity` | integer | Contracts filled |
| `price` | decimal | Fill price |
| `fee` | decimal | Transaction fee |
| `filled_at` | timestamp | When fill occurred |
| `receipt_key` | text | #2064 receipt identity; partial unique index `uq_live_fills_receipt_key`. `live_order:<id>:complete` = one aggregate receipt per source order, `nt_execution:<id>` / `tradovate_fill:<id>` = one per native execution, NULL = pre-#2064 row or identity-less partial. `_record_fill` also refuses receipts that would sum past `live_orders.quantity`. Historical duplicates are reviewed read-only with `scripts/live_fills_duplicate_receipts_evidence.sql`. |

### Modified Existing Tables (V4.0)

| Table | Column | Change |
|-------|--------|--------|
| `winners` | `live_enabled` | Added BOOLEAN DEFAULT FALSE |
| `winners` | `winner_mode` | **V5.1** Added VARCHAR(10) — 'eval', 'pa', or NULL (legacy pre-V5.1 winners) |
| `instruments` | `tradovate_symbol` | Added VARCHAR(20) for Tradovate-specific symbols |

**V4.0.4 Behavior:** When a live strategy is disabled via `POST /api/live/strategies/:id/disable`, both `live_strategies.is_enabled` AND `winners.live_enabled` are set to FALSE. This ensures the explorer page shows the correct button state.

**Migration:** `scripts/migrate_v4-0_all.sql`

### V5.1 Schema Changes (Dual-Mode Engine)

| Table | Column | Change |
|-------|--------|--------|
| `bandit_weights` | `mode` | Added VARCHAR(10) DEFAULT 'eval' |
| `optimizer_state` | `mode` | Added VARCHAR(10) DEFAULT 'eval' |
| `runs` | `optimization_mode` | Added VARCHAR(10) |
| `winners` | `winner_mode` | Added VARCHAR(10) |

**New Indexes:**
- `idx_bandit_weights_unique` — UNIQUE(strategy_type_id, instrument_id, regime_id, mode)
- `idx_optimizer_state_unique` — UNIQUE(strategy_type_id, instrument_id, regime_id, mode)
- `idx_runs_optimization_mode` — INDEX(optimization_mode)
- `idx_winners_winner_mode` — INDEX(winner_mode)

**Migration:** `scripts/migrate_v5-1.sql`

### FT-Verification-Pipeline P0 Schema (issue #485)

Split-table verification state machine for the Forward-Test → Evidence-Based Verification
Pipeline (PRD `docs/prd/forward-test-verification-pipeline.md` §7). Edge-robustness is
**per-winner**; execution-fidelity is **per-seat** — two grains, two tables.

| Table | Column(s) | Purpose |
|-------|-----------|---------|
| `winners` | `edge_status` (varchar, CHECK `discovered`/`edge_validated`/`edge_rejected`/`edge_rejected_final`, default `discovered`) | per-WINNER OOS edge gate. `edge_rejected` is appealable ONCE (#1473); `edge_rejected_final` is TERMINAL |
| `winners` | `edge_validated_at`, `oos_trade_count`, `oos_expectancy`, `oos_ci_low` | edge-validation metrics. `edge_validated_at` is set **only on a pass** — use `edge_scored_at` for anything cohort-shaped. All four are overwritten by an appeal; the pre-appeal values live in `edge_first_*` |
| `winners` | `edge_scored_at` (timestamptz), `edge_gate_version`, `edge_fill_model`, `edge_oos_start`, `edge_oos_end` | **verdict provenance (#1470)** — stamped by `scripts/edge_validate.py` on EVERY decided verdict incl. rejections and defers. A trailing `?` on `edge_gate_version`/`edge_fill_model` marks a **backfilled, INFERRED** value, never a measured one. `edge_oos_*` are the entry-date bounds of the OOS trades the verdict was actually computed over (NULL when the run produced none, and on every pre-#1470 row) |
| `winners` | `edge_appeal_count` (CHECK 0..1), `edge_appeal_at`, `edge_appeal_ci_confidence`, `edge_appeal_outcome` (CHECK `overturned`/`upheld`) | #1473 one-shot appeal: exactly one re-test at a stricter bar (CI 0.975). `edge_rejected_final` is CHECK-constrained to require the full appeal *receipt* (count=1 AND `edge_appeal_at` AND `edge_appeal_ci_confidence`), so a final rejection cannot be minted by bumping a counter. `edge_appeal_outcome` and the counter are CHECK-paired — neither can exist alone |
| `winners` | `edge_first_verdict`, `edge_first_verdict_at`, `edge_first_oos_n`, `edge_first_oos_expectancy`, `edge_first_oos_ci_low` | #1473 pre-appeal verdict snapshot (both verdicts retained). `edge_first_oos_n` is the basis for the "OOS n ≥ 2× first test" ripeness leg — a non-consuming appeal deliberately writes nothing so this cannot recede |
| `edge_appeal_overturn_rate` (view) | `appeals_decided`, `appeals_overturned`, `overturn_rate`, `kill_switch_tripped` | #1473 kill-switch measurement: sustained overturn > 40% over ≥ 50 decisions ⇒ re-derive L1 thresholds. Keyed off the recorded `edge_appeal_outcome`, never the mutable `edge_status`, so a later all-statuses re-score cannot drift the rate. Un-decided appeals are excluded from the denominator |
| `winners` | `discovery_data_end` | OOS split boundary (backfilled from `forward_test_bench.backtest_training_end_date` else `created_at`) |
| `live_strategies` | `execution_status` (varchar, CHECK `pending`/`verifying`/`execution_verified`/`exec_failed`/`quarantined`/`grandfathered`, default `pending`) | per-SEAT exec gate |
| `live_strategies` | `execution_verified_at`, `t0_count`, `t1_count`, `t2_count`, `matched_trades`, `regime_buckets_covered`, `pnl_gap`, `fail_reason` | execution-verify (T0/T1/T2) metrics |
| `ft_pipeline_config` | `invariant_enforced` (bool, default TRUE) | single-row fail-closed invariant gate (armed by #830/#1073 cutover) |
| `ft_pipeline_config` | `l3_monitor_autodemote_enabled` (bool, default TRUE after #1074) | L3 canary-breach demotion gate; explicit `FALSE` is the emergency observe-only opt-out |

**Migration (verdict provenance, #1470):** `scripts/migrate_2026-08-06_winners_edge_verdict_provenance.sql`
— additive; backfills `edge_scored_at` from `edge_validated_at` (measured) and the gate/fill tags by
date rule (inferred, `?`-suffixed). **Rejections predating it stay permanently undatable** — the
backfill cannot invent a timestamp that was never written, which is exactly the #1469 confound
(regime vs. #494 fill-model skew) this column set closes going forward. Harness:
`scripts/__tests__/test_migrate_winners_edge_provenance.sh` (ephemeral container, no live DB).

**There is deliberately NO `'live'` value in either verification vocab** — liveness derives from
`is_enabled AND sim_accounts.is_active` (one source of truth). Verification tops out at
`execution_verified`; deployment is a separate axis.

**DB invariant + transition guard** (`trg_live_strategies_verification_guard`, BEFORE INS/UPD):
gated behind `ft_pipeline_config.invariant_enforced`. When enforced, rejects
`role='live' AND is_enabled=true` unless `execution_status` is `execution_verified`
(with the winner `edge_validated`) or the explicit `grandfathered` exemption; also rejects
illegal `execution_status` transitions (e.g. `pending`→`execution_verified` skip).

**Guarded promotion-write** `promote_live_strategy(ids[], winner_id, max_rows, actor)`:
the single writer for promotions — mandatory scoping (refuses unscoped), `pg_advisory_xact_lock`
single-writer, refuses `>max_rows` (cap 10), per-row verify gate, audited via the #375 trigger.

**P1 pre-cutover hardening (#492):**
- **Column CHECKs** (`live_strategies_verified_at_chk`, `live_strategies_fail_reason_chk`): make
  `execution_verified ⇒ execution_verified_at NOT NULL` and `exec_failed ⇒ fail_reason NOT NULL`
  true at the column level, independent of the trigger.
- **`live_strategies.winner_id → winners.id` FK** (`live_strategies_winner_id_fkey`): the split-table
  join is structurally enforced (added only after probing zero orphans).
- **Grandfather TTL + re-enable gate**: `ft_pipeline_config.grandfather_ttl_days` (default 60, measured
  from `grandfather_cutover_at`). The grandfather exemption is honored ONLY as a *continuation* of an
  already-live+enabled seat AND only while unexpired. A re-enable (`is_enabled` false→true) or an expired
  exemption must reach `execution_verified` (edge_validated winner) like any other — closing the
  "grandfathered seat toggled false→true re-enters live unverified indefinitely" hole.
- **Forced-verification path** `begin_grandfather_verification(ids[], max_rows, actor)`: deliberately
  walks named grandfathered seats offline onto `execution_status='verifying'` (same advisory lock + cap
  as promote; refuses unscoped; refuses any seat with an open `live_positions` row — gotcha #83, re-asserted
  in the per-row UPDATE predicate to close the count→write TOCTOU), so the P2 scorer can take them to
  `execution_verified`, after which `promote_live_strategy` re-enables them. **One-way offline step:** a
  walked seat is `role='live', is_enabled=false, verifying`; re-enabling it requires BOTH axes (its winner
  `edge_validated` AND `execution_verified`), same as any P1 promotion.

> **`execution_verified_at` lifecycle:** the `live_strategies_verified_at_chk` CHECK requires the timestamp
> be non-NULL *while* `execution_status='execution_verified'`; it is deliberately NOT cleared when the seat
> later demotes (it reads as "last verified at"). A grandfathered continuation may not change its
> `winner_id`/`sim_account_id` (the exemption is for *that* seat+strategy only); a swap must re-verify.

**Deploy posture:** the original #485 migration was additive and defaulted the flag FALSE so it
could land without changing fleet behavior. The #830/#1073 cutover migration first validates the
fleet, then sets both the singleton row and the column default TRUE; a recreated/seeded config
therefore remains fail-closed. Currently-live rows are explicitly queryable as `grandfathered`.

**Migrations:** `scripts/migrate_2026-06-06_ft_verification_pipeline.sql` (#485 P0) +
`scripts/migrate_2026-06-07_ft_p1_hardening.sql` (#492 P1 hardening) +
`scripts/migrate_2026-07-07_arm_ft_invariant.sql` (#830/#1073 cutover)
**Pre-apply probe:** `scripts/probe_485_pre_state.sql` (AC8)
**Test:** `scripts/__tests__/migrate_ft_verification_pipeline.test.sh` (ephemeral postgres:16; 45 checks)

### Archetype catalog and certificate lifecycle (issue #1098)

The target denominator and certificate proof are deliberately separate:

- `archetype_catalog_snapshots` — immutable version/hash, baseline/current/delta,
  signed reconciliation, authority versions, drift notes, and one atomic `is_current` pointer.
- `archetype_catalog_targets` — exact target identities in a snapshot, semantic
  key/fingerprint, strategy/instrument provenance, lifecycle lane, blockers, and supply counts.
- `archetype_certificate_events` — append-only `certifying`, `certified`, `observed`,
  `reopened`, `recertified`, `superseded`, and `backfilled` evidence history. The unique
  `idempotency_key` makes verifier and migration retries safe.
- `archetype_verdicts` remains the current authorization/evidence projection.
- `archetype_certificates` retains immutable certificate identity and original proof metadata.
- `archetype_shadow_verdicts` now records key/fingerprint schema and exact fingerprint on every
  contributing seat row.

Legacy `legacy:md5(...)` fingerprints are relabeled `execution-fingerprint/legacy-v0` by the
completion migration and excluded from current semantic certificate counts. The current catalog
is published only by the explicit hash-gated `scripts/archetype_catalog_sync.py`; ordinary scoped
verifier runs cannot replace the denominator or stale unrelated keys.

#### Canonical catalog publication

Publication is a deliberate **read-only exporter → deterministic snapshot → dry-run/hash review → CAS sync → DB/API readback** pipeline. The exact exporter command is:

```bash
SOURCE_JSON="$(mktemp "${TMPDIR:-/tmp}/archetype-source.XXXXXX")"
python3 scripts/archetype_catalog_export.py \
  --database-url "$DATABASE_URL" \
  --expect-database ralph \
  --output "$SOURCE_JSON"
chmod 0444 "$SOURCE_JSON"
```

Create and freeze the deterministic snapshot, validate it without database writes, then review its exact hash:

```bash
SNAPSHOT_JSON="$(mktemp "${TMPDIR:-/tmp}/archetype-snapshot.XXXXXX")"
python3 scripts/archetype_catalog_snapshot.py --input "$SOURCE_JSON" --output "$SNAPSHOT_JSON"
chmod 0444 "$SNAPSHOT_JSON"
python3 scripts/archetype_catalog_sync.py "$SNAPSHOT_JSON"
SNAPSHOT_HASH="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["snapshot_hash"])' "$SNAPSHOT_JSON")"
printf 'review snapshot hash: %s\n' "$SNAPSHOT_HASH"
```

Apply only with explicit database identity, the reviewed new hash, and an exact compare-and-swap predecessor. First publication must use `--expect-current-hash none`; later publications must use the exact current reviewed hash:

```bash
python3 scripts/archetype_catalog_sync.py "$SNAPSHOT_JSON" \
  --apply --database-url "$DATABASE_URL" \
  --expect-database ralph \
  --expect-current-hash none \
  --confirm-hash "$SNAPSHOT_HASH"
```

Then verify the target explicitly on both readback surfaces (never with host-level default-port `psql`):

```bash
psql "$DATABASE_URL" -X -v ON_ERROR_STOP=1 -c 'SELECT current_database(), inet_server_port();'
psql "$DATABASE_URL" -X -v ON_ERROR_STOP=1 -c \
  'SELECT snapshot_hash,current_denominator,is_current FROM archetype_catalog_snapshots WHERE is_current=true;'
curl -fsS -H "Authorization: Bearer $API_TOKEN" \
  "$API_URL/api/forward-test/archetype-catalog" | jq '{snapshot,denominator,reconciliation}'
```

Mutable source authority comes from `instruments`, enabled `forward_test_config`, `instrument_roll_calendar`, base-qualified `winners` joined to their authoritative `runs` rows, `forward_test_bench`/`live_strategies` seating checks, `archetype_verdicts`, `archetype_certificates`, and `archetype_certificate_events`. Repository code owns the campaign strategy universe, semantic keys, slippage/bracket mappings, canonicalization, schema/content versions, execution fingerprints, validation, and reconciliation.

`archetype_catalog_export.py` uses one `REPEATABLE READ, READ ONLY` transaction and verifies database name, server port, transaction read-only state, and isolation before reading. Source and snapshot files are unique temporary artifacts made read-only immediately after creation; do not edit or regenerate them between review and apply. Rollback is a new CAS publication of a previously reviewed immutable snapshot, using the currently published hash as the expected predecessor—not an in-place update or manual pointer change.

Only the explicit sync stage writes catalog snapshots and targets. The pipeline never places orders; activates, rotates, seats, or unseats strategies; updates broad `live_strategies` state; or mutates prop-farm/trading accounts.

**Migrations:** `scripts/migrate_2026-07-15_archetype_catalog.sql` +
`scripts/migrate_2026-07-15_archetype_catalog_completion.sql`
**Test:** `scripts/__tests__/migrate_archetype_catalog.test.sh` (disposable postgres:16)

### Campaign activation controls (issue #1240)

The evidence-velocity campaign uses a fail-closed ten-stage registry rather than
inferring activation from the latest plan mode.

| Object | Purpose |
|--------|---------|
| `campaign_activation_modes` | Current state for each canonical stage (`mode`, unique `stage`, `enabled`, last actor/time, rollback procedure). The migration seeds stages 1–2 armed and stages 3–10 disabled. |
| `campaign_activation_transitions` | Append-only transition receipts with previous/new state, actor, reason, rollback procedure, JSONB evidence, timestamp, and optional `rolled_back_from` link. A trigger rejects UPDATE and DELETE. |
| `set_campaign_activation_mode(...)` | Sole sanctioned write path. It row-locks the registry, requires nonblank audit fields and object evidence, enforces prerequisite/dependent ordering, and makes same-state requests receipt-free no-ops. |

The runtime role `ralph` receives `SELECT` on both tables and `EXECUTE` on the
`SECURITY DEFINER` transition function, but no direct table DML. Rollback is a
new forward transition linked to the receipt being reversed. The allocator
maps `observe`, `bounded_write`, and `campaign` to stages 2, 3, and 4 and fails
closed if the registry is absent or incomplete.

**Migration:** `scripts/migrate_2026-07-27_campaign_activation_controls.sql`
**Tests:** `scripts/__tests__/migrate_campaign_activation_controls.test.sh` +
`scripts/__tests__/campaign_activation_controls.test.ts`

### `fill_detection_metrics` - Fast-poll entry-fill detection telemetry (issue #751)

Append-only instrumentation table — one row per `fast_poll_entry_fill_detected` event in
`engine/src/live/executor.py`. Persists the #654 AC-3 detection telemetry (`detect_method`,
`detect_lag_s`, `db_poll_count`) to SQL so the db-vs-ct_rest distribution is queryable and
joinable to fills/fidelity tables instead of being scraped from the finite-retention journal.

| Column | Type | Description |
|--------|------|-------------|
| `id` | bigserial | Primary key |
| `detected_at` | timestamp | When the fill was detected (`NOT NULL DEFAULT NOW()`) |
| `live_order_id` | integer | Join key (un-enforced FK) — equals `live_orders.id` / `live_fills.live_order_id` (the entry order whose fill was detected) |
| `strategy_id` | integer | `live_strategies.id` of the detecting seat |
| `instrument` | varchar | Instrument id |
| `detect_method` | varchar | Which detection path won — `CHECK IN ('db', 'ct_rest')` (the #654 two paths) |
| `detect_lag_s` | double precision | Seconds from fast-poll start to detection (#654 `detect_lag_s`) |
| `db_poll_count` | integer | Number of 200 ms DB checks before detection (#654 `db_poll_count`) |
| `lag_from_placed_s` | double precision | Seconds from the order's `placed_at` to detection (`-1.0` when uncomputable) |
| `fill_source` | varchar | Fill-price provenance tag (`book` / `ct_suspect` / ...) for context |

**Indexes:**
- `idx_fill_detection_metrics_detected_at` — INDEX(`detected_at` DESC) — time-window AC-3 distribution scans
- `idx_fill_detection_metrics_order` — INDEX(`live_order_id`) — join to fills / orders
- `idx_fill_detection_metrics_strategy` — INDEX(`strategy_id`) — per-strategy analysis

**Design posture:** Pure instrumentation — no money-path behavior. Written best-effort by the
executor (wrapped, never raises) *after* the detection is already logged, so a write failure
cannot affect order booking. Append-only (no UPDATE/DELETE; no existing table altered) and
**deliberately no FK constraint** so the write stays decoupled from the `live_orders` lifecycle
(matching the `l3_fidelity_events` / `archetype_shadow_verdicts` append-only-audit style).
Idempotent (`CREATE TABLE / INDEX IF NOT EXISTS`); forward-looking only (no backfill).

**Migration:** `scripts/migrate_2026-06-25_fill_detection_metrics.sql`

### High-volume NT telemetry (issue #1705)

`nt_account_snapshots` (60s NT account cash) and `nt_tick_heartbeats` (~15s NT tick clock)
are append-only ingest logs. Probed 2026-09-09 on ralph-live: **11.0M snapshot rows /
1.9 GB** and **5.9M heartbeat rows / 2.4 GB**.

| Surface | Role | Retention |
|---|---|---|
| `nt_account_snapshots` | hot append log | 45 days (`observed_at`); older rows copy-verify-deleted into archive |
| `nt_tick_heartbeats` | hot append log | 14 days (`received_at`); older rows copy-verify-deleted into archive |
| `nt_latest_account_snapshots` | current-account read model (PK `account_name`) | one row per account, trigger-maintained |
| `nt_latest_tick_heartbeats` | current-instrument read model (PK `instrument`) | one row per instrument, trigger-maintained |
| `telemetry_archive.nt_account_snapshots` | cold copy, original ids | never deleted by the archive job |
| `telemetry_archive.nt_tick_heartbeats` | cold copy, original ids | never deleted by the archive job |
| `nt_account_snapshots_all` / `nt_tick_heartbeats_all` | `hot UNION ALL cold` reconstruct views | incident / payout EOD history |
| `telemetry_archive_runs` | audit of every dry-run and apply batch | append-only |

**Exact-evidence rules**

- Exact sequence is **moved**, never downsampled.
- Linked incident reconstruction reads the `*_all` views. Authoritative fill / finality / accounting tables (`nt_executions`, `live_positions`, `prop_farm_accounts`, `prop_farm_payouts`, `execution_finality_events`) are **not** archived by #1705.
- Archival is copy → verify archive presence **and** matching business columns → then DELETE from hot. A verify mismatch rolls back and writes `status=aborted_verify`. The job never DELETEs from archive.
- Restore: `telemetry_restore_account_snapshots(bigint[])` / `telemetry_restore_tick_heartbeats(bigint[])`.
- Live executor stale-tick / canonical-feed gates keep scanning the **hot 5–10 minute window** on `nt_tick_heartbeats` (not the latest table).
- `winner_score_history` is **KEEP ALL** (RUNBOOK AC9). The archive job hard-denies that table name.

**Job:** `scripts/archive_telemetry.py` via `ralph-telemetry-archive.timer` (08:00 UTC / 02:00 MT). Self-skips Mon–Fri 09:30–17:00 ET. Smoke-audit class **DENY** (force-run would DELETE). Kill switch `TELEMETRY_ARCHIVE_ENABLED=0`.

**Migration:** `scripts/migrate_2026-09-09_1705_telemetry_tier.sql`

### Normalized discovery evidence publications (#1952)

The legacy `discovery_evidence_publications` row remains the immutable metadata
anchor and preserves old `discovery-evidence/v1` payloads. Full-universe v2
publications keep candidates in `discovery_publication_items` so API filtering
and pagination do not load multi-gigabyte JSON payloads.

| Object | Purpose |
|---|---|
| `discovery_refresh_attempts` | Frozen source/inventory identity and terminal attempt receipt |
| `discovery_refresh_staging_batches` | Bounded (≤500 item) append-only batches used before atomic commit |
| `discovery_publication_items` | Immutable normalized candidate/product rows with indexed selectors and deterministic rank |
| `discovery_publication_commits` | One commit receipt per attempt, including source cutoff and manifest hash |
| `discovery_refresh_batch_receipts` | Immutable count/hash lineage retained after transient staging JSON is removed |
| `discovery_publication_archive_receipts` | Immutable pointer to the checksum of a publication moved out of the hot query tier |
| `discovery_refresh_failures` | Append-only retryable capture/publish/retention failure events; does not terminalize a resumable attempt |
| `ralph_create_discovery_refresh_attempt(...)` | Idempotent attempt creation |
| `ralph_stage_discovery_refresh_batch(...)` | Bounded staging entry point |
| `ralph_record_discovery_refresh_failure(...)` | Bounded failure-event writer |
| `ralph_discovery_refresh_manifest(...)` | Hash of ordered staged batch identities |
| `ralph_commit_discovery_publication(...)` | Count/hash/catalog reconciliation and stale-writer-fenced atomic commit |
| `ralph_prune_discovery_publication_hot_tier(publication_id, artifact_sha256)` | Targeted retention call after the caller verifies the exact local artifact; refuses either of the newest two publications |

`ralph_discovery_publication_writer` is a NOLOGIN capability role with EXECUTE
only on create/stage/failure/manifest/commit. The separate NOLOGIN
`ralph_discovery_retention_writer` can execute only the targeted prune routine.
Deployment grants each capability to a different service login; the normal
`ralph` API role stays read-only. The migration explicitly revokes money-path
DML and verifies that none of the SECURITY DEFINER routines writes accounts,
live strategies, orders, positions, or executions.

Staging JSON is removed only inside the successful commit transaction, after
normalized rows, immutable per-batch receipts, and the aggregate manifest are
durable. The latest and immediately previous normalized publications form the
hot query tier. Older publication metadata remains append-only and receives an
archive receipt containing the full evidence artifact SHA-256 before its hot
rows are pruned. A pinned request for an archived v2 publication returns HTTP
410 with that checksum instead of silently returning an empty result.

**Migration:** `scripts/migrate_2026-09-16_1952_discovery_refresh_storage.sql`
