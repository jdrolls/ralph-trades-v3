# Attended recovery integration status (#1616)

The read-only preflight is runnable on the deployed Linux checkout:

```bash
cd ~/live/ralph-trades-v3
engine/.venv/bin/python scripts/ninjatrader_recovery_preflight.py --json
```

Its nonzero exit means at least one gate is blocked or unproved. It intentionally cannot pass the UI/account/copier gates with the currently installed probes. No successful physical recovery, simulation drill, or automatic resumption is established by this command or by the simulation transcript registry. The monitoring service remains monitoring-only pending #1620/#1621.

The Windows executor, PostgreSQL intent store, and simulation transcript registry are separate components. The bounded manual close/absence/launch coordinator and signed relay now exist alongside [the attended transport](NT_ATTENDED_TRANSPORT.md). They still require independently verified maintenance containment, actual capture evidence and reviewed provisioning before execution. Process readiness alone is not complete recovery. Do not bind them by replacing unknowns with operator-supplied booleans. Agent attendance through the authorized macOS RustDesk console view is valid attendance; an additional Jonathan-only observation requirement is unnecessary.

## Integration defects corrected by this patch

- PostgreSQL reads through SQLAlchemy now accept its actual `Row` shape. Previously every heartbeat was discarded because only tuple/list rows were recognized.
- AddOn-loaded evidence requires source parity, compilation, and process ordering together. A compiled DLL with an old process is not loaded evidence.
- CrossTrade `CancelPending`, partial-fill, change-pending, and other recognized nonterminal states remain nonempty global order blockers. Unknown states remain degraded. Cancel acknowledgement is not cancellation completion.
- Global broker evidence retains the start of the two concurrent endpoint reads, rather than receiving a newer timestamp when the slower endpoint completes.
- Native Windows process handles use pointer-sized ctypes signatures for `OpenProcess` and `CloseHandle`.

These checks have synthetic/driver tests. They do not prove installed Windows behavior.

## Required integration work before an execution drill

This checklist began with the initial integration audit. The fixed worker and separate attended observer described in items 4–5 now have source and tests in [the transport runbook](NT_ATTENDED_TRANSPORT.md). They remain uninstalled and unproved physically; the existing autonomous recorder still refuses RDP.

1. Implement a manually invoked coordinator using the production capability registry, not `PostgresSimulationGrantStore` representations. Resolve the canonical incident/proposal/step, register owner-issued authorization and HMAC grant, acquire an exact host lease, and preserve the one-shot consumed intent, execution claim, and executor-only receipt. Keep issuer/observer privilege distinct from the capability consumer. The registry currently seeds an active kill switch and no issuer; neither a fabricated signature nor a broad application database credential is a substitute for provisioning these identities.
2. Implement the trusted evidence publisher. It must read exact simulation containment state, global strict broker positions/orders, the maintenance window, process PID/start/session identity, visible responsive Control Center, blocking dialogs, account connectivity, AddOn version/loading, exact-contract provider/source timestamps, and desired versus observed copier scope. Persist provenance and original observation timestamps with the bound intent and grant. The current preflight deliberately supplies no UI/account/copier success evidence.
3. Define and review outage transitions. CrossTrade cannot supply fresh NT-backed account evidence while NT is absent. The current executor asks for a new global-flat snapshot before launch, and its absent-process reader refuses that read. A new guarded transition needs durable pre-stop global-clear proof, continuing entry containment, exact process absence, a bounded outage, and a distinct postcondition that does not claim fresh broker truth. A cached snapshot with a new timestamp is forbidden. Reconnect must reacquire independent current broker evidence before readiness or resume. If continuing global containment cannot be enforced, require an independent broker evidence source; do not proceed.
4. Implement a fixed interactive Windows worker and authenticated claim-bound transport. Accept only lifecycle enums and exact host/process identities, never command text or arbitrary paths. Consume/fence the claim before dispatch, recheck attendance and process identity immediately before the effect, and acknowledge only an independently observed outcome. Handle transport timeout as unknown; an outstanding process operation must not outlive the claim and later execute unnoticed. The existing installed inspection-only task cannot be used for dispatch.
5. Bind attended RDP observation separately from autonomous console ownership. The existing `ComputerUseRecorder.session`/`AGENT_OWNED` contract refuses active RDP. Do not clear that latch to make an attended test pass. A reviewed attended capture/lease mode must preserve session identity, freshness, per-action checks, desktop reservation, takeover, and scrub evidence while explicitly allowing the authorized RDP attendee. Confirm the actual installed Control Center HWND identity; the executor's exact `ControlCenter` Win32 class matcher has not been proved against the running WPF application.
6. Persist the close-attempt transition and reconcile it explicitly before termination. The executor currently holds the predecessor only in process memory. A failed close receipt must remain unknown, not be relabeled successful to unlock a fallback. A guarded reconciliation must prove the same PID and process start remain, then authorize one bounded termination. Restarting the coordinator must not erase predecessor evidence or permit replay. Launch readiness must then include the full account/feed/heartbeat/copier contract, not only process/window responsiveness.

These are implementable dependencies, not requests for further user authorization. They require source, migrations where necessary, cross-vendor and security review, and tests before deployment. The transport source addresses part of this checklist, but the complete coordinator and physical proof remain unfinished; this patch must not close #1616.

## Physical drill sequence after those dependencies ship

1. Reserve the desktop and observe the same authenticated Windows session through macOS Windows App. Capture scrubbed timestamped evidence. If the visible client/session changes unexpectedly, stop and reestablish attendance before any input.
2. Claim a real simulation incident and prove exact affected simulation entry containment within 60 seconds for stale ticks or 90 seconds for unhealthy NT. Continue open-position monitoring. Do not mutate funded account orders.
3. Before any host-wide lifecycle effect, obtain current strict global positions and orders with no positions and no nonterminal orders, and verify the maintenance window from the trusted clock/calendar. A list containing even one simulation `CancelPending` order blocks this gate. Do not clear or ignore it to obtain a passing preflight.
4. Execute the claim-bound visible close, observe process outcome, and record it. Only a separately reconciled failed-close transition can authorize bounded termination of the exact unchanged process. No Windows reboot, logout, session transfer, or generic shell action is part of this drill.
5. Launch through the interactive worker under the guarded outage transition. Detect and surface any blocking dialog. Observe process/start/session, responsive Control Center, account/provider connection, loaded AddOn, correct copier mapping, and fresh exact-contract heartbeat rows with fresh underlying tick timestamps.
6. Maintenance may make fresh market ticks unavailable. Keep containment in place until current provider ticks actually arrive; process uptime and heartbeat receipt timestamps alone cannot pass. Require uninterrupted configured stabilization, then resume only the exact contained simulation entries through the reviewed scope gate.
7. Independently verify containment/claim/resume timestamps, append receipts and scrubbed artifacts, reconcile unknown outcomes, release leases, and restore the kill switch. Repeat the two incident scenarios. Report each unmet criterion explicitly and leave #1616 open until both physical drills and all acceptance criteria pass.
