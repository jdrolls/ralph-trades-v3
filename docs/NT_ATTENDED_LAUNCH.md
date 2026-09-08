# Bounded attended close and launch (#1616)

The manual coordinator now supports a second, separately authorized launch after
an exact close intent. Both operations retain UNKNOWN capability receipts and
leave the maintenance hold unreleased. Process/window observations do not prove
broker connections, account/order reconciliation, copier coverage, addon health,
feed freshness, or stabilization. There is no termination or order-writing leg.

## Authority and outage evidence

Apply the base production capability migration, reviewed terminate-fallback
migration, then `migrate_2026-09-08_attended_launch.sql` as the registry owner.
The new migration rejects existing new objects and an unexpected existing risk
validator body/owner; it does not silently adopt a replacement implementation.
Its new evidence tables are append-only, RLS-enabled, and inaccessible to runtime
roles except through narrow guarded routines. Signed evidence requires the exact
`ralph_production_observer` session and a configured observer key, separately from
the capability issuer key and executor role.

Before close dispatch, the coordinator extends the existing durable preclose
process publication with the exact close claim, incident/owner, PID/start/session,
original broker-risk ID, and maintenance hold UUID/generation. It does not duplicate
the existing process-attempt table. Launch absence proofs must reference that
same context, a completed UNKNOWN close receipt, and a new exact launch grant.
The absence observation must follow the close receipt and be at most five seconds
old. Repeated proof IDs fail; at most one launch grant binds a close, and existing
capability constraints and the local SQLite journal allow one claim/dispatch.

The authority request explicitly references process-absence reconciliation with
an **empty completed-step history**. It does not assert successful close or forced
termination. SQL independently binds the initial absence proof to preconditions
and rechecks newly published absence at consume/fence time.

The trust anchor for maintenance is the registry-owner-controlled guarded
`production_capability_verify_maintenance_hold(text,text)` routine. It must verify
continuing containment from all installed producers and return the exact incident,
owner, host, hold UUID, generation, positive acknowledged producer count,
`entry_state=blocked`, `release_policy=reconcile_only`, and observation time within
five seconds. The coordinator and SQL compare the same durable generation. This
routine remains an **uninstalled dependency** until provider containment is
reviewed and deployed; the migration supplies no substitute boolean or calendar.
Missing, changed, released or stale containment fails closed. Producer admission
UUIDs without durable pre-dispatch account/contract/execution-intent linkage are
not sufficient evidence; HTTP acceptance cannot drain outstanding entries. The older standalone
`NinjaTraderRecoveryExecutor` market-closed gate is not used by this manual path;
the interactive worker uses native platform primitives after typed permit checks.

The only change to risk timing is launch-specific: original pre-stop broker facts
may precede the new launch lease **only** through this durable outage binding.
All facts and their original timestamp must match the preclose risk row; a newly
signed, freshly timestamped copy is rejected. The existing 60-second broker
evidence age remains the maximum outage authorization window. No broker query is
made against absent NinjaTrader and no cached data receives a new timestamp.

## Attended invocation and evidence

After provisioning the existing four distinct database roles/services and five
separate keys, use the existing fixed Windows worker and Mac observer installation.
The packet endpoint now exposes the additional read-only `startup-report` route.
No scheduled task, responder activation or automatic restart is added.

1. Establish actual reserved desktop custody and start the fixed interactive
   Windows worker. Run `ninjatrader_recovery_coordinator.py --incident-id UUID`
   for read-only close preflight, then add `--execute` for its one close claim.
2. If the exact process remains, stop: launch refuses it. If absence is independently
   observed, start a **new** one-claim interactive worker and run
   `ninjatrader_recovery_coordinator.py --incident-id UUID --launch-after CLOSE_INTENT_UUID`
   for read-only launch preflight. Add `--execute` only for that manual launch.
3. The worker independently rechecks zero NinjaTrader processes before launch. Its
   subsequent read-only UIA child identifies Control Center and checks HWND owner,
   visibility and WM_NULL responsiveness. The coordinator separately rereads
   process identity over the fixed SSH probe and compares both observations.
   Timeout, another process, changed session, stale report or ambiguous window
   leaves startup unverified. Actual installed UIA selectors still require the
   attended target inspection; local tests are not that verification.
4. Keep the hold. Full broker/account/copier/feed reconciliation and stabilization
   are separate work; these commands cannot release containment or enable entries.

Cross-host wall clocks must agree closely enough for the existing two-second Mac
custody envelope; future timestamps fail, and no timestamp is rounded forward or
extended. OCR-only measurements do not establish end-to-end capture/relay timing.
Measure capture, OCR, signing, relay and final worker validation together during
an attended preflight before any physical drill. No freshness limit is widened.

Permits are capped at sixteen seconds after the SQL claim; process observation
gets an eighteen-second claim budget, preserving the thirty-second receipt window.
The coordinator waits out possible permit delivery before returning UNKNOWN.
Read-only observer shutdown/manifest collection occurs after receipt persistence
so it cannot consume the claim's receipt budget. If startup is slower, readiness
remains unverified. An expired claim retains the existing durable outbox and needs
reconciliation; no expired action is retried. This tight envelope can legitimately
refuse a slow host/network. The original sixty-second broker evidence is never
renewed merely to make a slow restart possible.

## Validation scope

The local suite uses disposable PostgreSQL with real HMAC grants, separate roles,
SQL claims/receipts, signed fixed-file relay, local SQLite replay persistence and
the actual worker dispatch function. Only physical OS/GUI effects and Mac capture
are test doubles. Fixture-only containment represents a test authority source,
not an installed production verifier. Tests reject signature/role/scope/replay,
changed holds, unresolved processes and refreshed cached-risk timestamps.

No target host, desktop, order, database or service is changed by these local tests.
