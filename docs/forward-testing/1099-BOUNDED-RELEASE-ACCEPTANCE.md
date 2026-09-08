# #1099 bounded allocator acceptance

The operator authorized completion using a scope grounded in the purpose of #1099
on September 8, 2026. The delivered allocator includes observe planning, stall
classification, evidence prioritization, distinct lanes, repair budget, and guarded
release/replacement/rollback primitives. The finite production acceptance test is
one certified simulation bench release and guarded restoration. When a safe
committed executor transition is unavailable, the two writes occur in one real
production transaction; that proves the SQL contract without exposing the transient
disable to the executor. A committed executor configuration canary remains an
additional, separately labeled option. It does not authorize fleet expansion or unattended full-campaign mode.

## What the capacity proof means

For this test the exact enabled-seat inventory must change from baseline N to N-1
by removing only the chosen seat, then return to the identical baseline N. No new
account, position, synthetic signal or broker order is created by the runner. This
proves zero additional capacity demand for the release/restore operation. It does
not prove a maximum fleet ceiling, a 60% concurrency result, or a broker order-path
stress test. Existing measured-capacity receipts and #1100's order-canary/full
rollout gates remain unmodified and may remain blocked.

A sparse natural fill rate is neither evidence of infrastructure failure nor proof
of spare capacity. The finite no-growth test does not need either inference. Its
only acknowledged SLO limitation may be the explicit capacity check; every other
independent reverse check must be present, fresh and passing. The actual failed
capacity verdict is retained in the activation transition evidence.

## Attended committed-configuration procedure

1. Independently review the complete diff and security/money path; run the Python,
   disposable PostgreSQL and campaign API tests. This adds an owner-operated write
   path, not an unattended writer or deploy trigger.
2. Apply `migrate_2026-09-08_release_drill_receipts.sql` as the pinned database owner
   with `expected_cluster`, `expected_database` and `reader_role` (the independent
   reverse-check reader). This must precede deployment of the daily-plan view
   consumers on live/discovery. Runtime receives SELECT only on receipts; completed
   receipts are append-only and database-validated against actual action/rollback
   ledgers and restored inventory.
3. Pin a fresh source observe plan/hash and one `release_certified` seat. Exclude
   any prop-farm link, non-simulation account, open DB position, broker position or
   working broker order. The existing shadow evaluator must pass. Run read-only
   preflight before `--execute`:

   ```bash
   engine/.venv/bin/python scripts/evidence_velocity_release_drill.py \
     --local-owner --expected-cluster '<observed cluster ID>' \
     --source-plan '<id>' --source-hash '<hash>' --seat '<id>' --actor '<operator>'
   ```

   `--local-owner` runs as root and opens its database connection with the postgres
   peer identity, then restores the root identity to read system journal evidence.
   The shadow check pins the same database/cluster; the existing engine environment
   supplies credentials for read-only broker queries;
   no secret values are logged. Supply `BUN_BIN` when Bun is not on PATH.
4. `--execute` commits exactly one release. Stage 3 is enabled and disabled inside
   that **same transaction**, using normal activation/pause/lease functions and
   guarded `apply_evidence_velocity_release`. Other sessions see stage 2 throughout;
   a failed transaction cannot leave elevated activation or a partial pair update.
5. Observe the exact `removed=[seat]` and completed executor reload, strict broker
   flat/zero-working state, and the N-1 inventory. The runner always attempts
   `rollback_evidence_velocity_action` in `finally`, including resolving ambiguous
   COMMIT acknowledgement by a unique run ID. It then requires exact added-seat
   reload, restored inventory, flat broker state, and zero inverse audit before
   recording success.
6. A crash may leave the simulation seat disabled, never broader write authority
   enabled. Recover with the same identity arguments and `--recover-plan <id>`.
   Recovery bypasses source freshness/enablement preflight because it reduces the
   unresolved change; the guarded SQL rollback still checks exact rows and positions.
   Do not mark a failed/unobserved canary passed. Its plan remains in the blocking
   daily read model until an owner-validated success receipt exists.

All plans remain in `evidence_velocity_plans`. Only fully restored, owner-certified
release drills are excluded from daily-cycle counting through
`evidence_velocity_daily_plans`. Receipts remain directly inspectable in
`evidence_velocity_release_drill_receipts`; they are not #1100 activation-drill or
safe-capacity receipts and cannot arm either gate.

## Acceptance evidence

Attach the production plan/action IDs, linked enable/disarm transitions, source
shadow verdict, before/released/restored inventories and audits, strict broker
snapshots, and either completed executor reload journal lines (committed mode) or
explicit transaction-only observation (atomic mode). Neither claims an executed
broker-order canary.

## Atomic production alternative

`--transaction-only --execute` calls the same guarded release and rollback within
one transaction. The intermediate inverse audit and exact N-1 inventory are real;
the committed inventory is always N. Action/rollback/activation receipts persist
with their true same-transaction timestamps. The receipt scope is
`transactional-release-restore`, with `exposed_inventory_delta=0` and
`executor_observation=no committed configuration transition`. It cannot masquerade
as a completed executor reload or broker-order canary.

The account must be flat in both the database and provider. Pre-existing pending
orders may be preserved in this atomic mode only: the runner neither changes them
nor exposes a disabled seat to their potential fills. It records their exact
ID/instrument/state/quantity/filled inventory before and after and refuses a pass
if that inventory changes. Normal committed mode still requires zero working orders.

On September 8, a stale MGC order on SimRalph-21 remained CancelPending after an
account-and-ID scoped cancellation. Acceptance of that cancel was not treated as
terminal evidence. The atomic alternative avoids resetting an account or stopping
other trading to satisfy an unrelated full-rollout gate. This is bounded SQL writer
acceptance for #1099; live executor-order rollout remains owned by #1100.

## Late executor restoration

Apply `migrate_2026-09-08_release_drill_recovery.sql` after the receipt migration.
A restored database with a late executor reload is not a passed canary. After a
watcher timeout, `--recover-plan <id> --finalize-restored` verifies exact guarded
rollback/authority ledgers, baseline inventory, the actual completed added-seat
reload since rollback (up to 600 seconds), and current broker flat/zero-working
state. Its owner-validated receipt is `scope=restored-only`,
`outcome=recovered_not_passed`. This removes a resolved attempt from daily-cycle
accounting without inventing its missing historical broker or removal evidence.
The failed canary remains inspectable; run a fresh atomic drill for acceptance.
The runner pins `NODE_PATH` to the installed API dependencies for its Bun shadow
subprocess, so it does not depend on an incidental root node_modules symlink.
