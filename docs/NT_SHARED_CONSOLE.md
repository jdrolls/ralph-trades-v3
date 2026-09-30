# Shared NinjaTrader Console Runbook

This isolated control plane is not integrated with responder execution: no database, deploy, production-write, reboot, or session transfer is made by it. The Database Mart VPS has a persistent virtual `console` session and no independent KVM/noVNC console. The canonical operator is `NINJATRADER-JDR\Administrator`.

## Reviewed full-agent operational authority boundary

Jonathan has authorized agents to operate NinjaTrader, providers, broker orders, and copiers **only through the reviewed typed capability**. `scripts/incident_operational_capability.py` is the sole responder-to-executor handoff: it accepts closed operation enums and exact host/account/instrument/order/copier bindings, never prose, aliases, or shell strings. Every operation requires a canonical incident/proposal/step, matching owner-attested HMAC grant, one-shot expiry, active lease, durable replay key, risk/market/copier/slippage gates, and append-only receipt. The generic responder and monitoring adapter remain unable to invoke operational clients directly.

The checked-in executor is deliberately capability-unavailable: this PR does not bind a live CrossTrade, NinjaTrader, provider, broker, copier, shell, SSH, or Windows adapter and does not prove a live drill. A deployment may add a separately reviewed typed executor only after it uses the production capability registry's guarded routines; it must return `unknown` on timeout or ambiguous results and reconcile exact post-action state before proceeding. Full authority does not bypass account/position scope, flatness, no-quantity-increase, no-global-cancel-all, firm-risk, market-window, copier-coverage, or slippage safeguards.

**Narrow view-only exception for issue #1617:** the attended, recorded copier view-navigation collector pins the supplied fresh HWND only after native PID ownership, window existence/visibility, and matching UIA Window/PID/NativeWindowHandle/runtime ID checks. The initial tree must contain exactly one owned `ApexCopierTab` beneath the unique selected `TabItem` and direct Tab parent, with complete bounded sibling membership. Before each selection and restoration it repeats HWND/root identity, membership, enabled-root, and same-process modal checks. It may select existing `TabItem` siblings only to realize their content; each selected sibling must then contain exactly one owned `ApexCopierTab` before it is inspected. A sibling that does not resolve is unsupported: scanning stops, and the original view is restored only while recorder, capture, lease, identity, membership, root-enabled, and modal checks remain valid. Unselected unrealized content is reported as unclassified and is never inferred from a tab label. This is a UI view change under the mandatory Computer Use recorder, not a copier money capability. It cannot create a tab, invoke a button, scroll, edit a field, or change account, instrument, filter, ratio, cross-trade, or armed values. Each selection is an individual `session.action(...)` with a fresh fixed-membership/runtime-identity check and verified selected state. A dispatched timeout is a sticky unresolved state; no next selection or restoration occurs. Human/RDP takeover, lost capture, changed process/root/membership, disabled root, owned modal, or lost lease suppresses restoration. No UI title or tab label is used as identity or version evidence. Output is bounded and contains no account/instrument text; `authoritative_topology=false`, `complete=false`.

After an ambiguous selection timeout or dispatch error, `--reconcile-only` performs one fresh recorded snapshot with the same full initial structural proof. It may report the selected runtime ID and bounded membership, but preserves the prior action as `unknown_unresolved`; it does not select, inspect, restore, or acknowledge the earlier action. An unsupported selected view or snapshot timeout fails closed.

`evaluate_responder_authority` authorizes only exact typed action/step pairs. It continues to reject Windows reboot, shutdown, logout, session transfer, generic provider restart, malformed/unbound/replayed/expired requests, global destructive requests, credential disclosure, and command aliases. The shared-console lease and recorder only serialize UI ownership/capture evidence. The provisioning wrapper accepts only typed lifecycle requests carrying the required authentication fields, then fails closed because no reviewed executor is installed; it is not a general PowerShell dispatch mechanism. Synthetic hermetic tests verify this contract; they are not a live Windows, NinjaTrader, provider, broker, or CrossTrade drill.

A Tailscale ping is **not** a GUI drill. Unavailable device drills remain **UNVERIFIED**; do not infer them from service, ID, or network checks.

## Provisioning

