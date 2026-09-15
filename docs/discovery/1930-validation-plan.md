# Fee-independent discovery validation plan

Declared before running policy comparison, 2026-09-15.

## Objective

The user chose fast passing subject to recent strength and acceptable risk.
Keep a reliability alternative. Research eligibility is independent of execution
certificates and paid fees. Do not change account assignments or place orders.

## Comparison design

Use frozen historical decision times. A candidate must have been discovered and
validated by the decision time; inputs must include only bars and rule versions
available then. A current backtest covering an earlier date does not establish
historical availability. Missing availability provenance is an exclusion, not
permission to assume availability. Record exclusion counts over the entire
inventory, including missing equity paths and unsupported product sizing.

Split chronological decision dates into calibration and final evaluation blocks.
Embargo the full outcome horizon between these blocks. Select policy thresholds
on calibration only. Compare old economic selection and proposed quality
selection on the same available population. Report when the old policy cannot
be reconstructed; do not substitute current cash ranks for historical ranks.

Measure passing by 3, 5 and 10 trading sessions, pass/failure/expiration within
30 calendar days, path drawdown, shortlist turnover, nearby-parameter stability
and sensitivity to outlier cash receipts. Include no-trade waiting time from
the decision time. Preserve right-censored starts and report probability bounds
rather than interpreting unknown outcomes as observed failures or successes.
Use nonoverlapping outcome blocks for independence accounting; raw overlapping
start count is not an independent sample count.

## Release gate

Successful parsing, CI and client/server agreement do not validate recommendation
quality. If historical information cannot support a comparison, report that
limitation and keep the new policy explicitly unvalidated. Do not mark the
historical acceptance gate passed or promote an unqualified recommendation.
Live acceptance must exercise the installed natural-language/concise CLI flow,
then product-specific intent, then optional account/cost context. Retain old
pinned economic publications and check stable ordering across page sizes.

## Initial relevance findings

Both production hosts and origin/main were at
`54367bbbc31ee25554713dbbc5d74436a37996ad`, the issue baseline. The scheduling
label was cleared by the user's explicit implementation request. The existing
evaluation publication contains 231 rows from a 46,919-row inventory; cash
horizon restrictions exclude 189 additional otherwise eligible candidates.

The old publisher samples trade-bearing session dates, starts the clock at the
first trade, and requires 90 calendar days of cash coverage. Its mean pass time
is conditional on successful starts. The legacy winner report exposes
`apex_avg_days` from persisted discovery results with a different simulation
population. These values must retain distinct provenance and labels.

The weekly recent proxy returns zero below ten trades; bulk refresh returns
null. A shared definition will preserve null for insufficient observations and
zero for observed nonpositive performance. Ten trades remains a display
convention, not a calibrated recommendation threshold.

## Full supported-timeframe extension (declared before replay)

The initial 50-candidate NQ/MNQ study and 150-candidate broader study are
retained, including their negative results. Review found an implementation
restriction that excluded supported 5m/15m parameter sets. The next replay
removes that restriction using the canonical signal alignment and 1m execution
clock. It also removes the bounded sample cap for all 22 instruments attested
by the existing broader source manifest. Candidate admission remains based on
availability, identical strategy source, parameters, and source coverage only.

April 20 calibration, July 1 holdout, the original threshold grid, 30-day
outcome horizon, and 21/45-day diagnostic sensitivities remain unchanged.
This is a development extension after observed negative results, not a newly
untouched confirmatory study. No July or August outcome may be used to choose
thresholds. A zero qualifying calibration sample cannot validate recommendation promotion.
It does not prevent an explicitly unvalidated research-only release with no
endorsed picks; that release must report the negative result and demonstrate
abstention rather than claim ranking efficacy.
Raw outputs, source hashes, exclusions, and prior reports must be preserved.

The supported-timeframe replay uses the existing canonical HTF entry alignment.
Native 1m behavior retains the next-bar entry offset. The initial retained
reports contain only native-1m parameter sets; added 5m/15m rows are newly
computed evidence, not numerically comparable archived historical metrics.
A bounded process-local session-coverage cache hashes every normalized UTC
timestamp. It changes repeated source preparation only. The pre-cache partial
run is retained, and every overlapping result will be compared with the final
run before interpreting it. Run limits, worker count, HTF configuration, and
runner hash are recorded with the final report.

## API population fields

Publication population counts describe the immutable source inventory, before
request selectors. Filtering never rewrites that provenance.

| Field | Meaning |
| --- | --- |
| `population.inventory_count` | All captured inventory rows before evidence exclusions |
| `population.candidate_count` | Published candidates before request filters |
| `population.excluded_count` | Source inventory excluded before publication |
| `population.filtered_candidate_count` | Published candidates matching supplied selectors; present when filters apply |
| `pagination.total` | Qualified shortlist population after filters, before page slicing |
| `research_pagination.total` | Matching research-only population, before research page slicing |

A client must not label the immutable `candidate_count` as the count matching
a filtered request. Product and plan selectors use exact published catalog
values; unmatched selectors produce no matching candidates, not fuzzy matching.
