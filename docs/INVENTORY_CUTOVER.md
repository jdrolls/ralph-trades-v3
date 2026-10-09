# Corrected-economics inventory cutover

`scripts/inventory_cutover.py` prepares the bounded inventory described by issue
1899. It is an inventory and evidence handoff tool, not an account-management
tool. It never writes `live_strategies` or `prop_farm_accounts`, and it does not
pause or restart a service.

## Safety and artifact model

The command is a dry run unless `--publish` is supplied. A published run creates:

* an immutable JSON manifest containing the exact `target_epoch`, source/config/data
  hashes, winner/strategy identities, current assignment identities, evidence
  identities, and a deterministic command plan for the existing
  `scripts/firm_score_worker.py`;
* a separate mutable checkpoint containing coverage progress.

Secrets are excluded recursively from identities. Account names, credentials,
tokens, DSNs, and connection strings must not be supplied in the snapshot. The
manifest hash covers the complete immutable inventory, so changing a winner,
assignment, source hash, or worker identity makes activation fail. A checkpoint
is accepted only for the same manifest hash and exact epoch.

The existing firm-score worker is intentionally not started by this tool. Its
commands are emitted as a deterministic work plan, with the manifest epoch as the
publication fence. An operator can run/review the existing worker under its normal
quiescence and model checks, then reconcile its database results into the checkpoint. This avoids
silently launching a broad production writer from an inventory command.

## Required migration order

Apply these migrations in this exact lexical order before deploying any consumer
of `winner_firm_scores_current` or starting the corrected worker:

1. `migrate_2026-09-14_1899_economic_epochs.sql`
2. `migrate_2026-09-14_1899_publication_fence.sql`
3. `migrate_2026-09-14_1899_publication_staging.sql`
4. `migrate_2026-09-14_1899_z_candidate_publication.sql`
5. `migrate_2026-09-14_1899_zz_prepared_epoch_abandonment.sql`

The staging migration depends on columns and functions created by the publication
fence, and it deliberately installs the final no-fallback current score view.
The fourth migration rewires the deployable candidate leaderboard to that view,
including Apex rows, so it has no legacy cache or `runs`-score fallback. Abort
the deployment if any migration fails or either view is absent afterward.
The fifth adds an operator-only terminal transition for a prepared epoch whose
cutover was aborted before activation. Use it only with a specific reason; it
does not activate or delete staged evidence and the application role cannot call
it. Capture and prepare a new immutable epoch after any source-revision change.

## Priority and coverage

Candidate rows are deduplicated by `(winner_id, firm, account_size)`. Active
assignments additionally include a hashed assignment identity so two paid seats
using the same winner are never collapsed into one review row. Rows are ordered as:

1. active prop assignments;
2. the edge-validated shortlist;
3. remaining non-archived candidates;
4. archived candidates with reconstructible inputs.

Every row has one of `complete`, `pending`, `deferred`, or `error`, with a reason
for deferred/error work. Missing artifacts are deferred rather than scored as zero.
The denominator and all four counts are included in the manifest/checkpoint summary.
An active seat is complete only when its immutable evaluation evidence names the
target epoch, economic evaluation, source snapshot, and source revision. A
`complete` status supplied by an upstream snapshot is not trusted by itself.
Active seats must also be one-to-one and contain winner, firm, account size,
assigned contract size, session start/end, canonical trading days, enabled and
sim liveness state, and unambiguous sim/prop/strategy lineage. Missing or
ambiguous fields are preserved as a seat row and deferred fail-closed.

Activation is a separate, fail-closed check:

```bash
python scripts/inventory_cutover.py plan \
  --input inventory-snapshot.json \
  --target-epoch firm-score-corrected-economics-v2 \
  --output inventory-manifest.json

# Review the deterministic output. Add --publish only after the dry-run receipt
# and source hashes are approved.
python scripts/inventory_cutover.py plan \
  --input inventory-snapshot.json \
  --target-epoch firm-score-corrected-economics-v2 \
  --output inventory-manifest.json \
  --publish

python scripts/inventory_cutover.py activate \
  --manifest inventory-manifest.json \
  --checkpoint inventory-manifest.json.checkpoint.json \
  --receipt inventory-activation.json
```

Once the prepared epoch has been independently reviewed, the optional database
integration verifies that its source revision/snapshot identity exactly matches
the manifest and calls the migration's atomic activation function. It is never
implicit:

```bash
RALPH_CUTOVER_DATABASE_URL="$OPERATOR_DATABASE_URL" python scripts/inventory_cutover.py activate \
  --manifest inventory-manifest.json \
  --checkpoint inventory-manifest.json.checkpoint.json \
  --activate-db --epoch-key firm-score-corrected-economics-v2 \
  --receipt inventory-activation.json
```

