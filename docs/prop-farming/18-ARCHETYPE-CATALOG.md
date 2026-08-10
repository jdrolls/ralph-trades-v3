# Archetype catalog and certificates

The catalog is a versioned target universe, not a count of observed shadow rows or active seats. `scripts/archetype_catalog_snapshot.py` combines exported mutable facts with production code authorities, then delegates every semantic key and fingerprint to `scripts/archetype_verify.py`. No second archetype taxonomy exists.

## Generate and publish

The canonical publication path is **read-only exporter → deterministic snapshot → dry-run/hash review → compare-and-swap (CAS) sync → DB/API readback**. Run it from the repository root with an explicit SQLAlchemy URL and expected database identity:

```bash
SOURCE_JSON="$(mktemp "${TMPDIR:-/tmp}/archetype-source.XXXXXX")"
SNAPSHOT_JSON="$(mktemp "${TMPDIR:-/tmp}/archetype-snapshot.XXXXXX")"

python3 scripts/archetype_catalog_export.py \
  --database-url "$DATABASE_URL" \
  --expect-database ralph \
  --output "$SOURCE_JSON"
chmod 0444 "$SOURCE_JSON"

python3 scripts/archetype_catalog_snapshot.py \
  --input "$SOURCE_JSON" \
  --output "$SNAPSHOT_JSON"
chmod 0444 "$SNAPSHOT_JSON"

python3 scripts/archetype_catalog_sync.py "$SNAPSHOT_JSON"
SNAPSHOT_HASH="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["snapshot_hash"])' "$SNAPSHOT_JSON")"
printf 'review snapshot hash: %s\n' "$SNAPSHOT_HASH"

python3 scripts/archetype_catalog_sync.py "$SNAPSHOT_JSON" \
  --apply --database-url "$DATABASE_URL" \
  --expect-database ralph \
  --expect-current-hash none \
  --confirm-hash "$SNAPSHOT_HASH"
```

Use `--expect-current-hash none` only for the first publication. For every later publication, replace `none` with the exact reviewed hash currently stored in the database; a concurrent publication then fails closed. Keep the source and snapshot in unique temporary files and make them read-only immediately after creation. Never regenerate or edit an artifact between hash review and apply.

Read back the result from both persistence and serving surfaces. Do not use an implicit/default database target:

```bash
psql "$DATABASE_URL" -X -v ON_ERROR_STOP=1 -c \
  'SELECT current_database(), inet_server_port();'
psql "$DATABASE_URL" -X -v ON_ERROR_STOP=1 -c \
  'SELECT snapshot_hash,current_denominator,is_current FROM archetype_catalog_snapshots WHERE is_current=true;'
curl -fsS -H "Authorization: Bearer $API_TOKEN" \
  "$API_URL/api/forward-test/archetype-catalog" | jq '{snapshot,denominator,reconciliation}'
```

The database is authoritative only for mutable facts: active instruments and tick values, enabled `forward_test_config` firms, future `instrument_roll_calendar` rows, base-qualified `winners` joined to their authoritative `runs` rows, bench/live seating exclusions, current `archetype_verdicts`, immutable `archetype_certificates`, and append-only `archetype_certificate_events`. Repository code remains authoritative for campaign strategy membership, key derivation, slippage/bracket semantics, canonical JSON, content hashes, schema versions, execution fingerprints, validation, and reconciliation.

The exporter opens one `REPEATABLE READ, READ ONLY` transaction, verifies `current_database()`, `inet_server_port()`, `transaction_read_only`, and `transaction_isolation`, and derives every fact from that single transaction timestamp. Identity or authority mismatch fails without producing a trusted source artifact.

## Scheduled publication (#1099)

The reviewed CAS command above is the operator path. It is not the only publisher: `scripts/forward-test-bench-refresh-wrapper.sh` publishes the snapshot it just rebuilt and validated, immediately before recording the #1099 evidence-velocity plan, so that plan is built on tonight's catalog.

