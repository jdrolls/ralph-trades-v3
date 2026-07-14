# Ralph Trades V3.4.1 - Winner Refinement Phase

**Branch:** `feature/v3.4.1-refinement-phase`  
**Created:** 2026-01-24  
**Status:** PLANNING - Awaiting Approval

---

## Executive Summary

V3.4.1 introduces a **two-phase optimization model**: sparse Discovery grids followed by dense Refinement around winners. This addresses the insight that market microstructure creates non-linear parameter sensitivity (e.g., tp=65 can beat both tp=50 and tp=100 due to stop clusters and institutional levels).

### The Problem

Current system tests ~80 parameter combinations per strategy/instrument/regime. While Bayesian optimization interpolates between grid points, it cannot discover local optima that fall between sparse grid values. A strategy might show promise at tp=100 but the actual optimum at tp=67 is never tested.

### The Solution

1. **Discovery Phase** (Current) - Sparse grid finds promising strategy/instrument/regime combinations
2. **Refinement Phase** (New) - Dense local search around winners finds true optima
3. **Sensitivity Tracking** - Learn parameter sensitivity gradients for meta-knowledge

### Key Changes

1. **RefinementOptimizer** - New class for dense local search with ±30% parameter sweeps
2. **Winner Refinement Trigger** - Automatically refine winners scoring above threshold
3. **Refinement Presets** - Dense parameter grids for each strategy type
4. **Sensitivity Metrics** - Track and store parameter sensitivity for meta-learning
5. **Extended Parameter Ranges** - Expand schema bounds for future exploration

---

## Combinatorial Analysis (Why This Matters)

### Current State

| Strategy | Grid Points | Combinations | Coverage |
|----------|-------------|--------------|----------|
| ORB | 4×3×3 | 36 | Sparse |
| Trend | 2×2×2×2 | 16 | Sparse |
| MR | 2×1×2×2 | 8 | Sparse |
| Donchian | 2×2×2 | 8 | Sparse |
| VA | 3×2×2 | 12 | Sparse |
| **Total per instrument-regime** | | **80** | |

**Full current space:** 80 × 17 instruments × 4 regimes = **5,440 backtests**

### Post-V3.4.1 State (Per Winner Refinement)

| Strategy | Refinement Points | Combinations | Depth |
|----------|-------------------|--------------|-------|
| ORB | 9×8×7 | 504 | Dense ±30% |
| Trend | 5×7×5×5 | 875 | Dense ±30% |
| MR | 5×5×5×5 | 625 | Dense ±30% |
| Donchian | 7×5×5 | 175 | Dense ±30% |
| VA | 7×5×5 | 175 | Dense ±30% |

**Per winner refinement:** ~200-875 additional backtests
**Expected benefit:** Find 10-20% improvement over discovery optimum

---

## Implementation Roadmap

### Phase A: Refinement Infrastructure (Priority 1)

| Step | Description | Estimate | Status |
|------|-------------|----------|--------|
| A1 | Create `RefinementOptimizer` class in `engine/src/learning/` | 2h | [ ] Pending |
| A2 | Add refinement presets to `strategy_presets_v2.json` | 1h | [ ] Pending |
| A3 | Add `refinement_parent_id` column to `runs` table | 30m | [ ] Pending |
| A4 | Create sensitivity metrics calculation in `engine/src/learning/sensitivity.py` | 1h | [ ] Pending |

### Phase B: Engine Integration (Priority 2)

| Step | Description | Estimate | Status |
|------|-------------|----------|--------|
| B1 | Add refinement trigger logic to main loop | 1h | [ ] Pending |
| B2 | Create `RefineWinner` endpoint in API | 30m | [ ] Pending |
| B3 | Store sensitivity metrics in database | 30m | [ ] Pending |
| B4 | Add refinement status tracking to Winner model | 30m | [ ] Pending |

### Phase C: Extended Parameters (Priority 3)

| Step | Description | Estimate | Status |
|------|-------------|----------|--------|
| C1 | Expand parameter schema bounds in `seed_strategies.py` | 30m | [ ] Pending |
| C2 | Add session variants (start_hour) to FastPass_v2 | 30m | [ ] Pending |
| C3 | Update Bayesian optimizer to handle wider ranges | 30m | [ ] Pending |

### Phase D: Dashboard & Visibility (Priority 4)

