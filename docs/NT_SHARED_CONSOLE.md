# Shared NinjaTrader Console Runbook

This isolated control plane is not integrated with responder execution: no database, deploy, production-write, reboot, or session transfer is made by it. Existing reboot denial remains authoritative. The Database Mart VPS has a persistent virtual `console` session and no independent KVM/noVNC console. The canonical operator is `NINJATRADER-JDR\Administrator`.

A Tailscale ping is **not** a GUI drill. All unavailable device and session-transfer drills remain **UNVERIFIED**; do not infer them from service, ID, or network checks.

## Provisioning

On `ralph-live`, run the relay only through Tailscale. Invoke with `bash` (executable mode is irrelevant). The default is RustDesk OSS `1.1.16` pinned to `docker.io/rustdesk/rustdesk-server:1.1.16@sha256:5c5d42feed1c85c54ffebaaf478dc2551e3efbab1b9ea97bc8bed5815f8c1d54`; any override must be reviewed and exactly `:1.1.16@sha256:<64 lowercase hex>`.

```bash
bash scripts/ninjatrader-console/Install-RalphRustDeskRelay.sh --dry-run --mode direct
bash scripts/ninjatrader-console/Install-RalphRustDeskRelay.sh --mode direct
```

It persists key data at `/opt/ralph-rustdesk-relay/data`, publishes TCP 21115–21117 and UDP 21116 only on `100.92.182.40`, verifies running containers and exact Tailscale-bound listeners, then prints only `id_ed25519.pub`. Retrieve only that public file with `sudo -n cat /opt/ralph-rustdesk-relay/data/id_ed25519.pub`; never copy `id_ed25519`.

## Reviewed Windows artifact staging and installation

**Never fetch these private reviewed artifacts from `raw.githubusercontent.com` (or any raw GitHub URL), and never place a GitHub credential on Windows.** An authenticated coordinator must stage the reviewed `Install-RalphSharedConsole.ps1`, `nt_ui_lease.py`, and `record_computer_use.py` through `ralph-live` to `nt-windows` at `%USERPROFILE%\RalphSharedConsole`. Before execution, the coordinator verifies SHA-256 equality for each artifact at the source, jump host, and Windows destination. This avoids both unauthenticated raw-GitHub fetches and a Windows GitHub credential; do not substitute another transfer path without review.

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

The RustDesk Windows service must run as **LocalSystem** (`NT AUTHORITY\SYSTEM`; `sc.exe qc` may report `LocalSystem`). Separately, the RustDesk application configuration store observed and validated on the host is the **LocalService profile** file `%WINDIR%\ServiceProfiles\LocalService\AppData\Roaming\RustDesk\config\RustDesk2.toml`; LocalService does not own the Windows service. The installer hashes RustDesk 1.4.9 before documented `--silent-install`, imports `--config` and the unattended password in the operator context, resolves that validated operator SID through `ProfileList`, and securely synchronizes the generated operator `RustDesk2.toml` to that LocalService application-config store. It requires a nonempty non-reparse source file, exact LocalSystem service-identity validation, same-volume staged SHA-256 equality, restricted SYSTEM/Administrators/LOCAL SERVICE ACLs, an atomic replacement, final in-memory private-relay validation, a running service, and bounded ID readiness. It never targets a SystemProfile RustDesk configuration path. These are the **installation-readiness** checks. Installer exit `0` or a RustDesk ID alone are not proof of installation readiness or private relay linkage. It disables AC/DC display and system sleep plus hibernate, verifies update reboot policy and RDP, and never reboots/restarts NinjaTrader. The lease monitor starts at the validated operator's logon under `InteractiveToken`, continuously polls at 0.1s, and must run in the same active VPS virtual-console session as Computer Use; SYSTEM/session 0 cannot prove input or visible windows.

**Private-relay linkage is a separate GUI requirement.** Only a successful macOS direct connection and then a successful forced-relay connection, each to the same Windows session, prove it. Service state, config synchronization, hashes, installer exit code, and ID readiness are not substitutes for those two connection proofs.

## Keyboard-fidelity recovery wrapper

Use this procedure only after the exposed unattended-password entry has been separately identified for rotation. Before execution, mandatory SHA-256 parity of the committed installer and wrapper across Mac, jump, and Windows must be confirmed; the wrapper does not replace that three-hop provenance check. Do not print or record hashes. The recovery wrapper is a prompt-only handoff to the reviewed installer: it does not edit protected configuration, change a service account, control services/processes, transfer sessions, or operate relay modes.

From the known **C:** elevated PowerShell context in the active break-glass RDP session, launch the short rooted Windows path exactly as follows. Do not paste secrets into the command line:

```powershell
& \Users\Administrator\RalphSharedConsole\Invoke-RalphSharedConsoleRecovery.ps1
```

