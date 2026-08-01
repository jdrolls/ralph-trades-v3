# Trading-day entry eligibility decision (#1390)

## Rule

For each cell, the drawdown increase is `(max_dd_new - max_dd_old)` multiplied by its largest contract size (or one lot for an empty list). Its cushion is the exported cell-level cushion; older panels without that field use the minimum non-null live-session trailing drawdown. A missing cushion fails closed. Gate A passes when drawdown decreases or consumes no more than the headroom budget; Gate B requires non-negative net-profit delta. Pair verdicts use every evaluated cell and failure precedence no-cushion, DLL-headroom, then profit-regression. A pair is no_effect only when every evaluated cell has zero new Globex entries.

## Policy constant

`headroom_budget_pct = 10`

## Per-pair verdicts

| Instrument | Strategy | Verdict | Cells | Live seats | Bench | Worst DD increase USD | Worst headroom % | Worst profit delta % | Min cushion USD | Globex-reachable seats |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| CL | donchian | rejected_dd_headroom | 4 | 3 | 4 | 7496.75 | 374.837 | -23.3587 | 2000 | 0 |
| CL | orb | rejected_dd_headroom | 3 | 1 | 3 | 8283.61 | 414.18 | -26.0394 | 2000 | 0 |
| ES | bb_squeeze | admitted | 1 | 0 | 1 | -1034.16 | -51.7082 | 5.01138 | 2000 | 0 |
| ES | donchian | rejected_dd_headroom | 2 | 0 | 2 | 6127.6 | 306.38 | -23.3058 | 2000 | 0 |
| ES | orb | rejected_dd_headroom | 1 | 0 | 1 | 1872.93 | 93.6467 | 10.3577 | 2000 | 0 |
| ES | trend_mtf | rejected_dd_headroom | 5 | 3 | 5 | 8361.81 | 418.091 | 8.3613 | 2000 | 0 |
| GC | micro_scalp | rejected_dd_headroom | 3 | 3 | 3 | 10643.4 | 425.734 | 1.49257 | 2000 | 0 |
| GC | orb | rejected_dd_headroom | 3 | 3 | 3 | 2298.45 | 114.923 | 92.3608 | 2000 | 0 |
| GC | stoch_pop | rejected_dd_headroom | 1 | 1 | 1 | 1664.01 | 66.5603 | 49.8287 | 2500 | 0 |
| GC | trend | rejected_dd_headroom | 1 | 1 | 1 | 1375.37 | 68.7687 | 26.1248 | 2000 | 0 |
| HG | donchian | rejected_dd_headroom | 1 | 1 | 1 | 6525.42 | 261.017 | -230.757 | 2500 | 0 |
| HG | orb | rejected_dd_headroom | 3 | 2 | 3 | 10535.1 | 526.755 | -293.471 | 2000 | 0 |
| M2K | bb_fade | rejected_profit_regression | 1 | 1 | 0 | -2126.67 | -106.333 | -448.014 | 2000 | 0 |
| MCL | bb_fade | rejected_no_cushion | 2 | 1 | 1 | 67.9913 | -7.33002 | -85.2518 | 2000 | 0 |
| MCL | donchian | rejected_dd_headroom | 3 | 1 | 3 | 3042.54 | 121.702 | -60.2754 | 2000 | 0 |
| MCL | orb | rejected_dd_headroom | 4 | 3 | 4 | 926.853 | 46.3426 | -34.2544 | 2000 | 0 |
| MES | orb | rejected_dd_headroom | 3 | 3 | 3 | 2098.64 | 104.932 | -182.215 | 2000 | 0 |
| MGC | bb_squeeze | rejected_dd_headroom | 1 | 1 | 1 | 3082.06 | 154.103 | 60.5809 | 2000 | 0 |
| MNQ | donchian | rejected_no_cushion | 4 | 4 | 2 | 2721.16 | 64.9283 | -6.76918 | 2000 | 0 |
| MNQ | micro_scalp | rejected_no_cushion | 3 | 3 | 2 | 1142.15 | 57.1077 | -1.42122 | 2000 | 0 |
| MNQ | orb | admitted | 1 | 1 | 0 | 86.8978 | 4.34489 | 1.95231 | 2000 | 0 |
| MNQ | stoch_pop | admitted | 1 | 1 | 1 | -78.0259 | -3.12104 | 50.9505 | 2500 | 0 |
| MNQ | trend_mtf | rejected_dd_headroom | 4 | 3 | 4 | 5579.53 | 278.976 | -51.2274 | 2000 | 0 |
| MYM | bb_squeeze | rejected_dd_headroom | 2 | 2 | 2 | 1285.29 | 64.2647 | -89.9983 | 2000 | 0 |
| MYM | orb | rejected_dd_headroom | 3 | 3 | 3 | 825.771 | 41.2886 | -304.533 | 2000 | 0 |
| NG | grid_scalp | rejected_dd_headroom | 6 | 2 | 6 | 3299.57 | 164.979 | -114.941 | 2000 | 0 |
| NG | trend_mtf | rejected_dd_headroom | 2 | 0 | 2 | 445.802 | 22.2901 | 24.3233 | 2000 | 0 |
| NQ | bb_squeeze | rejected_dd_headroom | 5 | 4 | 5 | 15192.6 | 759.631 | -68.3577 | 2000 | 0 |
| NQ | donchian | rejected_dd_headroom | 1 | 0 | 1 | 14394.1 | 575.763 | 597.221 | 2500 | 0 |
| NQ | micro_scalp | admitted | 1 | 2 | 1 | 156.569 | 7.82845 | 64.3138 | 2000 | 0 |
| NQ | orb | rejected_dd_headroom | 5 | 4 | 5 | 15844.2 | 792.21 | 90.7568 | 2000 | 0 |
| NQ | stoch_pop | rejected_dd_headroom | 9 | 9 | 8 | 9917.3 | 495.865 | 22.5636 | 2000 | 0 |
| PL | micro_scalp | rejected_dd_headroom | 1 | 0 | 1 | 3908.63 | 195.432 | 106.698 | 2000 | 0 |
| PL | orb | rejected_dd_headroom | 4 | 4 | 4 | 2044.73 | 102.236 | 25.4363 | 2000 | 0 |
| QM | donchian | rejected_dd_headroom | 5 | 2 | 5 | 22749.3 | 1137.46 | -135.719 | 2000 | 0 |
| RTY | micro_scalp | rejected_dd_headroom | 1 | 0 | 1 | 8252.32 | 412.616 | -889.405 | 2000 | 0 |
| RTY | orb | rejected_no_cushion | 8 | 7 | 7 | 4983.87 | 249.193 | -364.428 | 2000 | 0 |
| SI | donchian | rejected_dd_headroom | 5 | 2 | 5 | 7280.97 | 364.049 | 35.3127 | 2000 | 0 |
| SI | micro_scalp | rejected_dd_headroom | 8 | 4 | 8 | 13691 | 684.551 | 29.5546 | 2000 | 0 |
| SI | orb | rejected_dd_headroom | 1 | 1 | 1 | 17593.8 | 879.69 | 36.7835 | 2000 | 0 |
| UB | orb | rejected_no_cushion | 4 | 4 | 3 | 1588.97 | 63.5588 | -18.8125 | 2000 | 0 |
| YM | bb_squeeze | rejected_no_cushion | 2 | 2 | 0 | 2490.02 | n/a | 50.8427 | n/a | 0 |
| YM | donchian | rejected_profit_regression | 2 | 2 | 2 | -275.783 | -13.7891 | -6.42933 | 2000 | 0 |
| YM | micro_scalp | admitted | 1 | 1 | 1 | -2858.59 | -114.343 | 211.649 | 2500 | 0 |
| YM | orb | rejected_no_cushion | 6 | 4 | 5 | 3064.14 | 153.207 | -33.7222 | 2000 | 0 |
| ZB | orb | rejected_no_cushion | 4 | 4 | 3 | 2717.51 | 135.876 | -50.5222 | 2000 | 0 |
| ZF | orb | rejected_dd_headroom | 3 | 3 | 3 | 501.664 | 25.0832 | -199.762 | 2000 | 0 |
| ZN | donchian | rejected_dd_headroom | 2 | 0 | 2 | 1586.61 | 79.3303 | -177.278 | 2000 | 0 |
| ZT | donchian | admitted | 1 | 0 | 1 | -109.624 | -5.4812 | 8.77154 | 2000 | 0 |
| ZT | orb | admitted | 2 | 0 | 2 | -617.946 | -30.8973 | 19.4676 | 2000 | 0 |