| Step | Description | Estimate | Status |
|------|-------------|----------|--------|
| D1 | Add "Refine" button to Winners page | 1h | [ ] Pending |
| D2 | Show refinement children in Winner detail | 30m | [ ] Pending |
| D3 | Visualize sensitivity curves | 1h | [ ] Pending |

### Phase E: Documentation Cleanup (Priority 5)

| Step | Description | Estimate | Status |
|------|-------------|----------|--------|
| E1 | Update PROJECT_OVERVIEW.md with refinement phase | 30m | [ ] Pending |
| E2 | Archive obsolete UPDATE_REPORT files | 15m | [ ] Pending |
| E3 | Update QUICKSTART.md with new workflow | 15m | [ ] Pending |
| E4 | Create REFINEMENT.md detailed documentation | 30m | [ ] Pending |
| E5 | Update V4_ROADMAP.md to reflect completed items | 15m | [ ] Pending |

**Total Estimated Time:** ~12 hours

---

## Detailed Specifications

### A1: RefinementOptimizer Class

```python
# engine/src/learning/refinement.py

from dataclasses import dataclass
from typing import Optional
import numpy as np

@dataclass
class RefinementResult:
    """Result of a refinement sweep."""
    original_score: float
    best_refined_score: float
    improvement_pct: float
    best_params: dict
    sensitivity: dict[str, float]  # param_name -> sensitivity score
    all_results: list[dict]  # Full sweep results for analysis
    

class RefinementOptimizer:
    """
    Dense local search optimizer for winner refinement.
    
    Unlike Bayesian optimization which explores globally,
    this does an exhaustive grid search in a ±30% neighborhood
    around a known-good parameter set.
    """
    
    # Default refinement range (percentage of original value)
    DEFAULT_RANGE_PCT = 0.30
    
    # Number of points per parameter dimension
    DEFAULT_RESOLUTION = 7
    
    def __init__(
        self,
        base_params: dict,
        parameter_schema: dict,
        range_pct: float = DEFAULT_RANGE_PCT,
        resolution: int = DEFAULT_RESOLUTION,
    ):
        self.base_params = base_params
        self.parameter_schema = parameter_schema
        self.range_pct = range_pct
        self.resolution = resolution
        
    def generate_grid(self) -> list[dict]:
        """
        Generate a dense grid of parameter combinations
        centered on base_params with ±range_pct variation.
        
        Returns:
            List of parameter dictionaries to test
        """
        grids = {}
        
        for param_name, value in self.base_params.items():
            schema = self.parameter_schema.get(param_name, {})
            param_type = schema.get("type", "int")
            
            if param_type in ("int", "float") and isinstance(value, (int, float)):
                # Skip if value is 0 (can't compute percentage)
                if value == 0:
                    grids[param_name] = [value]
                    continue
                    
                # Calculate range
                low = value * (1 - self.range_pct)
                high = value * (1 + self.range_pct)
                
                # Respect schema bounds
                if "min" in schema:
                    low = max(low, schema["min"])
                if "max" in schema:
                    high = min(high, schema["max"])
                
                # Generate points
                if param_type == "int":
                    points = np.linspace(low, high, self.resolution)
                    grids[param_name] = [int(round(p)) for p in points]
                    # Remove duplicates while preserving order
                    grids[param_name] = list(dict.fromkeys(grids[param_name]))
                else:
                    grids[param_name] = np.linspace(low, high, self.resolution).tolist()
            else:
                # Non-numeric params stay fixed
                grids[param_name] = [value]
        
        # Generate all combinations
        import itertools
        param_names = list(grids.keys())
        all_values = [grids[name] for name in param_names]
        
        combinations = []
        for combo in itertools.product(*all_values):
            combinations.append(dict(zip(param_names, combo)))
            
        return combinations
    
    def calculate_sensitivity(
        self, 
        results: list[dict]
    ) -> dict[str, float]:
        """
        Calculate parameter sensitivity from refinement results.
        
        Sensitivity = (max_score - min_score) / mean_score
        when varying that parameter while holding others at base.
        
        Higher sensitivity = more fragile to parameter changes.
        Lower sensitivity = more robust.
        """
        sensitivities = {}
        
        for param_name in self.base_params.keys():
            # Filter results to those where only this param varies
            # (others at base values)
            relevant = []
            for r in results:
                params = r["params"]
                other_params_match = all(
                    params.get(k) == self.base_params.get(k)
                    for k in self.base_params.keys()
                    if k != param_name
                )
                if other_params_match:
                    relevant.append(r)
            
            if len(relevant) < 2:
                sensitivities[param_name] = 0.0
                continue
                
            scores = [r["score"] for r in relevant]
            mean_score = np.mean(scores)
            
            if mean_score == 0:
                sensitivities[param_name] = 0.0
            else:
                sensitivities[param_name] = (max(scores) - min(scores)) / mean_score
                
        return sensitivities

    def analyze_results(
        self,
        results: list[dict],
        original_score: float
    ) -> RefinementResult:
        """
        Analyze refinement sweep results.
        
        Args:
            results: List of {"params": dict, "score": float}
            original_score: Score of the original winner
            
        Returns:
            RefinementResult with analysis
        """
        if not results:
            return RefinementResult(
                original_score=original_score,
                best_refined_score=original_score,
                improvement_pct=0.0,
                best_params=self.base_params,
                sensitivity={},
                all_results=[]
            )
            
        best = max(results, key=lambda r: r["score"])
        best_score = best["score"]
        
        improvement = 0.0
        if original_score > 0:
            improvement = (best_score - original_score) / original_score * 100
            
        sensitivity = self.calculate_sensitivity(results)
        
        return RefinementResult(
            original_score=original_score,
            best_refined_score=best_score,
            improvement_pct=improvement,
            best_params=best["params"],
            sensitivity=sensitivity,
            all_results=results
        )
```