This exists because the catalog's content is not stable. Every nightly rebuild between 2026-07-28 and 2026-08-10 produced a distinct `snapshot_hash`, and two exports twenty minutes apart already differ — new winners and edge-status changes move the candidate maps continuously. The published pointer, meanwhile, had not moved since 2026-07-17. Since the allocator's catalog gate compares the published hash against a hash recomputed from current authorities, a catalog published only on operator initiative left every plan `catalog_stale` and made #1099's three-clean-session precondition unsatisfiable by construction.

`--unattended` is what makes an unreviewed apply safe. It only ever runs with `--apply`, and it:

- resolves `--expect-current-hash auto` **inside** the `pg_advisory_xact_lock(1098)` transaction, so the compare-and-swap still serialises against a concurrent publication;
- treats unchanged content as a no-op (`catalog_snapshot_unchanged`) rather than churning rows;
- refuses — before any write — a publication whose `catalog_schema_version`, `key_schema_version` or `fingerprint_schema_version` differs from the published snapshot's, whose target set is empty, or whose target count or denominator shrank by more than `UNATTENDED_MAX_SHRINK_PCT` (10%) against the published snapshot. Growth is unconstrained; only collapse and schema movement need a human.

A refusal is deliberately non-fatal to the read-only pipeline. The published catalog simply stays where it is, the wrapper sends a named Telegram and exits 9, and the allocator that runs afterwards finds the hash mismatch and reports `catalog_stale` itself — so a refused publication can never let a session count as a clean shadow session. Recover by reviewing the refusal and publishing by hand with the operator CAS command above.

Every guarantee of the reviewed path is retained: identity assertion, advisory lock, compare-and-swap, target identity rehashing, candidate-map scoping, persisted row readback, target count check, and the atomic pointer move. `--expect-current-hash auto` is rejected without `--unattended`, so the operator path cannot accidentally skip its own hash review.

Rollback does not edit an existing snapshot or move a pointer by hand. Retrieve a previously reviewed immutable snapshot, dry-run it again, review its hash, and republish it through the same CAS command using the currently published hash as `--expect-current-hash` and the prior snapshot's hash as `--confirm-hash`.

This pipeline writes only catalog snapshot/target publication state during the explicit sync step. Export and snapshot generation are read-only with respect to the database. No step activates or rotates strategies, changes `live_strategies`, seats or unseats forward-test winners, places orders, or mutates prop-farm/trading accounts.

The individual stages are:

1. Export `archetype-source/v1` mutable facts under the verified read-only transaction.
2. Generate deterministic JSON:

   ```bash
   python3 scripts/archetype_catalog_snapshot.py --input source.json --output snapshot.json
   ```

3. Validate without writes (the default):

   ```bash
   python3 scripts/archetype_catalog_sync.py snapshot.json
   ```

4. Apply only after reviewing the exact hash and migration. The example below is for replacement of an existing snapshot; first publication uses `--expect-current-hash none`:

   ```bash
   python3 scripts/archetype_catalog_sync.py snapshot.json \
     --apply --database-url "$DATABASE_URL" \
     --expect-database ralph --expect-current-hash 'sha256:reviewed-current' \
     --confirm-hash 'sha256:new'
   ```

The apply path takes an advisory lock, verifies the exact database identity and compare-and-swap current hash, validates a non-empty complete schema/hash/reconciliation, persists the immutable snapshot and targets, verifies the target count, then atomically moves the current pointer. It does not write activation, rotation, account state, `execution_status`, or broad `live_strategies` state.

## Denominator and lifecycle

Parent issue #1095 recorded **136 as a count-only planning estimate**. No historical 136-key manifest exists, so the catalog must not fabricate one. Every snapshot includes one `-136` planning line and one `+1` line for every current exact key; those signed lines must sum to `current - 136`. Drift records separately preserve the known authority mismatches: runtime registry 16 versus the 15-strategy campaign (`heartbeat_safety` excluded), nine matrix firms versus enabled bench configs, and `HAS_MINI_INSTRUMENTS` versus `MINI_INSTRUMENT_MAP`.

