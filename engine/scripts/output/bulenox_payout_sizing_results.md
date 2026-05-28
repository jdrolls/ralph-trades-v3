# Bulenox Payout Sizing Experiment

- Winner ID: `f558da9e-55a6-4f97-9eb0-f80d12e559ef`
- Run ID: `e131d879-be46-405e-a6e2-20ec3726c4eb`
- Starts requested: 90
- Starts used: 90
- Minimum first payout gate: $1,000
- Days-to-payout means average only starts that achieved that payout; `NA` means no starts did.
- Ranking: P(>=2 payouts) descending, then mean days-to-first-payout ascending.

| Rank | Cell | P(>=1) | P(>=2) | Mean days 1st | Mean days 2nd | Mean payouts | Mean extracted 90d | Blow rate |
|---:|---|---:|---:|---:|---:|---:|---:|---:|
| 1 | constant 0.2 | 98.9% | 83.3% | 24.4 | 42.9 | 2.92 | $6,410.98 | 35.6% |
| 2 | lock-and-coast 1->0.1 | 84.4% | 76.7% | 18.4 | 40.5 | 2.17 | $8,050.89 | 82.2% |
| 3 | constant 0.5 | 95.6% | 74.4% | 21.7 | 38.6 | 2.61 | $12,537.64 | 72.2% |
| 4 | lock-and-coast 1->0.25 | 84.4% | 73.3% | 18.4 | 39.6 | 2.48 | $11,736.54 | 66.7% |
| 5 | constant 0.1 | 90.0% | 67.8% | 36.0 | 43.1 | 2.86 | $3,754.01 | 14.4% |
| 6 | lock-and-coast 1->0.5 | 84.4% | 66.7% | 18.4 | 36.4 | 2.36 | $14,504.72 | 78.9% |
| 7 | constant 1 | 84.4% | 51.1% | 18.4 | 34.6 | 1.76 | $10,145.83 | 90.0% |
| 8 | lock-and-coast 2->0.1 | 27.8% | 21.1% | 13.8 | 44.5 | 0.68 | $4,624.04 | 91.1% |
| 9 | lock-and-coast 2->0.5 | 27.8% | 16.7% | 13.8 | 38.6 | 0.68 | $6,370.94 | 91.1% |
| 10 | lock-and-coast 2->1 | 27.8% | 12.2% | 13.8 | 33.6 | 0.51 | $2,401.79 | 96.7% |
| 11 | constant 2 | 27.8% | 1.1% | 13.8 | 21.0 | 0.30 | $450.00 | 97.8% |

## Interpretation (verified run, 2026-05-28)

- **Live deployment = `constant 1`** (verified: `live_strategies.contract_size=1`, all live fills `quantity=1` = 1 full SI contract). That cell ranks #7: **90.0% blow rate, P(>=2 payouts)=51.1%**, ~1.76 payouts, $10,146 extracted. NOT the size-2 row (size 2 is a hypothetical larger size in the sweep, never deployed).
- **`constant 0.2` is the winner for the stated goal** (max ≥2 payouts, fast): P(>=2)=83.3%, P(>=1)=98.9%, ~2.92 payouts avg, blow rate 35.6%. Note: SI point_value=5000 vs SIL (micro) point_value=1000 → **0.2 ≈ trading 1 micro Silver (SIL) instead of 1 full SI**.
- **Dropping from live `constant 1` → `0.2`**: P(>=2) 51.1% → 83.3%, blow 90.0% → 35.6%. **`constant 0.1`** is safest (blow 14.4%) but slower/smaller (P(>=2)=67.8%, first payout 36d, $3.75k).
- **lock-and-coast is inferior to small constant size**: it runs full size BEFORE the first payout, so the blow risk is front-loaded where coasting can't help.
- Method caveats: linear size scaling (ignores slippage nonlinearity); backtest (no live-friction haircut); `$1,000` min-payout gate is a published value not in FirmConfig; 2nd-payout cadence requires a trade entering on a Wednesday (slight undercount); fractional→physical mapping for SI (0.2≈1 micro SIL) is inferred from point-value ratio.
