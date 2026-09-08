# Fixed attended NinjaTrader transport

The manually started worker now runs inside the mandatory shared
`ComputerUseRecorder.session()` broker. Native Windows capture begins before the
visible challenge; every challenge update and lifecycle dispatch uses the broker.
Independent Mac attendance watches the exact protected RustDesk peer window.
Only `attended_console` is accepted; old RDP packets fail rather than being
reinterpreted. No service, scheduled task, session transfer, latch reset or
unattended recovery activation is added. The existing coordinator supplies exact
PostgreSQL grants/claims and durable preclose evidence; process observations do
not establish broker/account/copier/feed readiness or release a maintenance hold.

## Authority and custody

`ninjatrader_recovery_transport.py` accepts three purpose-separated authenticated packet kinds. The dedicated `transport.key` signs dispatch permits and reports; `challenge.key` authenticates worker challenges to the Mac; `observer.key` signs Mac custody acknowledgements. All keys must be distinct random 32-byte values provisioned privately. None is the production capability grant issuer key. The Mac must never receive the transport signing key. The worker must never receive the production issuer or database credentials.

A dispatch permit must be signed only by the trusted coordinator after `PostgresDurableIntentStore.execution_fence()` succeeds through the guarded `production_capability_terminate_fence` wrapper. The forward `migrate_2026-09-08_terminate_fallback.sql` migration must be applied; the original fence is no longer granted directly to the capability consumer. Persist the exact claim/intent/grant/lease IDs, operation, process ID/start identity, session ID, custody proof and gate evidence before signing. A bare claim UUID is not proof. `seal()` is a trusted signing utility with no CLI; it is not a substitute for checking durable SQL state. There is no installed generic signer accepting request JSON.

Every permit includes exactly:

- Canonical UUIDs: `claim_id`, `intent_id`, `grant_id`, `lease_id`, `observer_run_id`.
- `operation`: only `ninjatrader_close`, `ninjatrader_terminate`, or `ninjatrader_launch`.
- `host`: exactly `nt-windows`.
- `process_id` and timezone-aware ISO `process_started_at`, preserving microseconds; both null only for launch, which requires process absence.
- `session_id`, matching the worker's active Administrator console session, and its random 32-digit `nonce`.
- `gate_evidence_id` referencing the independently published global-flat, order-clear, maintenance, containment and operation-specific predecessor evidence.
- UTC epoch `issued_at` and `expires_at`, with lifetime at most ten seconds and no future-issued acceptance.

The Mac acknowledgement binds that exact claim, worker nonce/PID/session, observer run, screenshot SHA-256, RustDesk process/window ID and title digest. Its lifetime is at most two seconds, measured from capture start. Changing the Mac process, foreground window, input counters, or Windows session/input baseline stops that observation session. A restarted observer has a different run UUID and cannot replace the observer named by an existing permit. The worker rejects input or session changes again immediately before its one native effect. This establishes bounded machine-observed custody, not a claim of impossible atomic exclusivity across two computers.

## Reviewed provisioning prerequisites

Do not stage or run these files through the historical inspection-only provisioning wrapper. A separate reviewed artifact staging/install step must verify source parity and provision the following fixed trust roots before use; the runtime refuses missing or unsafe roots rather than creating a privileged root from operational input.

Windows fixed root: `%ProgramData%\RalphAttendedRecovery` on the C: system drive. Its protected ACL must allow only SYSTEM and BUILTIN Administrators, with no reparse/link entries. Runtime files inherit that protected root; owners may be SYSTEM, Administrators, or the canonical Administrator. Provision the three keys privately. Install the Python modules together in the reviewed script directory, using the existing canonical Python 3.12 interpreter. `pywinauto` supplies read-only UIA discovery, and the standard Tkinter component displays the challenge. No install task is added by this patch.

Mac fixed root: `~/Library/Application Support/RalphAttendedRecovery`, owned by the observer and mode 0700. Provision `challenge.key`, `observer.key`, `secret-patterns.json` and `rustdesk-peer-title.txt` as owner-only mode 0600 files. The title must be the exact observed RustDesk connection-window title for the intended host; do not substitute a guessed title or generic application name. Secret detectors must be a nonempty JSON list of regex strings supported by both Python and Foundation. The binary requires Screen Recording permission and must observe the exact foreground RustDesk window entirely within the primary display.

