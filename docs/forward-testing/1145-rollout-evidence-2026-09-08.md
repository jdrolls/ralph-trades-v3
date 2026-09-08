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

**Earlier hold (18:02 UTC):** the canary producer and its accepted verification were then missing, so #1145 remained open. That delivery hold is resolved by #1741/#1743 and the closeout below. The recorded zero canary rollout events and zero real session observations remain historical facts. The separately recorded evaluation-only routing pilot in [the platform acceptance report](1095-bounded-acceptance-2026-09-08.md) still does not prove execution-fill or faulty-artifact rollback.

Activation remains at stages 1–2, with stages 3–10 disabled. The shadow-session pass alone does not authorize raising these stages. Full acceptance of #1099/#1100 must not be inferred from this narrower evidence report.

## Observer timeout correction

The live journal records the exact removal of seat 1252 and completed reload at 17:26:39 UTC, then its exact addition and completed reload at 17:32:21 UTC. The normal drill observer previously allowed only 180 seconds. Its default is now 600 seconds for each observation phase. This accommodates the demonstrated slow evaluation cycle while retaining immediate service-failure refusal and exact-seat/completed-reload requirements. An elapsed timeout still fails; it never becomes successful evidence. Database rollback remains in the existing `finally` path.

Focused regressions simulate a valid completion at 345 seconds for both removal and addition, missing completion through the 600-second deadline, and immediate service failure. The timeout repair does not turn plan 51 into a passed historical drill.


## Delivery closeout after #1097

After #1097 closed, the operator directed: “Okay 1097 has been closed so you should be good now. Go ahead and finish up with this issue 1145.” This closeout follows the [accepted historical/simulation delivery boundary for #1097](1097-replay-acceptance-2026-09-08.md), together with the already-observed #1145 production evidence. It does **not** claim that closing a dependency created real canary sessions or fulfilled the original full production-promotion requirement.

The warning is closed as a **delivery/evidence follow-up** on this explicit basis:

| Requirement / evidence boundary | Closeout evidence |
|---|---|
| At least three clean observe-only sessions before the drill | Five observed dates, August 31 and September 1–4; immutable plans 43–47 above. |
| Staged bounded write and reversible committed configuration canary | Actual production plan 52 above: exact seat release, completed removal reload, guarded rollback, completed restoration reload, exact inventory and zero audits. |
| Missing canary evidence producer | #1741 repaired and deployed process-pinned exercised-signal receipts and the existing scheduled audit collector. #1743 completed the independently reviewed verification and closed #1097. |
| Canary-controller and failure behavior for delivery acceptance | #1097's actual collector SQL is exercised with two **simulated** sessions into the unchanged verifier; attributable defects fail and degraded audits invalidate a prior pass. Controller simulations verify policy refusal, bounded phase changes, failure-driven phase disable and exact-prior rollback manifests. These are simulation proofs, not a production controller-cycle receipt. |
| Independent verification | Re-ran all 130 tests with six local PostgreSQL integration tests, no skips. Replayed the 20 historical bundles and matched the committed #1097 report exactly. Fresh production readback of plan 52 exactly matches the committed receipt. [Verification summary](evidence/1145-2026-09-08/delivery-verification.json). |

The [fresh production snapshot](evidence/1145-2026-09-08/delivery-closeout-state.json) at 19:47 UTC confirms that the plan 52 receipt remains present, its inventory restoration matches, all seven allocator audit counters are zero, no canary seats are designated, and stages 3–10 are disabled. The repaired producer runs under PID 1191466 with its matching process-bound `f825d195` artifact marker. Later checkout changes do not imply a new running artifact.

**Original production requirement retained:** zero real canary-session observations and zero canary rollout events remain in this snapshot. A real qualifying execution-canary/controller cycle is not claimed. Production promotion still requires its genuine calibration, exact-version isolated-fill evidence, two-session/24-hour gate and measured rollout requirements under the still-open #1100. Artifact checkout/restart rollback remains operator-mediated. The closed #1099 likewise accepted bounded controller delivery, not full-fleet capacity or campaign activation.

This reconciles the changed delivery acceptance explicitly instead of marking the original unobserved production condition passed. No threshold, feature phase, seat, calibration, timer, or production closure ledger is changed by this closeout. The original shadow and committed-drill requirements retain their real production proof; only the remaining canary delivery acceptance follows #1097's accepted historical/simulation basis. Independent GLM review, merge, live checkout verification and the final issue note complete the closeout.
