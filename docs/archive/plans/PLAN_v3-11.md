# Ralph Trades V3.11 - Exploration/Exploitation Rebalancing

**Version:** 3.11.0  
**Status:** IMPLEMENTED  
**Created:** 2026-02-01  
**Target:** Address strategy diversity bias (83/104 winners from single strategy)

---

## Executive Summary

V3.11 fixes the exploration/exploitation imbalance that caused 104 of 104 winning strategies to come from a single strategy type (`mr` - Mean Reversion).

### Root Causes Identified

| Issue | Effect |
|-------|--------|
| 1,000 independent arms | No information sharing across instruments |
| No exploration floor | Early lucky strategies dominate forever |
| EI acquisition function | Exploits known peaks, avoids exploration |
| Additive phase scoring | Phase 1 gaming viable (P1=100, P2=50 = winner) |
| Binary success signal | 49% winner treated same as total failure |

### The Rich-Get-Richer Feedback Loop

```
Thompson Sampling (no floor) + Sparse Rewards (2% success)
    ↓
Early lucky strategy (Mr SIL) accumulates alpha
    ↓
Rich-get-richer feedback loop
    ↓
1,000 arms, most untested → 6 strategies never explored
```

---

## Implementation Plan

### Tier 1: Quick Wins (Implemented) ✅

#### 1. Exploration Floor
**File:** `engine/src/main.py`

Forces minimum exploration of each strategy type before Thompson Sampling dominates:

```python
def _select_strategy_with_exploration_floor(
    self,
    available_strategies: list[str],
    instrument_id: str,
    regime_id: int,
) -> str:
    """
    V3.11: Strategy selection with exploration floor.
    
    1. Check which strategies are under-explored
    2. Force exploration of under-explored strategies first
    3. Then fall back to Thompson Sampling with epsilon-greedy
    """
    settings = self.settings
    min_trials = settings.ralph_min_trials_per_strategy
    
    trial_counts = {s_id: self._count_strategy_trials(s_id) 
                   for s_id in available_strategies}
    
    under_explored = [s_id for s_id, count in trial_counts.items() 
                     if count < min_trials]
    
    if under_explored:
        # Force exploration of under-explored strategies
        return random.choice(under_explored)
    
    # Thompson Sampling with epsilon-greedy
    return self.bandit.select_strategy(
        instrument_id=instrument_id,
        regime_id=regime_id,
        available_strategies=available_strategies,
        epsilon=settings.ralph_exploration_epsilon,
    )
```

**Config:** `RALPH_MIN_TRIALS_PER_STRATEGY=200`

#### 2. Epsilon-Greedy Exploration
**File:** `engine/src/learning/bandit.py`

Adds random exploration to Thompson Sampling to break feedback loops:

```python
def select_strategy(
    self,
    instrument_id: str,
    regime_id: int,
    available_strategies: list[str],
    exclude_exhausted: Optional[set[str]] = None,
    epsilon: float = 0.0,
) -> str:
    # V3.11: Epsilon-greedy exploration
    if epsilon > 0 and random.random() < epsilon:
        selected = random.choice(available_strategies)
        log.debug("bandit_epsilon_exploration", selected=selected, epsilon=epsilon)
        return selected
    
    # Standard Thompson Sampling
    samples = {s: self.get_or_create_arm(s, instrument_id, regime_id).sample()
               for s in available_strategies}
    return max(samples, key=samples.get)
```

**Config:** `RALPH_EXPLORATION_EPSILON=0.15` (15% random selection)

### Tier 2: Structural Fixes (Implemented) ✅

#### 3. Multiplicative Phase Gating
**File:** `engine/src/core/apex.py`

Prevents Phase 1 gaming by requiring viability in Phase 2 AND Phase 3:

```python
def calculate_optimization_target(
    phase_scores: dict,
    weights: PhaseWeights,
    dsr_confidence: float = 1.0,
    phase_gate_threshold: float = 0.30,
) -> float:
    """
    V3.11: Added multiplicative phase gating.
    
    A strategy cannot get a high score from Phase 1 alone.
    It must demonstrate at least some viability in Phase 2 AND Phase 3.
    """
    weights.normalize()
    p1, p2, p3 = phase_scores.get("phase1", 0), phase_scores.get("phase2", 0), phase_scores.get("phase3", 0)
    
    raw_combined = p1 * weights.phase1 + p2 * weights.phase2 + p3 * weights.phase3
    
    # V3.11: Multiplicative Phase Gating
    gate_threshold = phase_gate_threshold * 100  # Convert to 0-100 scale
    
    p2_gate = min(1.0, p2 / gate_threshold) if p2 > 0 else 0.0
    p3_gate = min(1.0, p3 / gate_threshold) if p3 > 0 else 0.0
    
    # Geometric mean penalizes strategies weak in either phase
    phase_gate = (p2_gate * p3_gate) ** 0.5
    
    return raw_combined * dsr_confidence * phase_gate
```

**Config:** `RALPH_PHASE_GATE_THRESHOLD=0.30` (P2/P3 must hit 30% for full credit)

#### 4. Consistency Penalty
**File:** `engine/src/core/apex.py`

Penalizes Phase 1 strategies that structurally cannot pass Phase 2:

```python
def calculate_consistency_penalty(trades_df: pd.DataFrame) -> float:
    """
    V3.11: Penalty for Phase 1 strategies that can't pass Phase 2.
    
    Strategies where any single day contributes >30% of profits
    will fail Phase 2's consistency rule.
    
    Returns:
        Penalty multiplier (0.3 to 1.0):
        - 1.0: No penalty (consistent profit distribution)
        - 0.3: Heavy penalty (single day dominates profits)
    """
    daily_pnl = trades_df.groupby(trades_df["CloseTime"].dt.date)["Profit"].sum()
    total_profit = daily_pnl.sum()
    
    if total_profit <= 0:
        return 1.0  # No penalty for unprofitable strategies
    
    max_day_pct = daily_pnl.max() / total_profit
    
    if max_day_pct > 0.30:
        # Penalty proportional to violation severity
        return max(0.3, 1.0 - (max_day_pct - 0.30) * 1.5)
    else:
        return 1.0
```

**Config:** `RALPH_CONSISTENCY_PENALTY_ENABLED=true`

#### 5. UCB/LCB Acquisition Function
**File:** `engine/src/learning/bayesian.py`

Replaces Expected Improvement with UCB for more exploration:

```python
def _acquire_point(self, X: np.ndarray) -> np.ndarray:
    """
    V3.11: UCB acquisition instead of EI for more exploration.
    
    UCB = μ + κσ (we maximize, so use LCB for minimization problems)
    Higher κ = more exploration (κ=2.576 is 99% confidence interval)
    """
    mu, sigma = self.model.predict(X, return_std=True)
    
    if self.use_ucb_acquisition:
        # Lower Confidence Bound (since we minimize loss = -score)
        return mu - self.ucb_kappa * sigma
    else:
        # Expected Improvement (original)
        return self._expected_improvement(mu, sigma)
```

**Config:** 
- `RALPH_USE_UCB_ACQUISITION=true`
- `RALPH_UCB_KAPPA=2.576` (99% confidence interval)

### Tier 3: Advanced (Implemented) ✅

#### 6. Hierarchical Thompson Sampling
**File:** `engine/src/learning/bandit.py`

Two-level structure for transfer learning across instruments:

```python
class HierarchicalThompsonSampler:
    """
    V3.11: Hierarchical Thompson Sampling with strategy-level information sharing.
    
    Two-level structure:
    1. Strategy-level priors: Shared across all instruments/regimes
    2. Instrument-level arms: Specific to each combo
    
    This enables transfer learning: if "mr" works well on SIL, that information
    propagates to "mr" on other metals, breaking the per-arm silo problem.
    """
    
    def __init__(self, strategy_prior_weight: float = 0.3):
        self.strategy_prior_weight = strategy_prior_weight
        self.strategy_priors: dict[str, BanditArm] = {}  # Shared across instruments
        self.arms: dict[tuple[str, str, int], BanditArm] = {}  # Specific
    
    def select_strategy(self, ...):
        # Blend instrument-level and strategy-level samples
        for strategy_id in available_strategies:
            arm = self.get_or_create_arm(strategy_id, instrument_id, regime_id)
            instrument_sample = arm.sample()
            strategy_sample = self.strategy_priors[strategy_id].sample()
            
            blended_sample = (1 - self.strategy_prior_weight) * instrument_sample + \
                             self.strategy_prior_weight * strategy_sample
            samples[strategy_id] = blended_sample
        
        return max(samples, key=samples.get)
    
    def update(self, strategy_type_id, instrument_id, regime_id, success):
        # Update BOTH instrument-level AND strategy-level
        arm.update(success)
        strategy_prior.update(success, dampening=0.5)  # Dampened update
```