On `ralph-live`, run the relay only through Tailscale. Invoke with `bash` (executable mode is irrelevant). The default is RustDesk OSS `1.1.16` pinned to `docker.io/rustdesk/rustdesk-server:1.1.16@sha256:5c5d42feed1c85c54ffebaaf478dc2551e3efbab1b9ea97bc8bed5815f8c1d54`; any override must be reviewed and exactly `:1.1.16@sha256:<64 lowercase hex>`.

```bash
bash scripts/ninjatrader-console/Install-RalphRustDeskRelay.sh --dry-run --mode direct
bash scripts/ninjatrader-console/Install-RalphRustDeskRelay.sh --mode direct
```

It persists key data at `/opt/ralph-rustdesk-relay/data`, publishes TCP 21115–21117 and UDP 21116 only on `100.92.182.40`, verifies running containers and exact Tailscale-bound listeners, then prints only `id_ed25519.pub`. Retrieve only that public file with `sudo -n cat /opt/ralph-rustdesk-relay/data/id_ed25519.pub`; never copy `id_ed25519`.

## Reviewed Windows artifact staging and installation

**Never fetch these private reviewed artifacts from `raw.githubusercontent.com` (or any raw GitHub URL), and never place a GitHub credential on Windows.** An authenticated coordinator must stage the four reviewed recovery artifacts—`Install-RalphSharedConsole.ps1`, `Invoke-RalphSharedConsoleRecovery.ps1`, `nt_ui_lease.py`, and `record_computer_use.py`—through `ralph-live` to `nt-windows` at `%USERPROFILE%\RalphSharedConsole`. Before execution, the coordinator verifies SHA-256 equality for each artifact at the source, jump host, and Windows destination. This avoids both unauthenticated raw-GitHub fetches and a Windows GitHub credential; do not substitute another transfer path without review.

On Windows, use an elevated PowerShell window **inside the active break-glass RDP session** and run only from `%USERPROFILE%\RalphSharedConsole`. `ServerConfig` is the sole encrypted RustDesk server/key configuration source. Supply exactly one permanent unattended-password source; do not put values in history. A protected file and command arguments can be exposed to local administrators: prefer `SecureString` and rotate after any exposure. Service/ID verification does not prove relay linkage; direct and relay GUI drills do.

Use prompts and variables rather than literal values. Do not put secret values in command history, documentation examples, GitHub, or output. The `finally` block removes both variables whether dry-run or installation succeeds or fails:

```powershell
Set-Location "$env:USERPROFILE\RalphSharedConsole"
$ServerConfig = Read-Host 'Paste encrypted ServerConfig'
$UnattendedPassword = Read-Host -AsSecureString 'Enter unattended password'
try {
    .\Install-RalphSharedConsole.ps1 -DryRun -ConsoleOperator 'NINJATRADER-JDR\Administrator' -ServerConfig $ServerConfig -UnattendedPassword $UnattendedPassword
    .\Install-RalphSharedConsole.ps1 -ConsoleOperator 'NINJATRADER-JDR\Administrator' -ServerConfig $ServerConfig -UnattendedPassword $UnattendedPassword
}
finally {
    Remove-Variable -Name ServerConfig -ErrorAction SilentlyContinue
    Remove-Variable -Name UnattendedPassword -ErrorAction SilentlyContinue
}
```

After the real installation returns, **stop**. Keep the RDP session active. If a real attempt fails before completion, leave RDP active and repeat the same RDP-local prompted command; it re-prompts for both secrets, preserves an installed RustDesk service, and reconciles the power and lease-task postconditions. Installer failure evidence contains only a controlled failure stage, exception type, and recovery disposition; do not add configuration contents, paths, hashes, passwords, keys, or command output to incident notes. Report only non-secret service status, RustDesk ID, scheduled-task presence, and installer completion evidence. Do not run `tscon` yet: it remains forbidden until every existing pre-transfer gate in the guarded handoff section passes.

`ConsoleOperator` must be `NINJATRADER-JDR\Administrator`, not a service, SYSTEM, LOCAL SERVICE, NETWORK SERVICE, or built-in identity. Installation resolves the account to a SID before making changes and fails closed if resolution or identity validation fails. Dry-run performs that read-only validation and prints the exact validated account/SID that its logon trigger and `InteractiveToken` principal would bind; it does not create the task.

