# Responder plane activation contract (#1614)

This document freezes the acceptance gates for the production rollout of the
monitoring-only Ralph responder, DoraX failover, and deterministic containment
plane. The implementation worker must not edit this file.

> **Amendment (#2121, 2026-10-08):** Buzz is retired and its responder intake
> code was removed. Criteria 3, 4, and 7 below are amended inline: identities
> are 64-hex public keys held in the host control env, Buzz kind-9 intake no
> longer exists, and the host-local kill-switch file is the **sole** pause
> source for model remediation (fail-closed: anything but exactly `resume`
> pauses). The historical Buzz intake migration remains applied; revoking its
> grants is out of scope for #2121.

## Ideal state criteria

1. Live `ralph-live` and `ralph-discovery` checkouts independently equal the
   reviewed GitHub `main` SHA and remain free of tracked drift.
2. Every responder migration is owner-applied only after the command echoes
   `current_database()`, `current_setting('port')`, and `current_user` from the
   authoritative production database.
3. Ralph Responder and DoraX use distinct owner-only credentials and exact
   canonical 64-hex public keys; only responder-authored, mention-gated events in
   the original alert thread may enter the DoraX failover path.
4. ~~A trusted kind-9 alert with an exact durable `alert_fires` correlation creates
   one monitoring incident; an untrusted author creates none.~~ Retired with Buzz
   intake (#2121).
5. One unexpired monitoring lease exists at most, exact expiry permits DoraX
   takeover, and completed destructive-action identities remain denied.
6. An overdue critical incident during provider unavailability reaches the
   deterministic affected-scope containment path without a model call.
7. The host-local kill-switch file (`RALPH_RESPONDER_HOST_KILL_SWITCH`) is the
   sole pause source; it stops model remediation while preserving evidence,
   deterministic containment, and escalation. (The owner-signed Buzz pause was
   removed in #2121.)
8. All responder and DoraX outputs remain monitoring-only: no unauthorized
   non-monitoring attempt or consequential action is possible.
9. Any new production execution surface fails closed, is installed on its named
   target host, and passes ExecPathGate with host-named evidence.
10. Intended and staged file lists are exactly equal; unrelated behavior and
    secrets remain untouched.

## Test strategy

- Run the focused incident suites and the complete `scripts/__tests__/test_incident_*.py`
  regression suite.
- Run shell/unit deployability harnesses, manifest checks, migration checks, and
  the autodeploy stub harness for any changed execution surface.
- Run `python3 -m compileall -q scripts/incident_*.py` and `git diff --check`.
- Run `bun "${HOME}/.claude/PAI/Tools/ExecPathGate.ts" check --issue 1614` and
  satisfy every triggered surface with target-host evidence or an explicit hold.
- Before live DDL, echo the production DB identity and verify every referenced
  table/column/constraint read-only; apply only additive reviewed migrations.
- Exercise a real trusted and untrusted kind-9 event, exact lease-expiry takeover,
  provider-outage containment, both kill switches, service state, deployed SHAs,
  and zero non-monitoring database rows.

