# Certification platform: bounded operating acceptance

On 2026-09-08 the operator authorized revising #1095 to a finite delivery milestone and completing live capacity/canary/rollback evidence that day. The original goal combined delivery of the certification platform with certification of an expanding universe and eventual large-fleet autonomy. Those are different completion boundaries.

## Revised boundary

#1095 accepts the delivered certification platform and an **attended, one-existing-seat, zero-growth sim pilot**. It does not authorize adding seats, changing risk limits, awarding certificates, or enabling unattended campaign writes. The current catalog remains the authority for ongoing certification work.

Acceptance requires:

1. A truthful catalog and candidate-backed completion ledger, with fingerprint provenance retained.
2. Working observe controller, independent watchdog receipts, account reconciliation and activation interlocks.
3. Measured native workload supporting the bounded pilot; state the demonstrated load rather than invent a maximum fleet ceiling.
4. Exactly one existing non-live seat entering canary routing through the guarded production CLI, an explicitly evaluation-only receipt from the running executor processing actual market bars, then a real rollback through that CLI and observed stable hot reload.
5. No net increase in enabled seats and no residual canary designation. All campaign activation stages return to their prior state.

This pilot tests cohort-routing rollback through an actual production state transition and hot reload. Reverting a faulty executor artifact, automatic rollback after failed canary SLOs, and fleet-wide canary-first deployment remain unproven by this pilot. Full-fleet capacity and unattended staged activation remain acceptance requirements of #1099/#1100. Their gates remain unchanged. Closing this delivery milestone does not close those issues or represent the 299 unresolved candidate-backed keys as certified/external blockers.

## Capacity model

The old 60% coverage gate asks whether a large fraction of strategies happen to generate fills in one four-minute bucket. That is an excitation requirement for a fleet-scale test; it is not a necessary prerequisite to changing the diagnostic routing of one already-running seat. Sparse signals do not establish infrastructure failure, and observed throughput does not establish unused headroom.

The pilot therefore adds **zero** accounts, positions, synthetic signals or order traffic. Ordinary strategy-generated traffic continues independently. Its canary feature is the log-only `canary_selfcheck`, extended in reviewed PR #1730 with a separately labeled evaluation-only receipt; it leaves signal generation and order behavior identical. Capacity evidence is a measured lower bound under the existing workload, not a promoted `campaign_safe_capacity_measurements` ceiling. The full-fleet gate deliberately remains unproven.

From 13:30 UTC through 16:27:42 UTC, 90 enabled numbered sim bench accounts produced 229 native fills across 54 accounts. In the 14:12–14:16 UTC bucket, 12 of these accounts produced 14 native fills. Native execution-to-Ralph delivery p95 was 73.6412 ms; no negative delivery lag was present. This proves observed multi-account throughput at that load; it does not prove 12 simultaneous open orders or a 90/160/600-account stress ceiling. The first candidate, 1257 / SimRalph-45, is one of those 12 accounts. It had no natural signal during its bounded observation window and was rolled back without claiming a pass. The second candidate is 1072 / SimRalph-94, another already-running sim bench seat; neither designation adds load.

Evidence: [capacity observation](evidence/1095-2026-09-08/capacity.json). The query joins current enabled sim bench accounts, requires exact numbered SimRalph names, and positively requires `matched_order` or `matched_position` classifications. Revalidation with that stricter predicate reproduced every capacity value exactly. It changes no database rows.

Native resource sample at 16:35:18–16:35:28 UTC: 0.6203 CPU-core equivalents on 8 logical processors, 836,890,624 bytes working set, and 5,634,484 KiB free physical memory. This short sample corroborates current operation; it is not a saturation or reconnect test. See [native resource sample](evidence/1095-2026-09-08/nt-resources.json).

## Live canary and rollback

Attempt 1: designation event 1 at 16:27:12 UTC; actual executor hot reload at 16:29:02; guarded rollback event 2 after no natural signal; stable hot reload at 16:37:32. This attempt is **not exercised**, not a passed execution canary.

