# Production operation capability boundary

This change provides a reviewed typed authority boundary, durable database-routine contract, and test seam for narrowly scoped operational intents. It does **not** provide a production executor adapter: the shipped `UnavailableOperationalExecutor` returns `capability_unavailable`.

## Durable boundary

- Every action is an exact `CapabilityOperation` and `OperationScope`, bound to a canonical proposal, owner-issued HMAC grant, bounded lease, one-shot replay key, fresh risk/precondition evidence, and append-only receipt.
- `ralph_production_capability` may validate and consume an intent, but it has no direct table access and cannot record an execution receipt.
- `ralph_production_executor` is a separate `NOLOGIN` role reserved for a separately reviewed operational adapter; only that role may call the guarded receipt routine. Receipt persistence is not broker truth by itself: a future adapter must attach independently observed post-action state and reconcile unknown outcomes before reporting success.
- The kill switch initializes active, no issuer secret or grant is seeded, and no live adapter is bound by this migration.
- The forward scope migration restricts `copier_repair` to the exact, short-lived test-only route `test-only:1617:SimRalph-test:ES:SimRalph-147`, on `nt-windows`, follower account `SimRalph-147`, and its reviewed resolved contract `ES 12-26`. For this route only, the database master name and `broker_account_name` must both equal `SimRalph-test`; its proposed native CrossTrade master identity is the separately pinned exact string `SimRalph-Test`. This explicit mapping does not enable case-insensitive matching or accept arbitrary aliases. All other copier repair scopes fail closed. The route reservation must be revalidated or retired before the contract rolls over; no dynamic contract resolution or grant is implied. This exact reservation does not issue a grant or make the executor available.

No physical NinjaTrader/Windows, broker, provider, copier, or account action is performed or claimed by this change. No NT/broker drill is claimed. A future adapter requires separate review, exact scope reconciliation, and an operational drill before it can be bound to this contract.
