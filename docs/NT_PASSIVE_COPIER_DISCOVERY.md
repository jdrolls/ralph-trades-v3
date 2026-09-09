# Passive copier UI discovery (#1617)

`inspect_copier_structure.py` launches only the adjacent reviewed
`ninjatrader-provisioning/Inspect-RalphCopierStructure.ps1` through the fixed
Windows PowerShell executable. It reads UIA structure; it never invokes, toggles,
selects, scrolls, focuses, clicks, changes values, launches NinjaTrader, or writes
copier configuration. It does not use the provisioning account enumerator.

Run the Python supervisor in the attended Windows interactive session. Supply an
independently inspected exact NinjaTrader PID, Windows session ID, process start
UTC .NET ticks, and the exact copier window HWND. The inspector checks the
supervisor's session, NinjaTrader identity before and after traversal, root window
identity, and PID ownership of every discovered node. It has no first-process,
desktop-root, foreground-window or alternate-window fallback. A background SSH
session is not an acceptable way to run it. Existing custody/attendance and
reservation rules remain prerequisites for any future attended use.

The fixed child has an eight-second traversal limit, depth 16, a prefix of at most 128 nodes,
and at most 32 supported patterns per node. The Python parent kills and reaps the
child after twelve seconds or output over 256 KiB. Blocking UIA reads are bounded
by that parent deadline; do not invoke the PowerShell child directly. Missing,
foreign, repeated, invalid or timed-out structures fail without emitting
exception-time partial evidence. Reaching the sample node/depth boundary ends
the selected prefix and sets `truncated: true`; omitted nodes remain unknown. No child process is detached.

Machine-readable output must be consumed through a private pipe by the evidence
collector and, if retained, stored under that collector's existing private ACL.
Terminal output is refused. There is no raw UI text artifact: password metadata
is omitted; unknown names become HMAC tokens using a new random key for each
capture, which is never emitted. Safe identifier-shaped AutomationId and
ClassName values are retained as bounded selector metadata; arbitrary values are
omitted. Only fixed public labels
(`Apex Copier`, `Apex Trade Copier`, `Control Center`, `ON`, `OFF`) remain readable.
Text/value patterns are not queried. Name tokens cannot identify accounts or be
used as selectors across captures; subsequent selector verification must
correlate structural/pattern evidence with an attended view. Bounds are finite
screen-correlation hints only; null bounds represent offscreen or empty controls
and are never click authorization. No credentials, account names,
window titles from other applications, or screenshots are collected here.

A successful diagnostic sample uses schema version 3, `status: diagnostic_sample`,
`traversal_view: control`, `coverage: bounded_prefix`, `sample_limit: 128`,
`complete: false`, and `authoritative_topology: false`. It is only a bounded
breadth-first control-view prefix from the exact HWND. Even if `truncated` is
false, it does not claim complete account topology. It does not establish that every copier tab/follower is exposed,
that a hidden virtualized row is absent, that a TogglePattern represents copier
arming, or that exclusions were intentionally OFF. Other windows require separate
exact-HWND inspections. Actual Apex selectors and control behavior are unverified.
This source neither signs copier topology receipts nor grants writer authority.

Local validation:

```
python3 -m pytest scripts/__tests__/test_inspect_copier_structure.py -q
```

Tests exercise command construction, identity/completeness rejection, structural
and privacy bounds, passive UIA method checks, and real local subprocess timeout
and oversized-output termination. They do not execute Windows UIA. Windows
PowerShell parsing and a reviewed attended discovery run remain runtime checks
before treating this inspector as verified on the target host.
