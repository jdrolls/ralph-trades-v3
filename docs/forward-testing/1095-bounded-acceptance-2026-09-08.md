# Certification platform: bounded operating acceptance

On 2026-09-08 the operator authorized revising #1095 to a finite delivery milestone and completing live capacity/canary/rollback evidence that day. The original goal combined delivery of the certification platform with certification of an expanding universe and eventual large-fleet autonomy. Those are different completion boundaries.

## Revised boundary

#1095 accepts the delivered certification platform and an **attended, one-existing-seat, zero-growth sim pilot**. It does not authorize adding seats, changing risk limits, awarding certificates, or enabling unattended campaign writes. The current catalog remains the authority for ongoing certification work.

Acceptance requires:

1. A truthful catalog and candidate-backed completion ledger, with fingerprint provenance retained.
2. Working observe controller, independent watchdog receipts, account reconciliation and activation interlocks.
3. Measured native workload supporting the bounded pilot; state the demonstrated load rather than invent a maximum fleet ceiling.
4. Exactly one existing non-live seat entering canary routing through the guarded production CLI, a receipt from the running executor's actual signal path, then a real rollback through that CLI and observed stable hot reload.
5. No net increase in enabled seats and no residual canary designation. All campaign activation stages return to their prior state.

Full-fleet capacity and unattended staged activation remain acceptance requirements of #1099/#1100. Their gates remain unchanged. Closing this delivery milestone does not close those issues or represent the 299 unresolved candidate-backed keys as certified/external blockers.

## Capacity model

The old 60% coverage gate asks whether a large fraction of strategies happen to generate fills in one four-minute bucket. That is an excitation requirement for a fleet-scale test; it is not a necessary prerequisite to changing the diagnostic routing of one already-running seat. Sparse signals do not establish infrastructure failure, and observed throughput does not establish unused headroom.

The pilot therefore adds **zero** accounts, positions, synthetic signals or order traffic. Its canary feature is the existing log-only `canary_selfcheck`; it leaves signal generation and order behavior identical. Capacity evidence is a measured lower bound under the existing workload, not a promoted `campaign_safe_capacity_measurements` ceiling. The full-fleet gate deliberately remains unproven.

From 13:30 UTC through 16:27:42 UTC, 90 enabled numbered sim bench accounts produced 229 native fills across 54 accounts. In the 14:12–14:16 UTC bucket, 12 of these accounts produced 14 native fills. Native execution-to-Ralph delivery p95 was 73.6412 ms; no negative delivery lag was present. This proves observed multi-account throughput at that load; it does not prove 12 simultaneous open orders or a 90/160/600-account stress ceiling. The first candidate, 1257 / SimRalph-45, is one of those 12 accounts. It had no natural signal during its bounded observation window and was rolled back without claiming a pass. The second candidate is 1072 / SimRalph-94, another already-running sim bench seat; neither designation adds load.

Evidence: [capacity observation](evidence/1095-2026-09-08/capacity.json). The query joins current enabled sim bench accounts, requires exact numbered SimRalph names, and excludes known synthetic/test classifications. It changes no database rows.

Native resource sample at 16:35:18–16:35:28 UTC: 0.6203 CPU-core equivalents on 8 logical processors, 836,890,624 bytes working set, and 5,634,484 KiB free physical memory. This short sample corroborates current operation; it is not a saturation or reconnect test. See [native resource sample](evidence/1095-2026-09-08/nt-resources.json).

## Live canary and rollback

Attempt 1: designation event 1 at 16:27:12 UTC; actual executor hot reload at 16:29:02; guarded rollback event 2 after no natural signal; stable hot reload at 16:37:32. This attempt is **not exercised**, not a passed execution canary.

Attempt 2: guarded designation of flat seat 1072, recorded in [attempt2-designate.json](evidence/1095-2026-09-08/attempt2-designate.json). Evidence collection in progress. No completion claim is valid until the live receipt and rollback are recorded below.
