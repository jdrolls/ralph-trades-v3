# Timer Smoke-Audit (`scripts/smoke-audit-timers.sh`)

> Issue #882 (split from #867 item 2). Purpose: catch post-cutover systemd-timer
> regressions **at cutover**, not days later — the class that produced #867 (bun
> exit-127), #813 (four ralph-live timers `inactive dead`), and #821
> (`ralph-nightly-batch` disabled/never-fired).

## What it does

For every **enabled** `ralph-*` / `forward-test*` `--user` timer on a box, the tool:

1. **Preflight** — resolves the service's `ExecStart` launcher (`path=`) and asserts
   it is executable; if the argv names a shell wrapper it `bash -n`s it. This
   catches the "wrapper unwired / interpreter missing" class without running any
   business logic. (A wrapper whose *inner* command is missing — e.g. `bun`/`psql`
   not installed — passes preflight because its launcher `/bin/bash` exists, and
   is caught by the exit-status check below instead. The two are complementary.)
2. **Exit-status attestation** — reads the last real run's exit code from the
   `systemctl show -p ExecStart` struct (`status=`/`start_time=`). When that
   in-memory state has been cleared by a `daemon-reload` (which **every git-deploy
   triggers**), it falls back to the **persistent journal** for the last terminal
   run — so a failure can't hide behind a post-deploy `PENDING`.
