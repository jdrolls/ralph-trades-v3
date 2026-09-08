# NT entry lifecycle correlation (#1616)

The producer creates a durable admission before sending a CrossTrade webhook.
It stores the account, canonical NinjaTrader contract, action, quantity and a
unique CrossTrade caller marker (`order_id`). The executor passes the existing
#1660 execution intent UUID as that marker when available; direct canaries may
provide a stable marker, and the provider generates one otherwise.

`Sent`, `api_received`, transport errors and unsupported lifecycle responses
remain open admissions. They do not establish broker finality. The trusted
reconciler `scripts/reconcile_nt_entry_admission.py DISPATCH_ID` reads the
CrossTrade lifecycle endpoint itself, verifies an exact terminal event against
the stored request, hashes the complete response, and records a typed receipt.
It accepts no caller-supplied evidence payload or evidence string.

Apply `scripts/migrate_2026-09-09_nt_entry_lifecycle_correlation.sql` after the
maintenance admission migration. The new producer overload must be granted to
the registered `ralph_nt_entry_producer` login; the receipt function is granted
only to the dedicated `ralph_nt_evidence_reconciler` login. The migration
refuses to install when an open admission lacks the new request identity fields.
Operators must disposition those legacy rows before producer startup; the
migration never purges them or invents lifecycle proof.

The CrossTrade lifecycle endpoint requires Add-On v1.13.2 or later. Its
`api_received` event is an API receipt, while `order_update` and `execution`
events are the broker-side evidence used by the verifier.

The endpoint's documented lifecycle contract is the official
[Get Order Lifecycle](https://crosstrade.io/docs/api/orders/get-order-lifecycle)
page. Its account URL segment is not a server-side filter, so the verifier
requires the account on the response event itself. Execution rows are
synthesized read-time fill records and are not final order state; only a
terminal `order_update` is accepted. The bounded reader rejects a response at
its 200-event limit because truncation would make “latest” ambiguous.

Final receipt validation selects the unique latest native `order_update` by the
API's numeric millisecond `epoch`, independent of array order. It rejects
ambiguous timestamps, partial fills claimed as Filled, missing or capped event
counts, and events before the durable admission or after observation. The CLI
requests `includeFills=false`; synthesized execution rows cannot resolve an
admission. Python and SQL validate the same native identity and final state.
Cross-host clock disagreement therefore leaves the admission unresolved.

The real PostgreSQL tests in `scripts/__tests__/test_nt_lifecycle_receipts.py`
exercise the actual CLI and receipt routine with isolated broker fixtures. Run
that suite separately from engine tests so the engine's production-database
guard does not reject the disposable fixture's historical database name.

The migration is an atomic, one-time forward change. It refuses preexisting
receipt objects, correlation columns or unexpected admission overloads instead
of adopting their owners, grants or constraints. It also refuses a rerun after
successful installation. Inspect an incomplete installation explicitly; do not
remove existing data or silently replace its functions to make a retry pass.
Payload hashing uses PostgreSQL's built-in SHA256 function, so the capability
registry's protected pgcrypto schema does not break receipt publication.

## Recorded unresolved lifecycle fixture

`scripts/__tests__/fixtures/nt_lifecycle_cancel_pending_anonymized.json` is an
anonymized, read-only CrossTrade lifecycle response captured during operational
inspection on 2026-09-08 at approximately 23:07 UTC. Account, native order,
OCO, and price identifiers were anonymized; the fixture preserves the response
shape, numeric epoch, ISO timestamp precision, `order_update` source, and
`CancelPending` state. The response has `originalOrderId: null`, so it does not
prove correlation to any Ralph admission and remains unresolved. `CancelPending`
is not a terminal state accepted by the verifier. The fixture is evidence of a
broker lifecycle observation only; it is not evidence that an order was
cancelled, that an account is flat, or that copier exclusions are intentional.
