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

The PowerShell bridge no longer treats the UIA `Name` as identity. It validates
the supplied live HWND against native window existence, visibility, PID, and
UIA Window, PID, NativeWindowHandle, enabled state, and a freshly repeated
runtime ID. Before invoking the AddOn's read-only menu item, it performs two
bounded read-only proofs of one selected `ApexCopierTab`, its direct Tab parent,
unique selected TabItem, and complete stable sibling membership. It refuses if
that structure changes. The AddOn then independently binds the requested HWND
to exactly one typed Apex window in `Application.Current.Windows`, checks the
native PID/session/visibility, and requires the selected tree to remain stable.
Neither the PowerShell output nor the AddOn response includes window titles,
tab labels, account names, instrument labels, filter text, control text,
exception text, or runtime identifiers.

The AddOn's public WPF binder has no compile-time Apex reference. It compares
the observed public `Window`/`DependencyObject` runtime full names and assembly
identity against the pinned `Apex.Phoenix.NT8` assembly, loaded module MVID
`b136c905-d8b2-4f13-8fcd-ffbf3bb8e66a`, and SHA-256
`21be78bad0a98aa8622db2f3cf0454bd779ec16bf6cb9a9af58d91bc74ba0a47`. Runtime
type identity uses public `GetType()` metadata only; no private fields, method
reflection, or dynamic invocation is used. This avoids requiring the
NinjaTrader.Custom project to add an Apex assembly reference.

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

## Scoped hot-compile gate and owner grant template

NinjaTrader documents that AddOn changes take effect immediately after a
NinjaScript Editor compile without restarting the platform. It also documents
that `OnWindowCreated()` runs for a recompile, and that `TabControl.AddNTTabPage`
is the public helper for registering an `NTTabPage`. See the official
[AddOn Development Overview](https://ninjatrader.com/support/helpGuides/nt8/addon_development_overview.htm),
[OnWindowCreated](https://static.ninjatrader.com/support/helpGuides/nt8/onwindowcreated.htm), and
[TabControl](https://ninjatrader.com/support/helpGuides/nt8/tabcontrol.htm) pages.
This observer does not create a tab and uses no restart. Compile can reload
other NinjaScript components, so a compile must be separately owner-granted,
market-closed, flat, and recorded. The current typed capability enum does not
include a NinjaScript compile operation; this template is a specification for
a separately reviewed capability and is not currently consumable.

The one-use grant must bind exact source and reference baselines, active host
identity, full account-wide risk preconditions, and recorder ownership. The
owner service must canonicalize and HMAC-sign actual values; angle-bracket
fields below are mandatory values to obtain, never accepted literal values.

```json
{
  "version": 1,
  "operation": "ninjatrader_addon_compile",
  "host": "nt-windows",
  "owner_id": "<canonical owner id>",
  "incident_id": "<canonical issue 1617 incident>",
  "proposal_idempotency_key": "<single-use proposal key>",
  "step_idempotency_key": "<single-use compile step key>",
  "expires_at": "<UTC timestamp no more than five minutes after issue>",
  "target": {
    "addon_name": "RalphCopierNativeObserver",
    "source_path": "services/nt-webhook/RalphCopierNativeObserver.cs",
    "source_sha256": "<64 lowercase hex from reviewed commit>",
    "staged_addon_path": "C:\\Users\\Administrator\\Documents\\NinjaTrader 8\\bin\\Custom\\AddOns\\RalphCopierNativeObserver.cs",
    "staged_addon_sha256": "<must equal approved source SHA-256>",
    "protected_provenance_copy": "C:\\ProgramData\\RalphSharedConsole\\passive-collector\\addons\\RalphCopierNativeObserver.cs",
    "current_custom_project_sha256": "ec176be2d1525b426ab08d586014c8db3d62851724acad7039a65768d9e94c54",
    "current_custom_assembly_sha256": "<fresh precompile installed NinjaTrader.Custom.dll SHA-256>",
    "apex_reference_sha256": "21be78bad0a98aa8622db2f3cf0454bd779ec16bf6cb9a9af58d91bc74ba0a47",
    "apex_reference_mvid": "b136c905-d8b2-4f13-8fcd-ffbf3bb8e66a"
  },
  "runtime_binding": {
    "process_id": "<fresh NinjaTrader PID>",
    "session_id": "<fresh interactive session id>",
    "process_start_ticks": "<fresh UTC process start ticks>",
    "copier_root_hwnd": "<fresh native HWND verified to exact ApexCopierWindow>"
  },
  "required_preconditions": {
    "market_closed": true,
    "all_native_accounts_flat": true,
    "all_native_working_orders_clear": true,
    "broker_working_orders_clear": true,
    "copier_master_and_all_followers_flat": true,
    "copier_working_orders_clear": true,
    "recorder_required": true,
    "lease_owner": "copier-native-observation",
    "lease_generation": "<active generation>"
  },
  "precondition_evidence": {
    "evidence_id": "<fresh independent all-account flat/order/market snapshot>",
    "evidence_sha256": "<64 lowercase hex>",
    "observed_at": "<UTC timestamp within evidence freshness bound>"
  },
  "postconditions": {
    "compiled_custom_assembly_sha256": "<captured after compile>",
    "addon_loaded_provenance": "<signed compile receipt plus exact unique menu/addon binding>",
    "recorder_capture_stopped_clean": true,
    "account_positions_and_working_orders_unchanged": true
  },
  "signature": "<owner-service HMAC over canonical grant>"
}
```

The typed workflow must separate `stage_fixed_addon_source` from
`ninjatrader_addon_compile`, each with its own one-use step key and receipt.
Staging is limited to the two exact paths and approved source hash; it cannot
replace or enumerate other NinjaScript files. Compilation is limited to the
identified NinjaScript Editor session and fixed `NinjaTrader.Custom` project.
The source SHA-256, installed project SHA-256, and currently loaded assembly
SHA-256 must be rechecked at admission; no project-reference diff is authorized
by this grant. The Apex assembly identity and MVID above are a read-time runtime
binding, not permission to modify or replace the vendor assembly.

After compile, establish loaded provenance without restarting NinjaTrader:
revalidate the same PID/session/start, record the postcompile
`NinjaTrader.Custom.dll` hash, prove exactly one enabled fixed menu item from
the candidate AddOn in the same process, then run the separately approved
recorded observer. The response nonce, exact root HWND, lease generation, and
postcompile assembly hash must match the signed compile receipt. If the menu or
response is missing/duplicated or source/assembly identity differs, retain
`unknown` and stop. NinjaTrader's docs state changes are reflected on Editor
compile; `OnWindowCreated()` also runs on recompile, so the unique menu check
guards against stale or duplicated AddOn registration.

The grant is refused if either source hash differs, the current project or
loaded NinjaTrader.Custom assembly changes after approval, any account has a
position or working order, market-open status is uncertain, the recorder/lease
is not active, the runtime PID/session/start/HWND changes, or loaded AddOn
provenance cannot be tied to the approved source. An entered compile with an
unknown result is sticky unknown; no blind retry or platform restart follows.
The post-compile loaded proof is a separate recorded read and does not set
`authoritative_topology` or `complete`.

For a future reviewed stage, copy the AddOn source byte-for-byte to
`C:\ProgramData\RalphSharedConsole\passive-collector\addons\RalphCopierNativeObserver.cs`
and create the protected `C:\ProgramData\RalphSharedConsole\native-observer`
directory with the same restricted ACL as the recorder root. This note is not
deployment authorization. Do not run the collector until the AddOn has been
compiled, loaded, and independently reviewed through the documented market-
closed typed lifecycle process.
