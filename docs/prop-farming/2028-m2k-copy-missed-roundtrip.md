# Issue #2028: M2K follower missed round trip

Issue #2028 remains relevant to the current build. Episode `2826` records a
`follower_missed_roundtrip` for source `SimCT-Tradeify-3`, follower
`TDFYSL50948981871`, runtime contract `M2K.v.0`, and source trade
`e30eaae0-1d37-4e17-abb4-48cec13c9bc4` (source entry position 2). The copier coverage check
also reported `follower_off` / no follower node for this route. That gate is
currently unavailable for repair under #1617; its failure must be recorded
before containment is armed.

The containment is intentionally scoped. The live unit adds
`SimCT-Tradeify-3` to the exact source allowlist. The attended SQL arms one
durable halt for the episode's exact source, follower, and canonical contract;
the executor continues to allow exits, protection, flattening, and
reconciliation. The SQL refuses missing, changed, or already handled evidence
and fails closed if run again.

## Attended rollout

1. Confirm current broker positions and working orders for both accounts are
   flat/clear, with zero working orders.
2. Run
   `copier_coverage_reconcile.py --check-seat SimCT-Tradeify-3
   --check-instrument M2K --check-follower TDFYSL50948981871 --check-firm
   Tradeify` and record the expected exact-route `follower_off` / missing-node
   failure. Do not wait for this gate to become mirrorable; #1617 currently
   prevents the repair path.
3. On `ralph-live`, install the reviewed `scripts/systemd/ralph-live.service`,
   run `systemctl daemon-reload`, and inspect `systemctl cat ralph-live` to
   confirm the source allowlist includes `SimCT-Tradeify-3`.
4. With `psql -v ON_ERROR_STOP=1`, run
   `scripts/ops/contain_2028_copy_route.sql` once after the checks above.
5. Restart `ralph-live` and verify the active halt has
   `rearmed_at IS NULL`, new entries return `copy_episode_route_halted` only
   for this route, and unrelated routes remain permitted.

Repair the copier later only through the reviewed typed capability and owner
grant required by #1617. After repair, require mirrored-fill proof before any
rearm. Rearm requires the established attended `rearm_copy_route_halt`
workflow with verified copier configuration, account flatness, native order
evidence, and the mirrored-fill proof. This containment change does not bypass
the coverage gate or write production state by itself.
