# Deploying `RalphFillsExporter.cs` to nt-windows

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
scripts/nt_addon_loaded_check.sh              # from the Mac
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

Expected values are derived from `services/nt-webhook/RalphFillsExporter.cs` at run time —
bumping `ADDON_VERSION` cannot stale the checker.

## Deploy procedure

**Market-closed window with an explicit approved request.** Jonathan has authorized full agent operation only through the reviewed typed capability boundary; this document does not authorize a shell, SSH, or arbitrary UI command. Restarting NinjaTrader interrupts the Apex Copier, so a typed NinjaTrader lifecycle request still requires exact host/account scope, lease, risk/copy/slippage gates, and durable receipts. The checked-in capability executor is unavailable, and this document is not evidence of a live agent drill. Steps 3 and 4 are GUI-only; NinjaScript has no compile CLI.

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

## Pre-flight before a market-closed window

Cheap to do ahead of time, from ralph-live:

- The `AUTH_TOKEN` literal in the staged file matches prod `RALPH_NT_WEBHOOK_TOKEN` in
  `services/nt-webhook/.env`, or every fill POSTs a 401.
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

`RalphTickHeartbeatExporter.cs` is deployed the same way and is **also drifted** (box 20,410
bytes @ 2026-07-13 vs repo 17,851). This checker does not cover it — `scripts/nt_addon_parity.py`
does (#1534).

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

Reach for the parity check to learn *that* something drifted; reach for this one to learn *which
deploy step* was missed. Both are read-only.
