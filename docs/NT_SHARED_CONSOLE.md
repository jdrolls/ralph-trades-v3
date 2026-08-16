# NinjaTrader shared console

This control plane gives Jonathan and explicitly leased automation one persistent NinjaTrader desktop. RustDesk is restricted to Tailscale, the relay is a fallback, and the UI lease always yields to recent human input or RDP. The tooling is inert until an operator installs it; it does not integrate with the active incident responder.

## Safety contract

- `FREE`, `AGENT_OWNED`, and `HUMAN_OWNED` are the only lease states.
- Automation must hold the exact owner and generation returned by `nt_ui_lease.py acquire`.
- A Computer Use caller must start `record_computer_use.py` before obtaining an automation token and call public `assert_safe(session)` before every UI action and on a short heartbeat. The controller detects takeover; it cannot forcibly pause code that bypasses this contract.
- Human input, active RDP, probe errors, stale state, malformed state, clock regression, capture failure, or incomplete secret-scrub evidence fail closed.
- RDP disconnect never frees the console. Recovery is explicit and requires the process to be in the physical active-console session with a visible NinjaTrader Control Center.
- Never reboot, run `tscon`, disable RDP, restart NinjaTrader, log credentials, or place a secret in command history or evidence.

## Installation

Stage the reviewed RustDesk 1.4.9 installer and encrypted RustDesk server configuration through an authenticated private channel. Verify the installer SHA-256 is `eaedeb0088e687bf46f7c46a9c6ea5493ce51f3134dfd6acbedb47b5b9136274`. Keep the configuration and unattended password out of Git, logs, shell history, and screenshots.

On `ralph-live`, first inspect the relay plan:

```bash
sudo bash scripts/ninjatrader-console/Install-RalphRustDeskRelay.sh \
  --tailscale-ip 100.92.182.40 --mode direct --dry-run
```

After review, omit `--dry-run`. The installer pins the image digest, publishes TCP 21115–21117 and UDP 21116 only on the supplied Tailscale address, and prints only the public key and its path. Store the private key only in the protected relay data directory.

In an elevated PowerShell 5.1 console on `NINJATRADER-JDR`, bind the unattended password without printing it and preview the Windows plan:

```powershell
$password = Read-Host 'RustDesk unattended password' -AsSecureString
.\scripts\ninjatrader-console\Install-RalphSharedConsole.ps1 `
  -RustDeskInstaller 'C:\PrivateStage\rustdesk-1.4.9-x86_64.exe' `
  -ServerConfig 'C:\PrivateStage\rustdesk-encrypted-config.txt' `
  -UnattendedPassword $password `
  -ConsoleOperator 'NINJATRADER-JDR\Administrator' -DryRun
```

Run the same command without `-DryRun` only after the preview is correct. It preserves RDP, disables AC/DC display and system sleep plus hibernate, prevents logged-on-user automatic reboot, creates restricted ProgramData directories, and registers the same-user interactive lease monitor. It never reboots or restarts NinjaTrader.

## Acceptance drills

Record every result as `PASS`, `FAIL`, or `UNVERIFIED`. A Tailscale ping proves routing only; it is not a GUI drill. Any drill not actually performed remains `UNVERIFIED`.

### macOS and iPhone direct drill

1. Confirm relay mode is `direct`, RustDesk service is running, RDP is disconnected, and the lease is `FREE`.
2. From macOS on Tailscale, connect to the Windows RustDesk ID, authenticate, view the NinjaTrader Control Center, then disconnect. Repeat from iPhone.
3. Record client, time, displayed Control Center, direct connection classification, and clean disconnect. Do not record credentials.

### Forced-relay drill and restore

1. Reconcile with `--mode forced-relay`; verify `ALWAYS_USE_RELAY=Y`, both containers running, and listeners bound only to `100.92.182.40`.
2. Connect from macOS and iPhone and prove the session reports relay use while the Control Center remains usable.
3. Always restore with `--mode direct`; verify `ALWAYS_USE_RELAY` is absent and repeat one direct connection. A forced-relay result without the restore is a failure.

### Same-session handoff and immediate takeover

1. With no RDP and a ready physical console, run `recover-console`, acquire an agent lease, start recording, and note its generation.
2. Automation calls `assert_safe(session)`, performs one harmless read-only UI action, and calls it again.
3. Jonathan moves the mouse or types. The monitor must immediately latch `HUMAN_OWNED`; the next `assert_safe` must raise before another UI action.
4. Disconnecting the human client must not clear the latch. Explicit recovery is required.

### RDP break-glass and recovery

1. Connect through RDP for break-glass access. The monitor must latch `HUMAN_OWNED`; agent acquisition must fail.
2. Disconnect RDP normally. Do not use `tscon`. Confirm the latch remains.
3. Restore the physical/virtual console, confirm a visible NinjaTrader Control Center, then run `recover-console`. It must fail if RDP is active, the session IDs differ, or no Control Center is visible.

### Recording and scrub drill

1. Acquire a lease, start capture through the controller, and prove output initiation before any UI token is issued.
2. Exercise heartbeat checks and a benign UI read. Finalize with complete OCR/text and log metadata.
3. Confirm nonempty media, SHA-256, UTC bounds, host, incident/session IDs, lease generation, and an approved scrub verdict.
4. Repeat with a configured test-secret marker. Approval must fail while not-clean evidence is preserved. Missing OCR/text or invalid patterns must also fail.
5. Verify retention preserves files exactly 90 days old, deletes only older regular files in the exact `recordings/` and `evidence/` directories, and ignores symlinks/outside files.

## Rollback

Stop and unregister `RalphSharedConsoleLeaseMonitor`, uninstall RustDesk through Windows Apps, and remove only the reviewed `Ralph\SharedConsole` state after evidence retention/export requirements are satisfied. On `ralph-live`, run `docker compose down` using `/opt/ralph-rustdesk-relay/compose.yaml`; retain the protected key data unless an operator explicitly authorizes destruction. Restore power policy manually from the recorded pre-install values. Rollback never includes a reboot, `tscon`, RDP disable, or NinjaTrader restart.

## Evidence checklist

- Source hashes, pinned RustDesk versions/digests, target host identities, and exact Tailscale listener bindings
- Windows service state and non-secret RustDesk ID
- Scheduled-task XML: operator SID, `InteractiveToken`, highest run level, trigger identity, exact monitor action/arguments, and restart settings
- Power/RDP verification, directory ACL summary, lease transition/generation log, and failure-latch evidence
- macOS/iPhone direct and forced-relay results, direct-mode restore, handoff/takeover, RDP recovery, and recording/scrub drill outcomes
- Recording hash, evidence JSON, retention result, reviewer, UTC timestamp, and every still-unperformed item marked `UNVERIFIED`
