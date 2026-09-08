# NT Entry Finality Reconciliation (#1660)

## Scope

The #1660 reconciler derives Ralph `live_orders` finality only from **persisted
local NT evidence**. It does not call CrossTrade, NinjaTrader, a broker, or an
order API. A transport acceptance is not a fill receipt.

The worker considers an accepted `execution_intent` only when a persisted native
fill or `nt_order_events` rejection can be safely correlated. Its bounded scan
reserves a finite repair lane for `uncertain`/`ambiguous` history while reserving
the majority of each pass for fresh `pending`/`partial` work. Fresh work is
therefore not starved by an unbounded historical repair backlog.

## Correlation and rejection policy

A native fill or rejection can terminalize an entry only when an exact decision
fingerprint or NT native order ID agrees on both the source intent and native
receipt. Account, resolved contract, entry side, quantity, and bounded event-time
must also agree, but are not source-order identity. A tuple alone is never a
source-order identity: a tuple-shaped fill without a durable link is retained as
`Uncertain`, not `Filled`. A tuple-shaped receipt whose known decision fingerprint
or native order ID **disagrees** is instead `ambiguous` (`native_decision_fingerprint_mismatch`,
`native_order_id_mismatch`, or `native_durable_identity_conflict`); it is not
silently excluded as pending or treated as an ordinary missing-correlation event.

`OrderAction.SellShort` is the NT vocabulary for a short **entry** and maps to
Ralph `Sell`. `Sell` and `BuyToCover` are exit vocabulary and are excluded from
entry-rejection correlation.

### Historical M2K rejection rule

A historical producer-shaped event such as `M2K SEP26`, `SellShort`, quantity
one, and `Rejected` without a durable source link is retained as:

- `finality_state = uncertain`
- `live_orders.status = Uncertain`
- reason `native_rejection_missing_durable_correlation`

for alert-eligible seats. It is **not** `Rejected`. Do not invent a fingerprint
or native order ID from account, contract, action, quantity, or timestamp. It
can become terminal only after an authoritative end-to-end correlation source is
persisted on both sides.

## Additive migration and deployment order

Apply `scripts/migrate_2026-09-02_1659_1660_execution_evidence_foundation.sql`
before `scripts/migrate_2026-09-03_1660_nt_entry_finality.sql`. The finality
migration is additive, rerunnable, grants the runtime role explicitly, and
self-checks its runtime-facing schema, constraints, and transition trigger.

`autodeploy.sh` may restart `ralph-nt-webhook` before a changed `scripts/` path
is synchronized and a migration is applied. That code-before-migration sequence
is intentionally safe:

1. The webhook discovers whether both #1660 `nt_order_events` columns exist.
2. Before either column exists, it uses the legacy insert and preserves the
   complete authenticated OrderUpdate payload in `raw_json`; its response and
   logs explicitly report `finality_migration_required`.
3. After both columns exist, it also writes normalized `native_reason` and a
   validated decision fingerprint. A partially applied one-column schema fails
   closed with an HTTP 500 rather than discarding or partially indexing evidence.
4. A malformed optional fingerprint is preserved in `raw_json` but is never
   indexed or used for correlation, so it cannot manufacture rejection finality.

The pre-migration raw receipt is intentionally not backfilled or terminalized by
#1660. It remains preserved forensic evidence, but lacks the durable correlation
needed to classify a source order safely.

## Verification

Focused coverage lives in `engine/tests/test_1660_nt_entry_finality.py`, including
the producer-shaped M2K fixture, rejection correlation, fair-lane SQL shape, and
the code-before-migration order-update sequence. The hermetic PostgreSQL contract
is `scripts/__tests__/migrate_2026-09-03_1660_nt_entry_finality.test.sh`.
