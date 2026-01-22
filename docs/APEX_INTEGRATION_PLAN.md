# Ralph V3 → Apex Integration Plan

**Created:** 2026-01-22  
**Priority:** HIGH  
**Status:** PLANNED

---

## Problem Statement

Ralph V3 currently filters strategies using generic metrics (Sharpe > 1.5, Profit Factor > 1.5). These don't align with **Apex Trader Funding** evaluation criteria, which have specific rules:

| Phase | Goal | Min Days | Consistency Rule | Trailing DD |
|-------|------|----------|------------------|-------------|
| **Phase 1** | $3,000 profit | 1 day | None | $2,500 |
| **Phase 2** | $3,000 profit | 8 days | 30% (no single day > 30% of total) | $2,500 |
| **Phase 3** | $3,200 profit | 8 days | 30% | $2,500 |

**Current Gap:** Ralph V3 finds strategies with good Sharpe ratios, but doesn't test if they can **pass Apex evaluations**.

---

## Solution: Apex-Aware Filtering

### Architecture Change

Instead of:
```python
passed = (
    sharpe >= 1.5 and
    profit_factor >= 1.5 and
    total_trades >= 20
)
```

We need:
```python
# Run Apex Phase Simulator on the backtest results
phase1_pass_rate, phase1_avg_days = simulate_apex_phase(trades, phase=1)
phase2_pass_rate, phase2_avg_days = simulate_apex_phase(trades, phase=2)
phase3_pass_rate, phase3_avg_days = simulate_apex_phase(trades, phase=3)

# A strategy "passes" if it can clear at least ONE phase with >50% pass rate
passed = (
    phase1_pass_rate > 0.50 or
    phase2_pass_rate > 0.50 or
    phase3_pass_rate > 0.50
)
```

---

## Implementation Plan

### Step 1: Integrate Phase Simulator into Engine

**File:** `engine/src/core/apex.py` (NEW)

Copy the logic from `phase_simulator.py` and adapt it to work with Ralph's backtest output.

```python
from src.core.apex import ApexPhaseSimulator

def run_backtest(...):
    # ... existing backtest logic ...
    
    # NEW: Run Apex simulation
    simulator = ApexPhaseSimulator(
        trades_df=result["trades"],  # Need to return trades from backtest
        instrument=instrument["id"]
    )
    
    # Optimize contract size for each phase
    phase1_results = simulator.optimize_for_phase(phase_num=1)
    phase2_results = simulator.optimize_for_phase(phase_num=2)
    phase3_results = simulator.optimize_for_phase(phase_num=3)
    
    result["apex"] = {
        "phase1": phase1_results,
        "phase2": phase2_results,
        "phase3": phase3_results,
    }
    
    return result
```

### Step 2: Update Database Schema

**Add columns to `runs` table:**
```sql
ALTER TABLE runs ADD COLUMN apex_phase1_pr90 REAL;
ALTER TABLE runs ADD COLUMN apex_phase1_contracts REAL;
ALTER TABLE runs ADD COLUMN apex_phase2_pr90 REAL;
ALTER TABLE runs ADD COLUMN apex_phase2_contracts REAL;
ALTER TABLE runs ADD COLUMN apex_phase3_pr365 REAL;
ALTER TABLE runs ADD COLUMN apex_phase3_contracts REAL;
ALTER TABLE runs ADD COLUMN apex_best_phase INTEGER;  -- 1, 2, or 3
```

**Add columns to `winners` table:**
```sql
ALTER TABLE winners ADD COLUMN apex_phase INTEGER;  -- Which phase this wins
ALTER TABLE winners ADD COLUMN apex_pass_rate REAL;
ALTER TABLE winners ADD COLUMN apex_contracts REAL;
ALTER TABLE winners ADD COLUMN apex_avg_days REAL;
```

### Step 3: Update Passing Criteria

**Current:**
```python
passed = (
    sharpe >= 1.5 and
    profit_factor >= 1.5 and
    total_trades >= 20
)
```

