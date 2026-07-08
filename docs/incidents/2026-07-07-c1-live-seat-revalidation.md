# C1 Live-Seat Honest Revalidation — 2026-07-07

Issue: #857
Related: #827, #856, #862

## Summary

After the 2026-07-07 23:30 UTC winner re-eval window, the C1 follow-up was executed against the 10 active `role='live'` seats.

Operational result:

- `live_positions.closed_at IS NULL` pre-check: `0` open positions.
- Ralph-discovery data freshness check: latest `daily_bars` date `20260707`; latest stitched NT cache mtime `2026-07-07 22:34`.
- Active live cohort: 10 winners.
- Real `rebacktest_winners --winner-id` runs:
  - 6 winners rewrote `runs.raw_results` successfully.
  - 4 metal winners hit the #822 coverage guard (`coverage_days=12`, `min_required_days=30`) and did **not** overwrite `raw_results`.
- `score_winners_for_firms.py --winner-id` was run for each active live winner.
- Honest-floor demotion removed `150` `winner_firm_scores` rows total: 10 winners × 15 firm/size rows.
- Post-check confirmed all 10 active live winners now have `0` `winner_firm_scores` rows.
- No deploy, restart, or live-executor service mutation was performed.

## Live winners demoted from funded-candidate scoring

| Seat | Winner | Strategy | Instrument | Execution status | Fresh PF | Firm-score rows after |
|---|---:|---|---|---|---:|---:|
| SimCT-Apex-1 | `4e6b6f75` | donchian | CL.v.0 | grandfathered | 0.87396187 | 0 |
| SimCT-Bulenox-1 | `9b34fa13` | stoch_pop | SI.v.0 | grandfathered | 0.65584683 | 0 |
| SimCT-Goat-1 | `2398ffa4` | orb | MNQ.v.0 | grandfathered | 0.80321854 | 0 |
| SimCT-Goat-2 | `b98a36d1` | stoch_pop | MGC.v.0 | grandfathered | 0.96399575 | 0 |
| SimCT-Goat-3 | `2c02e69a` | orb | MCL.v.0 | grandfathered | 0.97281860 | 0 |
| SimCT-Tradeify-1 | `b6e099c8` | donchian | MES.v.0 | grandfathered | 0.89500410 | 0 |
| SimCT-Tradeify-2 | `616dadb7` | orb | MCL.v.0 | grandfathered | 0.82488710 | 0 |
| SimCT-Tradeify-3 | `8cb024dd` | orb | MGC.v.0 | grandfathered | 0.86345166 | 0 |
| SimRalph-4 | `5e200c7c` | trend_mtf | ES.v.0 | execution_verified | 0.80237820 | 0 |
| SimRalph-5 | `a879aabc` | orb | GC.v.0 | execution_verified | 0.58862560 | 0 |

## Notes

This demotes the winners from funded-candidate scoring (`winner_firm_scores`) rather than disabling the active live seats directly. Direct live-seat disabling remains governed by the live-executor kill-switch / demote path and the #83 open-position guard.

The 4 metal winners that hit the coverage guard should not have `raw_results` overwritten until full-history stitched data is available, but their current `winners.fresh_*` scores already failed the honest floor and were sufficient for funded-candidate demotion.
