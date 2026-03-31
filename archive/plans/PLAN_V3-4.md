# Ralph Trades V3.4 - Continuous Bayesian Scoring

**Branch:** `feature/v3.4-continuous-scoring`  
**Created:** 2026-01-23  
**Status:** IN PROGRESS

---

## Executive Summary

V3.4 transforms Ralph from a binary winner/loser system to a continuous Bayesian scoring model. Every strategy gets per-phase scores (0-100), and the optimizer continuously seeks higher scores rather than just passing arbitrary thresholds.

### Key Changes

1. **Per-Phase Scoring** - Each Apex phase (Sprint, PA Builder, Income) gets its own 0-100 score
2. **DSR as Confidence Multiplier** - Statistical rigor without hard rejection
3. **Persistent Learning** - Bayesian optimizer and regime detector state survives restarts
4. **Dynamic Leaderboards** - Ranked views instead of binary winners table
5. **Configurable Phase Weights** - User controls optimization priorities

---

## Implementation Roadmap

### Phase A: Learning Persistence (Priority 1)
Fix the critical gap where Bayesian optimizer loses state on restart.

| Step | Description | Status | Tests |
|------|-------------|--------|-------|
| A1 | Wire up optimizer state loading in `main.py` | [x] Complete | [ ] |
| A2 | Add periodic checkpoint saves (every N runs) | [x] Complete | [ ] |
| A3 | Save optimizer state on graceful shutdown | [x] Complete | [ ] |
| A4 | Train regime detector on startup from history | [ ] Pending | [ ] |
| A5 | Persist regime detector cluster centers | [ ] Pending | [ ] |

### Phase B: Scoring Infrastructure
Build the per-phase continuous scoring system.

| Step | Description | Status | Tests |
|------|-------------|--------|-------|
| B1 | Add phase score calculation functions to `apex.py` | [x] Complete | [ ] |
| B2 | Add DSR confidence multiplier function | [x] Complete | [ ] |
| B3 | Create database migration for new columns | [x] Complete | [ ] |
| B4 | Update main loop to calculate/store phase scores | [x] Complete | [ ] |
| B5 | Add phase weights configuration | [x] Complete | [ ] |

### Phase C: Leaderboard & API
Replace binary winners with dynamic rankings.

| Step | Description | Status | Tests |
|------|-------------|--------|-------|
| C1 | Create SQL views for per-phase leaderboards | [x] Complete | [ ] |
| C2 | Update API with new leaderboard endpoints | [ ] Pending | [ ] |
| C3 | Add weighted overall leaderboard view | [x] Complete | [ ] |

### Phase D: Dashboard Updates
Visualize the new scoring model.

| Step | Description | Status | Tests |
|------|-------------|--------|-------|
| D1 | Add phase tabs to leaderboard page | [ ] Pending | [ ] |
| D2 | Show phase scores in run details | [ ] Pending | [ ] |
| D3 | Add phase weight configuration UI | [ ] Pending | [ ] |

### Phase E: Robustness Fixes
Address remaining issues from Red Team analysis.

| Step | Description | Status | Tests |
|------|-------------|--------|-------|
| E1 | Fix jitter logic to reject fragile strategies | [ ] Pending | [ ] |
| E2 | Add consistency margin calculation to Apex sim | [ ] Pending | [ ] |

---

## Detailed Specifications

### Per-Phase Scoring Formulas

#### Phase 1: Sprint Score (0-100)
Optimizes for: Fast achievement of $3,000 target

```python
def calculate_phase1_score(apex_result: dict) -> float:
    pr90 = apex_result["phase1"]["pr90"]  # 0.0 to 1.0
    avg_days = apex_result["phase1"]["avg_days"]
    
    # Speed bonus: fewer days = higher score (max +20)
    speed_bonus = max(0, min(20, (30 - avg_days)))
    
    # Core score from pass rate (0-80)
    base_score = pr90 * 80
    
    return base_score + speed_bonus
```

#### Phase 2: PA Builder Score (0-100)
Optimizes for: Consistent profit accumulation with 30% rule compliance

```python
def calculate_phase2_score(apex_result: dict) -> float:
    pr90 = apex_result["phase2"]["pr90"]
    avg_days = apex_result["phase2"]["avg_days"]
    consistency_margin = apex_result["phase2"].get("consistency_margin", 0)
    
    base_score = pr90 * 70
    consistency_bonus = min(20, consistency_margin * 100)
    efficiency_bonus = max(0, min(10, (30 - avg_days) / 3))
    
    return base_score + consistency_bonus + efficiency_bonus
```

