# Archetype catalog and certificates

`scripts/archetype_catalog.py` is the authoritative read-only catalog generator. It imports and calls `scripts/archetype_verify.py:derive_archetype_key`; it does not maintain a second taxonomy.

Input records are candidate-shaped under `refresh_bench.ts`'s discovery-volume floor (10). The report labels each exact key as theoretical, candidate_backed, eligible, certifying, certified, blocked, or superseded; blockers are `no_supply`, `no_edge_validated`, `instrument_unavailable`, `roll`, and `other`. Lanes 0–4 are respectively no supply/block, candidate supply, edge-eligible, certifying, and certified.

The denominator always carries both the planning baseline (136) and the current input-derived value with an explicit delta. Generate the report from a captured candidate-shaped input to record the exact line-item reconciliation for that run; the 136 baseline is never silently replaced by a row count from `archetype_shadow_verdicts`.

## Execution fingerprint

`execution-fingerprint/v1` hashes canonical JSON composed only of the key and key-schema version plus explicit versions for: executor/order translation; strategy signal adapter; CrossTrade route, protocol and order type; bracket/sizing/quantity; timing/session; instrument/contract mapping and roll; and fill reconstruction/P&L comparison. It intentionally excludes repository revision and calendar age. Changing any component version changes the fingerprint; unrelated changes do not.

The migration adds current provenance to `archetype_verdicts` and immutable `archetype_certificates` keyed by key plus fingerprint. A changed fingerprint supersedes the old certificate rather than erasing it. A later exact-fingerprint divergence is reopened as `certifying`, not treated as calendar expiry. Source verifier/config/threshold versions, contributors, reasons, observed timestamps, and last real-signal evidence are retained. Unknown key or fingerprint versions are data-contract errors on read paths.

The generator and API are read-only. The verifier's existing publisher is the separately-invoked transactional writer; this issue adds no activation, rotation, seat mutation, or production sync command.