`--activate-db` requires an operator/admin DSN with the migration's activation
privilege; do not point it at the application `RALPH_DATABASE_URL`. The
resulting receipt includes the activated DB epoch state. The function's
transaction retires any prior active epoch and is rolled back if the post-call
state is not `activated`; this command does not publish account assignments.

For a bounded, read-only database population fence, use a repeatable-read
connection. The URL is read only from the named environment variable and is
never serialized:

```bash
RALPH_DATABASE_URL="$DATABASE_URL" python scripts/inventory_cutover.py capture-db \
  --target-epoch firm-score-corrected-economics-v2 \
  --source-revision "$(git rev-parse HEAD)" \
  --output inventory-db-capture.json
```

`--source-revision` is required whenever the capture host is not a checked-out
deployment; otherwise it defaults safely to the local repository's `git HEAD`.
The capture records that revision, the repeatable-read transaction snapshot ID,
and a SHA-256 `source_snapshot_hash` over the immutable populations/learning
payload. These three canonical values are the source fence used by prepare and
activation.

The capture is directly consumable by `plan`; no hand-authored intermediate
JSON is needed. Active seats are combined first with prioritized winners and
deduplicated while preserving each active seat. Missing joins remain explicit
deferred rows:

```bash
python scripts/inventory_cutover.py plan \
  --input inventory-db-capture.json \
  --target-epoch firm-score-corrected-economics-v2 \
  --output inventory-manifest.json \
  --checkpoint inventory-manifest.json.checkpoint.json \
  --publish
```

The command recognizes the `inventory-cutover-v1-db-capture` schema, validates
its canonical source identity, and carries capture population digests into the
manifest. Raw trials remain count/digest-only; active and prioritized rows are
the row-addressable work set.

After each bounded worker batch (and after an interrupted batch), rebuild the
checkpoint directly from immutable database evidence. This command is read-only
against PostgreSQL and atomically replaces only the local checkpoint file:

```bash
RALPH_DATABASE_URL="$DATABASE_URL" python scripts/inventory_cutover.py reconcile \
  --manifest inventory-manifest.json \
  --checkpoint inventory-manifest.json.checkpoint.json
```

Published evidence must name the exact target epoch, evaluation key, source
snapshot hash, and source revision. One economic result is mapped to every
row-addressable paid seat that uses that winner/firm/size; unrelated database rows
cannot enter the manifest denominator.

`capture-db` drives the active-seat population from active
`prop_farm_accounts` (including eval/PA-active states), then left-joins sim,
live, and winner records. An unassigned prop account or missing live mapping is
retained as one explicit deferred seat. It records prioritized rows by identity,
crossed with the firm/size combinations already present in the score inventory
(plus Apex 50K/100K), so every emitted shortlist row has executable worker
arguments. The remaining nonarchived/archive winner cohorts are retained as
count/digest denominators for the post-activation tail. Raw runs, learning state,
and score populations are recorded as deterministic
counts/digests. Every reconstructible `runs` query is explicitly filtered by
`eval` or `pa`; NULL/unknown legacy modes are recorded separately as an
unreconstructible count/digest. No raw million-row JSON is materialized. It
never commits a transaction.

After old and corrected workers produce result references, generate the paired
same-window and fresh-window attribution denominator:

```bash
python scripts/inventory_cutover.py report \
  --manifest inventory-manifest.json \
  --old-results old-results.json \
  --new-results corrected-results.json \
  --fresh-results fresh-results.json \
  --output inventory-attribution.json
```

Only exact same-window pairs count as paired attribution. Missing/mismatched
results stay in the denominator rather than being interpreted as zero effect.

`activate` refuses to produce a successful receipt while any active assignment or
edge-validated shortlist row is pending, errored, or deferred without a specific
reason. An explicitly unsupported product may remain deferred and resolved rather
than receive fabricated zero-dollar evidence; the receipt distinguishes
`priority_resolved` from the stricter `priority_complete`. Non-priority tail work
may remain pending, but its denominator remains visible. Re-running a plan
with a different target epoch or altered source identity creates a different
manifest; it cannot overwrite an existing immutable manifest.

Use `--batch-size N` to put the stable work plan into bounded batches (the default
is 100 rows). The batch number is derived from the priority-sorted candidate key,
so a rerun produces the same boundaries and a checkpoint can resume one finite
batch at a time.

## Snapshot shape

The input is a read-only JSON snapshot. At minimum each row supplies
`winner_id`, `firm`, and positive integer `account_size`. Optional fields include
`active_assignment`, `assignment_status`, `shortlist`, `edge_status`, `archived`,
`strategy_identity`, `assignment_identity`, `artifact_available`,
`execution_identity` (certificate key/fingerprint/scope/status), `score_epoch`,
`score_version`, immutable economic/source keys, `coverage_status`, and explicit
deferred/error reasons. Top-level
`source_hashes`, `config_hashes`, and `data_hashes` should identify the source
commit/configuration/data snapshot used to assemble the inventory.

