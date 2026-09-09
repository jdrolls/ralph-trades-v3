# Recorded passive copier collector (#1617)

The collector composes the existing #1631 console recorder with the bounded
passive inspector. It acquires the real shared lease through
`ComputerUseRecorder.session()`, starts `nt_recovery_drill.ScreenshotCapture`, and
uses the broker's `action()` for the fixed inspector and private artifact write.
It never injects input, navigates a copier tab, changes a value, transfers a
session, starts NinjaTrader, or clears a lease latch. An existing HUMAN_OWNED
lease is a refusal, including when `rdp_latched=false`.

## Reviewed installation prerequisites

Deploy only after source review and merge. Preserve the source layout under:

```
C:\ProgramData\RalphSharedConsole\passive-collector\scripts\
  inspect_copier_structure.py
  ninjatrader-provisioning\Inspect-RalphCopierStructure.ps1
  ninjatrader-console\collect_copier_structure.py
  ninjatrader-console\Test-RalphPassiveCollector.ps1
  ninjatrader-console\nt_ui_lease.py
  ninjatrader-console\record_computer_use.py
  ninjatrader-console\nt_recovery_drill.py
```

Compare all seven installed hashes to the reviewed merged commit before use.
The collector records those hashes in its signed evidence; a recorded hash is
provenance evidence, not self-authorization of an unreviewed build. The lease and
recorder copies must match the current reviewed #1631 implementation. They use
the existing shared `RalphSharedConsole` root and lease, not a second lease.

Provision the code directories privately and retain the existing protected root,
lease files, and evidence-HMAC key. The fixed PowerShell preflight reads ACLs and
rejects reparse points, untrusted principals, noncanonical ACLs, or an unprotected
root. Root ownership must remain SYSTEM. Nested evidence/code permissions may
allow only SYSTEM, Administrators, and the executing identity; the collector
never repairs ACLs or provisions missing security material.
The existing evidence key must be a regular 32-byte file.

Use the existing absolute Windows Python 3.12 interpreter with Pillow and the
reviewed pywinrt 3.2.1 projections documented in `NT_SHARED_CONSOLE.md`. Native
Windows OCR operates on captured pixels. Missing OCR/capture support fails closed;
there is no synthetic fallback. No service or scheduled task is added here.

## Invocation from the active console

Independently inspect and pin the target NinjaTrader PID, session, process-start
UTC .NET ticks, and exact visible copier window HWND. Invoke the fixed collector
inside that same active Windows console session with those four numeric values:

```
collect_copier_structure.py --process-id PID --session-id SESSION --start-ticks TICKS --window-handle HWND
```

There is no configurable script, callback, executable, evidence path, lease root,
or UI operation. Before any `LeaseStore.status()` or acquisition, the passive
native preflight verifies that its process and the target occupy the active
console, the executable/start identity matches, and the HWND belongs to that PID.
Only then do the existing console-readiness/RDP probes and shared broker run.
An SSH/session-0 launch fails before touching lease state. Do not invoke
`nt_ui_lease.status` over SSH as an inspection workaround: its safety probes can
persist a takeover latch. The wrapper does not call `recover-ready`.

The inspector receives no raw stdout destination: its existing bounded subprocess
uses a private anonymous pipe. Only validated discovery metadata is written to
`artifacts/<generated-session-id>/copier-structure.json` under the private root.
The recording's HMAC evidence binds that structure digest, exact target, source
hashes, and explicit `passive_authoritative_topology=false`. Raw screenshots/OCR
remain private in the existing recorder's evidence locations. Public stdout
contains only a sanitized verdict, generated session ID and digests.

The broker rechecks safety before retaining the result and runs its heartbeat
throughout the bounded inspection. Takeover, lost capture, child failure, stale
observation, or scrub failure cannot return a successful collector result. The
existing broker finalizes capture and releases only its own lease generation on
both normal and exceptional exits; takeover ownership is preserved. Failed
inspection attempts carry `passive_result=failed`. A `clean` recording verdict
alone is not a recorded diagnostic sample: require the collector's
`verdict=recorded_diagnostic_sample`, its bound structure digest, and the validated
schema-3 sample together. The sample carries `status=diagnostic_sample`,
`traversal_view=control`, `coverage=bounded_prefix`, `sample_limit=128`,
`complete=false` and `authoritative_topology=false`. `truncated` reports whether
the bounded traversal reached a limit; even `truncated=false` does not turn this
sample into complete account topology. Recording evidence retains
`passive_result=diagnostic_sample` and `passive_coverage=bounded_prefix`.

The collector records only a bounded diagnostic prefix of one exposed UIA
Control View subtree. It does
not establish complete topology, deliberate exclusions, correct arming semantics,
writer authority, a simulated mirrored fill, or #1617 completion. Missing or
virtualized controls require further independently reviewed observation, never
input hidden in an inspection flag.

## Local validation

`test_recorded_copier_collector.py` composes the real lease and mandatory recorder
with local OS/capture doubles. It tests native-preflight ordering, refusal of
human ownership, capture-before-inspection, post-inspection and post-save takeover, exception
cleanup, scrub refusal, fixed commands, sanitized output, and HMAC binding.
Windows PowerShell parsing, actual ACLs, native pixels/OCR and exact target
selectors remain target-runtime validation; none was executed during source work.

The combined collector, inspector, recovery-drill and shared-console suite passed
66 tests on Linux. Two existing tests require Windows (`msvcrt` process locking
and junction attributes) and were skipped; this does not establish Windows
runtime readiness.
