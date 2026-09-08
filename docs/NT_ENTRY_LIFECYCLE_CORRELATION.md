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
only to the dedicated `ralph_nt_evidence_reconciler` login. Existing pre-change
open admissions remain visible for manual reconciliation but cannot be created
by the new contextual adapter.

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