The RustDesk Windows service must run as **LocalSystem** (`NT AUTHORITY\SYSTEM`; `sc.exe qc` may report `LocalSystem`). Separately, the RustDesk application configuration store observed and validated on the host is the **LocalService profile** file `%WINDIR%\ServiceProfiles\LocalService\AppData\Roaming\RustDesk\config\RustDesk2.toml`; LocalService does not own the Windows service. The installer hashes RustDesk 1.4.9 before documented `--silent-install`, imports `--config` and the unattended password in the operator context, resolves that validated operator SID through `ProfileList`, and securely synchronizes the generated operator `RustDesk2.toml` to that LocalService application-config store. It requires a nonempty non-reparse source file, exact LocalSystem service-identity validation, and that the current installer SID exactly equal the canonical operator SID before either secret-bearing RustDesk CLI call. The separate `%ProgramData%\RalphSharedConsole` lease/evidence root and its `recordings` child must be real directories, never junctions or other reparse points; the installer fails closed on unsafe direct children rather than redirecting or deleting existing runtime evidence. It uses same-volume staged SHA-256 equality and a protected canonical ACL owned by `SYSTEM` with exactly two full-control allow principals: `SYSTEM` and `BUILTIN\Administrators`. Before any ACL rewrite, it discovers anchored rollback snapshots: it creates one only when none exists, reuses exactly one only when its pre-mutation file shape and ACL already meet the hardened provenance contract, and rejects weak or multiple snapshots without deleting recovery material. Before consuming configuration or starting RustDesk, it rejects direct directory/reparse children and applies that file ACL to every direct regular config child except a validated preserved rollback anchor. `LOCAL SERVICE` has no access to this LocalSystem-consumed configuration store. It then performs an atomic replacement, final in-memory private-relay validation, a running service, and bounded ID readiness. It never targets a SystemProfile RustDesk configuration path. These are the **installation-readiness** checks. Installer exit `0` or a RustDesk ID alone are not proof of installation readiness or private relay linkage. It disables AC/DC display and system sleep plus hibernate, verifies update reboot policy and RDP, and never reboots/restarts NinjaTrader. The lease monitor resolves and pins the validated absolute Python executable from the canonical Administrator installation context, so a minimal Task Scheduler `PATH` cannot prevent current-session startup. It retains an `AtLogOn` trigger and, after task XML validation, is also started and boundedly confirmed `Running` in the already-authenticated canonical Administrator session. It continuously polls at 0.1s and must run in the same active VPS virtual-console session as Computer Use; SYSTEM/session 0 cannot prove input or visible windows.

**Private-relay linkage is a separate GUI requirement.** Only a successful macOS direct connection and then a successful forced-relay connection, each to the same recorded Windows session, prove it. Service state, config synchronization, hashes, installer exit code, and ID readiness are not substitutes for those two connection proofs.

## LocalService-profile ACL repair

The standalone RustDesk rollback-recovery helper enforces this same boundary before it publishes a recovery stage or starts the service: it rejects unsafe direct children and resets the fixed LocalService-profile directory and every direct regular file, including `RustDesk.toml`, `RustDesk2.toml`, and stale recovery artifacts, to the SYSTEM-owned two-principal ACL.

The LocalService-profile RustDesk configuration is a privilege boundary: a service running as `LOCAL SERVICE` must not be able to alter files consumed by the `LocalSystem` RustDesk service. If ACL provenance is uncertain, use only the reviewed fixed-target repair from the known **C:** elevated PowerShell context; do not supply paths or configuration values:

```powershell
& \Users\Administrator\RalphSharedConsole\Repair-RalphSharedConsoleAcl.ps1
```

The repair requires elevated administration, verifies that RustDesk runs as `LocalSystem`, and does not start, stop, or restart the service. It requires the fixed LocalService-profile directory and live non-reparse `RustDesk.toml` and `RustDesk2.toml`, rejects direct reparse or directory children, and preserves exactly one anchored rollback file only when its pre-repair ACL is already the hardened two-principal contract. Weak or multiple rollback snapshots fail closed before ACL mutation; they are never rewritten into provenance. The repair resets the directory and all other direct regular files, and removes only anchored stale stage, restore, or recovery-stage artifacts. It verifies that service status and PID are unchanged before returning.

