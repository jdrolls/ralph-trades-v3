# Attended scoped copier discovery

`collect_scoped_copier_discovery.py` is a recorded, read-only diagnostic for
the selected Apex copier tab. It is intentionally separate from the passive
collector. The operator must be in the reviewed active console with the shared
lease `FREE`; the collector acquires and releases its own reviewed lease
generation. Supply the exact NinjaTrader PID, session, raw process start ticks,
and verified root HWND.

The operator must bring that exact root window and selected copier tab to the
foreground before starting the collector. The collector never changes focus;
it starts the fixed PowerShell child with `CREATE_NO_WINDOW`. The child checks the
same PID/start identity, finds exactly one selected tab whose class is
`ApexCopierTab`, and bounds traversal to its `ScrollViewer` row subtree. It
does not click, invoke, toggle, select, scroll, or change any copier value.
Unknown UI names and values are per-capture HMAC tokens. Class and automation
identifiers are retained only from the fixed structural allowlist; all other
identifiers are null. Only exact public `ON`/`OFF` labels may be emitted as
state; missing or unsupported state remains null.

The signed recording is scoped and explicitly has
`authoritative_topology=false` and `complete=false`. It cannot authorize a
copier write, unlatch an exclusion, or establish that an account is safe to
trade. A post-action identity and recorder-custody check is required before
the evidence is accepted.

## Attended-console procedure

This procedure is read-only and must run in the already active
`NINJATRADER-JDR\Administrator` console session that shows the existing
NinjaTrader Control Center. Do not start a second Windows session, use SSH, or
run it from session 0. Stage the reviewed files under this exact protected
layout, preserving the existing `RalphSharedConsole` lease and evidence root:

```
C:\ProgramData\RalphSharedConsole\passive-collector\scripts\
  inspect_copier_structure.py
  inspect_scoped_copier_discovery.py
  ninjatrader-provisioning\Inspect-RalphCopierStructure.ps1
  ninjatrader-provisioning\Inspect-RalphScopedCopierDiscovery.ps1
  ninjatrader-console\collect_scoped_copier_discovery.py
  ninjatrader-console\collect_copier_structure.py
  ninjatrader-console\Test-RalphPassiveCollector.ps1
  ninjatrader-console\nt_ui_lease.py
  ninjatrader-console\record_computer_use.py
  ninjatrader-console\nt_recovery_drill.py
```

Before running, compare all ten staged files with the reviewed merged source and
retain only their resulting non-secret SHA-256 provenance in the recorder. Do not
fetch code from a raw GitHub URL or put a GitHub credential on Windows. Use this
confirmed absolute Python 3.12 executable; do not substitute `python`, `py`, or
a PATH lookup:

```powershell
$ReviewedPython = 'C:\Users\Administrator\AppData\Local\Programs\Python\Python312\python.exe'
$PythonFile = Get-Item -LiteralPath $ReviewedPython -ErrorAction Stop
if (-not ($PythonFile -is [System.IO.FileInfo]) -or $PythonFile.VersionInfo.ProductVersion -notmatch '^3\.12\.') {
  throw 'reviewed Python 3.12 executable is missing or has the wrong version'
}
```

With the visible copier window still open in that same console, inspect and pin
the exact target identity once. The following read-only PowerShell expression
prints the values to use; if it finds anything other than one NinjaTrader
process with a nonzero main window handle, stop:

```powershell
$NtProcesses = @(Get-Process -Name NinjaTrader -ErrorAction Stop | Where-Object { $_.MainWindowHandle -ne 0 })
if ($NtProcesses.Count -ne 1) { throw 'expected exactly one visible NinjaTrader process' }
$Nt = $NtProcesses[0]
[pscustomobject]@{
  ProcessId = $Nt.Id
  SessionId = $Nt.SessionId
  StartTicks = $Nt.StartTime.ToUniversalTime().Ticks.ToString()
  WindowHandle = $Nt.MainWindowHandle
}
```

`MainWindowHandle` is the root HWND expected by this collector. The native
preflight and PowerShell child independently verify that it belongs to this
PID, and the child rechecks the same native handle before emitting evidence. Do
not substitute a child control handle or a handle copied from another session.

With the exact NinjaTrader root window and the selected Apex copier tab already
foregrounded, run the collector from the exact staged `ninjatrader-console` directory, using
those four values and the pinned absolute Python executable:

```powershell
Set-Location 'C:\ProgramData\RalphSharedConsole\passive-collector\scripts\ninjatrader-console'
& $ReviewedPython .\collect_scoped_copier_discovery.py `
  --process-id $Nt.Id `
  --session-id $Nt.SessionId `
  --start-ticks $Nt.StartTime.ToUniversalTime().Ticks.ToString() `
  --window-handle $Nt.MainWindowHandle
```

The command must produce a recorded scoped-discovery result. Accept it only
when the sanitized result is successful, the signed recorder evidence reports
clean scrub, stopped capture, verified artifacts, and the matching lease
generation, and the retained structure has
`authoritative_topology=false` and `complete=false`. Recheck the NinjaTrader
PID, session, start ticks, and HWND after collection and confirm the lease is
free. A `NOT_READY` result, stale observation, failed custody check, missing
artifact, or any identity change is a failed attempt; preserve only its
sanitized failure code.

The next operations are separate attended changes. The reserved test candidate
is the exact route `SimRalph-test` → `SimRalph-147` on ES. Database preflight
identifies `SimRalph-147` as bench row 168 with two disabled strategies, zero
enabled strategies, zero positions, zero working or historical orders, zero
executions, no prop-farm row, and `tradovate_account_id=0`. Recheck those
allocations and resolve the live ES contract immediately before any later test;
the reservation is invalid if any of those facts changes.

After the read-only evidence has been reviewed, confirm whether the exact
`SimRalph-147` account already exists in the attended NinjaTrader UI. Create it
only if it is absent, using the authorized account-management UI, and never
create a duplicate. Account creation is distinct from copier-route mutation and
must be recorded separately. The route may then be proposed through the
reviewed typed copier capability, using only `SimRalph-test`, `SimRalph-147`, and
the resolved ES contract. It must not be created by editing XML, clicking
copier controls, SCP, or a shell command.

The production desired-state loader currently excludes this source/route, so it
cannot be treated as ordinary production desired state. A reviewed test-only
seam is required before the candidate can be observed or repaired by a typed
test operation. No copier capability grant is issued by this procedure; the
grant remains deferred until the test-only seam, exclusions, risk attestations,
and physical canary plan have been reviewed. Later route mutation and
mirrored-fill proof must be recorded separately from this read-only observation.
