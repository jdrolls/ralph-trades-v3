# Canary session evidence producer (#1097)

The post-market audit now produces the existing `executor-canary-session/v1`
contract from actual exercised-signal events, Ralph orders and reconciled NT
fills. It does not infer a running version from the checkout at audit time.
The executor captures a clean commit during import and requires the deployment
marker's commit and PID to match that process before recording a signal receipt.
An existing bounded background evidence worker persists the receipt separately
from order dispatch. Failure is logged and cannot interrupt trading.

This adds **new unattended append-only production DB writes** to
`executor_canary_events`. It changes no deploy triggers or schedules, risk gates,
seat assignments, feature phases, SLO thresholds or closure rules. The scheduled
post-market audit is the only session producer; there is no CLI accepting manual
fill counts or supplied observation JSON.

The collector requires:

- A numbered `SimRalph-*` bench/test seat and an exact 40-character feature target
  commit active before the audit's Mountain civil-day window begins.
- Completion of the 17:00 Eastern session close and a complete backtest/NT audit,
  including exported NT coverage through session close and a seat classified
  `A_MATCH`. Expected variance, degraded evidence and findings cannot yield green.
- A hash-valid exercised-signal receipt with the exact process, winner, account,
  instrument, parameters and contract size for **every** order in the window.
- Every entry order filled, with its complete quantity linked to reconciled
  `matched_order`/`partial_fill` NT rows on the same account, contract and side.
  Synthetic/mirror rows cannot count. Quantities are entry contracts; the audit
  remains responsible for complete signal/round-trip fidelity.
- Exported execution IDs plus duplicate physical-fill detection. The reserved
  `native_execution_id` column is not consumed: production currently does not
  populate it. No NT UUID is inferred or backfilled.

Evidence retains source signal snapshots/bars, source orders/fills, the audit
identity and the canonical archetype execution fingerprint. Serializable source
transactions protect the consistent snapshot. Observations pin `canary_started_at`;
the SLO verifier refuses an absent or different rollout epoch, even on the same
commit. Feature flags remain SELECT-only for the collector. Retries preserve one observation
per feature/commit/seat/session, irrespective of audit run ID. Changed evidence
or a later degraded audit appends an invalidation that makes the SLO
verifier inconclusive; it cannot silently retain an earlier green.

The actual `canary_selfcheck` signal call site is instrumented. Future feature
patches must explicitly call the same evidence primitive after exercising their
changed path and provide their feature name; merely enabling a flag or evaluating
market bars never creates execution evidence. This producer does not make a
whole-fleet executor restart into an isolated canary.

## Activation and acceptance

Deploy code through merged main and restart the executor with an exact
process-bound restart marker, owned by the service user with mode `0600`
(symlinks and writable-by-others markers are refused). The next existing scheduled audit loads the new
collector. Historical sessions cannot be backfilled because their missing
process/signal evidence cannot be recovered honestly.

An attended test must pin the feature target to the running commit, designate
an eligible existing flat sim seat through `canary_seat_manager.py`, and retain
that exact version for two distinct real trading sessions (at least 24 hours).
A quiet seat, missing proof or any adverse audit remains inconclusive. Restore
the seat through the same guarded CLI. Promotion/rollback policy and two-green
closure remain governed by their existing controllers.

This implementation is a prerequisite fix, **not completion of #1097**. Full
acceptance still requires calibrated independent model validity review, actual
isolated fill canary evidence, witnessed failure/automatic rollback and the
issue's remaining autonomous workflow criteria. Production's older
`execution_verify@...` calibration reports describe a different evaluator and
cannot certify the model validity evaluator. Its operator-labeling input remains
`scripts/fixtures/fidelity_eval_labeled_corpus.json`; labels must be independent
human ground truth rather than generated evaluator answers.

## Verification

Unit tests exercise successful producer→unchanged-SLO handoff, missing/wrong
version and identity, premature/degraded sessions, synthetic/unlinked fills,
physical duplicate rejection and process restart provenance. Disposable
Postgres tests execute the actual collector SQL and prove retry idempotency and
invalidation. Run the latter only with `CANARY_TEST_DATABASE_URL` pointing to a
loopback disposable database named `canary_1097_test`.