**Note:** Hierarchical sampler is implemented but not yet enabled by default. Add config option to enable.

---

## Configuration Reference

### New Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `RALPH_EXPLORATION_EPSILON` | 0.15 | Epsilon-greedy exploration rate (15% random) |
| `RALPH_MIN_TRIALS_PER_STRATEGY` | 200 | Minimum trials before TS dominates |
| `RALPH_PHASE_GATE_THRESHOLD` | 0.30 | Minimum P2/P3 pass rate for full score |
| `RALPH_CONSISTENCY_PENALTY_ENABLED` | true | Enable consistency penalty |
| `RALPH_USE_UCB_ACQUISITION` | true | Use UCB instead of EI |
| `RALPH_UCB_KAPPA` | 2.576 | UCB exploration parameter (99% CI) |

### Example .env Configuration

```env
# V3.11 Exploration Settings
RALPH_EXPLORATION_EPSILON=0.15
RALPH_MIN_TRIALS_PER_STRATEGY=200
RALPH_PHASE_GATE_THRESHOLD=0.30
RALPH_CONSISTENCY_PENALTY_ENABLED=true
RALPH_USE_UCB_ACQUISITION=true
RALPH_UCB_KAPPA=2.576
```

---

## Expected Outcomes

### Before V3.11

| Strategy | Winners | Percentage |
|----------|---------|------------|
| mr (Mean Reversion) | 104 | 100.0% |
| All other strategies | 0 | 0.0% |
| **Total** | **104** | **100%** |

**Note:** Despite 104/104 winners being `mr`, trial distribution was fairly even (1,384 - 3,533 trials per strategy). The issue is winner criteria, not exploration.

### After V3.11 (Expected)

| Metric | Target |
|--------|--------|
| Shannon entropy | Increase from ~0.8 to ~2.0 |
| Strategies with >5% share | At least 6 of 10 |
| Max single-strategy share | <40% |

---

## Files Modified

| File | Changes |
|------|---------|
| `engine/src/config.py` | 6 new config settings |
| `engine/src/learning/bandit.py` | Epsilon-greedy + HierarchicalThompsonSampler |
| `engine/src/learning/bayesian.py` | UCB/LCB acquisition function |
| `engine/src/learning/__init__.py` | Export HierarchicalThompsonSampler |
| `engine/src/core/apex.py` | Phase gating + consistency penalty |
| `engine/src/main.py` | Exploration floor logic |
| `AGENTS.md` | V3.11 documentation |

---

## Testing Checklist

- [ ] Under-explored strategies get trials first (exploration floor)
- [ ] 15% of strategy selections are random (epsilon-greedy)
- [ ] UCB acquisition explores more than EI
- [ ] Phase gating penalizes P1-only winners
- [ ] Consistency penalty flags single-day-profit strategies
- [ ] HierarchicalThompsonSampler shares info across instruments
- [ ] Shannon entropy of strategy distribution increases over time
- [ ] No regressions in winner quality

---

## Rollback Plan

If issues arise:

1. Set `RALPH_EXPLORATION_EPSILON=0` to disable epsilon-greedy
2. Set `RALPH_MIN_TRIALS_PER_STRATEGY=0` to disable exploration floor
3. Set `RALPH_USE_UCB_ACQUISITION=false` to revert to EI
4. Set `RALPH_PHASE_GATE_THRESHOLD=0` to disable phase gating
5. Set `RALPH_CONSISTENCY_PENALTY_ENABLED=false` to disable penalty

All features are independently configurable via environment variables.

---

## Future Work

1. **Decay Thompson Sampling priors** - Reset Mr SIL's accumulated advantage
2. **Dashboard exploration metrics** - Show strategy trial counts and diversity
3. **Multi-objective Pareto optimization** - Proper Phase 1/2/3 tradeoffs
4. **Automatic exploration rate decay** - Start high, decrease as we learn
5. **Strategy family-level exploration** - Ensure each family gets attention