Accept only the single sanitized marker `SAFE_RUSTDESK_ACL_REPAIR PASS`. On any `SAFE_RUSTDESK_ACL_REPAIR FAIL:<stage>` marker, stop and preserve only the marker and non-secret service-status evidence. Do not read, display, copy, hash, or retain RustDesk configuration contents, protected values, ACL dumps, or paths as proof.

## macOS RustDesk client preflight and repair

Windows service/socket health does not prove that the macOS client uses the private relay. Before either connection drill, quit any stale connection window and verify the client network settings. The client was initially querying public rendezvous `rs-ny.rustdesk.com`; seeing a healthy Windows relay socket while the client still uses that public service is a failed preflight.

Set the reviewed private values through RustDesk's privileged CLI. Use shell variables populated through the approved local secret flow; never paste the real public key or an unattended password into documentation, logs, or captured output:

```bash
RUSTDESK_BIN="/Applications/RustDesk.app/Contents/MacOS/RustDesk"
RUSTDESK_RENDEZVOUS="<private-rendezvous-host>"
RUSTDESK_RELAY="<private-relay-host>"
RUSTDESK_PUBLIC_KEY="<private-relay-public-key-from-approved-secret-flow>"

sudo "$RUSTDESK_BIN" --option custom-rendezvous-server "$RUSTDESK_RENDEZVOUS"
sudo "$RUSTDESK_BIN" --option relay-server "$RUSTDESK_RELAY"
sudo "$RUSTDESK_BIN" --option key "$RUSTDESK_PUBLIC_KEY"
```

Privileged execution is mandatory. A non-privileged `--option` invocation can misleadingly exit `0` while printing `Installation and administrative privileges required!`; exit status from `--option` alone is insufficient. Never display or read back the key value. After the privileged writes, close and reopen RustDesk, then perform the connection drill below. Accept the settings as proved only by sanitized client transport evidence showing the reviewed private rendezvous endpoint, the private relay endpoint, and a successful secure connection—for example, the semantic log markers `rendezvous server`, `relay_server`, and `secure_connection ok`. Sanitize peer IDs and endpoints in all retained evidence.

## Keyboard-fidelity recovery wrapper

Use this procedure only after the exposed unattended-password entry has been separately identified for rotation. Before execution, mandatory SHA-256 parity of the committed installer and wrapper across Mac, jump, and Windows must be confirmed; the wrapper does not replace that three-hop provenance check. Do not print or record hashes. The recovery wrapper is a prompt-only handoff to the reviewed installer: it does not edit protected configuration, change a service account, control services/processes, transfer sessions, or operate relay modes.

From the known **C:** elevated PowerShell context in the active break-glass RDP session, launch the short rooted Windows path exactly as follows. Do not paste secrets into the command line:

```powershell
& \Users\Administrator\RalphSharedConsole\Invoke-RalphSharedConsoleRecovery.ps1
```

The first line must be exactly `SAFE_RECOVERY_WRAPPER_READY`. At the ordinary acknowledgement prompt, type the visible literal non-secret value `READY`. Before it performs the exactly case-sensitive ASCII `READY` comparison, the wrapper removes only surrounding Unicode whitespace or format-control characters (for example, surrounding transport BOM/zero-width artifacts, including supplementary-plane format controls). It does not apply compatibility normalization: fullwidth, mixed compatibility-glyph, punctuation, extra-text, and internal-control inputs are rejected. The wrapper must then emit exactly `SAFE_RECOVERY_WRAPPER_INPUT_READY` before any direct Keychain typing; no secrets may be entered before that marker. Only after that second marker, type the new replacement unattended password twice and the encrypted relay configuration directly from Keychain into their secure prompts. Never enter, reuse, or retain the exposed old password in this flow.

Retain the new Keychain replacement-password entry only if the final marker is exactly `SAFE_RECOVERY_RESULT PASS`; then delete the exposed old Keychain entry. For `SAFE_RECOVERY_RESULT FAIL:InputReadinessNotConfirmed`, `SAFE_RECOVERY_RESULT FAIL:PasswordConfirmationMismatch`, any sanitized installer failure, or any other result, stop immediately. Do not retry by typing values at a normal prompt; rotate through a separate safe process.