## Summary

VERDICTS admitted=7 rejected_dd_headroom=33 rejected_profit_regression=2 rejected_no_cushion=8 no_effect=0 pairs=50
cushion_coverage resolved=139 unresolved=10 cells=149

## Panel provenance

Widened panel: `1390-session-entry-parity-panel-widened.json` — **149/149 cells, 0 failed**,
365d, run on ralph-discovery against the real stitched 1m bar cache on 2026-08-01.

The 15-cell #1388 panel used each strategy's **registered default** parameters. This one runs
one cell per distinct winner across the whole live-seat + FT-bench population, using each
winner's **stored** parameters — 149 winners spanning 50 (instrument, strategy) pairs
(91 both live+bench, 45 bench-only, 13 live-only). That change is what makes the DLL-headroom
gate measurable: deployed winners carry far tighter drawdowns than registry defaults, so the
cushion comparison discriminates instead of rejecting everything.

Cushion coverage: **139/149 cells resolved** (132 `ft_bench_firm`, 4 `mixed`,
3 `prop_farm_account`); 10 unresolved and therefore fail-closed.

## The finding that reshapes AC-3

**All 106 enabled+active live seats read `globex_reachable = false`**, and every admitted pair
reports `globex_reachable_seats = 0`.

The executor gates entries on `SessionConfig.can_enter()` with a NULL → RTH 09:30–16:00 ET
default (`engine/src/live/session.py:168-182`); the fleet's maximum `session_end` is 17:00
(67 seats NULL, 30 at 09:30–16:00, 5 at 08:00–11:30, 3 at 07:00–17:00, 1 at 03:00–11:30). The
18:00–23:59 ET Globex band is therefore structurally unreachable for every live seat today,
and `execution_verify` applies that same window to its counterfactual (the #590/#593
executor-mirror invariant). Both entry models produce an **identical** backtest for these
seats.

