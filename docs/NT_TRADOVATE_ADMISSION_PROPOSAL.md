# Tradovate admission correlation proposal (F1)

Status: design only. The existing fallback still lacks required admission
arguments; this integration does not disable it, exempt it, or claim it fixed.

The executor calls `EntryAdmissionGate.acquire()` without context before
`_execute_tradovate()`. Supplying five arbitrary values would remove that error
but leave the CrossTrade-only receipt resolver unable to prove the Tradovate
submission. The current bracket wrapper also stores a strategy ID in
`entry_order_id`, which must not become a purported native entry-order binding.

The official [Tradovate API](https://api.tradovate.com/) documents `clOrdId` on
single-order submission and `uuid` on strategy submission, both bounded strings.
Strategy reads retain `uuid`; `OrderStrategyLink` joins strategy and order IDs.
Commands retain `clOrdId` and order ID; execution reports bind command, account,
contract, order, action and cumulative quantity. These are usable correlation
primitives, not an idempotency guarantee. No real correlated Tradovate response
has been inspected for this task.

Proposed implementation:

1. Add a closed provider discriminator and provider-native account/contract IDs
   to the durable admission. Preserve the common host advisory lock and hold
   fence. Persist the exact account, contract symbol, side, quantity, independent
   attempt UUID and provider before dispatch. Use a fresh marker only after a
   definitively rejected attempt; unknown outcomes never trigger replacement.
2. Pass that context through `_execute_tradovate` into the existing trader.
   Use the attempt marker as `clOrdId` for a single order, and as `uuid` for a
   bracket strategy. Preserve the current bracket order type, prices, protection
   and contract selection. Store native strategy identity separately from native
   order identity. Retain the admission ID in the result for later reconciliation.
3. Add an explicit single-attempt transport for these two entry endpoints. The
   current generic Tradovate client retries POST transport failures. A marker is
   not proof of server deduplication, so read timeouts must remain unknown with
   the original admission open. This changes retry safety without disabling
   fallback or bypassing its admission check.
4. Add a provider-specific read-only resolver and SQL receipt verifier. Recover
   exact IDs through the marker even when the acknowledgement was lost; join
   strategy links or command records to native entry orders. Validate account,
   contract, requested action/quantity, admission time and unique latest broker
   state. Persist the complete bounded response and its hash under the existing
   independent reconciler role. Do not translate Tradovate data into a fabricated
   CrossTrade `originalOrderId`/`order_update` payload.
5. Keep missing, ambiguous, truncated, partial or nonterminal observations open.
   Re-prove current flatness/order clearance independently when activating or
   consuming maintenance authority. Child protective orders remain part of that
   global order check; an accepted or completed strategy alone is insufficient.

Before implementation is called runnable, inspect real read-only responses to
verify strategy-link labels and entry-versus-exit identification, marker retention
on timeout recovery, complete pagination/order semantics, and broker terminal
status encoding. The API documentation also describes strategy submission in
WebSocket terms, while the current wrapper uses REST; confirm the installed
transport contract instead of silently switching protocols. Test both bracket
and single-order paths through the actual executor/admission boundary, rejected
retry and unknown-no-retry behavior, then exercise the provider-specific receipt
SQL in disposable PostgreSQL. No fallback changes are included in this proposal.
