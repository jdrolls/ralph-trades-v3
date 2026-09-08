# Campaign #1095: current-build decision packet

Read-only production checks on 2026-09-08 confirm that this epic remains relevant.
The original 136-key planning baseline is superseded by the generated catalog;
neither that baseline nor historical certificate counts are completion evidence.

## Observed production state

| Evidence | Result |
|---|---|
| Current catalog snapshot | 19, generated 2026-09-08 00:02:07 UTC |
| Current population | 990 distinct keys / 1,485 exact targets |
| Certified in current catalog | 4 distinct keys / 8 exact targets |
| Remaining target lifecycle | 1,188 blocked; 193 candidate-backed; 78 theoretical; 12 certifying; 6 eligible |
| Blocked-target reasons | 1,185 roll; 3 enrollment guard |
| Owner allocator audit | `(0,0,0,0,0,0,0)` |
| Exact #1099 repair receipt | `1099:bench479:live629`, `restore_retired_enrollment` |
| Latest immutable plan | 50, observe, input 2026-09-08 00:04:28 UTC |
| Plan 50 producer freshness | catalog, archetype verifier, and seat evidence all fresh |
| Activation registry | stages 1–2 enabled; stages 3–10 disabled |
| Latest independent reverse check inspected | 39, 2026-09-07 15:01:24 UTC, degraded |

The deployed shadow evaluator reports `gate_met=true` with six session dates:
August 31, September 1–4, and September 7. These are evaluator results, not a new
operator sign-off on every session. Its RTH witness is live bars, not an exchange
holiday calendar. Plans 48 and 50 are clean; plan 49 reports stale archetype
verification. Repeated weekend plans are not additional distinct sessions.
The older issue notes claiming a missing ledger repair and `0/3` are stale.

The 18 non-superseded `archetype_verified` certificate rows are a different
population from current catalog coverage. They must not replace the current
catalog's four certified distinct keys in the campaign numerator.

## Remaining gates

1. PR #1511 remains held for independent complete-diff and dedicated security
   review. Following the initial Claude OAuth failure, the operator selected
   GLM 5.3 Flash through OpenCode. The Z.ai coding-plan route works. Its security
   review identified an unsatisfiable drill evidence gate; drill transitions now
   use the shared complete-evidence contract, with re-review required before merge.
2. The old Actions billing failure is cleared: rerunning workflow 32833099425
   passed both API and dashboard dependency audits. A subsequent branch update
   still needs checks on its new head.
3. Production lacks `campaign_activation_drill_canary_requests`; the new drill
   executable and request-poll timer are not deployed. The protected
   `campaign-reverse-check-db.env` file is absent on both deployment hosts.
   Provision the distinct reader/writer identities through the reviewed
   migration contract before switching either producer to this PR's code.
4. Reverse-check receipt 39 reports an unmeasured capacity ceiling and four
   disabled/missing discovery timers, in addition to plan 49's stale verifier.
   Those are not proof of safe capacity or a completed activation drill.
5. Genuine current-fingerprint certification and the remaining acceptance
   evidence are still required. Neither merging this PR nor an activation
   boolean can close the campaign.

A subsequent read of receipt 40 (2026-09-08 15:01 UTC) showed the discovery timer
checks healthy. Its remaining failures were unmeasured capacity and two unapplied
observe-only proposals. The latter is a gate defect: observe plans must not apply
their proposals. The producer now reads persisted plan mode, expects zero writes
in observe mode, and rejects missing mode/count evidence or any observe-mode write.
A fresh read-only capacity probe observed 13 concurrent fillers among 90 enabled
seats, below the unchanged 60% evidence floor, so capacity remains unproven.

## Verification of the held branch against current main

The branch was merged with main without conflicts. Focused validation passed:
194 Bun tests (950 assertions), 87 Python tests, the disposable PostgreSQL drill
migration harness, the reverse-check receipt migration harness, and 11 unit
deployment assertions. The receipt harness initially reached the image's
temporary initialization server before its test database existed. Waiting for
the final TCP listener fixes that fixture startup race; the identity check still
pins the disposable in-container database before any DDL.

This branch changes deployment configuration (a request-poll timer and producer
credentials) and adds unattended receipt writes. These require the dedicated
review; the passing fixture tests do not authorize skipping it. No production
mutation, activation, service restart, or deployment occurred during this audit.
