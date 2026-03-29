# RALPH 5.0 — Apex 4.0 Engine Overhaul PRD

**Date:** 2026-03-12
**Author:** Jonathan + PAI
**Status:** IMPLEMENTED (V5.0 deployed 2026-03-12, V5.1 dual-mode engine 2026-03-15, V5.1.1 fixes 2026-03-16)
**Effort:** 1 day intensive build (aggressive timeline)

---

## Executive Summary

Ralph 5.0 adapts the discovery engine to Apex Trader Funding's "Version 4.0" rules (effective March 1, 2026). This is the most significant engine overhaul since V3.0.

**Core philosophy shift:** Ralph currently optimizes for "pass Apex eval" as the objective function. Under 4.0, eval is trivially easy (no consistency, no min days). The hard part moved to the Performance Account (PA) phase. Ralph 5.0 inverts the objective: **optimize for risk-adjusted market edge first, use Apex compliance as a boolean filter.**

**What changes:**
1. New 2-mode Apex simulator (Eval + PA) with EOD drawdown support
2. Objective function inversion — Sharpe/Sortino primary, Apex as filter
3. Learning data epoch — keep the map, discard old scores
4. Database cleanup — purge 19 GB of dead `raw_results` TOAST data
5. Suspended instruments flagged (metals banned on Apex)

**What stays the same:**
- All 15 strategies (they discover market edge, not Apex tricks)
- Backtest engine, data pipeline, bar storage
- Live executor (runs legacy PA accounts unchanged)
- Dashboard, API (minor display updates later)
- Coordinator/worker architecture

---

## Background: Apex 4.0 Rule Changes

### Rules Removed (no longer need simulation)
- MAE (Maximum Adverse Excursion) — Ralph never simulated this
- 5:1 Risk-Reward Ratio — Ralph never simulated this
- One-Direction Rule — Ralph never simulated this
- 7-Day Minimum Trading Requirement — Phase 1 already allowed 1-day
- Monthly Subscription Billing — business model, not technical
- Manual Payout Reviews — business model, not technical

### New Eval Rules (simplified)
| Account | Profit Target | Trailing Drawdown | Max Contracts |
|---------|--------------|-------------------|---------------|
| $25K | $1,500 | $1,000 | 4 |
| $50K | $3,000 | $2,000 | 6 |
| $100K | $6,000 | $3,000 | 8 |
| $150K | $9,000 | $4,000 | 12 |

- Zero minimum trading days (can pass in 1 day with 1 trade)
- NO consistency rule during eval
- 30-calendar-day expiration, no resets
- Two drawdown types: Intraday Trailing (TDD) and End-of-Day (EOD)

### New PA Rules (the real gauntlet)
| Account | PA Contracts | Scaling Start | Safety Net Floor |
|---------|-------------|---------------|-----------------|
| $25K | 2 | 1 | $26,100 |
| $50K | 4 | 2 | $52,100 |
| $100K | 6 | 3 | $103,100 |
| $150K | 9 | 4-5 | $154,100 |

- Contract limits LOWER than eval (100K: 8 → 6)
- Scaling: start at HALF contracts, unlock full when EOD balance > start + drawdown + $100
- Safety net: balance floor = start + drawdown + $100. **PERMANENT.** Never goes away.
- Consistency rule: 50% (no single day > 50% of total profit since last payout)
- 5 qualifying trading days per payout ($250+ profit each on 100K)
- Payout ladder: 6-step caps ($2K → $4K on 100K)
- Profit split: 100% first $25K, then 90/10

### EOD vs Intraday Drawdown
| Aspect | Intraday (TDD) | End-of-Day (EOD) |
|--------|---------------|------------------|
| Drawdown recalc | Tick-by-tick, real-time | At market close only |
| Intraday protection | None — breach = fail | Daily Loss Limit pauses trading |
| Best for | Scalpers, tight stops | Swing trades, wider stops |
| Daily Loss Limit | None | $500-$2,000 per session |
| Simulation model | Current Ralph Numba loop | **NEW** — needs session-boundary tracking |

