# GAP-4 rollout evidence (#1145)

Production was rechecked on September 8, 2026. The historical zero-clean-session finding is obsolete; the staged drill requirement must be evaluated separately from the presence of its implementation.

## Three-session prerequisite

The deployed evaluator, run against a read-only production export, returns `gate_met=true`. Plans 43–47 are observe-only, unapplied, and have no proposal invariant violations. They resolve to August 31 and September 1–4 respectively, before the September 8 activation drills. These five dates satisfy the minimum without counting Labor Day or weekend reruns. Each selected plan hash and verdict is retained in [the shadow receipt](evidence/1145-2026-09-08/shadow-gate.json).

The original freshness, catalog-publication, and lane-ledger failures no longer prevent clean sessions. An independent live `audit_evidence_velocity_allocator()` returned all seven counters zero.

## Staged production drill

At the initial 17:38 UTC recheck, `evidence_velocity_release_drill_receipts` had no rows. Plan 51 had performed a bounded release and guarded rollback, but its executor reload witness timed out. Reviewed PR #1736 subsequently deployed as `7f70690`; plan 51 now has `scope=restored-only`, `outcome=recovered_not_passed`. It is not counted as a passed drill.

After that deployment, **committed drill plan 52 passed** through the normal attended runner, using source plan 50 and exact simulation bench seat 1252 / SimRalph-19. This was not `--transaction-only`. The sequence was:

| Evidence | UTC time / result |
|---|---|
| Guarded committed release | 17:56:12.115832; enabled inventory 129 → 128 |
| Exact removed-seat change, then completed executor reload | 17:58:07.898 → 17:58:08.135 |
| Guarded committed rollback | 17:58:10.530843; enabled inventory restored to 129 |
| Exact added-seat change, then completed executor reload | 18:01:30.522 → 18:01:30.665 |
| Runner exit | 0, `outcome=passed`, `scope=one-seat-release-restore` |

The [persisted receipt](evidence/1145-2026-09-08/committed-drill.json) was independently read from production and matched the successful CLI proof exactly. Its baseline and restored inventories are identical; the intermediate inventory removes only seat 1252. All three seven-counter audits are zero. Broker checks after release and restoration show no positions or working orders on the selected account. Activation authority transitions 13/14 are transaction-local; the seat release and restoration are externally visible committed transitions with completed executor reloads.

The [independent post-state](evidence/1145-2026-09-08/post-drill-state.json), captured at 18:02:35 UTC, confirms the rolled-back action, 129 enabled strategies, zero allocator audit counters, and stages 3–10 disabled. PR #1737's 600-second observer was essential: restoration took about 200 seconds after rollback and would have exceeded the former 180-second deadline.

**#1145 remains open for its separate canary-controller requirement.** The same post-state has zero canary rollout events and zero real canary-session observations. The separately recorded evaluation-only routing pilot in [the platform acceptance report](1095-bounded-acceptance-2026-09-08.md) does not prove execution-fill or faulty-artifact rollback. #1097 tracks the missing authoritative real canary-session producer; its verifier retains the two-session / 24-hour minimum. #1099/#1100 retain their broader capacity and activation acceptance requirements.

Activation remains at stages 1–2, with stages 3–10 disabled. The shadow-session pass alone does not authorize raising these stages. Full acceptance of #1099/#1100 must not be inferred from this narrower evidence report.

## Observer timeout correction

The live journal records the exact removal of seat 1252 and completed reload at 17:26:39 UTC, then its exact addition and completed reload at 17:32:21 UTC. The normal drill observer previously allowed only 180 seconds. Its default is now 600 seconds for each observation phase. This accommodates the demonstrated slow evaluation cycle while retaining immediate service-failure refusal and exact-seat/completed-reload requirements. An elapsed timeout still fails; it never becomes successful evidence. Database rollback remains in the existing `finally` path.

Focused regressions simulate a valid completion at 345 seconds for both removal and addition, missing completion through the 600-second deadline, and immediate service failure. The timeout repair does not turn plan 51 into a passed historical drill.