## Guarded handoff to the persistent VPS virtual console

**This is a manual, externally gated operation. Automation must never restart Windows or invoke provider restart. `tscon` is also manual unless the owner explicitly authorizes a session-scoped exception for the active drill.** A provider restart is last-resort human escalation only, never autonomous remediation.

Before transferring an authenticated session, record evidence that all of these gates pass:

1. Windows SSH works.
2. RDP credentials for `NINJATRADER-JDR\Administrator` are confirmed.
3. The RustDesk service is running and configured automatic, and `RustDesk.exe --get-id` returns a valid ID.
4. A macOS RustDesk client has successfully reached the VPS and shown the expected session; this is a visibility gate, not merely a Tailscale check.
5. NinjaTrader Control Center is visibly open in the authenticated Administrator session.

From a break-glass RDP connection authenticated as that operator, use `query session` to identify the authenticated Administrator session ID. Transfer that *same* session to the VPS virtual console manually:

```powershell
# Replace the placeholder with the authenticated Administrator session ID.
tscon.exe <authenticated-session-id> /dest:console
# For the observed session ID 2, the command is:
tscon.exe 2 /dest:console
```

Do not log out or create a second Administrator session. After the transfer, reconnect through RustDesk and prove continuity: `query session` must show the same authenticated `NINJATRADER-JDR\Administrator` session on `console`, no active `rdp-tcp` session remains, and the visible NinjaTrader Control Center is in that same session. Only then run `nt_ui_lease.py recover-ready` from that active virtual-console session. `recover-ready` fails closed unless the lease monitor itself is in the active console session, no RDP session is active, and a visible Control Center belongs to that exact session.

## RDP break-glass recovery and human takeover

RDP is break-glass and immediately suspends automation. Disconnecting RDP does not clear the latch. Preserve the authenticated Administrator session, manually transfer it back with `tscon.exe <authenticated-session-id> /dest:console`, reconnect through RustDesk, and repeat the same-session continuity proof above before running `recover-ready`. A console-session mismatch, PID-only check, or window-only check is insufficient.

Human takeover is authenticated keyboard or mouse input through a macOS or iPhone RustDesk client connected to the VPS. While agent-owned, that input must immediately persist `HUMAN_OWNED` and deny acquisition. It does not require an attached device.

## Bounded console recovery drill helper (#1631)

`scripts/ninjatrader-console/nt_recovery_drill.py` is an operator-invoked diagnostic. It does not transfer sessions, restart applications, or enable production UI automation. Stage it with the reviewed lease and recorder artifacts only after merge and provenance verification. The host must already have Pillow and the pinned pywinrt 3.2.1 projections for `Windows.Foundation`, `Windows.Foundation.Collections`, `Windows.Globalization`, `Windows.Media.Ocr`, and `Windows.Graphics.Imaging` installed in the monitor's absolute Python environment. OCR runs on the exact captured pixels and fails closed on unavailable or empty output.

Run `preflight` inside the authenticated interactive session to report console readiness, active RDP, and lease availability. After the guarded same-session handoff and visible Control Center proof, run `recover-ready`; its input-settle delay does not bypass any readiness probe. Control Center identification checks the anchored `Control Center` title, verifies that its owning executable is `NinjaTrader.exe`, and retains visibility, active-console session, and inactive-RDP checks.

Run `takeover --stimulus rustdesk --session-id <unique-safe-id>` only within the approved market-closed window. It obtains ownership through `ComputerUseRecorder.session(...)`, captures real desktop frames and native Windows OCR text from those exact pixels, and waits for external authenticated RustDesk input. Use a harmless mouse movement, never a trading control. The separate `--stimulus rdp` mode requires active RDP plus the persisted RDP latch and is used for the break-glass leg. Each mode must prove persisted `HUMAN_OWNED`, refusal of a broker-protected action, and refused broker reacquisition. Expected takeover produces interrupted-session evidence; capture, coverage, scrub, timeout, or cleanup failures still fail the drill. Keep screenshots and raw text in the protected host evidence root; publish only sanitized receipts.