### Suspended Instruments (Apex-wide, no return date)
- GC (Gold), SI (Silver), MGC (Micro Gold), HG (Copper), PL (Platinum), PA (Palladium)
- All metals banned. Ralph's GC.v.0, SIL.v.0 strategies are untradeable on Apex.

### Account Sizes Removed
- $75K, $250K, $300K gone. Only $25K, $50K, $100K, $150K remain.

---

## Architecture Changes

### Current Flow (Ralph 4.x)
```
Backtest → Apex 3-Phase Sim → optimization_score → Bandit/BO → Winner
                                    ↑
                        (Phase 1 Sprint + Phase 2 PA Builder + Phase 3 Income)
                        (weighted sum = single score)
                        (THIS is the optimization target)
```

### New Flow (Ralph 5.0)
```
Backtest → Market Edge Score (Sharpe/Sortino/MaxDD) → PRIMARY optimization target
              ↓
         Apex 4.0 Filter (Eval pass? PA viable?) → BOOLEAN gate
              ↓
         PA Sustainability Score → SECONDARY ranking among filtered strategies
              ↓
         Bandit/BO → Winner
```

**Key difference:** The Apex simulator changes from the objective function to a constraint/filter. Strategies are optimized for market edge, then filtered by Apex viability, then ranked by PA sustainability.

---

## Implementation Plan

### Phase 0: Database Prep (30 minutes)
**Goal:** Clean house before building new engine.

#### 0.1 Purge raw_results TOAST data
The `runs` table is 20 GB, of which 19 GB is `raw_results` JSONB (full trade-by-trade backtest output). This data cannot be re-scored for 4.0 rules and is not needed.

```sql
-- BACKUP WINNERS FIRST (4 MB)
CREATE TABLE winners_backup_v4 AS SELECT * FROM winners;

-- Purge the bloat (frees 19 GB)
UPDATE runs SET raw_results = NULL;

-- Reclaim space (this will lock the table, takes a few minutes)
VACUUM FULL runs;
```

#### 0.2 Epoch learning data
```sql
-- Reset optimizer scores (keep parameter bounds in model_pickle)
UPDATE optimizer_state SET best_score = 0, observation_count = 0;

-- Epoch bandit weights (multiply by 0.1 to keep direction, reduce confidence)
UPDATE bandit_weights
SET alpha = GREATEST(1.0, alpha * 0.1),
    beta = GREATEST(1.0, beta * 0.1),
    total_trials = GREATEST(1, (total_trials * 0.1)::int),
    total_wins = GREATEST(0, (total_wins * 0.1)::int);
```

#### 0.3 Add rule_version to winners
```sql
ALTER TABLE winners ADD COLUMN IF NOT EXISTS rule_version VARCHAR DEFAULT 'legacy';
UPDATE winners SET rule_version = 'legacy';
-- New winners discovered under 5.0 will be tagged 'v4.0'
```

#### 0.4 Flag suspended instruments
```sql
-- Mark metals as inactive for Apex (they can still be used for non-Apex strategies)
UPDATE instruments SET active = false
WHERE id IN ('GC.v.0', 'SI.v.0', 'SIL.v.0', 'MGC.v.0', 'HG.v.0', 'PL.v.0');
```

#### 0.5 Reset optimizer_state model pickles
The Bayesian optimizer pickles contain fitted GP models with old score distributions. These need resetting so the GP refits under new scoring.

```sql
-- Reset the GP models but keep the table structure
UPDATE optimizer_state SET model_pickle = NULL, exhausted = false;
```

---

### Phase 1: New Apex 4.0 Simulator (2-3 hours)
**File:** `engine/src/core/apex.py` — full rewrite of simulation logic

#### 1.1 Make account parameters configurable

Replace hardcoded constants with an account configuration system:

```python
# Current (hardcoded):
self.START_BALANCE = 50000.0
self.TRAILING_DRAWDOWN_DIST = 2500.0
self.MAX_THRESHOLD = 47500.0

# New (configurable):
@dataclass
class ApexAccountConfig:
    """Configuration for a specific Apex account size and type."""
    account_size: int              # 25000, 50000, 100000, 150000
    profit_target: float           # Eval profit target
    trailing_drawdown: float       # Max trailing drawdown distance
    drawdown_type: str             # 'intraday' or 'eod'
    daily_loss_limit: float        # EOD only (0 for intraday)
    eval_max_contracts: int        # Max contracts during eval
    pa_max_contracts: int          # Max contracts during PA (lower)
    pa_scaling_start_contracts: int # Starting contracts in PA (half of pa_max)
    safety_net_buffer: float       # $100 above drawdown floor
    consistency_threshold: float   # 0.50 (50% rule)
    payout_qualifying_days: int    # 5
    payout_min_day_profit: float   # $250 on 100K

APEX_V4_ACCOUNTS = {
    25000: ApexAccountConfig(
        account_size=25000, profit_target=1500, trailing_drawdown=1000,
        drawdown_type='intraday', daily_loss_limit=500,
        eval_max_contracts=4, pa_max_contracts=2, pa_scaling_start_contracts=1,
        safety_net_buffer=100, consistency_threshold=0.50,
        payout_qualifying_days=5, payout_min_day_profit=100,
    ),
    50000: ApexAccountConfig(
        account_size=50000, profit_target=3000, trailing_drawdown=2000,
        drawdown_type='intraday', daily_loss_limit=1000,
        eval_max_contracts=6, pa_max_contracts=4, pa_scaling_start_contracts=2,
        safety_net_buffer=100, consistency_threshold=0.50,
        payout_qualifying_days=5, payout_min_day_profit=150,
    ),
    100000: ApexAccountConfig(
        account_size=100000, profit_target=6000, trailing_drawdown=3000,
        drawdown_type='intraday', daily_loss_limit=1500,
        eval_max_contracts=8, pa_max_contracts=6, pa_scaling_start_contracts=3,
        safety_net_buffer=100, consistency_threshold=0.50,
        payout_qualifying_days=5, payout_min_day_profit=250,
    ),
    150000: ApexAccountConfig(
        account_size=150000, profit_target=9000, trailing_drawdown=4000,
        drawdown_type='intraday', daily_loss_limit=2000,
        eval_max_contracts=12, pa_max_contracts=9, pa_scaling_start_contracts=5,
        safety_net_buffer=100, consistency_threshold=0.50,
        payout_qualifying_days=5, payout_min_day_profit=350,
    ),
}
```

#### 1.2 New Numba simulation kernel — Eval mode

The eval simulation is SIMPLER than current. No consistency rule, no min days. Just:
- Start at account balance
- Apply trades sequentially
- Track trailing drawdown (intraday or EOD)
- If profit >= target before drawdown breach → PASS
- If drawdown breached → FAIL

```python
# Eval mode changes from current:
# - Remove consistency_rule parameter for eval
# - Remove min_days constraint for eval
# - Add drawdown_type parameter ('intraday' or 'eod')
# - EOD mode: only update threshold at session boundaries (date changes)
```

**EOD drawdown Numba kernel:**
The key difference is WHEN the trailing threshold updates:
- **Intraday:** threshold updates after every trade (current behavior)
- **EOD:** threshold only updates when the date changes (session boundary)
  - Within a session, the threshold stays at yesterday's close level
  - Intraday drawdowns below threshold do NOT fail (they use DLL instead)
  - DLL breach pauses trading for the session (not a failure)

```python
@njit(cache=True)
def run_eval_sim_batch(
    profits, dates, mae, start_indices,
    start_balance, target_profit, trailing_dist,
    drawdown_type,     # 0 = intraday, 1 = eod
    daily_loss_limit,  # Only for EOD mode
):
    """
    Apex 4.0 Eval simulation.

    Key differences from V3:
    - No consistency rule
    - No minimum days
    - EOD mode: threshold only updates at session boundary
    - EOD mode: DLL breach = session pause (not failure)
    """
    # ... (implementation details in code)
```