Compile `scripts/ninjatrader-console/Observe-RalphRecovery.swift` to the sibling fixed binary `Observe-RalphRecovery` with the macOS SDK. Verify parity before running it. The helper captures the main display privately because direct window capture may be unavailable, then crops to the validated exact foreground window before OCR. It verifies the same window ID, bounds and input counters afterward. Secret scrub occurs inside the native helper: raw OCR is never printed, and only scrubbed OCR coverage is retained as text. stdout contains digests and non-secret metadata only. The parent also verifies and scrubs the private coverage before publishing a custody acknowledgement. A failed capture can leave a private unsanitized image; its manifest is `not_clean`, and it must not be shared.

## One attended action

1. Start the fixed Windows `ninjatrader_recovery_worker.py --once` manually inside the authorized Administrator console session. It first proves the active console and protected code/evidence ACLs without probing lease state, verifies installed source hashes, starts native recording, checks WTS protocol/session/identity and input baseline, displays a fresh challenge, and writes authenticated `challenge.json` in the fixed root. It waits at most 110 seconds for one permit. It acquires the existing shared `AGENT_OWNED` lease through the mandatory recorder, and refuses HUMAN_OWNED even if the RDP latch is false. It never clears a latch or transfers a session.
2. The trusted coordinator relays that exact challenge packet to the Mac fixed root. Start `ninjatrader_recovery_observer.py --claim-id <durable-claim-uuid>` on the Mac via the existing noninteractive access path, without changing foreground focus or injecting input. The observer captures and checks repeatedly for up to 60 seconds. Every frame produces fresh authenticated `attendance.json`; any failure revokes the local acknowledgement and permanently ends that run. Keep all private capture artifacts and manifests for at least 90 days.
3. Relay the fresh acknowledgement to the worker's fixed root. Persist the pre-effect process/session/custody identity through the trusted SQL publisher and execution fence, then sign and relay `permit.json`, naming the observed run UUID. Files are bounded JSON data, never shell commands or arbitrary output paths. Arrange delivery inside the ten-second permit/two-second custody windows; lateness fails closed. Stale files are refused, not silently retried. The coordinator is responsible for delivering these fixed packet files and for monitoring observer failure; this source adds no polling service or network listener.
4. The worker validates both signatures and all bindings, durably inserts the claim and intent into local SQLite replay protection, and makes at most one native effect. It discovers the visible Control Center by its actual UIA class in a read-only killable subprocess; it does not confuse WPF's Win32 HWND class with UIA `ControlCenter`. Termination retains an image/start-verified process handle across the final safety check. Close and termination waits are limited to one second, fitting inside the remaining permit lifetime. Launch invokes only the fixed NinjaTrader executable.
5. Treat `dispatch-report.json` as transport evidence only. `requested` means an OS request was acknowledged, not successful close/launch, broker flatness, or readiness. Every ambiguous result or crash requires SQL reconciliation; the local journal prevents retrying either claim or intent. A timed-out close request can still be pending in the old process's window queue: keep host containment and the durable unknown claim until exact-process reconciliation. Never relabel that as a successful close or dispatch a replacement claim while the old effect remains unresolved.
6. The coordinator must independently verify the physical outcome and final clean observer manifest before recording success, then follow the full readiness and stabilization contract before exact-scope resumption. No receipt is minted by the worker or observer.

No physical drill is established by protocol tests or a successful macOS compilation. Current globally pending simulation orders still block any host-wide process operation. The complete #1616 vertical remains open until its SQL/coordinator binding and physical drills are proved.

Validation: the complete integrated Python suite passed 135 tests, including a real temporary PostgreSQL adapter exercise with separate capability/executor roles and authenticated close-attempt/fallback publication under the separate observer role. The updated Swift helper compiled successfully with the actual macOS SDK. The helper was not executed; neither compilation nor these tests establish installed custody, screen capture, or physical NT execution.

Fallback publication remains a trusted coordinator integration step: publish the signed pre-close identity while its intent is claimed, then separately publish a fresh matching observer proof for the pending terminate intent. The consumer may call `record_lifecycle_fallback(close_intent_id, terminate_intent_id)` only after those proofs exist; it cannot supply replacement process identities or gate booleans through that method. The termination wrapper rechecks fresh fallback evidence before delegating to the existing grant/lease/risk fence. The deployed 1700 migration is unchanged in the final diff.


## Mandatory console recording and source provenance

