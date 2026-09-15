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