**New:**
```python
# Extract Apex metrics
phase1_pr = result["apex"]["phase1"]["pr90"]
phase2_pr = result["apex"]["phase2"]["pr90"]
phase3_pr = result["apex"]["phase3"]["pr365"]

# Determine best phase
best_phase = None
best_pr = 0

if phase1_pr > best_pr:
    best_phase = 1
    best_pr = phase1_pr

if phase2_pr > best_pr:
    best_phase = 2
    best_pr = phase2_pr

if phase3_pr > best_pr:
    best_phase = 3
    best_pr = phase3_pr

# Pass if ANY phase has >50% pass rate
passed = best_pr > 0.50

# Save which phase it's best for
result["apex_best_phase"] = best_phase
result["apex_best_pr"] = best_pr
```

### Step 4: Update Dashboard

**New Metrics to Display:**

**Main Dashboard:**
- Replace "Pass Rate" with "Apex Phase 1 Pass Rate"
- Add "Apex Phase 2 Pass Rate"
- Add "Apex Phase 3 Pass Rate"

**Winners Page:**
- Show which phase each winner is optimized for
- Show pass rate for that phase
- Show optimal contract size
- Show average days to pass

**Heatmap:**
- Create 3 separate heatmaps (one per phase)
- Color by pass rate instead of win rate

**New Page: `/apex`**
- Phase 1 leaderboard (sorted by PR90)
- Phase 2 leaderboard (sorted by PR90)
- Phase 3 leaderboard (sorted by PR365)
- Contract size recommendations

### Step 5: Update Bandit Scoring

**Current:** Bandit rewards strategies that pass Sharpe filters

**New:** Bandit should reward strategies that pass Apex phases

```python
# In bandit.update()
success = (
    result["apex_best_pr"] > 0.50  # At least 50% pass rate in best phase
)
```

---

## Database Migration Script

```sql
-- Add Apex columns to runs table
ALTER TABLE runs 
ADD COLUMN apex_phase1_pr90 REAL,
ADD COLUMN apex_phase1_contracts REAL,
ADD COLUMN apex_phase1_avg_days REAL,
ADD COLUMN apex_phase2_pr90 REAL,
ADD COLUMN apex_phase2_contracts REAL,
ADD COLUMN apex_phase2_avg_days REAL,
ADD COLUMN apex_phase3_pr365 REAL,
ADD COLUMN apex_phase3_contracts REAL,
ADD COLUMN apex_phase3_avg_days REAL,
ADD COLUMN apex_best_phase INTEGER,
ADD COLUMN apex_best_pr REAL;

-- Add Apex columns to winners table
ALTER TABLE winners
ADD COLUMN apex_phase INTEGER,
ADD COLUMN apex_pass_rate REAL,
ADD COLUMN apex_contracts REAL,
ADD COLUMN apex_avg_days REAL;

-- Create view for Apex leaderboard
CREATE VIEW apex_leaderboard AS
SELECT 
    w.id,
    w.strategy_type_id,
    w.instrument_id,
    w.apex_phase,
    w.apex_pass_rate,
    w.apex_contracts,
    w.apex_avg_days,
    w.sharpe_ratio,
    w.deflated_sharpe,
    w.net_profit,
    w.created_at
FROM winners w
WHERE w.apex_pass_rate > 0.50
ORDER BY w.apex_phase, w.apex_pass_rate DESC;
```

---

## Updated Success Criteria

| Metric | Old (Generic) | New (Apex-Specific) |
|--------|---------------|---------------------|
| Primary Filter | Sharpe > 1.5 | Apex Pass Rate > 50% |
| Secondary Filter | Profit Factor > 1.5 | Consistency Rule (Phase 2/3) |
| Validation | Deflated Sharpe | Deflated Sharpe + Apex PR |
| Goal | Find high Sharpe strategies | Find Apex-passable strategies |

---

## Dashboard Redesign

### New Main Dashboard Layout

