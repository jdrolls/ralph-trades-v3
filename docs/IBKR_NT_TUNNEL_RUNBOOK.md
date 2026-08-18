# IBKR NT Tunnel + Config Runbook (issue #1590)

Point NinjaTrader on nt-windows at ralph-live's IB Gateway (`127.0.0.1:4001`) as the
**canonical market-data source**, and make the heartbeat addon attribute each
instrument's ticks to the connection that actually owns the stream.

Three pieces, deployed in this order:

1. **SSH tunnel** — `scripts/ninjatrader-ibkr/Install-RalphIbkrTunnel.ps1` (install / verify / uninstall)
2. **NT Config.xml** — `scripts/ninjatrader-ibkr/Set-RalphIbkrConfig.ps1` (apply / verify / rollback)
3. **Provider attribution** — `services/nt-webhook/RalphTickHeartbeatExporter.cs` (`ResolveProvider`)

This runbook covers install, authorize, apply, verify, interruption/reconnect proof,
rollback, and the live evidence that proves the whole chain end-to-end.

---

## 0. What is being built

```
nt-windows (NinjaTrader)
   │  NT connection "IBKR" -> 127.0.0.1:4001 (ClientId 60)
   ▼
127.0.0.1:4001  ── SSH tunnel (SYSTEM task, dedicated key) ──▶  ralph-live:127.0.0.1:4001
                                                                    │
                                                                    ▼
                                                            IB Gateway (Docker, :4001)
                                                                    │
                                                                    ▼
                                                              IBKR CME data

Ralph executor (ralph-live) uses IBKRFeed with RALPH_IBKR_CLIENT_ID (default 10) —
a DIFFERENT client id from NT's 60, so both coexist on one gateway.
```

The tunnel is **loopback-only** on the Windows side (`-L 127.0.0.1:4001:…`): the port is
reachable only by processes on nt-windows itself, and the only thing it forwards to is
ralph-live's loopback `:4001`. Nothing on the Windows box listens on a wildcard.

---

## 1. Install the tunnel

