# Ralph V3 - Apex Integration

**Status:** DEPLOYED  

---

## Overview

Ralph V3 evaluates **every strategy** against Apex Trader Funding evaluation criteria, not just generic Sharpe ratios.

### Key Metrics

| Metric | Description |
|--------|-------------|
| `apex_phase1_pr90` | Phase 1 pass rate (90-day lookback) |
| `apex_phase2_pr90` | Phase 2 pass rate (90-day lookback) |
| `apex_phase3_pr365` | Phase 3 pass rate (365-day lookback) |
| `apex_best_phase` | Which phase (1, 2, or 3) has best pass rate |
| `apex_best_pr` | Pass rate for best phase |
| `apex_potential_score` | Continuous score (0-300) for optimization |

---

## Apex Phase Rules (V3.3 Updated)

| Phase | Name | Profit Target | Min Days | Consistency | Mode |
|-------|------|---------------|----------|-------------|------|
| **Phase 1** | Sprint | $3,000 | 1 day | None | Target Reach |
| **Phase 2** | PA Builder | $3,000 | 8 days | 30% rule | Target Reach |
| **Phase 3** | Income | $800 | 8 days | 30% rule | Mini-Cycle |

### Phase 3 Update (V3.3)
Previously Phase 3 tested $3,200 survival. Now it tests **$800 mini-cycles**, representing realistic withdrawal cycles in the income phase.

### Trailing Drawdown
All phases use:
- Starting balance: $50,000
- Trailing drawdown: $2,500
- Max threshold: $47,500

### Consistency Rule (Phase 2 & 3)
No single trading day can contribute more than 30% of total profit.

---

## Apex Potential Score (NEW in V3.3)

### The Problem
The optimizer received `0.0` for any run that failed pass criteria, even if it made $2,900 profit. This created a "flat surface" where learning was impossible.

### The Solution
Implemented a continuous `apex_potential_score` (0-300+):

```
apex_potential_score = (phase1_pr90 * 100) + (phase2_pr90 * 100) + (phase3_pr365 * 100)
```

### Score Interpretation

| Score Range | Meaning |
|-------------|---------|
| 0-50 | Poor - fails most simulations |
| 50-100 | Marginal - occasional passes |
| 100-150 | Moderate - passes some phases |
| 150-200 | Good - passes multiple phases |
| 200-300 | Excellent - **Apex Winner** |

### Winner Criteria
A run qualifies as an "Apex Winner" when `apex_potential_score >= 200`, meaning it passes all three phases with combined 200%+ pass rate.

---

## How It Works

### 1. Trade-Level Evaluation
Every backtest returns trade-by-trade data:
```python
{
    "CloseTime": datetime,
    "Profit": float,
    "MAE": float  # Maximum Adverse Excursion (intra-trade drawdown)
}
```

### 2. Contract Size Optimization
For each phase, the simulator tests multiple contract sizes:
- 0.1, 0.2, 0.3, 0.5, 0.7, 1.0, 1.5, 2.0, 3.0, 5.0

Micro contracts are automatically used when size < 1.0.

### 3. Pass Rate Calculation
For each starting date in the lookback period:
1. Simulate Apex rules from that date forward
2. Track success/failure
3. Calculate percentage of successful simulations

---

## Database Schema

### runs table columns
```sql
apex_phase1_pr90      REAL    -- Phase 1 pass rate (90-day)
apex_phase1_contracts REAL    -- Optimal contracts for Phase 1
apex_phase1_avg_days  REAL    -- Average days to pass Phase 1
apex_phase2_pr90      REAL    -- Phase 2 pass rate (90-day)
apex_phase2_contracts REAL    -- Optimal contracts for Phase 2
apex_phase2_avg_days  REAL    -- Average days to pass Phase 2
apex_phase3_pr365     REAL    -- Phase 3 pass rate (365-day)
apex_phase3_contracts REAL    -- Optimal contracts for Phase 3
apex_phase3_avg_days  REAL    -- Average days to pass Phase 3
apex_best_phase       INTEGER -- 1, 2, or 3
apex_best_pr          REAL    -- Best phase pass rate
apex_potential_score  REAL    -- Continuous score (0-300)
```

### winners table columns
```sql
apex_phase      INTEGER  -- Best phase for this strategy
apex_pass_rate  REAL     -- Pass rate for that phase
apex_contracts  REAL     -- Recommended contract size
apex_avg_days   REAL     -- Average days to pass
```

---

## API Endpoints

```
GET /api/stats
  - Returns apex_phase1_pass_rate, apex_phase2_pass_rate, apex_phase3_pass_rate
  - Returns apex_winners count (score >= 200)

GET /api/runs
  - Includes all apex_* columns
  - Filters by apex_potential_score IS NOT NULL

GET /api/winners
  - Includes apex_phase, apex_pass_rate, apex_contracts
```

---

## Backfill Command

If existing runs have NULL `apex_potential_score`:

```sql
UPDATE runs SET apex_potential_score = 
  COALESCE(apex_phase1_pr90, 0) * 100 + 
  COALESCE(apex_phase2_pr90, 0) * 100 + 
  COALESCE(apex_phase3_pr365, 0) * 100
WHERE apex_potential_score IS NULL;
```

---

## Performance Impact

| Metric | V3.10.2 Performance |
|--------|---------------------|
| Full run with Apex | ~15 seconds avg |
| Runs per minute | ~45 (16 workers) |
| Data loading | ~0.3s (parquet cache) |

The Apex simulator is highly optimized with Numba JIT compilation and early-exit for losing strategies.

---

## Files

| File | Purpose |
|------|---------|
| `engine/src/core/apex.py` | ApexPhaseSimulator class |
| `engine/src/database/models.py` | Run and Winner ORM models |
| `api/src/index.ts` | API endpoints with Apex data |

---

**Status:** DEPLOYED  
**Current Stats:** 15,000+ runs, 104+ apex winners (as of V3.10.2)
