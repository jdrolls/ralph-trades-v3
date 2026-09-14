# Archetype throughput: September 2026 implementation

This change improves certification scheduling, not the definition of a pass.
Keep discovery broad across all 15 strategy families. Concentrate forward-test
capacity on cohorts that can finish the existing evidence gates, while leaving
ordinary exploration available.

## Implemented behavior

- The nightly execution verifier also rescores enabled, independently verified
  **bench** anchors. Inherited descendants are excluded from this added cohort.
  Counts and measured regime labels are recomputed together; an old pass is not
  exempt from current fidelity gates. A write-time compare-and-swap checks status,
  role, enablement, winner, account, size, session, evidence epoch and entry timing.
  Promotion or identity changes during scoring reject the stale write.
- Coverage targets still rank by failed certification gates first. Equal gate
  counts now favor fewer missing independent verified contributors before raw
  discovery volume.
- Within an archetype, candidates expected to produce at least ten trades in
  the 90-day evidence window rank ahead of slower/unknown-frequency candidates.
  Expected trades are not matched trades, and this preference never grants a pass.
  Slower research remains eligible when capacity is available.
- A clean, edge-validated, assignment-eligible final contributor can retain
  rotation protection when its realized rate can reach ten matches within 90 days,
  even if it misses the ordinary 21-day forecast. The pool must already have two
  verified contributors, 20 pooled matches, two regimes and no contributor T0.
  Its key/schema/execution fingerprint must match the current catalog target.
  Existing minimum-five-match and 60% immune-share limits remain in force.
- The manual verification-cohort picker now requires active bench accounts and
  checks both ledgers. An enabled strategy of any role occupies its account,
  including a strategy promoted in place; NULL ledger accounts cannot hide free
  capacity. This aligns the preview with the existing write-time occupancy guard.

**Write-path disclosure:** the existing nightly verifier's unattended write
population expands to independent verified bench anchors. No new unattended
job, migration, deployment trigger, execution order path or certification threshold
is introduced. No funded assignment is changed by this patch.

## Operational baseline and completion targets

Observed at 2026-09-14 02:02 UTC; these are snapshots, not permanent policy or
authorization to reuse a strategy/account ID without a fresh identity check.

There were 20 certified archetype keys, 76 enabled verification bench seats and
42 active uncertified keys. 41 of those 42 lacked three independently verified
contributors; 27 of 45 active keys had only one current bench seat. The bottleneck
was evidence completion, not a shortage of backtests.

| Priority cohort (standard scale) | Current path to quorum | Follow-on consideration |
| --- | --- | --- |
| GC trend, wide | SimRalph-92 at 9 matches and -89 at 8; one historical verified contributor | Preserve both; diagnose -21's zero matches; new enrollment roll-blocked |
| MGC limit-scalp, wide | -6, -35 and -27 each at 8 matches | All three need two more matches; new enrollment roll-blocked |
| RTY limit-scalp, wide | Two verified contributors; -83 and -16 at 6 matches | Either reaching ten completes the contributor gate |
| NG limit-scalp, wide | Two verified contributors; -11 at 6, -18 at 4, -14 at 3 | Protect viable final contributor; new enrollment roll-blocked |

UB stop-breakout/mid had three verified contributors but only one pooled regime.
Its already-verified seats were no longer refreshing labels. Let the amended
verifier measure their evidence; do not manufacture a second regime. These winners
also need independent edge validation before they are live-ready.

MGC trend/mid was near quorum, but its verified -74 winner was assignment-ineligible
after hard degradation. Fidelity evidence does not waive that restriction.

## Roster changes require fresh guarded execution

Nine legacy pins held edge-rejected winners. Five also failed execution fidelity:
SimRalph-12 (strategy 255), -17 (257), -4 (841), -44 (844), and -7 (253).
The remaining four (-38, -43, -50, -68) were independently fidelity-verified.
All nine had zero open positions at the audit, but that is not a write-time guard.
Retirement must preserve historical evidence, affect exact winner/account pairs,
respect position/order and real-account protections, and remain bounded. Do not
clear every pin or run a blanket bench disable.

An initial session-aware enrollment dry-run reported 15 candidate passes among
16 checked candidates in already-certified keys. The RTY ORB candidate was
correctly blocked by its stop-loss floor; three additional unscored-session
candidates were excluded. Cross-ledger validation then exposed false free-seat
reports: the manual picker missed promoted occupants, although its write-time
guard would refuse them. The picker correction above must precede a fresh preview.
The dry-run also does not reserve seats or simulate earlier picks' lane-cap writes;
therefore it is **not** permission to enroll all 15 at once. Favor a small batch
of distinct exact targets, then rerun guarded admission after every write. SI's
missing roll date remains an operational uncertainty despite CLI admission.

Do not turn on bounded/full campaign writes just to make a stale weekend plan
green. Stage-1 catalog and stage-2 observe-only activation were enabled; later
stages were disabled. Their activation prerequisites remain separate gates.

The three edge-rejected copy-master assignments (Bulenox-1, Tradeify-1 and
Tradeify-3) require their existing money-path review/replacement workflow, not
bench cleanup. No change in this patch promotes, disables or replaces them.

## Verification and release

Use the worktree, independent complete-diff review, dedicated security review and
git-only release workflow. These are scheduled scripts: deploy their merged
revision on ralph-discovery (where the nightly chain runs) and maintain git parity
on ralph-live. An executor restart is not necessary for these script-only changes.

Run the focused verifier, archetype and coverage tests plus PostgreSQL rotation
integration tests against a disposable schema. After deployment, use scoped
`execution_verify.py --strategy-id <id> --dry-run` on verified bench anchors before
the normal scheduled write; verify fresh measured labels and exact identities.
Then check the archetype producer's current pooled verdicts and the next catalog.
Success means additional independently verified contributors and certified keys,
followed by edge-valid, assignment-eligible seats passing normal live-admission
guards—not an increase in labels alone.