From an **Administrator** PowerShell on nt-windows (or via the scheduled-task launcher):

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File C:\ralph\scripts\ninjatrader-ibkr\Install-RalphIbkrTunnel.ps1 -Mode install
```

What it does, idempotently:

| Step | Detail |
|---|---|
| State dir | `C:\ProgramData\Ralph\IbkrTunnel` — ACL-restricted to SYSTEM + Administrators; ACL failure aborts install |
| Dedicated key | `ralph-ibkr-tunnel_ed25519` (ed25519, passphrase-less) — **never** your own key. The initial elevated-Administrator authorization probe runs first; before task registration the key is hardened and validated as SYSTEM-owned, protected, with exactly SYSTEM FullControl and BUILTIN\Administrators FullControl ACEs. There are no per-user ACEs. |
| known_hosts | `known_hosts` under the state dir; `StrictHostKeyChecking=yes` always. Populated from `-KnownHostsPath` if given, else one-time `ssh-keyscan` (TOFU). With `-HostKeyFingerprint`, every scanned, imported, and pre-existing line is revalidated and only exact `SHA256:...` matches are retained; zero matches abort. |
| managed proof | The supervisor writes an atomic state record only after its exact ssh child owns the listener. Install/verify require that record, PID ownership, and the live `ssh.exe` command line to match the dedicated `-F`, `-i`, exact `-L 127.0.0.1:4001:127.0.0.1:4001`, and `ubuntu@ralph-live` contract; an unrelated ssh listener fails. |
| ssh hardening | `BatchMode=yes`, `ExitOnForwardFailure=yes`, `ServerAliveInterval=30`, `ServerAliveCountMax=3`, `IdentitiesOnly=yes`, explicit `-F <empty ssh_config>` reset to a zero-length regular file during install and verified before supervise/auth ssh invocations |
| Bind | `-L 127.0.0.1:4001:127.0.0.1:4001` — loopback only |
| Task | `RalphIbkrTunnel`, principal **SYSTEM**, logon **ServiceAccount** (no interactive desktop), trigger AtStartup, `MultipleInstances IgnoreNew`, and restart-on-failure where supported. Install starts it immediately and fails unless the supervisor-managed exact tunnel proof appears. |

The **first** run prints the public key and then **fails clearly (exit 2)** until the key is
authorized on ralph-live — the task is not registered until the bounded BatchMode forwarding probe passes.

## 2. Authorize the key on ralph-live

The authorized-key installation is **orchestrator-side** (never done by the Windows script).

```bash
ssh ralph-live
# as the tunnel user (ubuntu):
mkdir -p ~/.ssh && chmod 700 ~/.ssh
# append the public key printed by install, RESTRICTED to exactly what the tunnel needs:
echo 'from="100.70.48.95",command="/bin/true",restrict,port-forwarding,permitopen="127.0.0.1:4001" <PUBKEY>' >> ~/.ssh/authorized_keys
chmod 600 ~/.ssh/authorized_keys
```

Breaking down the restriction line:

- `from="100.70.48.95"` — source-limits this key to nt-windows's Tailscale IP; any other source is refused.
- `command="/bin/true"` — replaces every shell or exec request with `/bin/true`; this is
  what prevents arbitrary remote commands for this dedicated key.
- `restrict` — disables PTY, agent forwarding, X11 forwarding, and forwarding by default.
  **It does not itself disable shell/exec**, so it is not sufficient without `command=`.
- `port-forwarding` — re-enables only the capability the tunnel requires.
- `permitopen="127.0.0.1:4001"` — permits only the gateway loopback destination. A request
  to any other destination is refused by sshd on ralph-live.

### Why `command="/bin/true"` remains compatible with `ssh -N`

The scheduled tunnel invokes `ssh -N -T -L 127.0.0.1:4001:127.0.0.1:4001`; `-N` makes no
remote shell or exec request. SSH forwarding is negotiated independently of a session
exec request, so `port-forwarding,permitopen` permits the requested forward. The forced
`/bin/true` applies if a client asks sshd to execute a command, replacing that requested
command instead of running it; it does not turn a no-session `-N` tunnel into a shell.
The installer auth probe uses the same `-N`, `ExitOnForwardFailure=yes`, loopback-only
shape on a temporary local port. It waits **past** `ConnectTimeout`, and succeeds only
when `Get-NetTCPConnection` proves the probe ssh PID owns exactly that `127.0.0.1`
listener; a merely alive child is never authorization proof and is killed in `finally`.
Do not replace `/bin/true` with a shell or wrapper that executes the client-supplied command.

The key is dedicated (not an operator key) and can be revoked independently by deleting
this single authorized_keys line.

Re-run install after authorizing:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File C:\ralph\scripts\ninjatrader-ibkr\Install-RalphIbkrTunnel.ps1 -Mode install
```

After the successful elevated-Administrator authorization probe, install hardens and validates the
key ACL before it can register or start the SYSTEM task. An ACL owner/ACE mismatch aborts
fail-closed. Administrators retain operator access only through BUILTIN\Administrators, so
subsequent elevated Administrator verify/install probes remain supported without per-user key ACEs.

Exit 0 + `AUTH|authorized=True` + `KEY_ACL_HARDENED` + `TASK_REGISTERED` lines mean the SYSTEM task is live and
the listener should come up within `ListenerWaitSeconds` (default 20s).

