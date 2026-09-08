# GAP-4 rollout evidence (#1145)

Production was rechecked on September 8, 2026. The historical zero-clean-session finding is obsolete; the staged drill requirement must be evaluated separately from the presence of its implementation.

## Three-session prerequisite

The deployed evaluator, run against a read-only production export, returns `gate_met=true`. Plans 43–47 are observe-only, unapplied, and have no proposal invariant violations. They resolve to August 31 and September 1–4 respectively, before the September 8 activation drills. These five dates satisfy the minimum without counting Labor Day or weekend reruns. Each selected plan hash and verdict is retained in [the shadow receipt](evidence/1145-2026-09-08/shadow-gate.json).

The original freshness, catalog-publication, and lane-ledger failures no longer prevent clean sessions. An independent live `audit_evidence_velocity_allocator()` returned all seven counters zero.

## Staged production drill

At the 17:38 UTC recheck, `evidence_velocity_release_drill_receipts` had no rows. Plan 51 performed a bounded release and guarded rollback, but its executor reload witness timed out. PR #1736 is repairing recovery accounting; a recovered attempt is not a passed drill. The separately recorded evaluation-only routing pilot in [the platform acceptance report](1095-bounded-acceptance-2026-09-08.md) does not prove execution-fill or faulty-artifact rollback.

Activation remains at stages 1–2, with stages 3–10 disabled. The shadow-session pass alone does not authorize raising these stages. Full acceptance of #1099/#1100 must not be inferred from this narrower evidence report.

## Observer timeout correction

The live journal records the exact removal of seat 1252 and completed reload at 17:26:39 UTC, then its exact addition and completed reload at 17:32:21 UTC. The normal drill observer previously allowed only 180 seconds. Its default is now 600 seconds for each observation phase. This accommodates the demonstrated slow evaluation cycle while retaining immediate service-failure refusal and exact-seat/completed-reload requirements. An elapsed timeout still fails; it never becomes successful evidence. Database rollback remains in the existing `finally` path.

Focused regressions simulate a valid completion at 345 seconds for both removal and addition, missing completion through the 600-second deadline, and immediate service failure. The timeout repair does not turn plan 51 into a passed historical drill.
