# Edge verdict receipt rollout (#1936)

This change adds a new unattended INSERT path from the existing scheduled edge
validator to `edge_verdict_receipts`. It does not change a deploy trigger,
statistical threshold, account assignment, or live order path.

## Pre-registered deployment checks

Before merge, run the edge scoring/appeal/rescore regression tests, freshness
policy boundary tests, and a disposable PostgreSQL persistence test. The database
test must prove migration idempotence, no invented historical receipts, rejection
of invalid codes, receipt immutability, and atomic rollback of a receipt when its
winner update fails. A deferred appeal must retain the governing rejection and
its unspent appeal while recording the new attempt separately.

Require independent complete-diff and dedicated security review. Deploy only
merged git content. Apply the migration on the live database as the migration owner (`postgres`)
before the discovery validator next executes; the migration grants the runtime `ralph` role
INSERT/SELECT on the table and sequence usage, withholding mutation rights. Verify both hosts
are tracked-clean at the merged revision.

The bounded production canary is one existing non-archived `discovered` winner
with a missing discovery boundary, if such a row still exists at deployment.
Record its identity and status before running it. First run the normal scorer
with `--dry-run --no-appeals --winner-id ID --workers 1`; require the explicit
missing-boundary error-defer. Then run the same single-winner command without
`--dry-run` and verify exactly one new receipt, unchanged `discovered` status,
unspent appeal, populated version/configuration identity, and the expected
decisive code. This exercises the real producer without a new economic decision.
If the row no longer exists or its preconditions change, do not substitute an
unregistered economic scoring cohort; use an attended transaction-rollback
persistence smoke check and document the limitation instead.

No bulk rescore is part of this rollout. The separate freshness reference policy
and its pre-registration requirements are documented in
[`EDGE_FRESHNESS_POLICY.md`](../EDGE_FRESHNESS_POLICY.md).

## Legacy and rollback

The migration creates no historical receipts and changes no existing winner
verdict. Absence of a historical receipt remains unknown. New attempt history is
append-only; roll back application code through git if needed, retaining the
additive table and its evidence. Do not delete receipts or manufacture legacy
reasons to make a verification count match.

## Operational audit queries

Verify the table owner is the migration owner, not runtime `ralph`; owner rights
cannot be removed by REVOKE. Runtime INSERTs are trusted producer evidence, not
protection against a compromised validator host. Check receipt growth alongside
normal database capacity reviews; permanent defers add one attempt per run.
The following attended queries are read-only:

```sql
SELECT tableowner FROM pg_tables WHERE schemaname='public' AND tablename='edge_verdict_receipts';
SELECT pg_size_pretty(pg_total_relation_size('edge_verdict_receipts'));
SELECT attempted_at::date, count(*) FROM edge_verdict_receipts
GROUP BY 1 ORDER BY 1 DESC LIMIT 14;
```

No automatic pruning is authorized. A retention change needs a reviewed policy
and migration-owner intervention that preserves audit evidence. Primary-reason
counts group by `decisive_reason` (one per attempt); secondary-condition counts
unnest `failed_conditions` and are overlapping. Never add those counts together,
or count multiple attempts as independent winners. Appeals retain the underlying
gate reason; `attempt_kind` and `appeal_consumed` describe the appeal outcome.
Weekly rechecks of existing passes have `attempt_kind=rescore` without a cohort
`rescore_batch`; only explicitly tagged cohort runs populate that tag. Inactive
instrument diagnostics are report-only skips, not scoring attempts, and never
write receipts or winner verdicts, including on worker failures.
