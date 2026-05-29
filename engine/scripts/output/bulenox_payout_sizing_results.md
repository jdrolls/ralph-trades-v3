# Bulenox Payout Sizing Experiment (CORRECTED — floor locked at $50,100)

- Winner: Quantum Ninja-6942 (orb SI 15m) · winner `f558da9e-55a6-4f97-9eb0-f80d12e559ef` · run `e131d879-be46-405e-a6e2-20ec3726c4eb`
- **CORRECTION 2026-05-28:** earlier blow rates were inflated by a config bug — `firm_configs.py` Bulenox `lock_drawdown_after=0` (trails forever) contradicts the live account (Auto Liquidate = $50,100 = start+$100, LOCKED). Harness now locks `max_threshold = $50,100`. Config bug filed separately.

## From-scratch sweep (start at $50k, 90 starts)

| Rank | Cell | P(≥1) | P(≥2) | Days→1st | Mean payouts | Extracted 90d | Blow |
|---:|---|---:|---:|---:|---:|---:|---:|
| 1 | constant 0.2 | 98.9% | 83.3% | 24.4 | 3.30 | $8,006 | 27.8% |
| 5 | constant 1 | 87.8% | 80.0% | 18.9 | 3.19 | $34,360 | 48.9% |
| 7 | constant 0.1 | 90.0% | 67.8% | 36.0 | 3.04 | $4,250 | 13.3% |
| 11 | constant 2 | 63.3% | 60.0% | 15.4 | 2.51 | $60,079 | 65.6% |

Fresh-account lesson: smaller size (0.2) best balances payout-count and survival — avoids building an anchor day you must later dilute.

## Current-state forward-to-first-payout (Jonathan's live account)

Seed: balance $57,762.14, floor $50,100 (locked), 3/10 trading days, $6,067.66 anchor day, need total ≥ $15,169.

| Size | P(reach 1st payout) | Mean days to unlock | Blow rate |
|---:|---:|---:|---:|
| 0.1 | 18.9% | 36.0 | 0.0% |
| 0.2 | 43.3% | 49.4 | 0.0% |
| 0.5 | 73.3% | 35.4 | 0.0% |
| **1.0 (live)** | **96.7%** | **28.3** | **0.0%** |
| 2.0 | 95.6% | 16.4 | 3.3% |

**Current-state conclusion: KEEP size 1.** From the live position the locked floor + $7,662 cushion means ~0% blow at size ≤1, and size 1 reaches the first payout 96.7% of the time in ~28 days. **Reducing size HURTS** — small future days can't dilute the $6,067 anchor fast enough inside the window (0.2 → 43%, 0.1 → 19%). Size 2 is faster but adds blow risk for slightly lower reach. The "reduce size" advice was an artifact of the drawdown bug.

**State-dependent sizing:** fresh account → run small (avoid anchor); mid-stream with an anchor + locked floor → keep size up to dilute out.
