# Manual attended close coordinator

`ninjatrader_recovery_coordinator.py` composes the real PostgreSQL capability boundary, fixed SSH packet endpoints, Mac observer, one-action Windows worker, and independent process inspection. It implements only an attended visible close. It has no launch, termination, order, cancellation, hold release, or resumption option. It does not activate the monitoring responder.

```bash
python3 scripts/ninjatrader_recovery_coordinator.py --incident-id <canonical-open-incident-uuid>
python3 scripts/ninjatrader_recovery_coordinator.py --incident-id <canonical-open-incident-uuid> --execute
```

The default invocation performs read-only preflight. Explicit execution first requires a persisted canonical, open actionable `ninjatrader_unhealthy` proposal for exactly `host=nt-windows`, a configured inactive capability kill switch, fresh strict global broker positions/orders, the worker's authenticated active RDP session challenge, and an independently acknowledged global entry hold. No missing read is converted into success, and no risk or attendance boolean can be supplied on the CLI.

## Current installation blocker: trusted continuing entry hold

The coordinator deliberately returns `NOT_READY: trusted_maintenance_hold_unavailable` until the separately reviewed final-entry containment dependency is installed and actually acknowledged by every covered entry producer. Merely creating a table or returning a hand-authored JSON object is not sufficient.

The proposed guarded read is `production_capability_verify_maintenance_hold(incident_uuid, owner_id)`. Its response must bind `hold_id`, exact `incident_id`, `owner_id`, `host=nt-windows`, positive `generation` and `producer_count`, `entry_state=blocked`, `release_policy=reconcile_only`, and a fresh server `observed_at`. The implementation must prove current producer acknowledgements and drainage of in-flight new entries, preserve exits/cancellation/monitoring, exclude unacknowledged producers, and prohibit release while any associated effect remains unresolved. Hold expiry must never reopen entries. The coordinator pins the hold generation and rechecks it before dispatch. This function is an explicit pending integration dependency; this patch does not create an unpopulated substitute or bypass it with caller booleans.

Operational maintenance is an owner-authorized interval under that continuing hold. It is not an assertion that every exchange is closed. The old unbound lifecycle adapter's literal market-closed condition is not used to fabricate a trading-calendar fact. For this close-only, zero-position, zero-order operation, firm-risk/copier/slippage permission follows from verified absence of exposure and prevention of new entries; this mapping must not be reused for order submission, termination, launch, or resumption.

## Provisioning required before execution

The capability and forward fallback migrations, including the Python observer codec's timestamp contract, must be deployed and verified. The monitoring service stays monitoring-only. Register the issuer and SQL observer keys through the owner-reviewed provisioning process; this CLI does not seed credentials, disable the kill switch, create roles, or change ACLs.

Create `/etc/ralph/attended-recovery` and `/var/lib/ralph/attended-recovery` privately for the coordinator identity, mode 0700. Files in the configuration directory must be owner-only and contain:

- `config.json`: exactly `owner_id`, `issuer_id`, `observer_id`, `issuer_db_role`, `capability_db_role`, `executor_db_role`, and `observer_db_role`. The final three roles must respectively be `ralph_production_capability`, `ralph_production_executor`, and `ralph_production_observer`. The issuer must own the guarded registry routines.
- Five independently generated, distinct 32-byte keys in `issuer.key`, `sql-observer.key`, `transport.key`, `observer.key`, and `challenge.key`. Never use a production credential as a test value or print these files.
- Four preconfigured libpq services named `ralph_attended_issuer`, `ralph_attended_capability`, `ralph_attended_executor`, and `ralph_attended_observer`. Their actual server/database identities must match, the database must be `ralph`, and their authenticated roles must be distinct and match the configuration. Use protected libpq credential files; no DSN or password is accepted on the command line.

The coordinator also requires its existing approved CrossTrade read credentials and the fixed SSH aliases `ralph-live`, `nt-windows` on that jump host, and `mac`. It accepts no alternative host or remote command from the request. The Windows packet endpoint is installed at `C:\ProgramData\RalphAttendedRecovery\bin\ninjatrader_recovery_packet_io.py` beside the worker and support modules. The Mac endpoint and observer live under `~/Library/Application Support/RalphAttendedRecovery/bin/`; the native helper is the observer's fixed sibling `ninjatrader-console/Observe-RalphRecovery`. Apply the private configuration, exact connection-window title, key separation, and artifact-parity requirements in [the attended transport runbook](NT_ATTENDED_TRANSPORT.md).

Start the Windows worker manually inside the reserved authenticated RDP session. The coordinator does not use the inspection-only provisioning task as a dispatcher. Existing unrelated/stale request files must not be mistaken for a new claim; an invalid worker run must be restarted with fresh custody after preserving its evidence.

## Execution and reconciliation

After preflight, the coordinator reconstructs and evaluates the canonical proposal, registers the exact owner authority, issues its HMAC grant, and acquires a bounded lease through guarded routines. It then obtains **new** broker evidence after lease acquisition, signs and persists risk/precondition evidence, and enters `execute_typed_capability`. The SQL execution fence creates the actual claim.

Only after that claim exists does the coordinator start the Mac observer for that exact claim. It requires fresh signed capture/custody evidence, rechecks the hold and global broker state, independently reads the Windows process/start/session identity, and publishes that pre-close identity through the separate SQL observer role. It then signs one short-lived fixed close permit. The Windows worker consumes the claim locally and independently checks its session/input/capture deadline before one native effect.

The coordinator relays fresh acknowledgements while awaiting the bounded dispatch report. On a relay timeout it waits through the permit's possible validity plus the native effect bound before returning; a late-delivered packet cannot become a later surprise action after the coordinator returns. The remote observer is read-only and bounded, and receives a run-specific stop request for final scrubbed evidence collection.

A worker `requested` report is never treated as physical success. The coordinator separately reads Windows process state and records `observed_absent`, `process_remains`, or `unverified`. It always records an **UNKNOWN** capability receipt for this first close-only path: NT-backed CrossTrade state cannot honestly be declared fresh while NT is absent. The active hold is never released, and the incident is not closed. A private local artifact retains the exact receipt, independent process observation and signed observer manifest. Launch and outage-specific broker reconciliation remain separate reviewed work.

No physical drill is established by these source tests. A missing trusted entry hold remains a real blocker before grant or order-path mutation.