After the RDP break-glass leg, repeat the guarded console return, same-session proof, and readiness recovery. A successful helper run does not by itself prove session transfer or RustDesk continuity; record those separately. Any owner-authorized exception to attendance/manual transfer applies only to the explicitly authorized session and does not change the general runbook restriction.

## Required drills and evidence

1. **macOS normal/default (historical #1615 linkage proof):** after the client preflight, define `RUSTDESK_PEER_ID` from the approved non-secret endpoint record and run `"$RUSTDESK_BIN" --connect "$RUSTDESK_PEER_ID"`. Select `RDP: Administrator (running)`; the recorded historical proof showed NinjaTrader Control Center in session ID 2 with exactly one responsive NinjaTrader process.
2. **Client-forced relay (historical #1615 linkage proof):** after the successful normal/default proof, run `"$RUSTDESK_BIN" --connect "$RUSTDESK_PEER_ID" --relay`. Select `RDP: Administrator (running)` and never `Console`; the recorded historical proof showed the same Control Center in session ID 2. For this drill, do not mutate or restart the relay server.
3. **iPhone direct — follow-up #1630, UNVERIFIED:** repeat the GUI proof from authenticated RustDesk iOS input. This remains fail closed and is not a #1615 completion gate.
4. **Persistent-console handoff and human takeover — follow-up #1631, PASS (2026-09-08):** the owner-authorized autonomous attendance waiver covered this session. Both guarded console transfers preserved Administrator session 3; RustDesk reconnected with the same visible Control Center; the lease broker recorded the RustDesk stimulus, persisted `HUMAN_OWNED`, refused the protected action, and refused reacquisition.
5. **RDP break-glass/recovery — follow-up #1631, PASS (2026-09-08):** the RDP stimulus persisted the latch and `HUMAN_OWNED`, preserved the same Administrator/NinjaTrader session, and the return transfer plus final `recover-ready` succeeded without restarting Windows, NinjaTrader, or providers.
6. **Mandatory recording scrub:** money-path automation uses `ComputerUseRecorder.session(...)` as its only supported entry point. The standalone lease CLI intentionally cannot acquire, heartbeat, or release `AGENT_OWNED`; the session broker owns those operations together with capture. It acquires the lease before starting capture, verifies capture alive before yielding control, calls `assert_safe(session)` immediately before every callback passed to `session.action(...)`, and repeats the same check and lease renewal on a bounded 0.05–5 second heartbeat. Direct recorder lifecycle calls fail closed. Every actual UI action must be one `session.action(...)` callback; grouping multiple UI actions inside one callback violates the contract. Configure at least one nonblank string secret-detector regex; detector configuration is compiled once, case-insensitively, and construction fails closed for an empty set, blank/non-string detector, or malformed regex. Finalization requires nonempty metadata, logs, and extracted OCR/text coverage. Missing/blank coverage, a configured secret-pattern match, capture failure, or lease/takeover failure writes a `not_clean` verdict when possible and blocks completion; secret values are never recorded in evidence.

Evidence checklist: UTC start/end, incident/session ID, host, lease generation, recording SHA-256, evidence HMAC, capture/scrub verdict and coverage, plus direct/forced-relay GUI proof. Recordings and evidence retain at least 90 days. Pruning is nonrecursive within exact evidence and `recordings/` roots, does not follow links, and preserves files exactly at the cutoff.

### Historical #1615 evidence

The Windows RustDesk installation is complete; its service is Running, Automatic, and LocalSystem, while the application configuration remains in the documented LocalService profile. The unknown unattended password was rotated through the reviewed prompt-only recovery wrapper, which returned `SAFE_RECOVERY_RESULT PASS`. The installer, recovery wrapper, lease monitor, and recording helper—four reviewed recovery artifacts—were verified equal across Mac → `ralph-live` → Windows for the recovery run. After the macOS client was repaired from public `rs-ny.rustdesk.com` rendezvous to the reviewed private-relay settings, both a normal/default connection and `RustDesk --connect <peer-id> --relay` succeeded through the private relay to the existing `RDP: Administrator (running)` session ID 2. Both visibly showed NinjaTrader Control Center chrome; exactly one responsive NinjaTrader process remained in session 2 throughout. The fixed-target ACL repair then returned `SAFE_RUSTDESK_ACL_REPAIR PASS`; a read-only verifier proved eight direct objects were SYSTEM-owned, protected, canonical, and limited to SYSTEM plus BUILTIN Administrators. The current #1631 drill is recorded below.

The lease task was re-registered with the validated absolute Python 3.12 executable and started in the already-authenticated session. `MONITOR_TASK_VERIFY PASS` proved task state `Running` (`LastTaskResult=267009`, the running status), exactly one monitor process under `NINJATRADER-JDR\Administrator` in session 2, and fail-closed lease state `HUMAN_OWNED` with the RDP latch set. Final continuity preserved RustDesk service PID 28528, NinjaTrader PID 27916 in session 2, and active RDP. These are the passed #1615 transport gates, ACL-boundary, and current-session monitor gates. The #1632 integration is covered by a synthetic, non-secret session drill that proves capture-before-action, per-action and heartbeat refusal, scrub blocking, and bounded link-safe retention without provider or trading mutation. iPhone direct (#1630) remains explicitly **UNVERIFIED** and fails closed in its follow-up.

### #1631 live drill receipt — 2026-09-08

The owner authorized a session-scoped autonomous attendance waiver for the market-closed window from 21:18–21:52 UTC, within the configured 21:00–22:00 futures closure. Final sanitized receipt IDs were `1631-20260908-rustdesk-final` and `1631-20260908-rdp-live3`. The initial and return `tscon` transfers both passed for the same authenticated Administrator session 3. NinjaTrader PID 1860 and RustDesk Windows service PID 2600 remained unchanged; the macOS RustDesk client was restarted for fresh preflight. RustDesk reconnected through the fresh client and showed the same Control Center. Final console `recover-ready` returned `FREE`, generation 12; the monitor remained in session 3 (PID 5292).

The readiness and recovery-drill changes were reviewed and deployed through [PR #1770](https://github.com/jdrolls/ralph-trades-v3/pull/1770), [PR #1772](https://github.com/jdrolls/ralph-trades-v3/pull/1772), and [PR #1775](https://github.com/jdrolls/ralph-trades-v3/pull/1775). The standalone Windows lock-ordering regression passed.

The final RustDesk broker run (generation 12, 21:51:06.215522–21:51:15.523653 UTC, 2 frames) and RDP run (generation 11, 21:47:51.433558–21:48:47.807828 UTC, 11 frames) both exited 0 with valid capture, stopped capture, text coverage, artifacts, recording SHA-256, and evidence HMAC. Sanitized hashes and transition receipts are published in the [issue evidence comment](https://github.com/jdrolls/ralph-trades-v3/issues/1631#issuecomment-5592382829). Each intentionally produced an expected `not_clean` interrupted-session verdict because takeover was the stimulus; this is distinct from capture or scrub failure. Both persisted `HUMAN_OWNED`, refused the protected action, and refused broker reacquisition. UI Automation failure was fail-safe; raw captured frames and OCR text were retained only in the protected host evidence root, and only sanitized receipts were published. No Windows, RustDesk Windows service, NinjaTrader, or provider restart occurred, and NinjaTrader logs showed no new activity during the inspected interval.

Issue #1631 is complete. iPhone direct (#1630) remains a separate unproven drill.

The historical `human-takeover/lease behavior` and `RDP recovery (#1631)` labels are superseded by this live receipt.

The iPhone direct (#1630) drill and any future unproven device drill remain explicitly **UNVERIFIED**.

Final restoration verification at 21:53 UTC showed lease `FREE`, generation 12, latch clear, no active RDP, monitor PID 5292 in session 3 and running, NinjaTrader PID 1860 responsive, RustDesk PID 2600 Running/Automatic, and protected ACLs intact. All 26 temporary drill tasks were removed.

## Rollback

First restore direct mode if needed, then `docker compose -f /opt/ralph-rustdesk-relay/compose.yaml down`; preserve retained data. Remove Windows task/service/configuration and ProgramData only after required evidence preservation. Restore power/update policy only via approved Windows change. RDP stays break-glass throughout.
