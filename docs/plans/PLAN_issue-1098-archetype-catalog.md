# Issue #1098 acceptance gates

This file freezes the review contract before delegated implementation. It is
read-only for the implementation worker.

## Ideal state criteria

1. The report derives archetype keys through `scripts/archetype_verify.py` and
   reconciles the 136 planning baseline with explicit line-item deltas.
2. Every key exposes theoretical, candidate-backed, eligible, certifying,
   certified, blocked, and superseded lifecycle facts with machine-readable
   blockers and lane counts from zero through four.
3. Certificates use a deterministic semantic fingerprint whose documented
   components cover key schema, executor/order translation, signal adapter,
   CrossTrade route/order type, brackets/sizing/quantity, timing/session,
   instrument/roll mapping, and reconstruction/comparison semantics.
4. Material semantic-version changes create a new target while unrelated
   repository changes and calendar age do not invalidate certificates.
5. A confirmed divergence reopens only the affected fingerprint; historical
   proof remains attributable and superseded rather than erased.
6. The migration preserves and populates provenance for existing live
   `archetype_verdicts`; catalog reads fail loudly on unknown key/fingerprint
   schema versions.
7. Deterministic JSON CLI and read-only API output answer denominator, exact
   certified keys, 0/1/2/3/4 lane counts, blockers, and superseded certificates.
8. No activation, rotation, deployment, production mutation, or broad write to
   `live_strategies`/`prop_farm_accounts` is introduced. The only write surface
   is the reviewed catalog/certificate migration and explicit backfill/sync.

## Test strategy

- Python fixtures cover all 15 production strategy types and every entry
  mechanic branch, key stability/movement, fingerprint stability/movement,
  fail-loud schema versions, lifecycle reopening, and deterministic JSON.
- Bun API tests exercise the real Hono route with DB fixtures, including empty,
  blocked, certified, lane-count, and unknown-schema failure cases.
- The migration harness runs only against an ephemeral PostgreSQL instance,
  echoes `current_database()` and `inet_server_port()` before DDL, and proves
  both column existence and populated legacy provenance.
- Targeted Python, Bun, migration, and schema-conformance tests all pass.
- Before the final commit, the staged-file set exactly equals the reviewed
  intended manifest.