## 3. Verify the tunnel

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File C:\ralph\scripts\ninjatrader-ibkr\Install-RalphIbkrTunnel.ps1 -Mode verify
powershell -NoProfile -ExecutionPolicy Bypass -File C:\ralph\scripts\ninjatrader-ibkr\Install-RalphIbkrTunnel.ps1 -Mode verify -Json
```

Exit codes: `0` ok · `1` degraded (task or listener present but not fully healthy) · `2` error.

```text
VERIFY|task_name=RalphIbkrTunnel
VERIFY|task_exists=True
VERIFY|task_enabled=True
VERIFY|last_task_result=0
VERIFY|ssh_binary=C:\Windows\System32\OpenSSH\ssh.exe
VERIFY|private_key_exists=True
VERIFY|private_key_acl_valid=True
VERIFY|private_key_acl_reason=SYSTEM owner; exact SYSTEM and Administrators FullControl ACEs
VERIFY|ssh_config_valid=True
VERIFY|ssh_config_reason=zero-length regular file
VERIFY|known_hosts_entries=1
VERIFY|listener_up=True
VERIFY|listener_reason=supervisor-managed exact ssh tunnel listener
VERIFY|listener_owner_pid=1234
VERIFY|managed_listener_up=True
VERIFY|managed_listener_reason=supervisor-managed exact ssh tunnel listener
VERIFY|authorized=True
VERIFY|verdict=ok
```

A `listener_up=True` result is fail-closed managed-process evidence: the atomic supervisor
state, `Get-NetTCPConnection` PID ownership, and live `Win32_Process.CommandLine` all match
the exact dedicated ssh contract. A wildcard, duplicate listener, foreign ssh.exe, stale state,
or mismatched `-F`/`-i`/`-L`/target fails verification. This proves only the local tunnel
process; it does not prove the gateway protocol. To prove the far end is actually the IB
Gateway, see §8.

## 4. Apply the NT Config.xml change

**Market-closed window, NinjaTrader fully stopped.** NT rewrites `Config.xml` on exit, so a
mutation while it runs would be silently clobbered — the script hard-gates on it:

```powershell
# 1. stop NinjaTrader (Control Center File → Exit; confirm no NinjaTrader.exe remains)
# 2. apply (idempotent; preserves every existing connection + ConnectOnStartup)
powershell -NoProfile -ExecutionPolicy Bypass -File C:\ralph\scripts\ninjatrader-ibkr\Set-RalphIbkrConfig.ps1 -Mode apply
```

Before any mutation it writes, under `C:\ProgramData\Ralph\NtConfig`:

- `baseline-<ts-ms>.json` — machine-readable evidence for every pre-existing direct option:
  `[{element_name, name, provider, connect_on_startup, outer_xml_sha256}]`, both
  future-connection preferences, `config_sha256`, `captured_at`, and `nt_process_running`.
  **No raw `OuterXml`, Password, AccessToken, MdAccessToken, User, or other connection
  value is persisted or printed.** The UTF-8 `OuterXml` digest is compared in memory during
  validation, preserving content without copying production credentials into ProgramData.
- `Config.xml.backup-<ts-ms>.xml` (sibling of Config.xml); its `backup_sha256` is recorded in the apply manifest.

It loads `NinjaTrader.Cbi.IBOptions` from the installed core DLL at
`$env:ProgramFiles\NinjaTrader 8\bin\NinjaTrader.Core.dll` (normally
`C:\Program Files\NinjaTrader 8\bin\NinjaTrader.Core.dll`), serializes it, and inserts the
complete **direct** `<IBOptions>` element under `/NinjaTrader/ConnectOptions`. NT 8.1.8.1
has root `<NinjaTrader>` — not `<Configuration>` — and its connections are serialized
option objects directly under `ConnectOptions`, not `Connection/Options` wrappers. The
script refuses a file missing that exact root, direct connection container, or either node
at `/NinjaTrader/MarketDataOptions/MarketDataOptions/Preferred*FutureConnection`.

The single owned `IBKR` `IBOptions` element has this contract:

| Property | Value | Why |
|---|---|---|
| Name | `IBKR` | exactly one connection with this name |
| Provider | `InteractiveBrokers` | |
| Host | `127.0.0.1` | through the tunnel |
| PortTws | `4001` | IB Gateway (`IBOptions` has `PortTws`, not `Port`) |
| ClientId | `60` | distinct from executor's `RALPH_IBKR_CLIENT_ID` (default 10) |
| CanManageOrders | `false` | data-only — NT never manages orders here |
| CheckForMarketData | `true` | keep requesting market data from the gateway |
| ConnectOnStartup | `true` | |

and sets **both** `PreferredRealtimeFutureConnection` and `PreferredFutureConnection` to
`InteractiveBrokers`.

Before `Config.xml` can change, the script atomically writes and flushes a recoverable apply
manifest with `status=pending`, original/backup hashes and paths, baseline evidence, desired
IB values, and preferences. Existing manifest and baseline JSON updates use the same safe
same-directory swap-backup replacement behavior described below. The new document is written to a **same-volume sibling temp file**,
parsed + fully validated (exactly-one IBKR name and element type, provider, all IBOptions
fields, both preferences, and every pre-existing connection's safe identity plus `OuterXml`
SHA256 digest), then atomically replaced over `Config.xml` with `[System.IO.File]::Replace` using
a unique same-directory non-null swap-backup path (required by Windows PowerShell 5.1). The swap
backup is removed after a successful replacement; a crash-left `.swap-backup-<guid>` sibling is
non-authoritative and is never manifest evidence or a rollback artifact. Only after post-swap
validation does it atomically finalize that manifest to `status=complete` with the post-apply
hash. A pending manifest is a valid rollback pair after a crash. The separately created
millisecond-timestamped backup remains the rollback artifact. Output ends:

```text
APPLY|status=complete
APPLY|config=C:\Users\Administrator\Documents\NinjaTrader 8\Config.xml
APPLY|backup=...\Config.xml.backup-20260814-153000-123.xml
APPLY|baseline=...\baseline-20260814-153000-123.json
APPLY|manifest=...\apply-20260814-153000-123.json
APPLY|sha256_before=…
APPLY|sha256_after=…
```

Keep `manifest` + `backup` together — they are the deterministic rollback pair.

**Restart NinjaTrader** so the connection loads. The six prop connections (Bulenox, APEX,
etc.) keep `ConnectOnStartup=true` — the script asserts it.

## 5. Restart seed and roll verification

The addon's restart seed is the current enabled exact NT `FullName` fleet: `ES SEP26`,
`GC DEC26`, `HG SEP26`, `M2K SEP26`, `MCL SEP26`, `MGC DEC26`, `MNQ SEP26`, `MYM SEP26`,
`NG SEP26`, `NQ SEP26`, `PL OCT26`, `RTY SEP26`, `SI SEP26`, `UB SEP26`, `YM SEP26`, and
`ZB SEP26`. Account order/position snapshot discovery remains an additive fallback.

At every contract roll, deploy verification must compare this seed set exactly against
`canonical_feed_health_state.predicate_evidence.enabled_seats`; update the seed before the
roll is relied on. Issue #1592 remains the authoritative certification writer; this addon and
#1591 consume/observe that exact fleet and do not write certifications.

## 6. Verify the config

## 6. Verify the config

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File C:\ralph\scripts\ninjatrader-ibkr\Set-RalphIbkrConfig.ps1 -Mode verify
```

