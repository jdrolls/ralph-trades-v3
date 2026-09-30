# Issue #1617 native read-only observer candidate

This is unactivated source preparation for a reviewed, request-gated NinjaTrader
AddOn. It does not grant copier write authority, establish authoritative
topology, or set `complete=true`. It must not be deployed until the Windows
NinjaScript compile and lifecycle request have their separate review and
approval.

The AddOn registers one fixed Control Center Tools menu item. It takes no
snapshot at startup. The recorded collector creates a fresh nonce-bound request
only after the existing Computer Use recorder has acquired its lease and live
capture, then invokes only the AddOn menu's fixed AutomationId through one
`session.action`. The AddOn checks the process/session/start ticks, root HWND,
request nonce, current lease owner/generation, and fixed Apex assembly SHA-256
before reading. Its UI-thread walk has a 750 ms budget. It emits fixed counts
and booleans only; account names, instrument labels, filter text, control text,
exception text, and arbitrary UI strings never leave the process.

The PowerShell bridge also requires the UI Automation root `Name` to equal one
exact reviewed literal. That runtime binding has not been verified against the
current window, so the bridge currently returns only the fixed
`native_observer_root_binding_unverified` classification and does not invoke the
menu. Do not broaden the comparison or deploy this candidate until the binding
is established from sanitized, independently reviewed evidence.

The visitor examines every `Application.Current.Windows` member and every
`TabControl.Items` item on an exact `ApexCopierWindow`, including unselected
tab content when present in the WPF logical/visual tree. Absence of
`SimRalph-Test` is a candidate only when every exact copier tab exposes one
account selector and one instrument selector and two complete passes retain
the same object inventory and no target master. If the target exists, the
candidate additionally requires the selected tab, exact `ES 12-26`, empty
filter, no virtualization panel, exact sibling row groups, one-to-one equality
between row labels and connected `Account.All` display names excluding the
master, and the reserved follower at ratio 1, cross OFF, copy OFF. Any unknown
control, duplicate, unsupported row, source-set mismatch, or unstable snapshot
fails closed.

The AddOn startup menu search and snapshot walks have separate fixed monotonic
time and node/queue bounds; traversal failures fail closed. The Python parser
accepts an exact response schema and nonce, enforces all bounds, and rejects raw extra
fields or any attempt to set topology authority or completeness. The recorder
stores the sanitized response using the existing
mandatory capture, scrub, lease, artifact, and HMAC custody path. The current
source has not been compiled against NinjaTrader's Windows-only AddOn project;
offline Python tests do not substitute for that compile or any lifecycle gate.

For a future reviewed stage, copy the AddOn source byte-for-byte to
`C:\ProgramData\RalphSharedConsole\passive-collector\addons\RalphCopierNativeObserver.cs`
and create the protected `C:\ProgramData\RalphSharedConsole\native-observer`
directory with the same restricted ACL as the recorder root. This note is not
deployment authorization. Do not run the collector until the AddOn has been
compiled, loaded, and independently reviewed through the documented market-
closed typed lifecycle process.
