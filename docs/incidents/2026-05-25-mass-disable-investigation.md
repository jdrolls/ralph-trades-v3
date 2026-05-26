# 2026-05-25 13:34:05 UTC — live_strategies mass-disable investigation

**Issue:** [#375](https://github.com/jdrolls/ralph-trades-v3/issues/375)
**Impact:** ~24 hours of zero strategy coverage on prop sim leaders + bench (Sunday Globex through Monday market-open recovery ~13:13 UTC).
**Status:** Root cause identified (manual operator UPDATE, evidence below). Code-side scripts EXONERATED. Two hardening surfaces added: server-side audit trail + canary alert.

---

## What the DB shows

```sql
SELECT COUNT(*), is_enabled, role
  FROM live_strategies
 WHERE updated_at = '2026-05-25 13:34:05.388754'
 GROUP BY is_enabled, role;
--  count | is_enabled | role
-- -------+------------+------
--     37 | f          | bench
--      6 | f          | live
```

43 rows flipped to `is_enabled=false` in a single transaction (shared microsecond timestamp). Spanning BOTH `role='live'` and `role='bench'` proves the UPDATE had **no role filter and no sim_account_id filter** — it was a wholesale wipe.

(Issue title says 48; reconciling, the actual single-tx count is 43. The remaining 5 may have been re-touched by subsequent ON CONFLICT updates that landed during Monday recovery, or were already-disabled rows touched by the same tx that issue's count grouped together.)

---

## Scripts ruled out

| Script | Verdict | Evidence |
|---|---|---|
| `scripts/refresh_bench.ts` (PR #379 baseline) | EXONERATED | `enrollFirm()` lines 1247-1362 has no `UPDATE live_strategies SET is_enabled=false` pre-step. Uses INSERT ... ON CONFLICT (winner_id, sim_account_id) DO UPDATE per-row — re-enables rather than disables. No wholesale wipe path. |
| `scripts/bulk_refresh_winners.py` | EXONERATED | Only SELECTs from live_strategies (lines 527, 635); no UPDATE statements. |
| `scripts/weekend_winner_refresh.sh` | EXONERATED | grep for `live_strategies|is_enabled|UPDATE` returns zero matches. |
| `scripts/live-trading-check.sh` | EXONERATED | Only SELECTs (lines 288, 298, 302, 351, 361, 448, 600); no UPDATEs. |
| `scripts/mark_eval_passed.py` | EXONERATED | Disables per-strategy in a loop, scoped to a single account_id. Not invoked on Sunday (no `mark_eval_passed_starting` log line in window). |
| `scripts/update_prop_farm_balances.py` (ralph-prop-farm-balance.service) | EXONERATED | Ran at 13:30:01 (logged), completed at 13:30:30 with "0 updated, 0 blown, 0 refused-open, 6 skipped, 0 errors". Disable cascade only fires on auto-blown — none did. |
| `engine/src/jobs/eval_threshold_monitor.py` (ralph-eval-threshold-monitor) | EXONERATED | Ran at 13:30:15 and 13:35:36 — neither at 13:34:05. Both logged `passed=0`, so `handle_eval_pass()` (the per-strategy disable path) never fired. |
| `engine/src/live/risk.py` (executor's per-strategy auto-disable) | EXONERATED | Logged exactly ONE `strategy_disabled` event at 13:31:15 for `strategy_id=138` (PL ORB cliff, expected). The 13:34:05 mass-update produced ZERO `strategy_disabled` log lines because it bypassed Python code entirely (raw SQL). |
| `api/src/routes/live.ts` `/api/live/strategies/:id/disable` | UNLIKELY | Only disables one row at a time. Would require 43 sequential HTTP calls in one second — physically possible but no API access log evidence. |

---

## What the journal shows

The executor logs the symptom but NOT the cause (no `src.live.executor` event corresponds to the SQL UPDATE; the hot-reload loop detected the change 38s later):

```
May 25 13:33:37  executor_heartbeat: strategies=49 loop_age=9s
May 25 13:34:03  signal_bar_dedup_skip: strategy_id=85 ...
May 25 13:34:05  [SILENT — mass UPDATE landed; no executor log line]
May 25 13:34:15  executor_heartbeat: strategies=49 loop_age=11s
May 25 13:34:43  strategy_change_detected: added=none removed=[56, 84, 85, 86, 87, 88, 89, 90, 95, 97, ..., 176]  ← 49 ids
May 25 13:34:43  strategies_reloaded: total=0 removed_instruments=['6B','CL.v.0','ES.v.0','M2K.v.0','MCL.v.0','MES.v.0','NQ.v.0','PL.v.0','RTY.v.0','YM.v.0','ZF.v.0']
May 25 13:34:45  executor_heartbeat: strategies=0 loop_age=0s
```

(`removed=49` includes strategy_id=138 already-disabled by risk.py 3 min earlier + the 43 from the mass-update + a few that were disabled-but-not-yet-reloaded from prior loops.)

---

## What the journal shows about the operator

Three SSH sessions from IP `4.17.161.102` disconnected in tight sequence:

```
May 25 13:33:49  sshd: Received disconnect from 4.17.161.102 port 65317:11
May 25 13:34:05  sshd: Received disconnect from 4.17.161.102 port 57079:11   ← same second as mass UPDATE
May 25 13:34:17  sshd: Received disconnect from 4.17.161.102 port 58009:11
```

Three disconnects 16s apart, each on a distinct ephemeral source port, are the signature of three separate `ssh dora '<one-shot-command>'` invocations from the operator's Mac. The middle one (13:34:05) is the **same exact wallclock second** the 43 rows flipped.

`~/.bash_history` and `~/.psql_history` on dora are effectively empty (HISTFILE not persisting non-interactive ssh sessions), so we cannot recover the exact SQL text after the fact. **This is the gap the audit-trail migration in this PR closes.**

---

## Root cause

**Manual operator psql command via `ssh dora 'PGPASSWORD=ralph psql ... -c "UPDATE live_strategies SET is_enabled=false WHERE <...>"'`** with a WHERE clause too broad (or missing) — it matched all 43 enabled rows across both `role='live'` and `role='bench'`.

The likely intent was a role-scoped or sim_account-scoped wipe (e.g. retiring a stale bench cohort before refresh_bench enrollment, or pulling all live deployments ahead of a weekend rebuild). The actual UPDATE had no such filter, or the filter was a no-op (e.g. `WHERE 1=1`, or an OR-condition that evaluated TRUE everywhere).

The 38-second window between the UPDATE landing and the executor's hot-reload detecting it (and unsubscribing every active instrument) was the point at which the operator could have caught the mistake and re-enabled. Without the canary alert this PR adds, there was no notification surface.

---

## Fixes shipped in this PR

**B. live_strategies_audit table + row-level trigger** (`scripts/migrate_2026-05-26_live_strategies_audit.sql`)

Server-side audit trail capturing every INSERT/UPDATE/DELETE on live_strategies. Records the postgres `txid`, `session_user`, `application_name`, `inet_client_addr()`, before/after JSONB snapshots, and the list of changed columns. Forensic queries can group by txid to reconstruct mass-mutations exactly.

**C. canary_live_strategies_mass_change.sh** (`scripts/canary_live_strategies_mass_change.sh`)

Polls the audit table on a cron, fires a Telegram alert when any single tx in the last 15 minutes flipped >10 rows' `is_enabled`. De-duplicates via a high-water-mark state file so each tx alerts at most once. Cron recommendation in script header.

## Fixes deferred (TBD-followup)

**A. `--wipe-bench` flag on refresh_bench.ts** — **NOT NEEDED.** Investigation proved refresh_bench.ts has no wipe step today; gating a non-existent step is a no-op. If a future change introduces a wipe path, that change should ship the explicit-flag gate as part of its own PR.

**`#TBD-followup-1`** — Install canary as a systemd timer (currently the script ships standalone; a `ralph-canary-ls.service` + `.timer` unit pair should land in a follow-up so it runs without manual crontab editing).

**`#TBD-followup-2`** — Add audit-table size monitoring (the table will grow ~1 row per live_strategies mutation; at current cadence that's ~100s of rows/day; we should add a 90-day retention rotation in a separate PR).

**`#TBD-followup-3`** — Document the "safe operator wipe" pattern in `docs/RUNBOOK.md` — the right way to disable a cohort is `... WHERE role='live' AND sim_account_id IN (...)`, never an unscoped UPDATE. Operator runbooks belong in their own doc PR.
