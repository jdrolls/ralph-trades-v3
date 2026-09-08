# Campaign shadow rollout and activation drill

Issue #1100 remains open until a production drill proves bounded writes, an actual
simulation canary, and rollback. The executable registry drill proves grant and
revocation of authority while the allocator is paused. It does **not** apply seat
changes, so its receipt alone cannot satisfy that acceptance criterion.

## Relevance check — 2026-09-08

Read-only probes against the live database and the deployed discovery evaluator:

- `audit_evidence_velocity_allocator()` returned `(0,0,0,0,0,0,0)`.
  The August #1099 ledger-divergence blocker is no longer present.
- `evidence_velocity_shadow_gate.ts --assert` passed. It reported clean session
  dates August 31 and September 1, 2, 3, 4, and 7. September 7 was Labor Day;
  the five earlier weekday dates independently exceed the three-session minimum.
  The evaluator uses observed RTH bars, not a holiday-calendar assertion.
- Plans remain `observe`, with no `applied_at`. Plan 50 was fresh and clean;
  plan 49 retained its `archetype_verifier_stale` failure.
- Only `catalog_report_only` and `controller_observe_only` were enabled.
- Production had neither `campaign_activation_drill_sessions` nor
  `campaign_activation_controller_state`. Deploying code does not apply migrations.
- Latest reverse-check receipt 39 (September 7) was degraded: producer freshness,
  digest age, unmeasured safe capacity, and four disabled/missing discovery timers.
- The last persisted capacity measurement was July 23 and unproven. A fresh
  read-only probe on September 8, 14:38 UTC found 90 enabled bench seats,
  102 fills, and 13 peak concurrent fillers: coverage 0.1444 against 0.60 required.
  This cannot be promoted to a proven ceiling. The manifest now assigns the
  existing hourly measurement timer to live, restoring receipt collection only;
  it does not change capacity thresholds or enable any trading mode.

These observations supersede the old `0/3` shadow-session note, but do not prove
production activation readiness or authorize overriding an evidence gate.

## Deployment contract

The migration and credential order is mandatory. Both migrations revoke runtime
receipt-writing authority; changing the daily producer without supplying its
independent credentials would stop receipt production.

1. Complete the full-diff independent cross-vendor and dedicated security reviews,
   SQL integration tests, and CI. This change introduces a scheduled request
   consumer that appends production reverse-check receipts and changes systemd
   deploy inputs. It also re-enables the existing unattended capacity-measurement
   receipt writer on live. It does not schedule activation drills.
2. Provision a dedicated read-only database login with only the source-table
   `SELECT` privileges the reverse-check feeder needs, and a distinct independent
   producer login with no role memberships. The producer must not be reachable
   from runtime role `ralph`, own receipt storage, or have administrative rights.
   Do not reuse the runtime credential as either the independent receipt writer
   or a privileged reader.
3. Put `CAMPAIGN_REVERSE_CHECK_READER_{HOST,PORT,DB,USER,PASSWORD}` and
   `CAMPAIGN_REVERSE_CHECK_WRITER_{HOST,PORT,DB,USER,PASSWORD}` in the untracked,
   mode-0600 discovery file `~/.config/ralph/campaign-reverse-check-db.env`.
   Never print credential values or commit this file.
4. Merge reviewed code, then pull the committed `main` on the affected boxes.
   Before restarting producers, probe database, connection port, trusted owner,
   and `(pg_control_system()).system_identifier`. Apply, as that owner, in order:
   - `scripts/migrate_2026-07-18_campaign_reverse_check_results.sql`
   - `scripts/migrate_2026-08-05_campaign_activation_drills.sql`

   Both require `campaign_expected_database`, `campaign_expected_port`
   (`unix-socket` for a local socket), `campaign_expected_cluster_id`, and
   `campaign_expected_owner`. The first also requires
   `campaign_reverse_check_producer_role`. Pass `ON_ERROR_STOP=1`. Stop on any
   failed identity, privilege, ownership, or schema precondition.
5. Verify effective ACLs: runtime has no receipt mutation or sequence authority;
   the producer has only receipt `INSERT` and sequence `USAGE`; the reader can
   execute the real feeder and read the drill-request queue. Verify all new
   tables, functions, and triggers, not just the migration exit code.
6. Install the merged user service/timer units on discovery, reload its user
   manager, and run the daily producer once. Exit 2 means it produced a degraded
   receipt, not that activation is safe. Verify a new persisted receipt before
   enabling `ralph-campaign-reverse-check-request-poll.timer`. Its failure alerts
   have persistent primary/fallback backoff.
7. Verify deployed commit, tracked-tree cleanliness, installed unit contents,
   timer enablement, and the first scheduled receipt. Resolve actual freshness,
   timer, capacity, and canary defects before attempting a drill. The existing
   capacity timer on live also needs installing/enabling from the merged manifest;
   verify its first observation is persisted even when the result is unproven.

## Running the authority drill

After the shadow gate and all blocking SLOs pass:

```bash
bun scripts/campaign_activation_drill.ts run \
  --mode controller_bounded_write --actor '<operator>' \
  --reason 'reviewed staged authority drill'
```

The command uses the explicitly configured `DATABASE_URL`. Run it only from the
reviewed deployed commit. `--dry-run` evaluates the registry baseline without
writing a receipt or acquiring a pause; it does not prove readiness.

The real run checks SLO evidence before taking a persistent controller pause and
checks it again before arming. It records the same required evidence fields as
operator transitions: actor, timestamp, complete previous-state map, campaign
health, source SLO receipt, and rollback procedure. Degraded or unreadable evidence
refuses an arm. A telemetry-read failure during rollback is recorded explicitly
and does not prevent reducing authority.

The database issues a nonce bound to the originating backend and active pause.
The independent producer acknowledges the durable canary request inside its
acceptance window. Passed receipts require linked enable/rollback transitions,
an exact server-captured baseline restoration, and actual successful canary
execution evidence recorded while the mode was enabled. `not_applicable`, missing
results, advisory checks, and string-valued boolean claims are insufficient.

The six steps are:

1. `observe_only_baseline`
2. `bounded_write_armed`
3. `bounded_write_authority_granted`
4. `canary_blast_radius_verified`
5. `rolled_back_to_baseline`
6. `bounded_write_authority_revoked`

Rollback runs on failure. The controller pause remains held unless the receipt
is persisted and the exact baseline is authoritatively re-read. Failed drills
must deliver a warning before release; a receipt/database failure cannot suppress
that warning. A database outage can prevent persistence: stderr then carries the
unpersisted receipt, the process fails, and the pause remains held.

Recover an abandoned pause through the reviewed `campaign_activation_controls.ts
revoke` path after inspecting current state. Recovery refuses a live owner backend
and requires the minimum abandoned-pause age. Do not clear the pause with raw SQL.

## Completion evidence

Retain the actual production receipt IDs, deployed commit, shadow plans, full
before/after ledger audits, applied bounded action IDs, independent simulation
canary result, and action rollback receipts. Verify the campaign API reports the
same current catalog counts and the drill's stronger evidence contract.

Historical drill receipts 1–5 only toggled registry authority. Preserve them as
history; do not rewrite or reuse them as proof of a new session, actual bounded
seat writes, or an executor canary. No successful production rollout is claimed
by this document.