So the trading-day model's real exposure is the **discovery/scoring** side — `winners.fresh_*`
(recomputed by `bulk_refresh_winners.py`, which applies no session filter), session-grid
verdicts, archetype certification, and the FT bench — not live entry behaviour.

AC-3 is consequently satisfied by a **measured zero with a named mechanism**, not a vacuous
green check: 0 of 106 live seats require an `execution_verify` re-baseline, because 0 are
exposed to the band. `migrate_trading_day_entry_admissions.py` enforces this structurally via
a reachability guard — an admitted-pair seat whose window never reaches the band is skipped by
name (`SKIPPED_SEAT id=756 reason=not_globex_reachable`) rather than having its evidence reset.
Seat 756 is an `apex` eval on `SimCT-Apex-1` with `role='live'`; resetting its evidence would
drop it out of `execution_verified` and expose it to L3 auto-demote for zero behavioural
change. `--include-unreachable-seats` overrides the guard explicitly.

## Migration state as of this PR

| Step | State |
|---|---|
| Migration `migrate_2026-08-01_trading_day_entry_eligibility.sql` | **APPLIED** to prod (683 seats, 29,610 winners backfilled `calendar_day`; 87 seats stamped `evidence_entry_model='calendar_day'` from existing `execution_verified_at`) |
| 50 pair verdicts | **PERSISTED** to `trading_day_entry_eligibility` |
| Live seats migrated | **0** (0 Globex-reachable; 1 skipped by the guard) |
| Winners migrated | **0 — deliberately deferred**, see below |
| `check_no_mixed_entry_model.py` | **pass**, `seats=106 winners=29610 violations=0 pending=1141` |

The winner-side migration (1,136 winners on the 7 admitted pairs) is **not applied in this
PR**, and this is a sequencing precondition rather than a choice. `bulk_refresh_winners.py`
only learned to honour the admissions in this same PR. Applying the stamp before that wiring
is deployed would let tonight's 23:30 UTC sweep recompute those winners under `calendar_day`
while the column claims `trading_day` — precisely the mixed baseline this issue exists to
forbid. Run after merge + deploy:

```bash
python3 scripts/migrate_trading_day_entry_admissions.py --apply --confirm-database ralph
```

The checker reports the outstanding work as `ENTRY_MODEL_PENDING_MIGRATION rows=1141` and
exits 0: those rows are *un-migrated*, not *mixed* — their stamps still truthfully describe
their stored values. Only an over-claim (a row stamped `trading_day` whose pair is not
admitted) is a hard violation.

## Admitted pairs (7 of 50)

| Instrument | Strategy | Live seats | Bench | Headroom consumed % | Profit delta % | Cushion USD |
|---|---|---:|---:|---:|---:|---:|
| ES | bb_squeeze | 0 | 1 | -51.7 | +5.0 | 2000 |
| MNQ | orb | 1 | 0 | +4.3 | +2.0 | 2000 |
| MNQ | stoch_pop | 1 | 1 | -3.1 | +51.0 | 2500 |
| NQ | micro_scalp | 2 | 1 | +7.8 | +64.3 | 2000 |
| YM | micro_scalp | 1 | 1 | -114.3 | +211.6 | 2500 |
| ZT | donchian | 0 | 1 | -5.5 | +8.8 | 2000 |
| ZT | orb | 0 | 2 | -30.9 | +19.5 | 2000 |

Verdict counts: `admitted=7 rejected_dd_headroom=33 rejected_profit_regression=2
rejected_no_cushion=8 no_effect=0 pairs=50`. The gate discriminates on drawdown (33) rather
than on missing data (8) — that ratio is the check that the rule is measuring what it claims.
