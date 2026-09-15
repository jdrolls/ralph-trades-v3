# Discovery metric lineage

## Evaluation score baseline

`engine/src/core/apex.py::score_for_eval` computes
`min(100, 80 * pass_rate_90d + max(0, 20 * (1 - avg_days_to_pass / 30)))`.
A nonpositive pass rate returns zero. The comment promising all 20 speed points
at five days does not match the formula: five days contributes 16.67 points.
The score has no recent-profitability, freshness, sample-quality or forward
consistency gate. It is therefore retained as a legacy score, not used as the
new recommendation policy.

## Why the two pass-time values are not interchangeable

The reported 13.355556 and 5.083333 values came from different stored products.
They are both conditional on successful attempts; neither is an unconditional
probability of passing quickly.

The source run is `97c8656d-14f5-4104-9b61-f220ebdada57`, recorded July 7,
2026, with backtest bounds July 7, 2025 through July 7, 2026. Its persisted
`raw_results.v5.eval.avg_days_to_pass` and `raw_results.apex.phase1.avg_days`
both equal **13.355555555555556**, directly proving the winner-field mapping.
The raw result has 141 tradeable backtest days and a 90-day pass-rate field,
but does not preserve the individual passing starts or their durations.

The corrected **5.083333333333333** is directly present in the retained
economic publication: **12 passing starts out of 19 sampled starts**, with
57 recent censored starts reported separately. Its source revision is
`54367bbbc31ee25554713dbbc5d74436a37996ad`. The retained publication file hash
is `7ae7b8503f4659fc4fcd8292a519258b70076b652916e218014f40d48892c75f`.
It does not retain individual start durations either. We therefore prove
which aggregate produced each display, rather than infer start counts or
duration sums from the rounded decimals.

| Measurement | Population and clock | Availability condition |
| --- | --- | --- |
| Persisted winner `apex_avg_days` (13.355556 in the issue observation) | Legacy discovery result; the current `_run_eval_simulation` uses trade-bearing starts in its lookback window and measures successful calendar-day durations. The persisted row does not itself freeze its historical producer revision. | Evaluation follow-up, legacy model and stored winner result |
| Immutable economic publication `avg_days_to_pass` (5.083333 in publication 1 / epoch 6) | Corrected replay, purchased-product rules, trade-bearing starts in a 365-day window; clock starts at the selected trade. `evaluation_lifecycle` averages durations among passing attempts. | Starts must first have complete 90-calendar-day cash follow-up |
| Discovery five-session pass lower bound | Every declared market-session decision start, including starts with no trades; failed and expired starts remain in the denominator. Calendar expiry and trading-session deadlines are separate. | Evaluation-only follow-up; incomplete starts remain as explicit probability bounds |

The economic publication excludes the newest starts without complete cash
follow-up. It also uses a corrected execution path and an explicit product
scenario. The stored winner metric cannot be subtracted from that measurement
to attribute the difference to one cause: its exact original start-level
artifact and producer identity have not been recovered. This is a retained
lineage limitation, not a claim that the numerical gap has been reproduced.

Explorer retains its legacy metric with a legacy label, and shows pinned
discovery evidence separately. FindStrategy and the discovery panel consume
the same publication and expose lower/upper bounds, completed and censored
sample counts. Neither replaces or relabels historical economic publications.