Read-only; exit `0` ok, `1` fail, `2` missing/error. With a manifest it also asserts
preservation against the pre-apply baseline:

```powershell
... -Mode verify -ManifestPath C:\ProgramData\Ralph\NtConfig\apply-20260814-153000.json
```

```text
VERIFY|config_path=...
VERIFY|ibkr_connection=present
VERIFY|provider=InteractiveBrokers
VERIFY|host_port=127.0.0.1:4001
VERIFY|client_id=60
VERIFY|can_manage_orders=False
VERIFY|check_for_market_data=True
VERIFY|connect_on_startup=True
VERIFY|preferred_realtime_future_connection=InteractiveBrokers
VERIFY|preferred_future_connection=InteractiveBrokers
VERIFY|verdict=ok
```

## 6. Rollback

Deterministic: the backup must hash to the manifest's `backup_sha256` and restore to
`config_sha256` before the swap is allowed.

```powershell
# NinjaTrader stopped again
powershell -NoProfile -ExecutionPolicy Bypass -File C:\ralph\scripts\ninjatrader-ibkr\Set-RalphIbkrConfig.ps1 `
    -Mode rollback `
    -ManifestPath C:\ProgramData\Ralph\NtConfig\apply-20260814-153000.json `
    -BackupPath "C:\Users\Administrator\Documents\NinjaTrader 8\Config.xml.backup-20260814-153000-123.xml"