3. **Liveness** — a timer that is `enabled` but never armed (no next-elapse, no run
   history) is flagged **DEAD** (the #813/#821 class). A timer that is armed but
   simply hasn't reached its first schedule yet is **PENDING** (not a failure).

**Exit 0** = every enabled timer wired + last-run exit 0. **Exit 1** = any failure
(unwired wrapper, non-zero exit, or a dead/unarmed timer), naming each unit.

## Schedule (issue #1421) — this is no longer an operator-invoked command

`ralph-timer-smoke-audit.timer` fires **daily at 12:20 UTC on BOTH boxes**, in the
default non-invasive preflight mode with `--telegram`. It is installed by the
autodeploy user-unit rail from `scripts/systemd/` and carries the manifest row
`ralph-timer-smoke-audit.timer  both  …`.

Until #1421 this audit had **no timer, no cron, and no manifest row** — it ran only
when someone remembered to run it, which is why `ralph-ft-funnel` and
`forward-test-weekly-digest` sat registered-but-disabled on ralph-discovery for
12 days (2026-07-23 → 2026-08-04) with the detector that would have named them
sitting right there in the tree. A detector that only runs on request does not
detect anything.

**The recursion is bounded, not eliminated.** A run cannot observe its own
disablement. That is why the unit is registered on *both* boxes and appears in
*both* `EXPECTED` sets: if the discovery audit goes dark, the live audit names it,
and vice versa. Neither box's silence is self-certifying.

**Alert severity is load-bearing.** The FAIL line is sent at `WARNING`; STARTING
and PASS stay `INFO`. `scripts/notification_policy.py` maps INFO/DIGEST to
`DeliveryAction.BATCH` and there is no batch drain — an INFO alert is written to
`alert_fires` and delivered to nobody. Before #1421 every message including the
`🚨 … FAIL` line was hardcoded INFO, so the one message this tool exists to send
was structurally undeliverable. Regression-guarded by `S11`/`S12` in
`scripts/__tests__/smoke_audit_timers_stub.test.sh`.

**Box resolution.** One unit file serves both boxes, so it passes no box argument.
The script resolves the box from `RALPH_BOX`, then from the installed service
topology (`ralph-engine.service` ⇒ discovery; `ralph-api`/`ralph-dashboard`/
`ralph-nt-webhook` ⇒ live), then from the hostname, and **exits 2 loudly** if it
cannot. Hostname inference alone was not enough: the real hostnames are
`v2202606374065475836` and `vps-20eea485`, matching neither role substring.

## Usage (manual runs still work)

```bash
# non-invasive (default): preflight + attest from history; starts nothing
ssh ralph-live      'cd ~/live/ralph-trades-v3 && bash scripts/smoke-audit-timers.sh live'
ssh ralph-discovery 'cd ~/live/ralph-trades-v3 && bash scripts/smoke-audit-timers.sh discovery'

# --run: additionally FORCE-run the SAFE allowlist fresh and assert exit 0
bash scripts/smoke-audit-timers.sh live --run

# --include-heavy: also force-run HEAVY units (engine pause) ; --telegram: emit summary
```

## Safety model (this runs on a real-money box)

Force-running the wrong unit is dangerous, so the tool uses an **explicit per-box
allowlist** and is fail-safe — anything not proven safe is **never force-run**; it
is attested from its last scheduled fire instead. In particular, on ralph-live:

| Unit | Why never auto-force-run |
|------|--------------------------|
| `ralph-eval-threshold-monitor` | auto-**flattens** live accounts when a profit target is crossed (#336) |
| `ralph-daily-ibkr-backfill`, `ralph-sunday-ibkr-backfill` | IBKR gateway `clientId` contention with the live executor (#813: executor stability > backfill) |
| `ralph-nightly-batch` (discovery) | **pauses + restarts** the discovery engine (#535) — HEAVY, opt-in via `--include-heavy` |

An enabled timer that is in none of the lists is reported **UNCLASSIFIED** and is
never force-run — a new timer must be explicitly added to the allowlist.

Tests: `scripts/__tests__/smoke_audit_timers_stub.test.sh` (stubs `systemctl`,
drives all-green / dead-unarmed / pending / last-run-fail / preflight-fail /
fresh-run-fail / DENY-never-force-run / unclassified / journal-fallback).

## Findings + remediation — 2026-07-04 (first full audit, #882)

### ralph-live — 6 timers DEAD (enabled but never armed; #813/#821 class)
`ralph-canary-live-strategies`, `ralph-db-backup`, `ralph-eval-threshold-monitor`,
`ralph-live-eval`, `ralph-overnight-follower-heartbeat`, `ralph-prop-farm-balance`
were `enabled` but `inactive` (no next-elapse, zero journal history) after the
dora→ralph-live cutover. **Remediated:** `systemctl --user enable --now <timer>`
for all six; the safe five smoke-run exit 0 and `eval-threshold-monitor` verified
a safe no-op on the flat weekend book (`checked=8 skipped_stale=8 passed=0
refused_open=0 errors=0`). ralph-live audit now **PASS**.

### ralph-discovery — 3 failures
- `forward-test-weekly-digest` (was 127): **two** post-cutover gaps —
  (a) dora-hardcoded `BUN_BIN` default (same #867 bug, this sibling was missed) —
  fixed in-repo (`command -v bun` fallback + fail-loud guard); host also carries
  `BUN_BIN` in `.env` from #867. (b) `psqlOnDora` did `ssh ralph-live psql`, which
  fails host-key verification for root@discovery — resolved by setting
  `RALPH_LOCAL_PSQL=1` in discovery's `.env` so the digest uses the local
  `127.0.0.1:5432` DB tunnel + local psql. Now exits 0.
- `ralph-health-check` (was 127): discovery had **no `psql` client** post-split
  (`set -e` + a `psql` command-substitution aborted the script). Installed
  `postgresql-client` (host-local, like #867's bun install). Now exits 0.
- `ralph-firm-score` (status=1): **out of scope** — a scoring-engine SQL type bug
  (`operator does not exist: uuid = text` on `winners.id = ANY(text[])`), not a
  migration/wiring gap. Filed **#907**. (The audit correctly caught it.)

Host-local fixes (bun `.env`, `RALPH_LOCAL_PSQL`, `postgresql-client`) do not
survive a box rebuild — the durable protection is this smoke-audit re-catching any
regression at the next cutover.

## `session_slippage_records` on ralph-live (#882 AC#2)

**Resolved by MIGRATION.** `session_slippage_records` was absent from the (single,
ralph-live) DB, so `refresh_bench.ts` `promote` fail-closed every non-RTH candidate
to `held_rth_only` (with a noisy "unreadable — fail-closed" warning). Applied
`scripts/migrate_2026-06-15_session_slippage_records.sql` (additive, idempotent,
`CREATE TABLE IF NOT EXISTS`, structural self-verify — "11 columns, 4 constraints
verified"). Both boxes share this one DB (discovery reaches it via an SSH tunnel
`-L 5432:5432 ubuntu@ralph-live`), so one apply covers both.

**RTH-only posture is still expected and correct** until the #600 P3 cutover: the
slippage-record **producer does not exist yet** (Gates C/D/E are follow-up PRs), so
the table is empty and every non-RTH seat stays `held_rth_only` — identical
behavior to before, minus the fail-closed warning. The migration only makes the
schema consistent and silences the noise; it does not (and must not, yet) allow any
non-RTH funded deploy. See `engine/src/core/session_deploy_gate.py` and the
migration header for the full sequencing contract.