#### 1.3 New Numba simulation kernel — PA mode

PA simulation is a fundamentally new concept. It models the **ongoing funded account** with:
- Lower contract limits (scaling levels)
- Permanent safety net
- 50% consistency rule
- Payout cycle tracking (5 qualifying days)

```python
@njit(cache=True)
def run_pa_sim_batch(
    profits, dates, mae, start_indices,
    start_balance, trailing_dist, safety_net_floor,
    max_contracts, scaling_start_contracts,
    consistency_threshold,  # 0.50
    payout_qualifying_days, # 5
    payout_min_day_profit,  # 250.0
    drawdown_type,          # 0 = intraday, 1 = eod
    daily_loss_limit,
    simulation_days,        # How many trading days to simulate (e.g., 90, 180, 365)
):
    """
    Apex 4.0 PA sustainability simulation.

    Returns:
    - survived: bool (did not breach drawdown or safety net)
    - payout_cycles_completed: int (how many payouts extracted)
    - total_extracted: float (total $ withdrawn)
    - max_drawdown_from_peak: float
    - qualifying_days: int (days with $250+ profit)
    - consistency_violations: int (days where single day > 50% of profit)
    """
```

**PA simulation logic:**
1. Start at account balance with scaling_start_contracts
2. Apply trades, track balance, track trailing drawdown
3. When EOD balance exceeds safety_net_floor → unlock full contracts
4. Track qualifying days (days with profit >= payout_min_day_profit)
5. After 5 qualifying days, check consistency (max day < 50% of total)
6. If consistent → record payout cycle, reset tracking
7. If balance drops below safety_net_floor → FAIL
8. Continue for simulation_days
9. Return survival + payout count + total extracted

#### 1.4 Contract size scaling in PA simulation

Strategies discovered with contract_size=2.0 may not be tradeable in PA (max 6 contracts on 100K). The PA simulator must enforce contract limits:

```python
# During PA simulation:
# effective_contracts = min(strategy_contracts, current_scaling_level)
# If strategy needs 8 contracts but PA allows 6 → scale PnL proportionally
```

#### 1.5 Scoring functions

**Keep from current code:**
- `calculate_fee_for_contract_size()` — fees are market-based, not Apex-based
- `scale_trades_for_contract_size()` — contract scaling is market-based
- `INSTRUMENT_CONFIG` dict — instrument specifications unchanged
- `quick_phase1_check()` concept — but adapt for new eval rules

**Replace entirely:**
- `calculate_phase1_score()`, `calculate_phase2_score()`, `calculate_phase3_score()` → replace with single `calculate_eval_score()` and `calculate_pa_score()`
- `calculate_optimization_target()` → replace with new scoring pipeline
- `calculate_consistency_penalty()` → update threshold from 0.30 to 0.50, only apply for PA
- `PhaseWeights` class → remove (no longer 3-phase weighted)
- `ApexPhaseSimulator` class → replace with `ApexV4Simulator`
- `evaluate_strategy_for_apex()` → replace with `evaluate_strategy_v5()`
- `evaluate_strategy_for_apex_v310()` → replace with `evaluate_strategy_v5()`

#### 1.6 New top-level evaluation function

