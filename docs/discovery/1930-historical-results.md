# Historical discovery comparison

Report format `discovery-historical-experiment/v2` describes the retained bounded
experiment. The manifest-driven runner now emits `v3`, which additionally binds
the selected symbols and source-manifest hash. Old reports retain their original
version and are not relabeled as newly produced evidence.

## Bounded NQ/MNQ experiment, 2026-09-15

This experiment did **not** validate recommendation thresholds. No candidate
qualified in either calibration or holdout. The result is retained before
extending source coverage; it must not be replaced by a more favorable run.
The machine-readable summary is `1930-bounded-historical-result.json`; its
`source_report_sha256` binds the complete report retained in the attended
artifact archive on Jarvis.

The frozen decisions were April 20 (calibration) and July 1 (holdout), with
30-calendar-day outcomes and a full outcome-horizon embargo between blocks.
Selection used only prior information. Fifty deterministic candidates from
the original discovery-qualified winner cohort were replayed. Calibration
had 50 usable rows; holdout had 19 NQ rows. The 31 MNQ holdout exclusions lacked
expected prior market sessions in May and were not counted as failures.

| Result | Calibration | Holdout |
| --- | ---: | ---: |
| Admissible candidate rows | 50 | 19 |
| Proposed quality shortlist | 0 | 0 |
| All-candidate passes / failures / expirations | 1 / 22 / 27 | 5 / 10 / 4 |

All 19 holdout candidates had nonpositive recent net results and drawdown
above $1,500. Subsequent passes among those candidates do not justify relaxing
the prior-information gates. The cash-first baseline selected one candidate,
which failed with modeled maximum drawdown $2,107.21. This is cash ordering
**before** the execution-certificate gate: historical certificate state was
unavailable. The $59 evaluation / $0 activation scenario is a modeled scenario,
not a recovered historical fee quote.

These observations support abstention in this sample. They do not estimate
performance of a qualifying recommendation, validate the threshold grid,
establish superiority across instruments, or provide independent evidence
from 50 time blocks. Parameter variants share only two decision dates.
Near-parameter shortlist stability is unidentifiable when no variant qualifies.
Date-window and payout-outlier sensitivity remain separate requirements.

## Source lineage

Jarvis retains the original stitched NQ/MNQ prefixes through April 17. April 18
refresh-log receipts corroborate their row counts. July feature frames admit
only daily files whose retained change and modification times precede July 1.
The archive owns its covered prefix; later conflicting overlaps resolve by
explicit latest-known modification time. Per-file hashes, stat times, conflict
counts and frame hashes are retained in manifests. These receipts are not
signed historical content hashes; that evidentiary limitation remains visible.

Outcome files are used only after each decision. No later file replaces a
prior feature bar. Current replay derives session-close flags from timestamps
for **both** compared policies. Cached archive flags disagree with the current
canonical mask on 33,108 NQ rows and 34,788 MNQ rows. Therefore archived legacy
performance is not treated as equivalent replay output. Archived artifacts
establish candidate identity/availability; all comparison metrics are rerun.

## Broader coverage extension

The NQ/MNQ restriction was a bounded first experiment, not an evidence-based
instrument exclusion. Jarvis has dated prefixes for additional instruments.
The extension admits symbols by source availability and coverage only, retains
the same frozen decisions and gates, and records every exclusion. The initial
negative result remains part of the report. Recommendation promotion remains
blocked until independent review supports the calibration and holdout evidence.

## Completed 150-candidate broader replay

The original broader replay is preserved with SHA-256
`e350257bada97732a60bff69c93734284427fe390a91b94fa07eb4725dff82db`.
Independent source-hash and completed-session auditing removed 16 rows whose
source files ended before the decision cutoff. The audited report is
`historical-broader-coverage-audited.json`, SHA-256
`836784ebe5f2a6f5976fc81dee67aca7cd9b229fe77822c3280c2086aab6cd74`,
retained under `/home/jdrolls/ralph-artifacts/1930` on Jarvis.

The corrected sample contains 149 calibration rows (8 passes, 91 failures,
50 expirations) and six NQ holdout rows (1 pass, 4 failures, 1 expiration).
No candidate met the predeclared quality gates. The 21/45-day fixed-policy
recent-window diagnostics also selected no holdout candidate. The cash-mean
leader failed; median and leave-largest-out cash selected a different leader
that expired. Parameter-neighbor stability remains unidentifiable in this
six-row holdout. These are descriptive results, not calibrated policy approval.

The full supported-timeframe extension now removes the runner's arbitrary
1m-only restriction and sample cap. Its 1,411 admitted candidates retain the
same April/July dates and threshold grid. Earlier negative reports remain
part of the evidence; the extension does not erase or replace them.

## Historical numeric-rule audit

The March 15 source revision `e7a484027d44c11891c5192dcb9874dcafc11c6a`
records a $50K evaluation, $3,000 target, $2,000 intraday trailing drawdown,
six contracts, zero minimum days, no evaluation consistency rule, and
30-calendar-day expiry in `docs/RALPH_5.0_PRD.md`. Those numeric settings
match the current explicit replay scenario.

There is a material historical inconsistency: the March generic account
configuration stores a $1,000 daily-loss limit, while the same dated PRD
states that intraday evaluations have no daily-loss limit. This replay uses
the documented no-DLL evaluation scenario for both comparison policies.
It does not claim to reproduce the contradictory historical implementation.
The retained `historical-numeric-rule-audit.json` records this distinction.
Platform-specific historical permission, instrument permissions, certificates,
and historical fee quotes are not established by this numeric audit.

## Completed full replay and additional decision-date diagnostic

The full 1,411-candidate replay and the fixed-policy August NQ diagnostic are
complete. See `1930-review-status.md` and the linked issue record for their
counts, hashes, release receipts, and limitations. Both retain negative findings;
no recommendation policy was promoted. Earlier bounded reports above remain
unchanged historical records, not the final population totals.