The Windows root remains `C:\ProgramData\RalphAttendedRecovery`; install the
reviewed Python files in `bin` with `ninjatrader-console` below it. The exact
12-file manifest is `ninjatrader_console_session.FILES`, including every local
worker dependency and fixed preflight helper. Provision
`worker-source-sha256.json` privately from the independently reviewed deployed
commit as an exact filename-to-SHA256 object. The worker verifies each fixed code
file's ACL, reparse status, size and digest before any shared lease probe. A
manifest generated from unreviewed deployed files is not authorization. The
existing private Python runtime, Pillow/WinRT OCR and UIA dependencies must also
match reviewed provisioning. No source installer or runtime updater is added.

The existing `C:\ProgramData\RalphSharedConsole` lease/evidence root and 32-byte
recording key are reused. `Test-RalphRecoveryConsole.ps1` requires the executing
process to occupy the active nonzero console and validates fixed shared and
worker paths. It allows NinjaTrader absence for the separately claimed launch
leg; it never infers broker flatness from absence. Session0/SSH invocation cannot
reach lease status/acquisition. It does not run recover-ready or alter ACLs.

The Mac helper accepts only the observed bundle `com.carriez.rustdesk`. Its
private `rustdesk-peer-title.txt` must contain the exact independently inspected
connected-peer window title for the intended Windows host. The title remains
protected deployment configuration; no caller can supply a bundle, screenshot,
peer title or success boolean. The exact foreground PID/window/title, challenge
OCR and native input counters are checked with the existing two-second freshness
bound. Windows recording uses the existing native capture/OCR backend and secret
scrub, never a screenshot supplied by a caller.

Dispatch reports bind the claim to the recorder's session and shared lease
generation. After the durable UNKNOWN receipt, the coordinator stops/finalizes
Mac observation, then publishes a fixed signed `recording-finish` data packet
bound to claim, challenge nonce and recording session. The worker keeps the
challenge visible in a signed `dispatch_closed` recording phase until the
original permit expiry plus 45 seconds. The monotonic clock also bounds that
wait, and the deadline is checked again after reading the finish packet. The
coordinator validates this exact phase/deadline before accepting the dispatch
report. This separate recording window covers permit expiry, durable receipt
publication, Mac shutdown and relay latency; it cannot dispatch an operation. It then destroys the challenge only if
the broker still permits UI activity, finalizes the recording and releases only
its own lease generation. On takeover, process exit removes its own challenge;
no cleanup input is injected into a human-owned session.

The separately sealed `recording-report` contains the actual recorder evidence,
binding claim, intent, operation, nonce, source hashes and lease generation. The
coordinator checks it after receipt publication with a five-second bounded wait.
Missing/failed recording is reported as unavailable/not clean, never success.
Original permit, SQL claim, grant, broker freshness and 60-second outage bounds
are unchanged. Capture finalization and reporting cannot reopen an expired
operation or release maintenance. Screenshots/OCR remain private artifacts.

Local tests compose the real lease, mandatory recorder, claim journal and signed
packet handoff with fake OS/pixels/effects. These establish source behavior only;
actual console capture, exact peer title, cross-host latency, end-to-end two-second
attendance freshness and physical close/launch remain attended runtime gates.

The combined console worker, transport, coordinator, actual PostgreSQL outage,
shared lease and recorder tests passed 100 tests on Linux. Two existing checks
for Windows process locking and junction attributes were skipped. Native Windows
execution and the updated Mac helper's runtime custody proof were not performed
by this source work.


The fixed recovery recorder checks native active-console identity independently
of application readiness, so it can start a recorded challenge while NT is
absent. This grants no process action: the worker still consumes exactly one
signed operation permit and checks fresh independent Mac custody plus exact NT
process/window identity for close or fresh process absence for launch. Generic
collector/drill readiness and `recover-ready` still require Control Center.
There is no auto-unlatch or altered ownership state. The deployed-source monitor
path (`monitor -> status -> _suspend_if_needed`) checks input, RDP and stale lease
ownership; it does not call Control Center readiness, so NT absence alone does
not latch that monitor. Its installed provenance must still match the reviewed
source. Live physical close/launch and end-to-end relay timing remain unproved.

During the recording phase, every loop checks current console custody and the
mandatory recorder; finalization checks them again. The native capture backend's
health check requires a recent completed capture (1.5 seconds at this recorder's
0.5-second interval). A finish packet arriving after the bounded deadline,
platform takeover, stalled capture or missing scrub evidence yields failed or
unavailable recording evidence. No finish packet claims broker/account/copier
readiness, changes the 60-second outage rule or releases a maintenance hold.