```python
def evaluate_strategy_v5(
    trades_df: pd.DataFrame,
    instrument: str,
    base_contracts: float = 1.0,
    account_size: int = 100000,
    drawdown_type: str = 'eod',  # Default to EOD (more forgiving)
) -> dict:
    """
    Ralph 5.0 strategy evaluation.

    Returns:
        {
            'eval': {
                'pass_rate_90d': float,   # 90-day eval pass rate
                'pass_rate_365d': float,  # 365-day eval pass rate
                'avg_days_to_pass': float,
                'passes_eval': bool,      # Boolean gate (>= 50% pass rate)
            },
            'pa': {
                'survival_rate_90d': float,   # % of 90-day PA sims that survive
                'survival_rate_365d': float,  # % of 365-day PA sims that survive
                'avg_payout_cycles': float,   # Average payouts extracted
                'avg_total_extracted': float,  # Average $ extracted
                'consistency_violation_rate': float,  # % of sims with consistency fails
                'pa_score': float,            # 0-100 composite PA sustainability score
            },
            'market_edge': {
                'sharpe': float,
                'sortino': float,
                'max_drawdown_pct': float,
                'profit_factor': float,
                'trades_per_day': float,
            },
            'v5_score': float,  # Final composite score (replaces optimization_score)
        }
    """
```

---

### Phase 2: Objective Function Inversion (1-2 hours)
**File:** `engine/src/main.py` — modify the scoring pipeline

#### 2.1 New scoring pipeline in main loop

Replace the current scoring at lines ~1810-1900 of `main.py`:

**Current flow (lines 1810-1900):**
```
trades → evaluate_strategy_for_apex_v310() → apex_potential_score
      → calculate_all_phase_scores() → phase1/2/3_score
      → calculate_optimization_target() → optimization_score (with DSR, phase gating)
      → optimization_score feeds into bandit + BO
```

**New flow:**
```
trades → calculate_market_edge(trades) → sharpe, sortino, max_dd, pf
      → evaluate_strategy_v5(trades, instrument) → eval pass/fail, pa_score
      → v5_score = market_edge_score * apex_filter * pa_multiplier
      → v5_score feeds into bandit + BO
```

**v5_score formula:**
```python
def calculate_v5_score(market_edge: dict, eval_result: dict, pa_result: dict) -> float:
    """
    Ralph 5.0 composite score.

    Components:
    1. Market edge (60% weight) — Sharpe-based, what the strategy earns
    2. PA sustainability (30% weight) — survival rate + payout extraction
    3. Eval ease (10% weight) — small bonus for easy eval pass

    Multiplied by:
    - Apex filter: 0.0 if strategy can't pass eval at all, 1.0 if it can
    - DSR confidence: same as before
    """
    # Market edge score (0-100)
    sharpe = market_edge.get('sharpe', 0)
    sortino = market_edge.get('sortino', 0)
    pf = market_edge.get('profit_factor', 0)

    # Sharpe-based: 2.0 Sharpe = ~80 score, 3.0+ = ~100
    edge_score = min(100, max(0, sharpe * 40))
    # Sortino bonus (rewards asymmetric returns)
    edge_score += min(10, max(0, (sortino - sharpe) * 10))
    # PF bonus
    edge_score += min(10, max(0, (pf - 1.5) * 10))
    edge_score = min(100, edge_score)

    # PA sustainability score (0-100) — from PA simulation
    pa_score = pa_result.get('pa_score', 0)

    # Eval ease score (0-100) — bonus for high eval pass rate
    eval_pass_rate = eval_result.get('pass_rate_90d', 0)
    eval_score = eval_pass_rate * 100

    # Weighted composite
    raw_score = (edge_score * 0.60) + (pa_score * 0.30) + (eval_score * 0.10)

    # Apex filter — must pass eval at minimum
    apex_filter = 1.0 if eval_result.get('passes_eval', False) else 0.0

    return raw_score * apex_filter
```

#### 2.2 Update bandit success criteria

**Current (lines 2020-2027 of main.py):**
```python
p1_viable = p1_pr >= 0.70
p2_viable = p2_pr >= 0.30
p3_viable = p3_pr >= 0.30
bandit_success = p1_viable or p2_viable or p3_viable
```

**New:**
```python
# A "success" for the bandit is a strategy with market edge AND Apex viability
bandit_success = (
    market_edge['sharpe'] >= 1.5  # Has real market edge
    and eval_result['passes_eval']  # Can pass Apex eval
    and pa_result['survival_rate_90d'] >= 0.30  # Has PA sustainability potential
)
```

