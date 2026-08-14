# Issue #1615 — shared NinjaTrader console

## Ideal State Criteria

- ISC-1: A direct RustDesk drill from macOS and iPhone reaches the existing Windows console session and keeps NinjaTrader visible without creating a second session.
- ISC-2: A forced-relay RustDesk drill succeeds through the self-hosted Tailscale-only hbbs/hbbr pair when direct connectivity is disabled.
- ISC-3: One fail-closed UI lease exposes only FREE, AGENT_OWNED, and HUMAN_OWNED; fresh human keyboard/mouse input preempts and pauses agent UI automation.
- ISC-4: Any RDP session suspends Computer Use, and only an explicit console-readiness probe can clear suspension after RDP disconnects.
- ISC-5: AC/DC display sleep, system sleep, hibernate, and automatic reboot are disabled; responder authority still denies Windows reboot.
- ISC-6: Money-path Computer Use recording is mandatory, retained at least 90 days, and fails closed when secret-scrubbing checks cannot prove clean evidence.
- ISC-7: Intended files equal actual files, focused tests pass, and unrelated money-path behavior is unchanged.

## Intended Files

- scripts/ninjatrader-console/Install-RalphSharedConsole.ps1
- scripts/ninjatrader-console/Install-RalphRustDeskRelay.sh
- scripts/ninjatrader-console/nt_ui_lease.py
- scripts/ninjatrader-console/record_computer_use.py
- scripts/__tests__/test_nt_shared_console.py
- scripts/__tests__/nt_shared_console_stub_harness.sh
- docs/NT_SHARED_CONSOLE.md

## Test Strategy

- `python3 -m pytest -q scripts/__tests__/test_nt_shared_console.py`
- `bash scripts/__tests__/nt_shared_console_stub_harness.sh`
- `python3 -m py_compile scripts/ninjatrader-console/nt_ui_lease.py scripts/ninjatrader-console/record_computer_use.py`
- `bun "$HOME/.claude/PAI/Tools/ExecPathGate.ts" check --issue 1615`
- Run installer dry-runs with external commands stubbed, then run target-host install/probes on `ralph-live` and `ninjatrader-jdr` only after code review.
- Execute and record direct/forced-relay, human-input, RDP recovery, and recording-scrub drills; do not claim an iPhone GUI run without actual iPhone evidence.

## Decisions

- RustDesk OSS is pinned to client 1.4.9 and server 1.1.16 with published SHA-256 digests; relay binds to the Tailscale address and does not expose a public listener.
- Existing responder reboot denial is reused; this slice must not add a reboot-capable adapter.
- Gate-first: this file is read-only for the Forge producer.
