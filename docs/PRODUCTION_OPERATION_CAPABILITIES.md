# Production operation capability boundary

This change provides a reviewed typed authority boundary, durable database-routine contract, and test seam for narrowly scoped operational intents. It does **not** provide a production executor adapter: the shipped `UnavailableOperationalExecutor` returns `capability_unavailable`.

## Durable boundary

- Every action is an exact `CapabilityOperation` and `OperationScope`, bound to a canonical proposal, owner-issued HMAC grant, bounded lease, one-shot replay key, fresh risk/precondition evidence, and append-only receipt.
- `ralph_production_capability` may validate and consume an intent, but it has no direct table access and cannot record an execution receipt.
- `ralph_production_executor` is a separate `NOLOGIN` role reserved for a separately reviewed operational adapter; only that role may call the guarded receipt routine. Receipt persistence is not broker truth by itself: a future adapter must attach independently observed post-action state and reconcile unknown outcomes before reporting success.
- The kill switch initializes active, no issuer secret or grant is seeded, and no live adapter is bound by this migration.

No physical NinjaTrader/Windows, broker, provider, copier, or account action is performed or claimed by this change. No NT/broker drill is claimed. A future adapter requires separate review, exact scope reconciliation, and an operational drill before it can be bound to this contract.

The separately developed NinjaTrader recovery components are still unbound. See [attended recovery integration status](NT_RECOVERY_ATTENDED_INTEGRATION.md) for the runnable read-only preflight, concrete remaining transport/authority/outage dependencies, and physical drill sequence. Its tests and simulation transcript receipts do not establish a physical recovery.
