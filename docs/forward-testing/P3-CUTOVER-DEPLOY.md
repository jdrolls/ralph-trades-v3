# FT-pipeline P5 Cutover — Deploy Runbook (issue #488)

> **Status:** code merged; **cutover is a DELIBERATE operator action, NOT auto-applied by the merge.**
> **Decision (2026-06-06, Jonathan):** literal cutover **but keep the 7 grandfathered live seats trading** — the executor predicate honors `grandfathered`, matching the P0 migration's own cutover semantics. **Zero trading outage.**

## What this PR changed (code only)

| Change | File | Effect at merge | Effect at cutover |
|---|---|---|---|
| Real-seat enable predicate | `engine/src/live/executor.py` (both load queries) | none until `ralph-live` restarts | a `role='live'` seat trades only when `execution_status IN ('execution_verified','grandfathered')`; bench/test sims unaffected |
| Drop 14-day graduation clause | `scripts/refresh_bench.ts` (graduate eval + pa) | graduation no longer calendar-gated | — |
| `promote` command + auto-bump loop | `scripts/refresh_bench.ts`, `scripts/auto_bump.ts` | runs in `full`, but a **no-op until P1/P2 produce verdicts** | promotes `edge_validated` + `execution_verified` rows via the guarded `promote_live_strategy()` fn |
| Gate 12 unverified-real-seat canary | `scripts/live-trading-check.sh` | active immediately on next pre-market run | CRITICAL Telegram on any enabled `role='live'` seat not verified/grandfathered |

All promotion writes go through the P0 guarded `promote_live_strategy()` (scoped, row-count-capped, advisory-locked, audited). Auto-bump eviction is **opt-in** (`--auto-bump-evict`); the cron default fills only genuinely-free verification seats.

## ⚠️ Prerequisite for the pipeline to actually flow

P1 (`edge_validate.py`) and P2 (`execution_verify.py`) scorers are **NOT cron-wired** as of this merge. Until they are:
- No winner becomes `edge_validated`; no seat becomes `execution_verified`.
- `promote`/auto-bump are **no-ops** (nothing eligible).
- The 7 current live seats are all `grandfathered`, so they keep trading — but **no new strategy can be promoted to a real seat** until the scorers run.

### ✅ Cron-wiring (issue #497) — dedicated timers

Both scorers are now wired via a dedicated systemd timer + service + wrapper each (decoupled from the heavy weekend orchestrator; folding into `refresh_winner_scores.py` / PostMarketCheck per PRD §9.1 is a deferred consolidation). The wrappers mirror the canonical `daily-ibkr-backfill.sh` hardening (gotcha #81 exit capture, STARTING-before-redirect, lockfile, HTML-escaped FAILED tail) and surface the scorer's systemic-break alarm to Telegram even on exit 0.

| Producer | Wrapper | Units | Schedule |
|---|---|---|---|
| P1 `edge_validate.py` (writes `winners.edge_status`) | `scripts/edge-validate-wrapper.sh` | `ralph-edge-validate.{service,timer}` | Mon–Fri 23:45 UTC (after 22:30 daily IBKR backfill → fresh OOS bars) |
| P2 `execution_verify.py` (writes `live_strategies.execution_status`) | `scripts/execution-verify-wrapper.sh` | `ralph-execution-verify.{service,timer}` | Mon–Fri 22:45 UTC (after 21:00 close + settle → fills in `nt_executions`) |

**Safety:** P2 excludes the 7 grandfathered seats at the SQL load (`_load_seats`: `execution_status IN ('pending','verifying') AND != 'grandfathered'`) **and** at the `_persist` guard — running it never touches a grandfathered live seat. Both scorers are fail-safe (any uncomputable mark / error DEFERS, never passes). Running them does NOT flip the cutover — `invariant_enforced` stays whatever it was; they only produce the verdicts the cutover consumes.

**Install on dora (user systemd, `administrator`):**
```bash
ssh dora 'cd ~/live/ralph-trades-v3 && git pull'   # or the git archive | tar -x pattern
ssh dora '
  mkdir -p ~/.config/systemd/user
  for u in ralph-edge-validate ralph-execution-verify; do
    cp ~/live/ralph-trades-v3/scripts/systemd/$u.service ~/.config/systemd/user/
    cp ~/live/ralph-trades-v3/scripts/systemd/$u.timer   ~/.config/systemd/user/
  done
  systemctl --user daemon-reload
  systemctl --user enable --now ralph-edge-validate.timer ralph-execution-verify.timer
  systemctl --user list-timers | grep -E "edge-validate|execution-verify"
'
# First-run smoke (manual, safe — fail-safe + grandfathered-excluded):
ssh dora 'bash ~/live/ralph-trades-v3/scripts/execution-verify-wrapper.sh; echo exit=$?'
ssh dora 'bash ~/live/ralph-trades-v3/scripts/edge-validate-wrapper.sh; echo exit=$?'
```

Regression tests (stub-harness, run anywhere with bash): `scripts/test_edge_validate_wrapper.sh`, `scripts/test_execution_verify_wrapper.sh`.

**Daily funnel surface (PRD §9.6):** each wrapper's COMPLETED Telegram already carries the scorer SUMMARY counts (verified/pending/failed). A full *ranked* funnel (action-needed ordering, dashboard view) remains a separate §9.6 follow-up.

## Cutover steps (deliberate; market closed)

1. **Deploy code** (git-only, #743): merge to `main` → `ssh dora 'cd ~/live/ralph-trades-v3 && git fetch origin main -q && git pull --ff-only origin main'`. dora's tree is kept clean on `origin/main`, so the pull fast-forwards cleanly; if it ever refuses, dora carries un-gitted state — salvage it to a branch + PR rather than reaching for an rsync/`git archive` workaround.
2. **Restart the executor** at a flat-book window: `ssh dora 'sudo systemctl restart ralph-live'`. On reload it applies the new predicate. **Verify all 7 grandfathered seats still load** (`journalctl -u ralph-live` → `follower_accounts_loaded` for each SimCT-* leader). If a grandfathered seat is missing, STOP and investigate before flipping the flag.
3. **Flip the DB invariant** (the backstop): 
   `ssh dora "PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -c \"UPDATE ft_pipeline_config SET invariant_enforced=true, grandfather_cutover_at=now(), notes='P5 cutover #488' WHERE id=true\""`. 
   After the flip, grandfathered rows remain legal on UPDATE; only **new** unverified→live writes are rejected.
4. **Confirm Gate 12 is clean**: next pre-market `live-trading-check.sh` run should print `Gate 12 OK`. A CRITICAL here means a live seat is enabled but not verified/grandfathered — investigate before the session.

## Rollback

- **Executor:** revert the two `executor.py` predicate hunks + restart `ralph-live` (returns to `is_enabled AND sa.is_active` only).
- **DB invariant:** `UPDATE ft_pipeline_config SET invariant_enforced=false WHERE id=true` (trigger becomes a pass-through).
- Both are independent; flipping the flag back does not require a code revert.

## Tests (all green)

- `scripts/__tests__/executor_real_seat_predicate.test.sh` — exact predicate on ephemeral Postgres (dora docker): includes verified+grandfathered+bench+test, excludes unverified/disabled/inactive/NULL real seats.
- `scripts/__tests__/migrate_ft_verification_pipeline.test.sh` (P0) — DB invariant rejects unverified-real-seat + illegal transitions + guarded-fn caps.
- `scripts/test_live_trading_check.sh` — Gate 12 FAIL + OK cases.
- `scripts/__tests__/auto_bump.test.ts` — tenure-floor + slow-quota + progress-rate invariants.