#### 2.3 Update winner criteria

**Current (lines 2059-2078 of main.py):**
```python
p1_viable = p1_pr >= 0.70
p2_viable = p2_pr >= 0.30
p3_viable = p3_pr >= 0.30
is_apex_viable = p1_viable or p2_viable or p3_viable
```

**New:**
```python
is_winner = (
    passed  # Basic backtest quality gates (Sharpe, PF, min trades)
    and eval_result['passes_eval']  # Must pass Apex eval
    and pa_result['survival_rate_90d'] >= 0.40  # PA survival
    and pa_result['avg_payout_cycles'] >= 1.0  # Must extract at least 1 payout
    and market_edge['sharpe'] >= 1.5  # Real market edge
)
```

#### 2.4 Update what gets stored in `runs` table

Add new columns or repurpose existing ones:

| Column | Current Use | New Use |
|--------|------------|---------|
| `optimization_score` | Phase-weighted Apex score | `v5_score` composite |
| `apex_potential_score` | Sum of phase scores (0-300) | PA sustainability score (0-100) |
| `phase1_score` | Sprint score (0-100) | Eval pass rate × 100 |
| `phase2_score` | PA Builder score (0-100) | PA survival rate × 100 |
| `phase3_score` | Income score (0-100) | PA avg payout cycles × 10 |
| `apex_phase1_pr90` | Phase 1 pass rate | Eval pass rate (same concept) |
| `apex_phase2_pr90` | Phase 2 pass rate | PA 90-day survival rate |
| `apex_phase3_pr365` | Phase 3 pass rate | PA 365-day survival rate |
| `apex_best_phase` | 1, 2, or 3 | Repurpose: account_size evaluated (100000) |
| `apex_best_pr` | Best phase pass rate | Eval pass rate |
| `apex_phase2_consistency_margin` | Phase 2 consistency buffer | PA consistency violation rate |
| `apex_phase3_mini_cycles` | Phase 3 mini-cycles | PA payout cycles completed |

**No schema migration needed** — we reuse existing columns with new semantic meaning. The `rule_version` on `winners` distinguishes old vs new interpretation.

#### 2.5 Update config.py

```python
# Remove (or deprecate):
ralph_phase1_weight  # No longer 3-phase
ralph_phase2_weight
ralph_phase3_weight
ralph_phase_gate_threshold
ralph_consistency_penalty_enabled

# Add:
ralph_apex_account_size: int = Field(default=100000, description="Target Apex account size")
ralph_apex_drawdown_type: str = Field(default='eod', description="Drawdown type: 'intraday' or 'eod'")
ralph_v5_edge_weight: float = Field(default=0.60, description="Market edge weight in v5 score")
ralph_v5_pa_weight: float = Field(default=0.30, description="PA sustainability weight in v5 score")
ralph_v5_eval_weight: float = Field(default=0.10, description="Eval ease weight in v5 score")
ralph_pa_sim_days: int = Field(default=180, description="Days to simulate PA sustainability")
ralph_min_pa_survival: float = Field(default=0.40, description="Min PA 90-day survival rate for winners")
ralph_min_pa_payouts: float = Field(default=1.0, description="Min avg payout cycles for winners")
```

---

### Phase 3: Learning Algorithm Adjustments (30 minutes)
**Files:** `engine/src/learning/bandit.py`, `engine/src/learning/bayesian.py`

#### 3.1 Bandit (Thompson Sampling)

**No code changes needed.** The bandit's `update()` method takes a boolean `success`. We just change what "success" means (Phase 2.2 above). The alpha/beta parameters get epoched in the DB prep phase.

#### 3.2 Bayesian Optimizer

**Minimal changes:** The BO's `record()` method takes `(params, score)`. We just pass the new `v5_score` instead of `optimization_score`. The parameter bounds stay the same. The GP model will refit from the epoched (zeroed) state.