### A2: Refinement Presets

Add to `strategy_presets_v2.json`:

```json
{
    "Refine_ORB": {
        "description": "Dense refinement grid for ORB winners. Run after discovery.",
        "mode": "refinement",
        "orb": {
            "orb_min": [1, 3, 5, 7, 10, 15, 20, 25, 30],
            "tp_ticks": [50, 65, 80, 100, 125, 150, 175, 200],
            "sl_ticks": [100, 150, 200, 250, 300, 350, 400]
        }
    },
    "Refine_Trend": {
        "description": "Dense refinement grid for Trend winners.",
        "mode": "refinement",
        "trend": {
            "fast": [5, 9, 13, 17, 21],
            "slow": [30, 50, 75, 100, 150, 200, 250],
            "tp_ticks": [100, 150, 200, 300, 400],
            "sl_ticks": [100, 150, 200, 300, 400]
        }
    },
    "Refine_MR": {
        "description": "Dense refinement grid for Mean Reversion winners.",
        "mode": "refinement",
        "mr": {
            "window": [10, 14, 18, 21, 25],
            "dev": [1.5, 1.75, 2.0, 2.25, 2.5],
            "tp_ticks": [50, 80, 100, 130, 160],
            "sl_ticks": [100, 160, 200, 260, 320]
        }
    },
    "Refine_Donchian": {
        "description": "Dense refinement grid for Donchian winners.",
        "mode": "refinement",
        "donchian": {
            "window": [10, 15, 20, 30, 40, 50, 75],
            "tp_ticks": [100, 150, 200, 300, 400],
            "sl_ticks": [100, 150, 200, 300, 400]
        }
    },
    "Refine_VA": {
        "description": "Dense refinement grid for Value Area winners.",
        "mode": "refinement",
        "va": {
            "dist_ticks": [30, 50, 75, 100, 125, 150, 175],
            "tp_ticks": [20, 30, 40, 60, 80],
            "sl_ticks": [40, 60, 80, 120, 160]
        }
    }
}
```

### A3: Database Migration

```sql
-- Migration: V3.4.1 Winner Refinement
-- File: scripts/migrate_v3_4_1.sql

-- Track refinement relationships
ALTER TABLE runs ADD COLUMN refinement_parent_id UUID REFERENCES runs(id);
ALTER TABLE runs ADD COLUMN is_refinement BOOLEAN DEFAULT FALSE;

-- Store sensitivity metrics on winners
ALTER TABLE winners ADD COLUMN sensitivity_scores JSONB;
ALTER TABLE winners ADD COLUMN refinement_status VARCHAR(20) DEFAULT 'pending';
-- Values: pending, in_progress, completed, skipped

-- Track best refined version
ALTER TABLE winners ADD COLUMN refined_run_id UUID REFERENCES runs(id);
ALTER TABLE winners ADD COLUMN refined_improvement_pct DOUBLE PRECISION;

-- Index for finding refinement runs
CREATE INDEX idx_runs_refinement_parent ON runs(refinement_parent_id) 
    WHERE refinement_parent_id IS NOT NULL;

-- Index for refinement status queries
CREATE INDEX idx_winners_refinement_status ON winners(refinement_status);
```

