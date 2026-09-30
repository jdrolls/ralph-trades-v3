# Reserved native simulation mirror evidence (#1617)

`scripts/copier_sim_mirror_canary.py` contains a read-only verifier for exactly
`SimRalph-Test` → `SimRalph-147`, contract `ES 12-26`, under route ID
`test-only:1617:SimRalph-test:ES:SimRalph-147`. It has no order placement,
change, cancel, flatten, CLI dispatch, or database write path.

## Evidence required for a native pass

The verifier requires a versioned HMAC signed run ledger, typed source entry
and exit operation receipts, and follower copy observations linked to those
source receipts. At every snapshot, the adapter reads both the full `/accounts`
inventory and each exact account through `/accounts/{account}`. The specific
account response must report the exact native identity, `provider=Simulator`,
`status=Enabled`, and `connectionStatus=Connected`; the list's `id`, `name`,
and `status` alone do not identify account class, so a `Sim` prefix is never
used as proof of simulation status. Run ledger keys are injected by the caller
and have no default or fallback. Error messages do not include API payloads or
secrets.

This code does not provision verifier keys or produce broker operation
receipts. The caller must supply an independently provisioned verifier key and
the signed ledger from the separately reviewed run process. Until that producer
and trust setup exist, no live canary pass is available or claimed.

The ledger signature is lowercase hexadecimal HMAC-SHA256 over UTF-8 compact
JSON with lexicographically sorted keys and the top-level `signature` field
omitted. `key_id` selects a caller-provisioned verifier key. A completed
ledger also signs SHA-256 digests for the complete canonical baseline
snapshot, final snapshot, and lifecycle/order-action evidence. Changing any
read or timestamp invalidates the ledger; there is no unsigned fallback. The
ledger must contain exactly two master receipts (`entry`, `exit`) and two
follower copy observations correlated to their source receipt and fixed native
order IDs.

Before and after snapshots use strict account scoped position, order, and
execution reads. The adapter captures a clock interval around every inventory,
account detail, positions, orders, executions, lifecycle, and order detail
request. Authenticated baseline reads must all finish before the run starts;
all final reads must begin after it ends. Account and aggregate capture times
must be non-future and no more than 30 seconds old at verification. The verifier
requires flat positions and no working orders
at both boundaries, exact new fill sets bound to the four signed order IDs,
unique execution IDs per account, one contract unit per entry and exit, and
mirrored fills within the signed latency bound. The canary run must fit inside
the CrossTrade execution history window (maximum 900 seconds); the supported
route requests that maximum window. Fill epochs are integer milliseconds;
signed receipt and copy timestamps are floored to milliseconds by dropping
sub-millisecond precision. Every fill must be at or after its master submit
time (and follower copy observation) and no later than the authenticated
execution-read finish. Every lifecycle response must have an exact count below
its limit and every event must name the expected account. Native order events
must name the exact native order ID. A master `api_received` event may name
only that receipt's exact signed correlation ID; aliases are rejected. This is
required because CrossTrade documents that its lifecycle route does not filter
by account.

CrossTrade's documented NT8 execution row uses `id`, `orderId`, `account`,
`instrument`, `epoch`, `marketPosition`, `quantity`, `price`, `isEntry`, and
`isExit`. The verifier rejects missing or contradictory identity and does not
probe alternate field names. Execution `marketPosition` is not treated as
order direction proof. For this fixed long round trip, receipts require `Buy`
entry and `Sell` exit, and a separate exact native GET Order response must
confirm `orderAction` for all four master/follower order IDs. Native follower
source linkage uses only an explicitly named native lifecycle field and exact
value.

If native lifecycle evidence cannot establish that follower orders came from
the source orders, an `exclusive_attended_route` ledger basis is reported as
`NEEDS_ATTRIBUTION_REVIEW`, never `PASS`. That basis must represent a signed
exclusive attended lease and the tested route's isolation; it does not prove
native parentage. The old `SimFill` / `prove_sim_mirror` API remains for source
compatibility but is explicitly a heuristic and is not called by the native
verifier.

CrossTrade primary API references:

- [GET Accounts](https://crosstrade.io/docs/api/accounts/get-accounts)
- [GET Account](https://crosstrade.io/docs/api/accounts/get-account)
- [GET Executions](https://crosstrade.io/docs/api/executions/get-executions)
- [GET Order Lifecycle](https://crosstrade.io/docs/api/orders/get-order-lifecycle)
- [GET Order](https://crosstrade.io/docs/api/orders/get-order)
