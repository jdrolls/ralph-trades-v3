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

## Recorded view-navigation collector (#1617)

`collect_recorded_copier_view_navigation.py` is the narrow view-only exception
described in `NT_SHARED_CONSOLE.md`. It verifies the supplied fresh native
HWND belongs to the expected NinjaTrader PID, exists, and is visible; the
corresponding UIA element must be a Window with the same PID and
NativeWindowHandle. Its runtime ID is pinned and revalidated. The initial
bounded tree must contain exactly one owned `ApexCopierTab` beneath the unique
selected `TabItem` and its direct Tab parent. It pins that parent to the same
native root and inventories all
bounded `TabItem` children under that parent. An unselected item's unrealized
content is `unclassified`; its label is never used to infer content identity.
Each sibling may be selected only as a view-only probe. The bridge waits up to
two seconds for exactly one owned `ApexCopierTab` under that selected item,
then reclassifies it. If the content is not proven, navigation stops and it
attempts to restore the original view only while recorder, capture, lease,
root, membership, and modal checks remain valid. The report counts inventory,
views proven at any point, and views not successfully inspected. With the
current eight-item inventory, all eight remain diagnostic-only observations;
unrealized or unsupported items are reported as skipped rather than guessed.
The collector does not create tabs, call buttons, scroll, or write account,
instrument, filter, ratio, cross-trade, or armed values. Its result remains
diagnostic-only and incomplete.

Use `--reconcile-only` after an ambiguous selection timeout or dispatch error
when a fresh snapshot is needed before deciding on any later action. This mode
performs exactly one snapshot, requires the same full initial structural proof,
and records the current root/parent and bounded member runtime IDs, selected
member, membership digest, and classification counts. It never selects a tab,
inspects copier fields, restores a prior selection, or treats the snapshot as
acknowledgement of the prior action. The output keeps that prior outcome marked
`unknown_unresolved`; topology and completeness remain false. An unsupported
selected view or snapshot timeout fails closed.

The invocation still requires a fresh preflight of NinjaTrader PID, session,
UTC start ticks, and the exact structurally verified copier root HWND from the
active Administrator console. Resolve that HWND from fresh bounded native
window/tree metadata; `MainWindowHandle` is not a substitute when it points to
an Error dialog or another window. Do not reuse previously recorded identity values. Stage the existing ten-file scoped
collector set plus these two additional reviewed files at their fixed paths:

```
ninjatrader-console\collect_recorded_copier_view_navigation.py
ninjatrader-provisioning\Inspect-RalphCopierViewNavigation.ps1
```

The `-ViewNavigation` preflight switch extends the fixed protected-path
manifest by exactly those two files. Compare all twelve staged source hashes
with the reviewed merged source before invocation. Use the existing pinned
Python 3.12 collector entry point and its numeric process/session/start/HWND
arguments. No script path, shell text, UI target, tab runtime ID, or evidence
path is accepted as a CLI option.

From the staged `ninjatrader-console` directory, after repeating the fresh
identity preflight in the preceding procedure:

```powershell
& $ReviewedPython .\collect_recorded_copier_view_navigation.py `
  --process-id $Nt.Id `
  --session-id $Nt.SessionId `
  --start-ticks $Nt.StartTime.ToUniversalTime().Ticks.ToString() `
  --window-handle $CopierRootHwnd
```

For the one-snapshot reconciliation path, use the same fixed invocation with
`--reconcile-only` appended. Do not run ordinary navigation after an ambiguous
selection until the unresolved state has been reviewed.

Afterward recheck the same PID, session, start ticks, and HWND and confirm the
shared lease is free. Accept only the sanitized recorded-navigation result,
matching lease generation, clean recorder scrub, stopped capture, and verified
artifacts. A timeout, restore failure, custody failure, identity change, or
`NOT_READY` result is a failed attempt.

Before each selection (including restoration), the native bridge verifies the
current process/session/start, native HWND PID ownership/existence/visibility,
matching UIA Window/PID/NativeWindowHandle, the same root and copier-tab parent
runtime IDs, bounded current membership, unique target membership, an enabled
root window, and no same-process modal window. A refusal does not dismiss the modal.
It selects one existing TabItem under the pinned parent through one recorded
`session.action(...)`, then confirms the unique selected runtime identity and
requires selected content to resolve to exactly one owned `ApexCopierTab`.
The membership digest pins stable TabItem runtime IDs only; realized content
classification may change without pretending the inventory changed. Each
native step has a six-second deadline, the whole walk has a 180-second budget,
and the selected parent is limited to 128 tab items.
Each result includes per-capture HMAC tokens for the tab and
actual account/instrument selector values; it emits only fixed exact-match
booleans for `SimRalph-Test`, `SimRalph-147`, and only the reviewed exact
instrument displays `ES 12-26` or `ES DEC26`. Values such as `NG OCT26`,
`ES12-26`, case variants, and near aliases do not match. The filter binding is
not proven in this UI and is therefore emitted as `unknown`; it is never
inferred to be empty. UI titles and tab labels are not emitted or used for
identity or version classification. Schema header tokens are empty when no bounded,
semantically identified header binding is exposed. Every output explicitly
sets `authoritative_topology=false` and `complete=false`.