### A4: Sensitivity Metrics Module

```python
# engine/src/learning/sensitivity.py

from dataclasses import dataclass
from typing import Optional
import numpy as np
import structlog

log = structlog.get_logger()


@dataclass
class SensitivityProfile:
    """
    Parameter sensitivity profile for a strategy.
    
    Low sensitivity = robust, works across parameter ranges
    High sensitivity = fragile, only works at specific values
    """
    param_sensitivities: dict[str, float]
    overall_robustness: float  # 0-1, higher = more robust
    critical_params: list[str]  # Parameters with sensitivity > threshold
    
    
def calculate_robustness_score(sensitivities: dict[str, float]) -> float:
    """
    Calculate overall robustness from parameter sensitivities.
    
    Robustness = 1 / (1 + avg_sensitivity)
    
    Returns:
        Score from 0-1 where 1 = perfectly robust
    """
    if not sensitivities:
        return 1.0
        
    avg_sensitivity = np.mean(list(sensitivities.values()))
    return 1.0 / (1.0 + avg_sensitivity)


def identify_critical_params(
    sensitivities: dict[str, float],
    threshold: float = 0.5
) -> list[str]:
    """
    Identify parameters with high sensitivity (fragile).
    
    These parameters require careful tuning and may indicate
    overfitting risk.
    """
    return [
        param for param, sens in sensitivities.items()
        if sens > threshold
    ]


def compare_sensitivity_profiles(
    profile_a: SensitivityProfile,
    profile_b: SensitivityProfile
) -> dict:
    """
    Compare two sensitivity profiles to understand
    which strategy variant is more robust.
    """
    return {
        "robustness_diff": profile_a.overall_robustness - profile_b.overall_robustness,
        "more_robust": "a" if profile_a.overall_robustness > profile_b.overall_robustness else "b",
        "param_diffs": {
            param: profile_a.param_sensitivities.get(param, 0) - profile_b.param_sensitivities.get(param, 0)
            for param in set(profile_a.param_sensitivities.keys()) | set(profile_b.param_sensitivities.keys())
        }
    }
```

### B1: Main Loop Refinement Integration

Add to `engine/src/main.py`:

```python
# After saving a winner (line ~1242), add refinement trigger:

# 12b. Trigger refinement for high-scoring winners
REFINEMENT_THRESHOLD = 60.0  # optimization_score threshold

if passed and result.get("optimization_score", 0) >= REFINEMENT_THRESHOLD:
    # Queue for refinement (async background task)
    self.queue_refinement(
        run_id=run_id,
        strategy_type=strategy_type,
        instrument=instrument,
        params=params,
        base_score=result.get("optimization_score", 0)
    )

# New method in RalphEngine class:
def queue_refinement(
    self,
    run_id: str,
    strategy_type: dict,
    instrument: dict,
    params: dict,
    base_score: float
):
    """
    Queue a winner for refinement.
    
    For now, we just mark it as pending. A separate refinement loop
    (or manual trigger) will process the queue.
    """
    with get_db() as db:
        winner = db.query(Winner).filter(Winner.run_id == run_id).first()
        if winner:
            winner.refinement_status = "pending"
            db.commit()
            
    log.info(
        "refinement_queued",
        run_id=run_id,
        strategy=strategy_type["id"],
        instrument=instrument["id"],
        base_score=base_score
    )
```

### C1: Extended Parameter Schemas

Update `scripts/seed_strategies.py` parameter bounds:

```python
STRATEGY_TYPES = {
    "orb": {
        "name": "Opening Range Breakout",
        "description": "Trade breakouts from the opening range high/low",
        "category": "breakout",
        "parameter_schema": {
            "orb_min": {
                "type": "int",
                "min": 1,
                "max": 180,  # Extended from 120
                "description": "Opening range duration in minutes",
            },
            "start_hour": {
                "type": "int",
                "min": 0,
                "max": 23,
                "default": 9,
                "description": "Session start hour (ET)",
            },
            "tp_ticks": {
                "type": "int",
                "min": 0,
                "max": 3000,  # Extended from 2000
                "description": "Take profit in ticks (0 = exit on close)",
            },
            "sl_ticks": {
                "type": "int",
                "min": 0,
                "max": 3000,  # Extended from 2000
                "description": "Stop loss in ticks (0 = exit on close)",
            },
            "exit_on_close": {
                "type": "bool",
                "default": False,
                "description": "Exit at session close",
            },
        },
    },
    # ... similar extensions for other strategies
}
```

