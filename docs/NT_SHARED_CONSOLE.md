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

On Windows, run PowerShell as Administrator. `ServerConfig` is the sole encrypted RustDesk server/key configuration source. Supply exactly one permanent unattended-password source; do not put values in history. A protected file and command arguments can be exposed to local administrators: prefer `SecureString` and rotate after any exposure. Service/ID verification does not prove relay linkage; direct and relay GUI drills do.

```powershell
.\Install-RalphSharedConsole.ps1 -DryRun -ConsoleOperator 'NINJATRADER-JDR\Administrator' -ServerConfig '<encrypted config>' -UnattendedPassword (Read-Host -AsSecureString)
.\Install-RalphSharedConsole.ps1 -ConsoleOperator 'NINJATRADER-JDR\Administrator' -ServerConfig '<encrypted config>' -UnattendedPassword (Read-Host -AsSecureString)
```

`ConsoleOperator` must be `NINJATRADER-JDR\Administrator`, not a service, SYSTEM, LOCAL SERVICE, NETWORK SERVICE, or built-in identity. Installation resolves the account to a SID before making changes and fails closed if resolution or identity validation fails. Dry-run performs that read-only validation and prints the exact validated account/SID that its logon trigger and `InteractiveToken` principal would bind; it does not create the task.

The installer hashes RustDesk 1.4.9 before documented `--silent-install`, imports `--config`, verifies service and nonempty ID, disables AC/DC display and system sleep plus hibernate, verifies update reboot policy and RDP, and never reboots/restarts NinjaTrader. The lease monitor starts at the validated operator's logon under `InteractiveToken`, continuously polls at 0.1s, and must run in the same active VPS virtual-console session as Computer Use; SYSTEM/session 0 cannot prove input or visible windows.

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

1. **macOS direct:** retain relay `direct`; connect with RustDesk from macOS and prove the persistent VPS virtual console has visible NinjaTrader Control Center, without a second session.
2. **iPhone direct:** repeat that GUI proof from authenticated RustDesk iOS input.
3. **Forced relay:** run `bash scripts/ninjatrader-console/Install-RalphRustDeskRelay.sh --mode forced-relay`; it sets server-side `ALWAYS_USE_RELAY=Y`. Disable direct connectivity and prove macOS reaches the same virtual-console session. Revert exactly with `bash scripts/ninjatrader-console/Install-RalphRustDeskRelay.sh --mode direct`, which reconciles compose without that environment setting.
4. **Human takeover:** while agent-owned, use authenticated macOS/iPhone RustDesk keyboard or mouse input; monitor must immediately persist `HUMAN_OWNED` and deny acquisition.
5. **RDP break-glass/recovery:** prove the handoff procedure above, including same Administrator session continuity, inactive RDP, same-session Control Center, and successful `recover-ready`.
6. **Recording scrub:** money-path automation requires an `AGENT_OWNED` lease and capture backend. It must call `assert_safe(session)` before every UI action and on a short heartbeat interval; bypassing this integration contract cannot be forcibly paused by this library. Capture starts and is alive before automation, and remains checked during it. Configure at least one nonblank string secret-detector regex; detector configuration is compiled once, case-insensitively, and construction fails closed for an empty set, blank/non-string detector, or malformed regex. Finalization requires nonempty metadata, logs, and extracted OCR/text coverage. Missing coverage or matching configured secret patterns raises and writes `not_clean` audit evidence when possible; secret values are never recorded in evidence.

Evidence checklist: UTC start/end, incident/session ID, host, lease generation, recording SHA-256, evidence HMAC, capture/scrub verdict and coverage, plus direct/forced-relay GUI proof. Recordings and evidence retain at least 90 days. Pruning is nonrecursive within exact evidence and `recordings/` roots, does not follow links, and preserves files exactly at the cutoff.

Current blockers: `ralph-live` has Compose v2 and a provisioned, healthy Tailscale-only relay; forced-relay mode was exercised and direct mode restored. Windows SSH works through the documented `ralph-live` → `nt-windows` jump route, and the exact installer target-host dry-run for `NINJATRADER-JDR\Administrator` resolved SID `S-1-5-21-973052549-841589505-625096330-500` without changes. RustDesk remains absent on Windows, and encrypted server configuration and unattended-password secrets remain unavailable; no macOS/iPhone GUI, Windows install, `tscon`, human-input, RDP-recovery, or recording drill is claimed.

## Rollback

First restore direct mode if needed, then `docker compose -f /opt/ralph-rustdesk-relay/compose.yaml down`; preserve retained data. Remove Windows task/service/configuration and ProgramData only after required evidence preservation. Restore power/update policy only via approved Windows change. RDP stays break-glass throughout.
