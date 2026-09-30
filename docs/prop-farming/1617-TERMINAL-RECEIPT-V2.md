# Issue #1617 terminal receipt v2 preparation

This migration prepares append-only storage and a narrow database terminalizer for the reserved test-only copier route. It does not make `COPIER_REPAIR` available and it does not provide a production or NinjaTrader writer.

## Protected context required

A successful v2 receipt is accepted only when all of these rows already exist and match the exact intent and claim:

- `production_capability_copier_attempt_context_v2` pins the pre-action observation, grant and lease, lease generation, nonce, action plan and topology digests, native PID/session/start ticks/root HWND, and complete expected source roster count/digest.
- `production_capability_copier_executor_completions_v2` binds the authenticated executor's terminal receipt hash and completion time.
- `production_capability_copier_dispatch_drains_v2` records the latest possible dispatch permit and a separately confirmed drain time before a signed `UNKNOWN` can terminalize.

These tables are append-only and have no `INSERT` grant or runtime writer in this candidate. The capability role cannot create its own expected context. Without the protected rows, complete or drained-unknown terminalization fails closed. The 30-second claim age is not treated as evidence that a queued native handler has drained.

The disposable PostgreSQL tests seed these rows as the database owner solely to exercise matching, rejection, rollback, and concurrency behavior. Those test inserts are not a proposed runtime writer.

## Required future producer

A separately reviewed producer must capture the exact native process/window identity and complete account roster before dispatch, compare it with the independently authorized attempt context, and persist that context through an authenticated recorder path unavailable to the capability role. The execution adapter must persist the actual terminal receipt hash and completion time through an independently authenticated path. An unresolved dispatch needs a protected last-permit deadline and a positive executor drain confirmation; elapsed time or a UI snapshot alone cannot establish drain.

Until those producer paths, their authorization, and the typed coordinator consumer are implemented and independently reviewed, this migration and Python handle remain source preparation only. No role membership, key, grant, login, host activation, merge, or deployment is included.