```

`ROLLBACK|sha256_restored=<original hash>` proves the exact pre-apply bytes are back.
Tunnel uninstall (keeps keys unless `-RemoveState`):

```powershell
...\Install-RalphIbkrTunnel.ps1 -Mode uninstall            # stops + removes the task
...\Install-RalphIbkrTunnel.ps1 -Mode uninstall -RemoveState   # also deletes key/known_hosts/logs
```

## 7. Interruption / reconnect proof

The supervisor (`-Mode supervise`, the SYSTEM task body) logs to
`C:\ProgramData\Ralph\IbkrTunnel\tunnel.log`. A failure before the loop or ssh launch is
appended as `SUPERVISE|FATAL phase=pre_loop_or_ssh_launch ...` before it exits, so inspect this
log before diagnosing a missing listener:

```text
2026-08-14T15:30:00.0000000Z SUPERVISE|iteration=7 starting_ssh delay=5
2026-08-14T15:30:02.5000000Z SUPERVISE|iteration=7 listener_up
2026-08-14T15:30:02.5000000Z SUPERVISE|iteration=7 ssh_exited code=0        # ralph-live restarted / network blip
2026-08-14T15:30:02.5000000Z SUPERVISE|iteration=8 starting_ssh delay=5    # immediate reconnect, base delay
...
2026-08-14T15:31:00.0000000Z SUPERVISE|iteration=9 listener_not_up within 20s
2026-08-14T15:31:05.0000000Z SUPERVISE|iteration=10 starting_ssh delay=10  # backoff doubling, bounded at 60s
```

To prove reconnect on demand:

1. `-Mode verify` → note `listener_up=True` and the `ssh.exe` owner PID.
2. Kill only the exact `listener_owner_pid` reported by verify:
   `Stop-Process -Id <listener_owner_pid>`. Do not kill every `ssh.exe` process or bounce the gateway.
3. Within `ListenerWaitSeconds` + one backoff step the listener returns: re-run
   `-Mode verify` → `listener_up=True` again, and `tunnel.log` shows
   `ssh_exited` → `starting_ssh` → `listener_up` within seconds (bounded backoff 5s→60s).
4. If ralph-live is fully down (tunnel cannot establish), `tunnel.log` shows the bounded
   backoff ramping to `ReconnectMaxDelaySeconds` — it logs and reconnects without spinning.
   This implementation does **not** page or otherwise alert an operator.

## 8. Live evidence — proving the whole chain

With NT restarted and the `IBKR` connection green:

**A. The heartbeat now names the real owner.** The addon (`RalphTickHeartbeatExporter.cs`,
`v2026-08-17-issue1592-ibkr-quote-certification`) resolves the provider from the connection
that actually owns each instrument's `MarketDataStreams` dictionary (reflection over the
non-public per-connection dictionary, exact `Instrument.FullName` match), not the first
configured connection:

```sql
-- on ralph-live, after a few heartbeats
SELECT instrument, provider, source, last_tick_utc, tick_count
  FROM nt_tick_heartbeats
 WHERE last_tick_utc > now() - interval '15 minutes'
 ORDER BY last_tick_utc DESC LIMIT 20;