Any dispatched native-step timeout is a sticky unknown outcome. The collector
may take one fresh bounded snapshot to record the observed selection and
membership, but that observation never acknowledges completion. It never issues
another selection or attempts restoration after a timeout, even if the target
appears selected. A timed-out restoration is also unresolved; it is not retried
or acknowledged from a later visible state. Normal non-timeout errors restore
the original view only while recorder lease, capture, active-session identity,
and RDP/human latch checks still pass. If any of those checks fail, it does not
attempt restoration. Signed evidence retains only visited-tab digests,
per-inventory proven/skipped counts, a fixed failure code, and the restoration
outcome.
Such a result is diagnostic only and cannot establish copier coverage,
authority, or readiness for a route write.

## Recorded known-error inspection

`collect_known_nt_error.py` records one bounded read-only diagnostic using the
same protected computer-use recorder. The `-ErrorInspection` preflight extends
the fixed base source manifest by exactly these three files:

```
inspect_known_nt_error.py
ninjatrader-provisioning\Inspect-RalphKnownNtError.ps1
ninjatrader-console\collect_known_nt_error.py
```

The observer enumerates at most 256 visible top-level windows belonging to the
freshly identified NinjaTrader PID. It retains each candidate even when UI
Automation metadata, modal state, or native owner-chain proof is unavailable.
It recognizes only the two reviewed Apex root titles and `Control Center` as
fixed scope-root candidates. The supplied HWND may itself be the Error window;
that produces an unsupported caller-root status while a separately resolved
unique Apex root is still reported when present. It never treats the supplied
HWND as authority to dismiss or acknowledge a window. The root metadata reports
the two reviewed Apex title forms as fixed `compact` or `spaced` enums.

For exact `Error` titles, the observer reads a bounded UI Automation tree and
reports only fixed classification/availability booleans and ephemeral
per-capture HMAC tokens. The accepted known-message form is the exact
administrators-only order text, optionally followed by the exact `affected
Order: Buy 2 Market` line. It does not emit account names, message text,
window/class identifiers, or child HWNDs. Traversal is limited to 256 nodes
with unique runtime IDs and bounded sibling enumeration. It does not invoke
`OK`, select, focus, scroll, set values, or dismiss windows. The output and recorded result
are always `authoritative=false` and `complete=false`; an unsupported root or
unproven modal remains diagnostic evidence, not a safe acknowledgement.
This observer does not establish acknowledgement eligibility.

The observer itself does not read the recorder signing key. UI tokens use a
fresh random key for that capture; the recorder alone signs the saved artifact.
The existing protected recorder still retains its raw pixels/OCR according to
the current protected retention policy. Those raw records must stay inside that
protected evidence boundary and must not be exported with the sanitized
observer result. This inspection is not permission or implementation for any
button action.

The same fixed collector has an optional numeric `--candidate-window-handle`
mode for one caller-supplied HWND. It accepts only the existing DWORD HWND
range and records the normalized value in the signed target identity. The child
requires a fresh visible same-process native window and matching UI Automation
Window, PID, and HWND identity, then rechecks that identity and its fixed title
and class comparisons after the bounded read. For native caption and UIA name,
it emits only the anchored fixed title form (`compact`, `spaced`, or `none`) and
a closed boundary enum (`end`, `space_dash_space`, `space_open_parenthesis`,
`space`, `other`, or `not_applicable`), plus each string's length. It checks
the dash and parenthesis forms before generic space. It emits no title suffix,
suffix token, or arbitrary match string. It emits whitelisted
class enums (unknown classes only as per-capture HMAC tokens), native/UIA
string lengths and UIA empty status, bounded `ApexCopierTab` and owning TabItem
counts, and exact
text match counts for the two reviewed public Apex titles. Tree results carry
`tree_probe_status`, a closed `tree_failure` enum, and a `tree_counts_scope`:
`complete_tree` means the bounded walk finished; `processed_prefix` means
counts cover only nodes fully processed before the time or node limit; and
`none` means a structural/provider error invalidated the walk and every tree
count is null. Prefix counts cannot establish tree-wide counts or uniqueness.
The tree walk has a 2.5-second budget to leave time for final identity
revalidation. The root's fixed native/UIA identity, title and class metadata
remain available when the tree walk is bounded or unavailable, but are emitted
only after that final revalidation succeeds. It emits no raw
title, UIA name, class name, runtime ID, account, or control text. Candidate
traversal is limited to 256 nodes and rejects repeated runtime IDs. The
result is stored as `known-window-candidate.json` and remains
`authoritative=false`, `complete=false`; it is descriptive evidence only.
For the currently reviewed candidate, supply `--candidate-window-handle
57083020` after obtaining fresh NinjaTrader process/session/start and root HWND
values from the active console. For example:

```powershell
& $ReviewedPython .\collect_known_nt_error.py `
  --process-id $Nt.Id `
  --session-id $Nt.SessionId `
  --start-ticks $Nt.StartTime.ToUniversalTime().Ticks.ToString() `
  --window-handle $Nt.MainWindowHandle `
  --candidate-window-handle 57083020
```

The collector records this as a fresh diagnostic snapshot; it does not make the
candidate a verified application root or authorize any acknowledgement or
interaction.

Candidate failures may record only one of the fixed stages `candidate_native_identity`,
`candidate_uia_identity`, `candidate_title_read`, `candidate_class_read`,
`candidate_tree`, `candidate_tree_text_bound`, `candidate_parent`, or the
shared `initial_identity`, `window_inventory`, `error_inspection`,
`final_identity`, and `output` stages. PowerShell exception text is never
returned or recorded. The Python collector accepts only an exact ASCII stderr
token from this stage set; unknown text, suffixes, whitespace, or non-ASCII
bytes collapse to the generic `child_failure` code.