#### Phase 3: Income Score (0-100)
Optimizes for: Sustainable $800 mini-cycle completion over 365 days

```python
def calculate_phase3_score(apex_result: dict) -> float:
    pr365 = apex_result["phase3"]["pr365"]
    mini_cycles = apex_result["phase3"].get("mini_cycles_completed", 0)
    consistency_margin = apex_result["phase3"].get("consistency_margin", 0)
    
    base_score = pr365 * 60
    cycle_bonus = min(30, mini_cycles * 3)
    consistency_bonus = min(10, consistency_margin * 50)
    
    return base_score + cycle_bonus + consistency_bonus
```

### DSR Confidence Multiplier

Instead of rejecting strategies, DSR adjusts confidence:

```python
def apply_dsr_confidence(raw_score: float, n_trials: int, observed_sharpe: float) -> float:
    dsr_result = deflated_sharpe_ratio(
        observed_sharpe=observed_sharpe,
        n_trials=n_trials
    )
    
    # Floor at 0.3 so strategies aren't completely zeroed
    confidence = max(0.3, dsr_result.probability_of_skill)
    
    return raw_score * confidence
```

### Weighted Optimization Target

```python
@dataclass
class PhaseWeights:
    phase1: float = 0.33
    phase2: float = 0.33
    phase3: float = 0.34

def calculate_optimization_target(
    phase_scores: dict[str, float],
    weights: PhaseWeights,
    n_trials: int,
    observed_sharpe: float
) -> float:
    raw_combined = (
        phase_scores["phase1"] * weights.phase1 +
        phase_scores["phase2"] * weights.phase2 +
        phase_scores["phase3"] * weights.phase3
    )
    
    return apply_dsr_confidence(raw_combined, n_trials, observed_sharpe)
```

### Database Schema Changes

```sql
-- Migration: V3.4 Continuous Scoring
ALTER TABLE runs ADD COLUMN phase1_score DOUBLE PRECISION;
ALTER TABLE runs ADD COLUMN phase2_score DOUBLE PRECISION;
ALTER TABLE runs ADD COLUMN phase3_score DOUBLE PRECISION;
ALTER TABLE runs ADD COLUMN optimization_score DOUBLE PRECISION;
ALTER TABLE runs ADD COLUMN dsr_confidence DOUBLE PRECISION;
ALTER TABLE runs ADD COLUMN phase_weights JSONB;

-- Add consistency margin tracking to Apex results
ALTER TABLE runs ADD COLUMN apex_phase2_consistency_margin DOUBLE PRECISION;
ALTER TABLE runs ADD COLUMN apex_phase3_consistency_margin DOUBLE PRECISION;
ALTER TABLE runs ADD COLUMN apex_phase3_mini_cycles DOUBLE PRECISION;

-- Create index for leaderboard queries
CREATE INDEX idx_runs_phase1_score ON runs(phase1_score DESC NULLS LAST);
CREATE INDEX idx_runs_phase2_score ON runs(phase2_score DESC NULLS LAST);
CREATE INDEX idx_runs_phase3_score ON runs(phase3_score DESC NULLS LAST);
CREATE INDEX idx_runs_optimization_score ON runs(optimization_score DESC NULLS LAST);
```

### Leaderboard Views