The tool is resumable because the immutable manifest does not change while
checkpoints do. Checkpoint updates must use only manifest keys and one of the four
coverage states. A checkpoint from another epoch or manifest is rejected.

## Maintenance-window drill

Before real activation, record the enabled/active state of the engine, firm-score
timer, and firm-score service, then stop only discovery and score writers. Leave
live execution, market data, reconciliation, and payout monitoring running. Retain
receipts for each fail-closed case:

1. Run `activate` against the initial pending checkpoint; require exit 2 and verify
   that no active epoch changed.
2. Start one bounded manifest worker command, interrupt it, rerun the same command,
   and run `reconcile`; evaluation and attempt counts must converge without a
   duplicate logical outcome.
3. Invoke the retired persisted legacy scorer and require its pre-database exit 2.
   If canonical workers overlap, verify epoch/result unique keys converge and the
   current view exposes only the corrected identity.
4. Activate the prepared epoch, verify manifest/source/model identities and the
   assignment hash, then rehearse rollback in a transaction (or against the prior
   corrected epoch when one exists). Verify prior-state visibility and immutable
   staged rows.
5. Restore every service/timer to its captured enabled/active state and verify the
   deployed Git revision on both hosts.

A failed preflight, missing view, changed assignment hash, unresolved priority row,
or service-state mismatch aborts activation. Store commands, exit codes, row counts,
epoch states, and hashes in the cutover artifact directory.

## Pinned producer tree and repin

Every row in an epoch must come from exactly the epoch's `source_revision`, so
the nightly `ralph-firm-score.service` on ralph-discovery never runs from the
git-pull checkout. It runs from a detached worktree at
`~/ralph-worktrees/firm-score-producer` pinned at that revision (issue #2107,
gotcha #124). Main keeps deploying engine changes underneath it without tripping
the source fence.

Two `ExecStartPre=` steps guard each run:

1. `scripts/ensure-firm-score-producer-tree.sh <rev> <primary> <producer>`
   creates the worktree, or repins it in place when it is clean. It refuses a
   dirty or foreign tree. It symlinks `engine/{.venv,data,.env}` to the primary
   checkout. It also refuses when `engine/pyproject.toml` or
   `engine/requirements.lock` in the primary differ from `<rev>`, because the
   shared venv would then not match the epoch.
2. `scripts/verify-firm-score-epoch-source.sh <rev> <producer>` fences that tree.
   It checks tracked diffs and untracked producer files.

`ExecStopPost=` pages through `notify-unit-failure.sh` on any failure, including
a refusal from either guard.

**Repin step** (only after the new epoch is activated by this procedure):

1. Stop `ralph-firm-score.timer` so no sweep is running while the tree moves.
2. In `scripts/systemd/ralph-firm-score.service`, replace the 40-hex revision in
   every `ExecStart=` line and both `ExecStartPre=` lines. Change
   `--target-epoch` on every `ExecStart=` line to the new epoch key at the same
   time. The unit runs two sequential passes: all configured firms, then
   `--firm apex` (issue #2126). `scripts/__tests__/ensure_firm_score_producer_tree.test.sh`
   fails if these disagree.
3. Merge and deploy the change, then start the timer again. The next run repins
   the clean worktree to the new revision.
4. If the ensure script reports dependency drift, the new epoch needs its own
   venv; a shared venv is not enough. Build that venv before the producer can run.

## Rollback

The schema migration captures `winner_firm_scores_pre_1899` exactly once, before
any version-9 producer runs, and protects that rollback snapshot from update,
delete, and truncate. A code-only revert is intentionally insufficient: the
score-version fence will reject a version-8 writer after version-9 publication.

For rollback, first quiesce only discovery and score writers and verify that no
old or new score worker remains. Keep live execution, market data, reconciliation,
and payout monitoring running. Then, in one transaction, drop
`trg_winner_firm_scores_score_version_regression`, lock
`winner_firm_scores`, replace that derived cache from the immutable
`winner_firm_scores_pre_1899` snapshot, and deploy the prior producer/consumer
revision before restoring the captured service state. The two new economic
ledger tables remain append-only and are not deleted. Treat the restored cache
as explicitly legacy evidence; no corrected-economics consumer may remain live.

Before commit, compare source/destination column lists and abort if a later
migration changed the cache schema. After commit, verify row count and a stable
row hash against the pre-cutover receipt. To roll forward again, reapply this
migration (which reinstalls the regression trigger), deploy the corrected
revision, and resume from the retained manifest/checkpoint. This ordering avoids
both mixed objectives and a legacy writer blocked by the v9 fence.

## Tests

The database-free focused tests cover ordering and deduplication, secret omission,
epoch matching, resumable checkpoints, activation gating, tamper detection, and
the default dry-run boundary:

```bash
python scripts/test_inventory_cutover.py
```