The generator enumerates the 15 campaign strategies, active instruments, schema-reachable bracket bands, supported micro/standard scales, and firm allowance. It annotates discovered and edge-validated supply using the same discovery-volume floor (10), roll policy, and enrollment facts as `refresh_bench.ts`.

| State | Lane | Meaning |
|---|---:|---|
| `theoretical` | 0 | Code-valid target with no current candidate supply |
| `candidate_backed` | 1 | Candidate supply exists, but no edge-validated candidate |
| `eligible` | 2 | Edge-validated, enrollment-compliant supply exists |
| `certifying` | 3 | Exact fingerprint is gathering evidence or was reopened |
| `certified` | 4 | Exact current fingerprint has valid proof |
| `blocked` | 0 | Machine-readable instrument, roll, firm, enrollment, capacity, or source blocker |
| `superseded` | 0/history | Historical fingerprint replaced by material execution semantics |

The authenticated API endpoint `/api/forward-test/archetype-catalog` reads the current target snapshot first, left-joins current evidence and lifecycle events, and returns denominator/reconciliation, lanes 0–4, blockers, exact current certificates, and at most 20 reopened/recertified/superseded events per current key. Unknown or contradictory schemas fail with HTTP 500.

## Runtime catalog access

Apply `scripts/migrate_2026-07-17_archetype_catalog_runtime_grants.sql` with an explicit runtime role after the catalog-completion migration has created its objects:

```bash
psql "$DATABASE_URL" -X -v ON_ERROR_STOP=1 -v runtime_role=ralph \
  -f scripts/migrate_2026-07-17_archetype_catalog_runtime_grants.sql
```

The migration echoes `current_database()` and `inet_server_port()`, verifies the configured role and every catalog object before DCL, and fails loudly if either preflight fails. It grants the authenticated API read access to `archetype_catalog_snapshots`, `archetype_catalog_targets`, and `archetype_certificate_events`. The explicit, reviewed sync apply owns the only catalog writes: `INSERT`/`UPDATE` on snapshots and targets, plus `USAGE`/`SELECT` on the snapshot ID sequence.

It does not grant `ALL`, event writes, or any privilege on exporter source, trading, seat, or account tables. Existing exporter-source access remains separately owned; this migration never broadens it. Catalog publication remains limited to the snapshot/target objects and cannot activate strategies, change seats, or mutate accounts.

## Execution fingerprint and immutable history

`execution-fingerprint/v1` hashes canonical JSON containing the key/schema plus source-owned semantic versions for:

- executor and order translation;
- strategy signal adapter;
- CrossTrade route, protocol, and order type;
- bracket, sizing, and quantity semantics;
- timing and session semantics;
- instrument, contract, and roll mapping;
- fill reconstruction and P&L comparison.

Repository SHA, documentation changes, clock time, and calendar age are excluded. A material component bump creates a new fingerprint target. `archetype_certificate_events` is append-only: observations never overwrite original proof; confirmed same-fingerprint divergence appends `reopened`; later proof appends `recertified`; a different fingerprint appends `superseded`. Legacy `legacy:md5(...)` markers use `execution-fingerprint/legacy-v0` and are retained for provenance but excluded from current semantic certification.

Migrations:

- `scripts/migrate_2026-07-15_archetype_catalog.sql` — original verdict/certificate provenance.
- `scripts/migrate_2026-07-15_archetype_catalog_completion.sql` — normalized target snapshots and immutable lifecycle events; additive and idempotent.
- `scripts/migrate_2026-07-17_archetype_catalog_runtime_grants.sql` — explicit least-privilege runtime grants for catalog API reads and reviewed sync publication.