```sql
-- Phase 1 Leaderboard
CREATE VIEW phase1_leaderboard AS
SELECT 
    r.id,
    r.strategy_type_id,
    r.instrument_id,
    r.parameters,
    r.phase1_score,
    r.sharpe_ratio,
    r.net_profit,
    r.apex_phase1_pr90,
    r.apex_phase1_avg_days,
    RANK() OVER (PARTITION BY r.instrument_id ORDER BY r.phase1_score DESC) as instrument_rank,
    RANK() OVER (ORDER BY r.phase1_score DESC) as global_rank
FROM runs r
WHERE r.phase1_score IS NOT NULL
  AND r.phase1_score > 0;

-- Phase 2 Leaderboard  
CREATE VIEW phase2_leaderboard AS
SELECT 
    r.id,
    r.strategy_type_id,
    r.instrument_id,
    r.parameters,
    r.phase2_score,
    r.sharpe_ratio,
    r.net_profit,
    r.apex_phase2_pr90,
    r.apex_phase2_avg_days,
    r.apex_phase2_consistency_margin,
    RANK() OVER (PARTITION BY r.instrument_id ORDER BY r.phase2_score DESC) as instrument_rank,
    RANK() OVER (ORDER BY r.phase2_score DESC) as global_rank
FROM runs r
WHERE r.phase2_score IS NOT NULL
  AND r.phase2_score > 0;

-- Phase 3 Leaderboard
CREATE VIEW phase3_leaderboard AS
SELECT 
    r.id,
    r.strategy_type_id,
    r.instrument_id,
    r.parameters,
    r.phase3_score,
    r.sharpe_ratio,
    r.net_profit,
    r.apex_phase3_pr365,
    r.apex_phase3_avg_days,
    r.apex_phase3_mini_cycles,
    RANK() OVER (PARTITION BY r.instrument_id ORDER BY r.phase3_score DESC) as instrument_rank,
    RANK() OVER (ORDER BY r.phase3_score DESC) as global_rank
FROM runs r
WHERE r.phase3_score IS NOT NULL
  AND r.phase3_score > 0;

-- Overall Leaderboard (weighted)
CREATE VIEW overall_leaderboard AS
SELECT 
    r.id,
    r.strategy_type_id,
    r.instrument_id,
    r.parameters,
    r.phase1_score,
    r.phase2_score,
    r.phase3_score,
    r.optimization_score,
    r.dsr_confidence,
    r.sharpe_ratio,
    r.net_profit,
    RANK() OVER (ORDER BY r.optimization_score DESC) as overall_rank
FROM runs r
WHERE r.optimization_score IS NOT NULL
  AND r.optimization_score > 0;
```

---

## Testing Strategy

### Unit Tests (per step)

Each implementation step must have corresponding tests:

1. **Scoring functions** - Test edge cases (0 pass rate, perfect pass rate, edge values)
2. **DSR confidence** - Test multiplier bounds (never below 0.3, never above 1.0)
3. **Optimizer persistence** - Test save/load round-trip
4. **Regime persistence** - Test cluster center save/load
5. **Leaderboard views** - Test ranking logic with sample data

### Integration Tests

1. **Full loop test** - Run engine for 10 iterations, verify scores calculated and stored
2. **Restart persistence** - Run, stop, restart, verify optimizer state preserved
3. **API tests** - Verify new endpoints return correct data

### Validation Criteria

Before merging to main:

- [ ] All unit tests pass
- [ ] All integration tests pass
- [ ] Engine runs for 1 hour without errors
- [ ] Dashboard displays new phase scores correctly
- [ ] Optimizer state persists across restart (verified manually)
- [ ] Phase scores are within expected 0-100 range

---

## File Change Summary

| File | Changes |
|------|---------|
| `engine/src/core/apex.py` | Add phase score functions, consistency margin calc |
| `engine/src/learning/dsr.py` | Add `apply_dsr_confidence()` function |
| `engine/src/learning/bayesian.py` | No changes (persistence already implemented) |
| `engine/src/learning/regime.py` | Add save/load for cluster centers |
| `engine/src/main.py` | Wire up persistence, calculate phase scores |
| `engine/src/database/models.py` | Add new columns to Run model |
| `engine/src/config.py` | Add phase weights configuration |
| `scripts/migrate_v3_4.sql` | Database migration script |
| `api/src/index.ts` | Add leaderboard endpoints |
| `dashboard/src/app/apex/page.tsx` | Add phase tabs |
| `engine/tests/test_scoring.py` | New test file for scoring |
| `engine/tests/test_persistence.py` | New test file for persistence |

---

## Progress Log

### 2026-01-23

- [x] Created feature branch `feature/v3.4-continuous-scoring`
- [x] Created this plan document
- [ ] Starting Phase A: Learning Persistence

---

## Rollback Plan

If issues arise:

1. Switch back to main branch: `git checkout main`
2. No database changes until Phase B3, so DB is safe
3. After B3, rollback SQL available in `scripts/rollback_v3_4.sql`

---

## Success Metrics

| Metric | Current (V3.3) | Target (V3.4) |
|--------|----------------|---------------|
| Learning persists across restart | Partial (bandit only) | Full (bandit + optimizer + regime) |
| Scoring granularity | Binary (pass/fail) | Continuous (0-100 per phase) |
| Strategies with useful scores | ~200 winners | All runs (~4,500+) |
| Optimizer convergence visible | No | Yes (dashboard metric) |

---

**Next Step:** Begin Phase A1 - Wire up optimizer state loading
