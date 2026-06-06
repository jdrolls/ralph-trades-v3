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

**Do not expect new promotions until P1/P2 are scheduled.** That cron-wiring is separate follow-up work (PRD §9.1 MODIFY/REUSE on `refresh_winner_scores.py` + PostMarketCheck).

## Cutover steps (deliberate; market closed)

1. **Deploy code** (git-only, per the pinned-hub rule): merge → `ssh dora 'cd ~/live/ralph-trades-v3 && git pull'` (or the `git archive | tar -x` pattern if dora's tree is dirty).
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
