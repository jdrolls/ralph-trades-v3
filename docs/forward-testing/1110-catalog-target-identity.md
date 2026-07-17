# Exact catalog target identity (#1110)

`archetype_catalog_targets` is an exact-target read model, not just a semantic-key aggregate. Every newly published row has one canonical `target_identity` object:

- `strategy_type_id`
- `instrument_id`
- `contract_scale`
- `bracket_band`

`target_id` is the SHA-256 content hash of that canonical JSON object. The four scalar columns mirror it for allocator queries, while `target_identity` remains the canonical hash source.

Candidate provenance is likewise exact-target scoped. `candidate_winner_ids` and `edge_candidate_winner_ids` are sorted, unique winner UUID arrays from the raw snapshot record used to calculate `candidate_supply` and `edge_validated_supply`. They are not `contributing_winner_ids`, which remains certificate-evidence provenance.

The sync path rejects a publication when an identity fails to rehash, candidate arrays are malformed, maps do not match their counts, or a positive supply has an empty map. The API enforces the same data contract and returns HTTP 500 rather than a partial allocator view.

Older rows cannot be safely reconstructed from aggregate `strategy_types`/`instrument_ids` and an irreversible hash. The #1110 migration marks those rows `identity_unavailable=true`; consumers must fail closed until a new catalog snapshot republishes them. This is the identity/provenance dependency required by #1099 bounded replacement.
