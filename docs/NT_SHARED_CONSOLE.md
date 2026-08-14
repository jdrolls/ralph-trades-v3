# Shared NinjaTrader Console Runbook

This isolated control plane is not integrated with responder execution: no database, deploy, production-write, or reboot change is made. Existing reboot denial remains authoritative. A Tailscale ping is **not a GUI drill**; every unperformed drill remains **UNVERIFIED**.

## Provisioning

On `ralph-live`, run the relay only through Tailscale. Invoke with `bash` (executable mode is irrelevant). The default is RustDesk OSS `1.1.16` pinned to `docker.io/rustdesk/rustdesk-server:1.1.16@sha256:5c5d42feed1c85c54ffebaaf478dc2551e3efbab1b9ea97bc8bed5815f8c1d54`; any override must be reviewed and exactly `:1.1.16@sha256:<64 lowercase hex>`.

```bash
bash scripts/ninjatrader-console/Install-RalphRustDeskRelay.sh --dry-run --mode direct
bash scripts/ninjatrader-console/Install-RalphRustDeskRelay.sh --mode direct
```

It persists key data at `/opt/ralph-rustdesk-relay/data`, publishes TCP 21115–21117 and UDP 21116 only on `100.92.182.40`, verifies running containers and exact Tailscale-bound listeners, then prints only `id_ed25519.pub`. Retrieve only that public file with `docker compose -f /opt/ralph-rustdesk-relay/compose.yaml exec -T hbbs cat /root/id_ed25519.pub`; never copy `id_ed25519`.

On Windows, run PowerShell as Administrator. `ServerConfig` is the sole encrypted RustDesk server/key configuration source. Supply exactly one permanent unattended-password source; do not put values in history. A protected file and command arguments can be exposed to local administrators: prefer `SecureString` and rotate after any exposure. Service/ID verification does not prove relay linkage; direct and relay GUI drills do.

```powershell
.\Install-RalphSharedConsole.ps1 -DryRun -ConsoleOperator 'DOMAIN\operator' -ServerConfig '<encrypted config>' -UnattendedPassword (Read-Host -AsSecureString)
.\Install-RalphSharedConsole.ps1 -ConsoleOperator 'DOMAIN\operator' -ServerConfig '<encrypted config>' -UnattendedPassword (Read-Host -AsSecureString)
```

`ConsoleOperator` is required even when no physical-console user is logged on (for example, while NinjaTrader is in an RDP session). It must be the intended physical-console user account, not a service, SYSTEM, LOCAL SERVICE, NETWORK SERVICE, or built-in identity. Installation resolves the account to a SID before making changes and fails closed if resolution or identity validation fails. Dry-run performs that read-only validation and prints the exact validated account/SID that its logon trigger and `InteractiveToken` principal would bind; it does not create the task.

The installer hashes RustDesk 1.4.9 before documented `--silent-install`, imports `--config`, verifies service and nonempty ID, disables AC/DC display and system sleep plus hibernate, verifies update reboot policy and RDP, and never reboots/restarts NinjaTrader. The lease monitor starts at the validated operator's logon under `InteractiveToken`, continuously polls at 0.1s, and must run in the same physical console session as Computer Use; SYSTEM/session 0 cannot prove input or visible windows.

## Required drills and evidence

1. **macOS direct:** retain relay `direct`; connect with RustDesk from macOS and prove the existing physical console has visible NinjaTrader Control Center, without a second session.
2. **iPhone direct:** repeat that GUI proof from RustDesk iOS.
3. **Forced relay:** run `bash scripts/ninjatrader-console/Install-RalphRustDeskRelay.sh --mode forced-relay`; it sets server-side `ALWAYS_USE_RELAY=Y`. Disable direct connectivity and prove macOS reaches the same console. Revert exactly with `bash scripts/ninjatrader-console/Install-RalphRustDeskRelay.sh --mode direct`, which reconciles compose without that environment setting.
4. **Human takeover:** while agent-owned, move the physical mouse/press a key; monitor must immediately persist `HUMAN_OWNED` and deny acquisition.
5. **RDP break-glass/recovery:** RDP suspends control. Disconnect does not clear the latch. In the physical console session, with no RDP and a visible Control Center, run `nt_ui_lease.py recover-ready`. Console session mismatch or a PID-only/window-only check is insufficient.
6. **Recording scrub:** money-path automation requires an `AGENT_OWNED` lease and capture backend. It must call `assert_safe(session)` before every UI action and on a short heartbeat interval; bypassing this integration contract cannot be forcibly paused by this library. Capture starts and is alive before automation, and remains checked during it. Configure at least one nonblank string secret-detector regex; detector configuration is compiled once, case-insensitively, and construction fails closed for an empty set, blank/non-string detector, or malformed regex. Finalization requires nonempty metadata, logs, and extracted OCR/text coverage. Missing coverage or matching configured secret patterns raises and writes `not_clean` audit evidence when possible; secret values are never recorded in evidence.

Evidence checklist: UTC start/end, incident/session ID, host, lease generation, recording SHA-256, evidence HMAC, capture/scrub verdict and coverage, plus direct/forced-relay GUI proof. Recordings and evidence retain at least 90 days. Pruning is nonrecursive within exact evidence and `recordings/` roots, does not follow links, and preserves files exactly at the cutoff.

## Rollback

First restore direct mode if needed, then `docker compose -f /opt/ralph-rustdesk-relay/compose.yaml down`; preserve retained data. Remove Windows task/service/configuration and ProgramData only after required evidence preservation. Restore power/update policy only via approved Windows change. RDP stays break-glass throughout.
