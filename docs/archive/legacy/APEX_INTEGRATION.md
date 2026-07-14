# Ralph V3 - Apex Integration (LEGACY)

> **⚠️ LEGACY DOCUMENT** — This describes the V3/V4 3-phase Apex simulation (0-300 scoring). V5.0 replaces this with a 2-mode system (Eval + PA) and composite scoring (0-100). See [RALPH_5.0_PRD.md](../../RALPH_5.0_PRD.md) for current Apex 4.0 rules.

**Status:** SUPERSEDED by V5.0 (2026-03-12). Retained for historical reference on legacy/archived winners.

---

## Overview

Ralph V3 evaluates **every strategy** against Apex Trader Funding evaluation criteria, not just generic Sharpe ratios. The Apex Phase Simulator is the core gating mechanism that determines whether a strategy is viable for live trading.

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

## Apex Phase Rules

| Phase | Name | Profit Target | Min Days | Consistency | Mode |
|-------|------|---------------|----------|-------------|------|
| **Phase 1** | Sprint | $3,000 | 1 day | None | Target Reach |
| **Phase 2** | PA Builder | $3,000 | 8 days | 30% rule | Target Reach |
| **Phase 3** | Income | $800 | 8 days | 30% rule | Mini-Cycle |

### Trailing Drawdown
All phases use:
- Starting balance: $50,000
- Trailing drawdown: $2,500
- Max threshold: $47,500

### Consistency Rule (Phase 2 & 3)
No single trading day can contribute more than 30% of total profit.

### Phase Gating (V3.11)
Strategies must achieve P2 pass rate >= 30% OR P3 pass rate >= 30% for full score credit. This prevents Phase 1-only strategies from gaming the scoring system.

---

## Apex Potential Score

### Scoring Model
Continuous score (0-300+) combining all phase pass rates with multiplicative phase gating:

```
apex_potential_score = (phase1_pr90 * 100) + (phase2_pr90 * 100) + (phase3_pr365 * 100)
```

Phase weights are configurable via environment variables:
```env
RALPH_PHASE1_WEIGHT=0.33
RALPH_PHASE2_WEIGHT=0.33
RALPH_PHASE3_WEIGHT=0.34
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

### 2. Contract Size (V3.14 - Bayesian Hyperparameter)
Contract size is a **Bayesian hyperparameter** explored by the optimizer:
- Options: `[0.1, 0.2, 0.5, 1.0, 2.0]`
- 0.1 = 1 micro contract, 0.5 = 5 micros, 1.0 = 1 full, etc.
- Reduces drawdowns proportionally (0.1 = 10x DD reduction)
- Micro contracts have different fee structure ($0.52/trade vs $1.55/trade)

### 3. Slippage Tiers (V3.15)
Different strategy types use different slippage models:

| Tier | Strategies | Slippage (eta) | Rationale |
|------|-----------|---------------|-----------|
| `aggressive` | rsi_bounce, vwap_bands, micro_scalp, bb_fade, grid_scalp | 0.02 | Scalpers use limit orders |
| `standard` | trend, mr, va, stoch_pop, session_mom, trend_mtf | 0.05 | Default |
| `pessimistic` | orb, donchian, keltner, bb_squeeze | 0.10 | Breakouts chase momentum |

### 4. Early-Exit Optimization (V3.10)
The `evaluate_strategy_for_apex_v310()` function runs a fast Phase 1 viability check:
- `quick_phase1_check()` - 30-day Phase 1 simulation (50-100ms)
- If Phase 1 PR < 10%, skip full evaluation (saves 60-70% of Apex time)

### 5. Pass Rate Calculation
For each starting date in the lookback period:
1. Simulate Apex rules from that date forward
2. Track success/failure
3. Calculate percentage of successful simulations

### 6. Walk-Forward Validation (V3.15.1)
Winners must pass an out-of-sample gate:
- 75/25 train/test split
- OOS profit factor >= 0.8
- OOS profit > 0
- Minimum 5 OOS trades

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
contract_size         REAL    -- Contract size used (V3.14)
```

### winners table columns
```sql
apex_phase      INTEGER  -- Best phase for this strategy
apex_pass_rate  REAL     -- Pass rate for that phase
apex_contracts  REAL     -- Recommended contract size
apex_avg_days   REAL     -- Average days to pass
contract_size   REAL     -- Contract size from discovery run (V3.14)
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
  - Includes apex_phase, apex_pass_rate, apex_contracts, contract_size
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

## Files

| File | Purpose |
|------|---------|
| `engine/src/core/apex.py` | ApexPhaseSimulator class (1,423 lines) |
| `engine/src/database/models.py` | Run and Winner ORM models |
| `api/src/index.ts` | API endpoints with Apex data |
| `engine/src/config.py` | Phase weight configuration |

---

**Status:** SUPERSEDED by V5.0 (2026-03-12)