One change needed: the optimizer may need to handle the new score range. Currently optimization_score is roughly 0-100. The v5_score should also be 0-100 for compatibility.

#### 3.3 Walk-Forward Validation

**No changes needed.** WFV validates out-of-sample profit factor, which is market-edge-based and independent of Apex scoring.

#### 3.4 DSR (Deflated Sharpe Ratio)

**No changes needed.** DSR operates on Sharpe ratios, which are market-based.

#### 3.5 Refinement pipeline

**Update refinement scoring:** The refinement grid in `engine/src/learning/refinement.py` uses `apex_potential_score` to rank refined candidates. Change to use `v5_score` instead.

```python
# In refinement.py, where it scores refined candidates:
# Current: score = evaluate_strategy_for_apex_v310(...)['potential_score']
# New: score = evaluate_strategy_v5(...)['v5_score']
```

---

### Phase 4: Instrument and Strategy Cleanup (15 minutes)

#### 4.1 Flag suspended metals

In `engine/src/main.py`, when loading instruments, skip inactive ones:

```python
# Current instrument loading (somewhere in __init__ or setup):
instruments = self.load_instruments()

# Add filter:
instruments = [i for i in instruments if i.get('active', True)]
```

Verify this is already handled — if `active=false` instruments are already filtered, just the DB update in Phase 0.4 is sufficient.

#### 4.2 Remove metals from contract size config

In `engine/src/config.py`, remove GC.v.0 from `HAS_MINI_INSTRUMENTS`:

```python
HAS_MINI_INSTRUMENTS = {
    "ES.v.0", "NQ.v.0", "YM.v.0", "RTY.v.0",
    "CL.v.0", "NG.v.0",
    # Removed: "GC.v.0" — suspended on Apex
}
```

#### 4.3 Remove metals from INSTRUMENT_CONFIG in apex.py

Remove GC, MGC, SI, SIL, HG, PL entries from `ApexPhaseSimulator.INSTRUMENT_CONFIG` (or the new equivalent). These instruments can't be traded on Apex.

---

### Phase 5: Integration and Testing (1-2 hours)

#### 5.1 Unit tests for new simulator

Create `engine/tests/test_apex_v5.py`:

```python
# Test cases:
# 1. Eval intraday: strategy that hits $6K target on 100K → PASS
# 2. Eval intraday: strategy that breaches $3K drawdown → FAIL
# 3. Eval EOD: strategy with intraday drawdown > $3K but recovers by close → PASS
# 4. Eval EOD: strategy with DLL breach → session pause, not failure
# 5. PA survival: strategy survives 90 days with 2 payout cycles → score > 0
# 6. PA safety net: strategy drops below $103,100 → FAIL
# 7. PA consistency: single day > 50% of profit → consistency violation
# 8. PA scaling: strategy starts with 3 contracts, unlocks 6 after buffer
# 9. Contract size enforcement: strategy needs 8 contracts, PA allows 6
# 10. v5_score: strategy with high Sharpe but fails eval → score = 0
# 11. v5_score: strategy with low Sharpe but passes eval → low score
# 12. v5_score: strategy with high Sharpe AND good PA → high score
```

#### 5.2 Integration test with real data

Run the full discovery loop for ~50-100 iterations on a single strategy-instrument pair and verify:
- New scoring produces reasonable v5_scores
- Bandit updates work with new success criteria
- BO suggests parameters and records scores correctly
- Winners are saved with `rule_version = 'v4.0'`

#### 5.3 Smoke test the scoring on known strategies

Take 3-5 existing winners from the `winners` table. Re-run their backtest with the same parameters. Score them under both old and new systems. Verify the relative ordering makes sense.

---

## Files Changed Summary