### C2: Session Variants in FastPass

Update `strategy_presets_v2.json` FastPass_v2:

```json
{
    "FastPass_v2": {
        "description": "Multi-regime Phase 1 discovery with session variants.",
        "orb": {
            "orb_min": [1, 5, 15, 30],
            "start_hour": [3, 9, 12],
            "tp_ticks": [100, 200, 400],
            "sl_ticks": [400, 600, 800]
        },
        // ... rest unchanged
    }
}
```

This adds London (3), NY (9), and Noon (12) sessions to discovery.

---

## Database Schema Summary

### New Columns

| Table | Column | Type | Purpose |
|-------|--------|------|---------|
| `runs` | `refinement_parent_id` | UUID | Links to parent run being refined |
| `runs` | `is_refinement` | BOOLEAN | Marks refinement runs |
| `winners` | `sensitivity_scores` | JSONB | Parameter sensitivity metrics |
| `winners` | `refinement_status` | VARCHAR | pending/in_progress/completed/skipped |
| `winners` | `refined_run_id` | UUID | Best refinement run |
| `winners` | `refined_improvement_pct` | FLOAT | Improvement from refinement |

---

## Testing Strategy

### Unit Tests

| Test | Description |
|------|-------------|
| `test_refinement_grid_generation` | Verify dense grid respects bounds |
| `test_sensitivity_calculation` | Verify sensitivity math |
| `test_robustness_score` | Verify robustness calculation |
| `test_refinement_trigger` | Verify threshold-based triggering |

### Integration Tests

| Test | Description |
|------|-------------|
| `test_full_refinement_cycle` | Discovery -> Winner -> Refinement -> Analysis |
| `test_refinement_persistence` | Verify refinement relationships saved correctly |
| `test_api_refine_endpoint` | Verify manual refinement trigger works |

### Acceptance Criteria

Before merging:

- [ ] Refinement grid generates correct number of combinations
- [ ] Sensitivity scores are calculated and stored
- [ ] Winners with score >= 60 are queued for refinement
- [ ] Refinement runs are linked to parent correctly
- [ ] Dashboard shows refinement status and results
- [ ] Extended parameter ranges don't break existing optimizers
- [ ] Documentation is updated

---

## Documentation Cleanup Plan (Phase E)

### Files to Update

| File | Changes |
|------|---------|
| `PROJECT_OVERVIEW.md` | Add refinement phase to architecture diagram, update ML components section |
| `QUICKSTART.md` | Add refinement workflow to usage instructions |
| `INFRASTRUCTURE.md` | No changes needed |
| `APEX_INTEGRATION.md` | Add refinement scoring integration |
| `V4_ROADMAP.md` | Mark completed items, add refinement phase |

### Files to Archive (Move to `docs/archive/`)

| File | Reason |
|------|--------|
| `UPDATE_REPORT_V3.2.md` | Superseded by V3.3 |
| `UPDATE_REPORT_V3.2.1.md` | Superseded |
| `UPDATE_REPORT_V3.2.2.md` | Superseded |
| `UPDATE_REPORT_V3.2.3.md` | Superseded |
| `UPDATE_REPORT_V3.2.4.md` | Superseded |
| `UPDATE_REPORT_V3.2.5.md` | Superseded |
| `PHASE4_REPORT.md` | Completed phase |
| `PLAN_PHASE4.md` | Completed phase |
| `AI_AGENT_STATUS_REPORT.md` | Point-in-time snapshot, archive |
| `SESSION_REPORT.md` | Point-in-time snapshot, archive |
| `ROBUSTNESS_UPGRADE.md` | Integrated into V3.3 |

### New Files to Create

| File | Purpose |
|------|---------|
| `REFINEMENT.md` | Detailed refinement phase documentation |
| `PARAMETER_SENSITIVITY.md` | Guide to interpreting sensitivity metrics |

### Documentation Index Update

Create `docs/INDEX.md`:

