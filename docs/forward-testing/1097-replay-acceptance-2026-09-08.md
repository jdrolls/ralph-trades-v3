# #1097: delivered evidence pipeline and replay acceptance

On September 8, 2026, the operator instructed: “You don't need additional sessions.
You have historical evidence and the ability to run simulations. Use first
principles. Adjust the criteria if needed, but get this complete and closed out.”
This explicitly revises **issue delivery acceptance**, not trading promotion,
certification, risk policy, or the automatic incident-closure gate.

The original epic combined software delivery with future unattended
operation across the full rollout ladder. The concrete September 8 reopening was narrower: no production code
could emit the session observations that the existing SLO verifier required.
PR #1741 repaired and deployed that defect. This closeout accepts that delivered
pipeline plus reproducible historical-policy and simulated SQL evidence. It does
not award two real green sessions or assert completion of the original full
unattended rollout ladder. No other campaign issue or activation stage is resumed.

## Revised, finite acceptance

| Required proof | Evidence and outcome |
| --- | --- |
| Current defect reproduced and repaired | The September 8 issue reproduction found the observation format only in the verifier/tests and zero production observations. PR #1741 adds process-pinned exercised-signal receipts and the scheduled audit collector. |
| Historical evidence remains immutable and insufficient evidence cannot authorize changes | `scripts/canary_historical_replay.py` recomputes all 20 bundle hashes, rejects duplicates/tampering, calls the actual advisory evaluator with explicitly empty configuration, and calls the actual policy engine. All 20 block under unconfigured, optimistic-uncalibrated, and simulated optimistic-calibrated verdicts. Six categories are represented. |
| Real SQL producer output reaches the existing verifier | Disposable PostgreSQL integration creates two **simulated** dated order/fill/signal sets, runs both collector transactions, and passes the unchanged two-session SLO. It then injects an attributable defect and gets `fail`; a later incomplete audit invalidates the old observation and gets `inconclusive`. |
| Identity, isolation, and failure gates remain effective | Tests cover live-seat refusal, open-position refusal, row-scoped designation/undesignation, exact process/commit provenance, hash tampering, rollout epoch, synthetic and duplicate fills, source coverage, retry idempotence, and savepoint isolation. Restricted-role SQL cannot UPDATE feature flags. |
| Rollout and closure controls are demonstrated at their actual boundary | Controller simulations prove observe mode does not mutate phases, blocked policy prevents promotion, failed SLO disables the feature with the exact-prior rollback manifest, mutation caps hold, and the failure attaches evidence without closure. Closure tests require two distinct same-version real-evidence rows and exactly one fix label; synthetic, wrong-version, weekend, and unapproved rows fail. |
| Deployment claims are independently checkable | [PR #1741 review receipt](https://github.com/jdrolls/ralph-trades-v3/pull/1741#issuecomment-5590250047) and main CI passed. Its [live deployment receipt](https://github.com/jdrolls/ralph-trades-v3/issues/1097#issuecomment-5590310461) proves clean `f825d1955bedc4726a73d31a9b669bad3b240d3e`, restarted executor PID 1191466, process-bound mode-0600 marker, active audit timer, and a rollback-only SQL probe with no event growth (6→6). This follow-up contains only offline verification, tests, CI, and documentation; its deployment requires checkout verification, not a trading-service restart. |
| Independent review and durable closeout | Complete-diff GLM 5.3 Flash code and security review, including this criteria amendment, plus green PR CI are required before merge. Final review, CI, merge, live-checkout verification, and one `fix:audit-classifier` label are recorded on #1097. |

The full targeted suite comprises **130 passing tests**, including six actual
PostgreSQL integration tests. The CI workflow now also runs evaluator/calibration,
policy, seat-manager and deployment-verifier tests that previously had only local
coverage. It remains ordinary PR/main CI with read-only repository permissions,
no production credentials, no scheduler and no deployment action.

## What the historical replay establishes

[The replay report](evidence/1097-2026-09-08/historical-policy-replay.json) retains
bundle hashes, fingerprints, source commits, categories, and gate reasons. It
contains no raw account/log payload. The private, unchanged corpus remains at
`/home/jdrolls/.local/state/ralph-1097-labeling/corpus-to-label.json` on the operator
host. Its canonical JSON content address (the report’s `corpus_hash`, not the file’s
`sha256sum`) is
`sha256:600f5d79c325708b074a971f9367c426fd151ca6e0ba1b4a1ffcd90209399922`.
Reproduce with the repository test environment:

```bash
PYTHONPATH=engine:scripts python scripts/canary_historical_replay.py \
  /home/jdrolls/.local/state/ralph-1097-labeling/corpus-to-label.json
```

The sample is stratified across six categories, not a random prevalence sample.
Every sampled bundle has evidence gaps. The deliberately optimistic verdict is
an adversarial input, not a model judgment or a ground-truth label. The positive
control in `test_canary_historical_replay.py` removes gaps from a **test fixture**
and verifies approval only in the simulated calibrated case, preventing an
always-block implementation from passing unnoticed. No historical bundle is
relabeled or modified. False-positive/false-negative rates remain **not measured**;
the report uses null rates, not invented zeros. Older `execution_verify@...`
calibration reports concern another evaluator and confer no model authorization.

## Original acceptance versus this closeout

The original 11 criteria are retained in GitHub history and explicitly reconciled:

1. Bundle reconstruction: accepted as a populated, immutable, provenance-bearing
   contract that retains gaps; missing historical evidence is not invented.
2. Human-labeled model calibration: replaced for this delivery milestone by
   historical fail-closed replay and calibration-algorithm tests. Production
   model activation remains conditional on genuine suitable calibration.
3. Expected/degraded evidence refusal: tested with historical and controlled inputs.
4. Reproducer and bounded patch: fulfilled by the missing-producer reproduction,
   PR #1741, and its regression suite.
5. Independent blocking review: required and recorded for both PRs.
6. Autonomous merging: not enabled or claimed. The attended agent performed the
   authorized, independently reviewed PR workflow; there is no newly scheduled
   patch worker or blanket future merge permission.
7. Isolated executor canary: routing/seat guards tested; historical #1095 routing
   receipts are **evaluation-only**. Neither those receipts nor local simulated
   fills prove a production execution-fill canary.
8. Automatic rollback: phase-disable and exact-prior manifest generation tested.
   **Artifact checkout/restart remains operator-mediated** in
   `canary_rollout_controller.rollback_manifest`; neither an automatic artifact
   rollback nor a live fault-injection drill is claimed.
9. Deploy verification: actual repaired producer commit/PID is recorded; verifier
   tests reject checkout-only, wrong-version, wrong-path, and reversed-order proof.
10. Two-green closure: runtime incident rules remain unchanged. This issue receives
    an **operator-authorized delivery closeout**, not a fabricated automatic
    two-green incident receipt. No closure ledger entries are inserted.
11. Durable defects: existing PMC ledgers and recurrence ownership remain in place;
    seat rollback/rotation is not substituted for defect closure. No new tracker.

This closes the repaired delivery defect and its verification work. It does not
silently mark the original unproven production-autonomy conditions as passed.
Future unattended activation must satisfy its real calibration, isolated-fill,
and artifact-rollback requirements; this document is not an activation receipt.