| File | Change Type | Scope |
|------|------------|-------|
| `engine/src/core/apex.py` | **Full rewrite** | New simulator class, Numba kernels, scoring |
| `engine/src/main.py` | **Major modify** | Scoring pipeline (~lines 1810-1920), bandit criteria (~2020-2040), winner criteria (~2060-2080) |
| `engine/src/config.py` | **Modify** | New settings, remove phase weights, update instrument sets |
| `engine/src/learning/refinement.py` | **Minor modify** | Use v5_score instead of apex_potential_score |
| `engine/tests/test_apex_v5.py` | **New file** | Unit tests for new simulator |
| DB migration SQL | **New** | Columns, data cleanup, epoch |

**Files NOT changed:**
- `engine/src/strategies/*.py` — all 15 strategies unchanged
- `engine/src/learning/bandit.py` — interface unchanged, just different inputs
- `engine/src/learning/bayesian.py` — interface unchanged, just different inputs
- `engine/src/learning/dsr.py` — Sharpe-based, independent of Apex
- `engine/src/learning/sensitivity.py` — parameter sensitivity, independent
- `engine/src/live/executor.py` — live trading path unchanged
- `engine/src/tradovate/*.py` — API layer unchanged
- `engine/src/coordinator.py` — worker management unchanged
- `api/src/index.ts` — API unchanged (dashboard updates can be later)
- `dashboard/` — display updates can be a follow-up

---

## Legacy Account Strategy

Jonathan has 4 active Apex PA accounts under legacy rules:

1. **Do NOT touch the live executor** — existing strategies continue running on legacy PAs
2. **Do NOT re-score legacy winners** — they work under old rules, leave them
3. **Tag legacy winners** with `rule_version = 'legacy'` so they're distinguishable
4. **New winners** get `rule_version = 'v4.0'`
5. When legacy accounts close out naturally, legacy winners become historical data

---

## Risk Mitigation

| Risk | Mitigation |
|------|-----------|
| New scoring produces degenerate results | Smoke test with known winners before full deploy |
| EOD Numba kernel has bugs | Unit test with known trade sequences, compare to manual calculation |
| PA simulation too slow (adds overhead per run) | Use same batch-Numba pattern as current. PA sim only runs on strategies that pass eval (early exit) |
| Apex changes rules again | Account config is now data-driven (dict), not hardcoded. Adding 5.0 rules = adding dict entry |
| Bandit converges too slowly after epoch | 0.1 multiplier keeps directional signal. If too slow, increase to 0.2 |
| Winners found under new scoring are worse in practice | WFV still validates OOS. PA survival simulation is conservative. Monitor first live results carefully. |

---

## Success Criteria

1. Engine discovers strategies scored by market edge + PA sustainability (not eval pass rate)
2. EOD drawdown simulation produces different (more lenient) results than intraday
3. PA simulation identifies strategies that survive 90+ days and extract 1+ payout
4. Suspended instruments excluded from discovery
5. Legacy winners and live executor continue operating unchanged
6. Database reduced from 20 GB to ~1 GB
7. First 5.0 winners found within first day of running (warm start from epoched data)

---

## Appendix: Key Constants Reference

```python
# Apex 4.0 Constants (100K account, EOD)
EVAL_PROFIT_TARGET = 6000.0
EVAL_TRAILING_DRAWDOWN = 3000.0
EVAL_MAX_CONTRACTS = 8
EVAL_DAILY_LOSS_LIMIT = 1500.0  # EOD only

PA_MAX_CONTRACTS = 6
PA_SCALING_START = 3  # Half of max
PA_SAFETY_NET_FLOOR = 103100.0  # 100K + 3K drawdown + $100
PA_CONSISTENCY_THRESHOLD = 0.50
PA_PAYOUT_QUALIFYING_DAYS = 5
PA_PAYOUT_MIN_DAY_PROFIT = 250.0
PA_PAYOUT_LADDER = [2000, 2500, 3000, 3000, 3500, 4000]  # 100K account
```

---

*This PRD was generated from research across 30+ sources and red team analysis by 8 specialized agents. See `memory/WORK/20260312-152900_apex-v4-engine-adaptation/PRD.md` for the full analysis trail.*
