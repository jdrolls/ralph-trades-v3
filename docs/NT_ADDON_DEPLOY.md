# Deploying Ralph NinjaTrader AddOns to nt-windows

Issue [#1360](https://github.com/jdrolls/ralph-trades-v3/issues/1360). Drift mechanism: [#1534](https://github.com/jdrolls/ralph-trades-v3/issues/1534).

The NinjaTrader AddOn is the **only** part of the money path that does not deploy through
git. `git pull` reaches ralph-live and ralph-discovery; it does not reach the Windows box.
The AddOn gets there by hand, and the last three hands did it differently — which is how the
box ran a hand-patched fork of `5f46c84` (2026-05-13) for three months while three merged
fixes sat unloaded.

## Why the version string is not proof

The AddOn announces itself with:

```csharp
Log($"Configure complete version={ADDON_VERSION} ...");
// Log() → NinjaTrader.Code.Output.Process(..., PrintTo.OutputTab1)
```

`PrintTo.OutputTab1` is the NT **Output window**. It is never written to
`Documents\NinjaTrader 8\log\*.txt`, so the string is only readable by a human looking at a
GUI tab on that desktop. Worse, `ADDON_VERSION` is bumped by hand: the 2026-08-07 in-place
patch applied #1500 to the live file and never bumped it, so the designed drift signal
reported `v2026-05-13-issue220` while the file was something else entirely.

**Do not treat a version string as deploy evidence.** Run the checker.

## Checking whether the merged AddOn is actually loaded

```bash
scripts/nt_addon_loaded_check.sh              # fills (default)
scripts/nt_addon_loaded_check.sh --addon tick-heartbeat  # heartbeat AddOn (#1977)
NT_ADDON_SSH_JUMP=ralph-live scripts/nt_addon_loaded_check.sh   # from a box with no MagicDNS
scripts/nt_addon_loaded_check.sh --json       # for automation
```

Read-only — it copies, compiles and restarts nothing. Exit `0` loaded, `1` drift, `2` the
probe itself failed (never a silent pass). It asserts three things, one per deploy step:

| | Assertion | Fails when |
|---|---|---|
| A1 | `AddOns\RalphFillsExporter.cs` sha256 == the repo file's | the copy step never ran |
| A2 | `NinjaTrader.Custom.dll` carries the repo `ADDON_VERSION` **and** `FILL_REPLAY_SUPPRESSED`, `FILL_ORDER_UNRESOLVED`, `GRID_EXPORT_DONE` | F5 was never pressed |
| A3 | every running `NinjaTrader` process started **after** that DLL was written | NT was never restarted |

A2 reads string literals straight out of the assembly's UTF-16 user-string heap, so it sees
what was *compiled*, not what is sitting on disk. The checker decodes the DLL from both byte
offsets: ECMA-335 `#US` entries are UTF-16 but can begin at either byte parity in the PE
file, and decoding only from offset zero can falsely report a real marker as absent. A3 exists
because AddOns are instantiated
from the compiled DLL at startup only: on 2026-08-07 the DLL was rebuilt at 18:13 while the
running process had started at 09:10, so even the hand-applied #1500 work was never live.

Expected values are derived from the selected repo source at run time — bumping
`ADDON_VERSION` cannot stale the checker. `--addon tick-heartbeat` checks
`RalphTickHeartbeatExporter.cs`, requires its heartbeat markers in the compiled DLL, and
requires the running NinjaTrader process to have started after both the DLL and the deployed
heartbeat source were written. This prevents an old DLL with a matching version from passing
(#1977). It also checks A4, a boolean-only read of the Windows User
`RALPH_NT_WEBHOOK_TOKEN` configuration using the AddOn's trim/placeholder/control-character
rules, and verifies the NinjaTrader process owner SID matches the probed Windows User SID.
Missing/malformed probe fields or a configuration access error are operational failures;
missing, invalid, or mismatched User configuration is a drift verdict. The fills check keeps its existing lifecycle assertions.

The heartbeat AddOn also writes a nonsecret runtime receipt under the Windows User's
`%LOCALAPPDATA%\Ralph\TickHeartbeat\heartbeat-config-<pid>.json`. It contains only the AddOn
version, NinjaTrader PID/start time, and a boolean `configured` result; it contains no token,
token digest, or database write. A4 reads and type-checks that receipt for each running
NinjaTrader process, so provisioning the User environment after NT starts cannot make an old
process appear configured.

## Deploy procedure

**Market-closed window with an explicit approved request.** Jonathan has authorized full agent operation only through the reviewed typed capability boundary; this document does not authorize a shell, SSH, or arbitrary UI command. Restarting NinjaTrader interrupts the Apex Copier, so a typed NinjaTrader lifecycle request still requires exact host/account scope, lease, risk/copy/slippage gates, and durable receipts. The checked-in capability executor is unavailable, and this document is not evidence of a live agent drill. Compilation and restart use the attended NinjaTrader GUI; NinjaScript has no compile CLI.

1. **Confirm the drift.** `scripts/nt_addon_loaded_check.sh` — note which assertions fail.
2. **Stage** the repo file to `C:\ralph-deploy\RalphFillsExporter.cs` and verify sha256
   against `sha256sum services/nt-webhook/RalphFillsExporter.cs`.
   `scp` to a space-free Windows path works; `scp` into `Documents\NinjaTrader 8\…` does not,
   regardless of quoting.
3. **Back up** the live file to `RalphFillsExporter.cs.bak-YYYYMMDD`.
4. **Copy** `C:\ralph-deploy\RalphFillsExporter.cs` over
   `%USERPROFILE%\Documents\NinjaTrader 8\bin\Custom\AddOns\RalphFillsExporter.cs`.
   **This step is the one that has been missing.** Without it F5 recompiles the stale fork.
5. **NinjaScript Editor → F5.** Fix any compile error *before* restarting — a failed compile
   takes down the whole `NinjaTrader.Custom.dll`, not just this AddOn. The host only has the
   .NET 4.0 `csc.exe` (C# 5), which cannot parse `$"…"` interpolation, so F5 is always the
   first real Roslyn compile of a change.
6. **Restart NinjaTrader.**
7. **Verify:** `scripts/nt_addon_loaded_check.sh` must exit `0`.

Rollback: copy the `.bak-YYYYMMDD` file back, F5, restart.

### Heartbeat exporter (#1977)

The separate [scoped automated heartbeat maintenance path](NT_HEARTBEAT_AUTOMATED_DEPLOY.md) adds an on-demand, owner-signed executor with recording, lease, risk, and runtime receipts. It is disabled until explicitly provisioned and approved; it does not enable the generic lifecycle executor or constitute a live Windows drill.

The heartbeat exporter uses the same closed-market, attended procedure, with
`RalphTickHeartbeatExporter.cs` as the selected file. Before replacing the old source,
preserve its working credential in the **same Windows user's** User environment. The
following snippet is for the attended Administrator console; it prints no credential:

```powershell
$oldPath = Join-Path $env:USERPROFILE 'Documents\NinjaTrader 8\bin\Custom\AddOns\RalphTickHeartbeatExporter.cs'
$oldSource = [IO.File]::ReadAllText($oldPath)
$match = [regex]::Match($oldSource, 'private const string AUTH_TOKEN\s*=\s*"([^"]+)"')
if (-not $match.Success -or $match.Groups[1].Value -notmatch '^[0-9a-fA-F]{64}$') {
    throw 'Existing heartbeat credential cannot be migrated; obtain approved local provisioning.'
}
[Environment]::SetEnvironmentVariable('RALPH_NT_WEBHOOK_TOKEN', $match.Groups[1].Value, 'User')
if ([Environment]::GetEnvironmentVariable('RALPH_NT_WEBHOOK_TOKEN', 'User') -cne $match.Groups[1].Value) {
    throw 'User credential provisioning verification failed.'
}
Remove-Variable oldSource, match
```

Back up the old source, copy the unmodified merged source from
`C:\ralph-deploy\RalphTickHeartbeatExporter.cs`, compare its SHA-256 against the merged
repo source, F5 compile successfully, then restart NinjaTrader. Do not alter the fills
exporter. The credential remains outside git and outside the compiled assembly.

After restart, run all three read-only receipts:

```bash
scripts/nt_addon_parity.py --json
scripts/nt_addon_loaded_check.sh --addon tick-heartbeat --json
scripts/nt_addon_loaded_check.sh --addon fills --json
```

Each must exit `0`. Source/assembly/process parity alone does not prove authentication or
feed health: also require fresh `nt_marketdata` / `IBKR` QM heartbeat receipts, advancing
`last_tick_utc` when Last trades occur, and no fleet-burst `telemetry_capacity` drops in an
open-market sample. Do not close #1977 before these live receipts. If authentication fails,
restore the old source from its backup, F5 compile, restart, and verify the old telemetry
resumes; retain the failed deployment evidence.

## Pre-flight before a market-closed window

Cheap to do ahead of time, from ralph-live:

- For the fills exporter, verify its locally provisioned authentication matches the webhook configuration without printing either value.
- For the heartbeat exporter on `nt-windows`, the NinjaTrader Windows User environment contains
  `RALPH_NT_WEBHOOK_TOKEN` with the approved value before F5/restart. The heartbeat AddOn
  fails closed when that User-scoped setting is absent; never paste a production token into
  the checked-in source or print it during staging.
- Webhook and snapshot endpoints resolve to ralph-live / `100.92.182.40`; the retired dora
  box `100.82.174.29` appears nowhere.
- Braces and parens balance.

## Behaviour changes to expect

- **Grid CSV export target moves** from `C:\backtests` to `%USERPROFILE%\Documents\backtests`
  (#281). `Documents\backtests` is the Syncthing-watched folder, so
  [the NT CSV bridge](NT_CSV_BRIDGE.md) keeps working — but the `CopyDailyNTGridCsv`
  scheduled task becomes redundant, and the CLAUDE.md line naming `C:\backtests` the
  auto-export target goes stale (gotcha #80).
- **NT Output gains `FILL_ORDER_UNRESOLVED` / `FILL_REPLAY_SUPPRESSED` lines** on any
  Rithmic reconnect that replays fills. That is the #1354 guard working.

Confirm after the next reconnect-with-fills:

```sql
-- on ralph-live; must stay 0
SELECT count(*) FROM nt_executions
 WHERE nt_time::date = CURRENT_DATE AND coalesce(order_id,'') = '';
```

and that `Documents\NinjaTrader 8\outputs\RalphFills-<date>.csv` carries each fill once.

## Reaching the box

`nt-windows` (`100.70.48.95`, user `Administrator`, PowerShell 5.1) is reachable from the Mac
and from ralph-live. Verify the target before any write: `ssh -G nt-windows | grep -iE '^hostname|^user '`.

From a host with no Tailscale MagicDNS, nest through ralph-live and send base64 UTF-16LE
PowerShell — nested quoting is mangled otherwise:

```bash
B64=$(iconv -f UTF-8 -t UTF-16LE < script.ps1 | base64 | tr -d '\n')
ssh ralph-live "ssh nt-windows 'powershell -NoProfile -EncodedCommand $B64'"
```

`RalphTickHeartbeatExporter.cs` is deployed the same way. Use
`scripts/nt_addon_loaded_check.sh --addon tick-heartbeat` to verify source hash, compiled
version/markers, and process freshness. The heartbeat source must retain the host's approved
credential provisioning; do not substitute or print credentials while staging it. The AddOn
reads the token from the Windows User environment, so the checked-in source and deployed
source can remain byte-for-byte identical while the runtime credential stays host-local.

## The scheduled sibling — `nt_addon_parity.py` (#1534)

This checker is **on-demand and single-file**: you run it at each deploy step, and it answers
"is the merged `RalphFillsExporter` actually *loaded* in the running process?" across all three
deploy steps. It does not run on a schedule, so it cannot notice drift that appears between
deploys.

`scripts/nt_addon_parity.py` is the **scheduled and multi-file** half, running daily on ralph-live
at 11:30 UTC via `ralph-nt-addon-parity.timer`. It hashes **every** `AddOns\*.cs` against
`services/nt-webhook/*.cs` at `origin/main` and alerts at WARNING through `scripts/notify.sh`,
naming each drifted file and its deployed `ADDON_VERSION`. It is source-parity only — it does not
read the compiled DLL or the running process, which is what A2/A3 above are for.

`UNDEPLOYED_BY_DESIGN` in the checker lists repo-tracked AddOns that are intentionally not on the
box. Today that is `RalphCopierNativeObserver.cs`, the #1617 review candidate. Their absence prints
`SKIP: ... undeployed_by_design` instead of `missing_on_box` (#2156). The exemption covers absence
only. If such a file does land on the box, it is compared and its drift reports like any other.
Remove the entry when the file is deployed.

Reach for the parity check to learn *that* something drifted; reach for this one to learn *which
deploy step* was missed. Both are read-only.

## Heartbeat coverage guard — `nt_heartbeat_coverage.py` (#2156)

`ralph-nt-heartbeat-coverage.timer` runs on ralph-live Mon–Fri at 10:30 UTC (before the
earliest 11:00 UTC entry) and 16:00 UTC. For every root of an enabled `live_strategies` row
it resolves the executor's NT contract through `_instrument_for_nt`, then checks
`nt_latest_tick_heartbeats`. It pages one WARNING per root and class per UTC day:

| Class | Meaning | Remedy |
|---|---|---|
| `frozen` | the resolved contract's row exists but `last_tick_utc` is older than 5 min (`--stale-minutes`) | disconnect and reconnect IBKR in NinjaTrader; if still frozen, restart NT |
| `roll_mismatch` | rows exist only for other months of the root; the AddOn and executor disagree on the roll | check the heartbeat exporter's front-contract resolution (#2154) and hook the executor's contract |
| `missing_root` | no row for the root at all | the heartbeat exporter is not subscribed to the root; see the Heartbeat exporter section above |
| `clock_skew` | the resolved contract's only rows have `last_tick_utc` more than 2 min in the future, so liveness is unknown | check the nt-windows clock/NTP sync; future rows never count as fresh |
| `unmapped` | an enabled row maps to no traded instrument (blank `instrument_id`, or a fractional `contract_size` the executor rounds to zero micros) and no other row covers its root | fix or disable the `live_strategies` row; the executor skips it too |

The heartbeat AddOn (`v2026-10-09-tracked-roots`) consumes the same target set through the
webhook's read-only, bearer-authenticated `GET :8900/tracked_roots`. The endpoint reuses this
guard's `_TARGETS_SQL` and `resolve_coverage`, so both answer the same question. The AddOn fetches
it at startup and every 15 min (1 min after a failure), on a background task with a 5 s timeout.
It unions those roots with `SEED_ROOTS`, resolves each front through NT's rollover table, and also
hooks the executor's exact contract. A failed or invalid fetch keeps the last-known set and never
removes a hook. A newly enabled root therefore heartbeats within about 15 min with no F5. The
endpoint answers 503 rather than return a partial list. It needs the webhook's Python to import
`engine/` (the engine venv), and it returns 503 `tracked_roots_failed` when it cannot.

`contract_size` follows the executor's `float(contract_size or 1.0)`, so `NULL` and `0` both mean one full-size contract.
Every enabled root appears in the output: mapped roots get a contract class, and the rest are reported `unmapped`.

Roots whose market is closed now, or was closed within the staleness window, are skipped
(`cme_globex_open` plus the CBOT grain segments). Exit codes: 0 ok, 1 findings, 2 the check
could not evaluate (the wrapper pages that too; it also treats an exit 0/1 without the matching `SUMMARY:` line as a failure). The only DB write is the `alert_fires` audit row the `notify()` chokepoint appends (#1310); the checker's own reads run in a READ ONLY transaction. Read-only dry run on ralph-live:
`../engine/.venv/bin/python3 nt_heartbeat_coverage.py --dry-run --state-file /tmp/cov.json`.