```markdown
# Ralph Trades V3 Documentation Index

## Core Documentation
- [PROJECT_OVERVIEW.md](../../PROJECT_OVERVIEW.md) - Architecture and components
- [QUICKSTART.md](../../QUICKSTART.md) - Getting started guide
- [INFRASTRUCTURE.md](../../INFRASTRUCTURE.md) - Deployment and VPS setup

## Feature Documentation
- [APEX_INTEGRATION.md](../legacy/APEX_INTEGRATION.md) - Legacy Apex Trader Funding integration
- [REFINEMENT.md](../legacy/REFINEMENT.md) - Winner refinement phase
- Parameter sensitivity analysis (document no longer present)

## Development
- [EXTENDING.md](../../EXTENDING.md) - Adding new strategies
- [DEVELOPER_HANDOFF.md](../legacy/DEVELOPER_HANDOFF.md) - Historical developer context
- [AI_AGENT_ONBOARDING.md](../legacy/AI_AGENT_ONBOARDING.md) - Historical AI agent context

## Planning
- [PLAN_V3-4.md](PLAN_V3-4.md) - V3.4 continuous scoring plan
- [PLAN_V3-4-1.md](PLAN_V3-4-1.md) - V3.4.1 refinement phase plan (this file)
- [V4_ROADMAP.md](V4_ROADMAP.md) - Historical future enhancements

## Historical (Archive)
- [archive/](..) - Superseded update reports and completed plans
```

---

## File Change Summary

| File | Changes |
|------|---------|
| `engine/src/learning/refinement.py` | **NEW** - RefinementOptimizer class |
| `engine/src/learning/sensitivity.py` | **NEW** - Sensitivity metrics |
| `engine/src/learning/__init__.py` | Export new modules |
| `engine/src/main.py` | Add refinement trigger logic |
| `engine/src/database/models.py` | Add new columns to Run, Winner |
| `scripts/migrate_v3_4_1.sql` | **NEW** - Database migration |
| `scripts/seed_strategies.py` | Extend parameter bounds |
| `~/.config/.../strategy_presets_v2.json` | Add refinement presets, session variants |
| `api/src/index.ts` | Add `/api/winners/:id/refine` endpoint |
| `dashboard/src/app/winners/page.tsx` | Add Refine button |
| `docs/PROJECT_OVERVIEW.md` | Update with refinement phase |
| `docs/QUICKSTART.md` | Add refinement workflow |
| `docs/REFINEMENT.md` | **NEW** - Refinement documentation |
| `docs/INDEX.md` | **NEW** - Documentation index |
| `docs/archive/` | **NEW** - Archive old reports |

---

## Rollback Plan

If issues arise:

1. Switch back to main: `git checkout main`
2. Database changes are additive (new columns), no data loss
3. Rollback SQL available in `scripts/rollback_v3_4_1.sql`:

```sql
-- Rollback V3.4.1 changes
ALTER TABLE runs DROP COLUMN IF EXISTS refinement_parent_id;
ALTER TABLE runs DROP COLUMN IF EXISTS is_refinement;
ALTER TABLE winners DROP COLUMN IF EXISTS sensitivity_scores;
ALTER TABLE winners DROP COLUMN IF EXISTS refinement_status;
ALTER TABLE winners DROP COLUMN IF EXISTS refined_run_id;
ALTER TABLE winners DROP COLUMN IF EXISTS refined_improvement_pct;
```

---

## Success Metrics

| Metric | Current (V3.4) | Target (V3.4.1) |
|--------|----------------|-----------------|
| Winners refined | 0 | 100% of score >= 60 |
| Avg improvement from refinement | N/A | 10-20% |
| Sensitivity data available | No | Yes, for all refined winners |
| Session variants tested | 1 (9am only) | 3 (London, NY, Noon) |

---

## Progress Log

### 2026-01-24

- [x] Created feature branch `feature/v3.4.1-refinement-phase`
- [x] Created this plan document
- [ ] Awaiting approval to begin implementation

---

## Approval Checklist

Before proceeding with implementation:

- [ ] Jonathan approves overall approach
- [ ] Refinement threshold (60) confirmed or adjusted
- [ ] Session variants (3, 9, 12) confirmed or adjusted
- [ ] Parameter range extensions (3000 ticks) confirmed or adjusted
- [ ] Documentation cleanup scope confirmed

---

**Next Step:** Awaiting Jonathan's approval to begin Phase A implementation.