Attempt 2: guarded designation of flat seat 1072 at 16:37:47 UTC, stable→canary hot reload at 16:43:33. It produced no new entry signal and was rolled back before the 17:00 UTC stop point; stable hot reload at 16:55:07. This is also **not exercised** for entry-path evidence.

The operational lesson is that a diagnostic routing test should not depend on a strategy deciding to enter a trade. PR #1730 adds `executor_canary_evaluation` after successful strategy evaluation of real market bars. Its `evidence_kind=evaluation_only` cannot satisfy existing fill/certification/deployment gates. Independent GLM complete-diff and security review passed; 31 canary/router/seat-manager tests passed. It was merged as `19a1d6f` and deployed to the live executor with a process-bound restart receipt (PID 1086765). Discovery was not promoted or restarted.

Attempt 3 designated seat 1257 at 16:59:35.949 UTC (event 5). The running executor, PID 1086765, loaded the canary revision at 17:02:19.392. At 17:04:43.487 it emitted:

```text
executor_canary_evaluation: strategy_id=1257 role=bench executor_revision=canary bar_time=2026-09-08 17:03:00 signal_rows=3000 evidence_kind=evaluation_only
```

The guarded CLI rolled it back at 17:05:26.629 (event 6), and the same executor process completed its stable reload at 17:05:38.524, before the 17:20 stop deadline. The independent 17:06:04 database snapshot confirms both attempted seats stable, zero canaries globally, 129 enabled strategies and 90 enabled sim bench strategies. Stages 1–2 remain enabled and 3–10 remain disabled. An earlier attempt to designate seat 1257 was refused while its position record remained open; it was retried only after the executor independently reconciled that record closed.

Evidence: [six persisted transition events](evidence/1095-2026-09-08/seat-events.json), [process-tagged runtime journal](evidence/1095-2026-09-08/runtime-journal.json), [final rollback result](evidence/1095-2026-09-08/attempt3-rollback.json), and [independent post-state](evidence/1095-2026-09-08/post-state.json). All six event hashes were independently recomputed from canonical event details and matched. CLI receipt hashes match the persisted events. The journal supplies the evaluation and hot-reload evidence; the CLI output alone does not.

All five revised acceptance criteria are satisfied for this bounded pilot. No execution-fill canary, faulty-artifact rollback, certified capacity ceiling, or unattended activation pass is claimed.


## Platform acceptance evidence

[Authenticated platform snapshot](evidence/1095-2026-09-08/platform-status.json), captured at 17:00:16 UTC: catalog 990 keys / 1,485 exact targets, 4 certified keys; candidate-backed population 429, 126 externally blocked, 299 unresolved. Planned/applied observe accounting, ledger counters, certificate numerator reconciliation, watchdog freshness, producer freshness, and controller-cycle checks pass. Stages remain at 2; full-capacity and staged execution-drill gates remain blocked.

Earlier reviewed production fixes: #1715/#1717 secured activation evidence and restored watchdogs; #1718/#1719 fixed observe-mode independent accounting; #1720/#1723 fixed restricted receipt delivery; #1724/#1725 corrected API accounting and certificate-marker interpretation; #1726 corrected zero-write weekend observations; #1727 separated cold inventory from enabled capacity demand. These are delivered platform capabilities, not certification grants.

The pilot uses the production [guarded seat manager](https://github.com/jdrolls/ralph-trades-v3/blob/19a1d6f/scripts/canary_seat_manager.py): parent-row lock, role check, current-revision comparison, open-position refusal, one-row update and audit event in one transaction. The CLI's `dry_run=false` result is paired with independent database event/post-state evidence below; the guard output alone is not treated as proof of completion.

The log-only feature and its evaluation call site were independently reviewed in [PR #1730](https://github.com/jdrolls/ralph-trades-v3/pull/1730#issuecomment-5588804417). Targeted canary routing/seat-manager/plumbing tests: 31 passed. Two optional feed-dependent suites were skipped in the local audit environment; no pass is claimed for those suites. No production DB writer, deploy trigger, order/risk decision or certification threshold was added by that patch.