The first line must be exactly `SAFE_RECOVERY_WRAPPER_READY`. At the ordinary acknowledgement prompt, type the visible literal non-secret value `READY`. Before it performs the exactly case-sensitive ASCII `READY` comparison, the wrapper removes only surrounding Unicode whitespace or format-control characters (for example, surrounding transport BOM/zero-width artifacts, including supplementary-plane format controls). It does not apply compatibility normalization: fullwidth, mixed compatibility-glyph, punctuation, extra-text, and internal-control inputs are rejected. The wrapper must then emit exactly `SAFE_RECOVERY_WRAPPER_INPUT_READY` before any direct Keychain typing; no secrets may be entered before that marker. Only after that second marker, type the new replacement unattended password twice and the encrypted relay configuration directly from Keychain into their secure prompts. Never enter, reuse, or retain the exposed old password in this flow.

Retain the new Keychain replacement-password entry only if the final marker is exactly `SAFE_RECOVERY_RESULT PASS`; then delete the exposed old Keychain entry. For `SAFE_RECOVERY_RESULT FAIL:InputReadinessNotConfirmed`, `SAFE_RECOVERY_RESULT FAIL:PasswordConfirmationMismatch`, any sanitized installer failure, or any other result, stop immediately. Do not retry by typing values at a normal prompt; rotate through a separate safe process.

## Guarded handoff to the persistent VPS virtual console

**This is a manual, externally gated operation. Automation must never run `tscon`, restart Windows, or invoke provider restart.** A provider restart is last-resort human escalation only, never autonomous remediation.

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

## Required drills and evidence

1. **macOS direct (first linkage proof):** retain relay `direct`; connect with RustDesk from macOS and prove the persistent VPS virtual console has visible NinjaTrader Control Center, without a second session. Record the authenticated Windows session identity.
2. **iPhone direct:** repeat that GUI proof from authenticated RustDesk iOS input.
3. **Forced relay (second linkage proof):** after the successful macOS direct proof, run `bash scripts/ninjatrader-console/Install-RalphRustDeskRelay.sh --mode forced-relay`; it sets server-side `ALWAYS_USE_RELAY=Y`. Disable direct connectivity and prove macOS reaches the **same recorded Windows session**. Only this direct-then-forced-relay sequence proves private relay linkage. Revert exactly with `bash scripts/ninjatrader-console/Install-RalphRustDeskRelay.sh --mode direct`, which reconciles compose without that environment setting.
4. **Human takeover:** while agent-owned, use authenticated macOS/iPhone RustDesk keyboard or mouse input; monitor must immediately persist `HUMAN_OWNED` and deny acquisition.
5. **RDP break-glass/recovery:** prove the handoff procedure above, including same Administrator session continuity, inactive RDP, same-session Control Center, and successful `recover-ready`.
6. **Recording scrub:** money-path automation requires an `AGENT_OWNED` lease and capture backend. It must call `assert_safe(session)` before every UI action and on a short heartbeat interval; bypassing this integration contract cannot be forcibly paused by this library. Capture starts and is alive before automation, and remains checked during it. Configure at least one nonblank string secret-detector regex; detector configuration is compiled once, case-insensitively, and construction fails closed for an empty set, blank/non-string detector, or malformed regex. Finalization requires nonempty metadata, logs, and extracted OCR/text coverage. Missing coverage or matching configured secret patterns raises and writes `not_clean` audit evidence when possible; secret values are never recorded in evidence.

Evidence checklist: UTC start/end, incident/session ID, host, lease generation, recording SHA-256, evidence HMAC, capture/scrub verdict and coverage, plus direct/forced-relay GUI proof. Recordings and evidence retain at least 90 days. Pruning is nonrecursive within exact evidence and `recordings/` roots, does not follow links, and preserves files exactly at the cutoff.

Current state: `ralph-live` has Compose v2 and a provisioned, healthy Tailscale-only relay; forced-relay mode was exercised and direct mode restored. The authenticated coordinator staged the three reviewed Windows artifacts through the documented `ralph-live` → `nt-windows` route, and SHA-256 equality at source, jump host, and Windows was verified for this run. Windows SSH works through that jump route, and the exact installer target-host dry-run for `NINJATRADER-JDR\Administrator` resolved SID `S-1-5-21-973052549-841589505-625096330-500` without changes. Secure prompt entry, Windows installation, and all macOS/iPhone GUI, `tscon`, human-input, RDP-recovery, and recording drills remain unverified; no live install or GUI drill is claimed.

## Rollback

First restore direct mode if needed, then `docker compose -f /opt/ralph-rustdesk-relay/compose.yaml down`; preserve retained data. Remove Windows task/service/configuration and ProgramData only after required evidence preservation. Restore power/update policy only via approved Windows change. RDP stays break-glass throughout.
