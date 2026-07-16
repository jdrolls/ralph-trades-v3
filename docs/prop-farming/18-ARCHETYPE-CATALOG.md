# Archetype catalog and certificates

The catalog is a versioned target universe, not a count of observed shadow rows or active seats. `scripts/archetype_catalog_snapshot.py` combines exported mutable facts with production code authorities, then delegates every semantic key and fingerprint to `scripts/archetype_verify.py`. No second archetype taxonomy exists.

## Generate and publish

1. Export read-only facts using `archetype-source/v1`: current `instruments.active`, discovered winners and edge/enrollment state, enabled bench firms, roll blockers, current evidence, and certificate history.
2. Generate deterministic JSON:

   ```bash
   python3 scripts/archetype_catalog_snapshot.py --input source.json --output snapshot.json
   ```

3. Validate without writes (the default):

   ```bash
   python3 scripts/archetype_catalog_sync.py snapshot.json
   ```

4. Apply only after reviewing the exact hash and migration:

   ```bash
   python3 scripts/archetype_catalog_sync.py snapshot.json \
     --apply --database-url "$DATABASE_URL" \
     --expect-database ralph --expect-current-hash 'sha256:old-or-none' \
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
