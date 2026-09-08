# Tradovate admission correlation (F1)

Status: bounded source implementation, awaiting independent review and provider
verification. No live Tradovate response, entry, or reconciliation was performed.
This does not establish host containment or recovery readiness.

The executor now persists a typed `tradovate` admission before its fallback
request, including native account/contract IDs, submitted account spec/symbol,
action, quantity, single/bracket kind and a fresh attempt marker. The common
host lock and requested/active maintenance hold fence apply to both providers.
Each attempt sends once: single orders carry `clOrdId`; bracket strategies carry
`uuid`. HTTP errors, timeouts and acknowledgements leave the admission open.
There is no synthetic CrossTrade receipt or provider exemption. Existing exit,
cancel and generic non-entry transport behavior is preserved.

The official [Tradovate API](https://api.tradovate.com/) documents both marker
fields and native entity relationships. Its [Command List schema](https://partner.tradovate.com/api/rest-api-endpoints/orders/command-list)
retains `clOrdId`, native order ID and the `New` command type. Markers provide
correlation, not a documented idempotency guarantee.

The forward migration `migrate_2026-09-10_tradovate_entry_admission.sql` follows
the existing maintenance and lifecycle migrations. It refuses reruns or
preexisting new objects; it neither replaces the CrossTrade receipt function nor
rewrites its evidence. A provider guard prevents that function and the existing
producer completion API from resolving Tradovate admissions. A dedicated native
receipt persists the payload and its SHA-256 digest, then resolves the admission
under the host lock. Only the independently authenticated evidence reconciler
role may call it. No evidence, producer inventory or containment proof is seeded.

The supported reconciliation subset is a single, unamended native order:

1. Fetch `/command/list`, find exactly one matching attempt marker and require
   its `New` command with positive native order/command IDs.
2. Fetch `/orderVersion/deps?masterid=<order>` and require exactly one version
   with the admitted quantity. Fetch `/executionReport/deps?masterid=<command>`.
3. Fetch `/order/item?id=<order>` last. Bind account, contract, action, quantity,
   command/order IDs and admission time. Require one uniquely latest execution
   report, consistent native terminal order state, and full cumulative quantity
   for Filled. Python and SQL independently validate these relationships.

The fixed reader allows only those GET endpoints with positive integer IDs.
Each response is limited to 256 KiB, each collection to fewer than 200 rows,
each request to five seconds, and the sequence to twenty seconds. Missing,
amended, capped, duplicate, partial, nonterminal or ambiguously ordered evidence
remains unresolved. Observations expire after ten seconds; broker timestamps
are preserved. Clock synchronization between the broker and database is required;
this patch does not widen the admission-time boundary to accommodate skew.

After review, provisioning and validation, the manual single-admission command is:

```bash
PYTHONPATH=engine python scripts/reconcile_tradovate_entry_admission.py DISPATCH_ID
```

Configure the existing Tradovate authentication and a separate
`NT_EVIDENCE_RECONCILER_DATABASE_URL` for this command. The executor uses
`NT_ENTRY_PRODUCER_DATABASE_URL`, with its exact registered host/producer login.
Do not grant the producer reconciler membership, receipt-table writes, legacy
reconciliation functions or broad database ownership. Apply SQL through the
reviewed migration process before starting the new producer code. Protect native
payloads in the database; the command prints only dispatch/receipt IDs. Its CLI
accepts no caller payload or terminal-state flag. The trusted reconciler's actual
provider reads, installed source and protected credentials are part of the
containment inventory attestation; SQL relationships alone do not authenticate
arbitrary caller JSON as a broker response. No service or unattended job is added.

Remaining deployment gates are explicit:

- Inspect actual correlated Tradovate responses and verify retention of submitted
  markers, collection completeness, terminal encodings and timestamp behavior.
  Tests use documented-schema synthetic fixtures; none is actual provider proof.
- Bracket entries remain available with their exact UUID and one send. Their
  maintenance admissions deliberately remain open: actual `OrderStrategyLink`
  labels and the relationship identifying the entry versus protective exits
  have not been verified. The resolver rejects bracket evidence before reading
  or publishing a receipt. Add that supported native relationship only after
  observing and reviewing it; do not infer it from ID arithmetic or generic
  strategy completion. This can block a maintenance drain indefinitely.
- The existing strategy wrapper uses REST while the API documentation describes
  strategy submission in WebSocket terms. Verify the installed contract and
  response shape; this patch preserves transport and makes no runtime claim.
- `BracketOrderResult.native_order_strategy_id` is now separate from its unknown
  native `entry_order_id` (zero). Existing executor persistence/polling still
  stores the strategy ID in its historical `tradovate_order_id` column. Existing
  polling's strategy-ID-plus-one and contract/time fallback are a separate risk,
  preserved here and explicitly excluded from all maintenance evidence.
- The independent containment verifier must inventory and prove all actual entry
  paths, including Tradovate and external/native producers. Merely registering
  `ralph-live-entry`, resolving one admission or observing flatness does not
  supply that proof. Protective orders remain part of the separate global order
  clearance check. This patch does not release holds or enable recovery actions.

Python now rejects explicit empty or whitespace-containing attempt markers
(including internal tabs/Unicode whitespace) before admission or CrossTrade
entry dispatch; only `None` requests generation. Contract/account names retain
normal spaces. Existing CrossTrade quote retries still use independent markers
per definitively rejected attempt, with their original bounded policy.