```
┌─────────────────────────────────────────────────────────────────┐
│  RALPH V3 - APEX EDITION                                         │
├─────────────────────────────────────────────────────────────────┤
│                                                                  │
│  ┌──────────────┐  ┌──────────────┐  ┌──────────────┐           │
│  │ PHASE 1      │  │ PHASE 2      │  │ PHASE 3      │           │
│  │ Winners: 45  │  │ Winners: 23  │  │ Winners: 12  │           │
│  │ Avg PR: 67%  │  │ Avg PR: 58%  │  │ Avg PR: 54%  │           │
│  └──────────────┘  └──────────────┘  └──────────────┘           │
│                                                                  │
│  ┌─────────────────────────────────────────────────────────┐    │
│  │ PHASE 1 HEATMAP (90-Day Pass Rate)                      │    │
│  │         NQ    ES    6E    ZB    GC    CL                 │    │
│  │  ORB    67%   45%   23%   78%   34%   56%                │    │
│  │  Trend  89%   92%   45%   12%   23%   67%                │    │
│  │  MR     34%   23%   67%   89%   78%   45%                │    │
│  └─────────────────────────────────────────────────────────┘    │
│                                                                  │
│  ┌─────────────────────────────────────────────────────────┐    │
│  │ TOP PHASE 1 WINNERS                                      │    │
│  │ 1. Trend/NQ - 92% PR, 1.2 contracts, 4.3 days avg        │    │
│  │ 2. MR/ZB - 89% PR, 2.0 contracts, 3.1 days avg           │    │
│  │ 3. ORB/ZB - 78% PR, 1.5 contracts, 5.2 days avg          │    │
│  └─────────────────────────────────────────────────────────┘    │
│                                                                  │
└─────────────────────────────────────────────────────────────────┘
```

---

## Implementation Phases

### Phase A: Core Integration (2-3 days)
- [ ] Copy `phase_simulator.py` to `engine/src/core/apex.py`
- [ ] Modify backtest to return trade-level data (not just summary stats)
- [ ] Integrate Apex simulator into main loop
- [ ] Run database migration to add Apex columns

### Phase B: Filter Update (1 day)
- [ ] Update passing criteria to use Apex pass rates
- [ ] Update bandit to reward Apex-passable strategies
- [ ] Update DSR validation to consider Apex metrics

### Phase C: Dashboard Redesign (2-3 days)
- [ ] Add Apex metrics to main dashboard
- [ ] Create 3 separate heatmaps (one per phase)
- [ ] Update winners page to show phase and pass rate
- [ ] Create `/apex` page with phase-specific leaderboards

### Phase D: Validation (1 day)
- [ ] Compare Ralph V3 Apex results to legacy phase_simulator
- [ ] Verify pass rates match
- [ ] Test with known strategies from old leaderboard

---

## Expected Outcomes

**Before (Generic Metrics):**
- 852 runs → 146 "winners" (17% based on Sharpe)
- Unknown how many would actually pass Apex

**After (Apex Metrics):**
- 852 runs → ~50-80 Apex-passable winners (6-10%)
- Each winner tagged with:
  - Best phase (1, 2, or 3)
  - Pass rate for that phase
  - Optimal contract size
  - Average days to pass

**Key Insight:** We expect the win rate to DROP (fewer winners), but the winners we DO find will be **immediately deployable** to Apex accounts.

---

## Compatibility with Existing Tools

Ralph V3 will become the **discovery engine** that feeds into the existing Apex workflow:

```
Ralph V3 (Discovery)
    ↓
    Finds Apex-passable strategy
    ↓
    Saves to winners table with Apex metrics
    ↓
    [Manual Review]
    ↓
    NinjaScriptGenerator.py (existing tool)
    ↓
    add_strategy.py (existing tool)
    ↓
    Google Sheets Leaderboard (existing)
    ↓
    Deploy to Apex account
```

---

## Next Steps

1. **Fix heatmap error** (quick fix)
2. **Review this plan** with Jonathan
3. **Implement Phase A** (Core Integration)
4. **Test with 1,000 runs** to verify Apex metrics
5. **Redesign dashboard** around Apex phases

---

**Status: Ready for approval and implementation**