```

Expect `provider='IBKR'` for instruments streamed by the IB connection, `'unknown'` only
when no connection owns the stream (fail-closed — never a guessed name). Greppable NT
Output lines: `RESOLVE_PROVIDER_UNATTRIBUTED`, `RESOLVE_PROVIDER_AMBIGUOUS`,
`RESOLVE_PROVIDER_REFLECTION_FAILED`.

**B. NT is talking to the gateway through the tunnel.** In NT: Connections window →
`IBKR` shows **Connected**; account/data subscriptions resolve. From ralph-live:

```bash
ssh ralph-live "ss -tnp | grep :4001"   # the gateway socket is the tunnel's far end
```

**C. Both client ids coexist.** IB Gateway shows sessions from client id `60` (NT) and
`10` (Ralph executor) without a "duplicate client id" rejection.

**D. Deploy drift check.** After merging + deploying this branch, run
`scripts/nt_addon_loaded_check.sh`-style checks for the heartbeat addon so the new
`ADDON_VERSION` and `RESOLVE_PROVIDER_*` markers are proven compiled + loaded
(`docs/NT_ADDON_DEPLOY.md`).

## 9. Exact-contract quote certification (#1592)

After the Windows AddOn has been recompiled (NinjaScript Editor **F5**) and
NinjaTrader restarted, run the data-only certification command from the engine
working directory on ralph-live:

```bash
cd ~/live/ralph-trades-v3/engine
.venv/bin/python3 ../scripts/certify_ibkr_quotes.py --json
# diagnosis only: reads NT + IBKR but writes no certification rows
.venv/bin/python3 ../scripts/certify_ibkr_quotes.py --dry-run --json
```

The command loads `engine/.env`, connects once to IB Gateway as
`readonly=True`, and uses data-only client ID `61` by default. Override that
reserved ID only when required with `RALPH_IBKR_CERT_CLIENT_ID` or
`--client-id`; do not use the executor's `10` or NT's `60`. It resolves every
enabled live **and bench** seat through the production NT contract resolver,
then appends one `pass` or `fail` row per seat to
`canonical_contract_certifications`. A shared contract has one comparison
verdict but still receives one row for every enabled seat. Unsupported,
missing, or unqualified contracts are persisted as `fail`, never omitted.

`--json` emits an array of per-seat records with machine-readable `evidence`.
The evidence includes the exact provider, NT bid/ask and per-side timestamps
and age, IBKR bid/ask and snapshot timestamp/age, liquidity class, tick size,
spread and basis in ticks with their per-root tolerances, fixed-delay
classification, snapshot verdict, and `failure_reasons`.

Exit codes: `0` all certifications passed; `1` at least one certification
failed (the evidence identifies it); `2` operational/configuration failure.
`--dry-run` never writes rows.

This is an **observational** health surface. PR #1629 intentionally removed it
from normal entry admission; do not interpret a `fail` certification as an
instruction to block orders or alter risk behavior. Enforcement can only be
re-armed by a separately reviewed policy change.

## 10. Files

| File | Purpose |
|---|---|
| `scripts/ninjatrader-ibkr/Install-RalphIbkrTunnel.ps1` | tunnel install/verify/uninstall/supervise (SYSTEM task) |
| `scripts/ninjatrader-ibkr/Set-RalphIbkrConfig.ps1` | Config.xml apply/verify/rollback |
| `services/nt-webhook/RalphTickHeartbeatExporter.cs` | `ResolveProvider` — instrument-specific stream-owner attribution |
| `scripts/__tests__/test_ibkr_tunnel_contract.py` | hermetic source-contract tests (tunnel) |
| `scripts/__tests__/test_ibkr_config_contract.py` | hermetic source-contract tests (Config.xml) |
| `engine/tests/test_tick_heartbeat_webhook.py` | heartbeat webhook + `ResolveProvider` source-contract tests |

Never commit credentials to any of these files. The tunnel key is generated on the box
under ProgramData; the IB Gateway credentials live only in ralph-live's Docker environment.
