# On-demand NinjaTrader heartbeat AddOn maintenance

`run_nt_heartbeat_maintenance.py` is the attended, on-demand entrypoint for
the reviewed heartbeat AddOn maintenance seam. It is a fixed adapter for
`nt-windows`; it is not a general command runner, deploy trigger, or scheduled
job. No timer, service, cron entry, installer, or autodeploy hook is provided.

The host must be the active NinjaTrader Windows console. The entrypoint refuses
to run on another operating system, over a non-console session, or while the
shared UI lease is unavailable. It uses the real `LeaseStore`,
`ComputerUseRecorder`/desktop screenshot and OCR capture, `NativeWindowsProbe`,
`NativeCrossTradeReader`, `NativeRiskReader`, and fixed Windows UI backend.
Every UI operation is sent through the recorder session and the backend uses
only fixed NinjaTrader selectors. There is no shell, SSH, taskkill, arbitrary
URL, arbitrary file path, or caller-supplied UI command.

## Owner-provisioned files

All control files live beneath the protected Windows root
`C:\ProgramData\RalphSharedConsole\heartbeat-maintenance`:

| File | Contents |
| --- | --- |
| `config.json` | Exactly `{"enabled": true, "kill_switch_active": false}` for an approved run. Missing, malformed, disabled, or kill-switch-active config refuses. |
| `owner-hmac.key` | Existing owner-issued HMAC key, at least 32 bytes. The entrypoint never creates, rotates, prints, or logs it. |
| `crosstrade-rest.key` | Existing protected CrossTrade REST key for this host. It is injected into the fixed native reader and never taken from the request or printed. |
| `request.json` | Existing owner-signed exact heartbeat maintenance grant. It binds the reviewed artifact, host/user/process identity, source and input-tree digests, account set, approvals, and bounded expiry. |
| `bundle/manifest.json` plus `bundle/` | Fixed release manifest whose `ref` must equal the signed request ref and whose seven allowlisted Python files plus `services/nt-webhook/RalphTickHeartbeatExporter.cs` must hash-match before any adapter, lease, or recorder effect. |
| `maintenance.jsonl` | Append-only claim and result journal under the same protected root. |

The request is consumed by an exclusive durable claim before source, User
environment, compile, or lifecycle effects. A failed or interrupted claim is
never retried with the same request. Obtain a new owner-signed request after
reconciliation. The kill switch defaults to refusal because execution requires
an explicit owner-provisioned `kill_switch_active: false`.

The AddOn credential is host-local. The backend may verify/migrate the legacy
heartbeat credential into the same Windows User environment as a bounded part
of the approved request. It never emits the credential into the request,
journal, or source tree. Protected raw desktop recordings can contain visible
UI text, so the recorder must scrub finalized evidence; any scrub failure
fails closed with an unknown result, and protected raw retention is not proof
that a secret was never captured.

## Read-only preflight and execution

Run these commands from the active Windows console with the reviewed Python
environment. The first command performs read-only validation only. It does not
acquire the UI lease or perform any source, environment, compile, close, or
launch mutation; it does perform the strict native CrossTrade and backend
preflight reads needed to establish readiness.

```powershell
& 'C:\Users\Administrator\AppData\Local\Programs\Python\Python312\python.exe' `
  'C:\ProgramData\RalphSharedConsole\heartbeat-maintenance\bundle\scripts\ninjatrader-console\run_nt_heartbeat_maintenance.py' preflight
```

After the market-closed approval and owner review, the explicit on-demand
operation is:

```powershell
& 'C:\Users\Administrator\AppData\Local\Programs\Python\Python312\python.exe' `
  'C:\ProgramData\RalphSharedConsole\heartbeat-maintenance\bundle\scripts\ninjatrader-console\run_nt_heartbeat_maintenance.py' execute
```

The entrypoint first validates the fixed request, owner and CrossTrade keys,
release manifest, config, and protected roots. It then performs a real
read-only backend preflight, console/lease readiness check, and native risk
read. The native risk reader performs strict authenticated reads: the
complete `/accounts` inventory, two full `/accounts/snapshot` reads bracketing
the active `/orders?activeOnly=true` read, exact account identity/status, and
zero native positions and active orders. Any timeout, degraded response,
coverage mismatch, account-set change, stale response, or CrossTrade offline
state fails closed. An empty collection is accepted only from a confirmed HTTP
200 `success: true` response with complete count semantics where required.

The backend verifies the staged and active source hashes, old source hash,
fills hash, complete custom-source digest, and exact process identity before
each effect. It backs up the old source, preserves the credential, replaces
only the fixed heartbeat source, compiles through the visible NinjaScript UI,
and requires the expected assembly markers before a graceful close and normal
launch. It never force-terminates NinjaTrader. Post-launch verification binds
the new source/DLL, process start time, Windows User SID, and nonsecret runtime
heartbeat receipt. The recorder writes signed scrubbed evidence and the journal
records only sanitized receipt metadata.

This path is intentionally on-demand until its dedicated integration and
closed-market drill are separately reviewed. Do not add a scheduler or invoke
it from deployment automation without a new authority review. During execution
the kill-switch callback rereads the protected configuration at every policy
fence. A changed, missing, malformed, or newly armed config stops the path;
the cached startup value cannot keep an operation alive after an owner stop
request.
