# Handoff — Forward-Test Pipeline 100% Close-out (AUTONOMOUS OVERNIGHT)

> **Filed 2026-05-15T03:20Z.** Supersedes HANDOFF-2026-05-15A and -B. Designed for **unattended overnight execution** — Jonathan is asleep. No `AskUserQuestion` gates. No "Cato real" waits. Every design decision is pre-committed below; if you hit something not pre-committed, file a `DEFERRED-VERIFY` with a follow-up ticket and continue. Goal: Jonathan wakes up to **all 14 PRD §11 ISCs passing, bench live in conservative mode, PR merged to main, issue #259 closed.**
>
> **Read this file end-to-end before doing anything.** It encodes 7 hours of audit + 7 phantom discoveries and 4 design decisions.

---

## Operating doctrine for this session

**Effort:** E5 — comprehensive. Multi-phase, ~10-14h of work. You have until ~7am MDT (Jonathan's wake). Budget aggressively; cut scope on the LAST phase if you're behind, not the first.

**Mode:** ALGORITHM throughout. Read `~/.claude/PAI/ALGORITHM/v6.4.0.md` first if you haven't.

**Cato substitution:** **Engineer (Claude-family) substitutes for Cato everywhere this session.** Codex/GPT-5.4 quota does not reset until 2026-05-16T18:47 MDT — DO NOT WAIT. Every Cato-mandatory point (E4/E5 cross-vendor audit, Rule 2a Verification Doctrine) → spawn `Agent(subagent_type="Engineer", description="Cato-fallback audit of X", prompt="<audit prompt>")`. Document the same-family coverage gap ONCE at the top of every Engineer-as-Cato output and file a single rollup follow-up ticket `FU-2026-05-17-CATO-RERUN-FORWARD-TEST` to re-audit the final commit with real Cato post-quota-reset. Acceptable — better than skipping. See `~/.claude/projects/-Users-jdrolls-live-ralph-trades-v3/memory/feedback_cato_engineer_fallback.md`.

**Forge substitution:** **Engineer substitutes for Forge.** Same codex constraint. Apply via `Agent(subagent_type="Engineer")` wherever Forge auto-include binding fires (E3+ coding work). Forge real-rerun ticket: `FU-2026-05-17-FORGE-RERUN-FORWARD-TEST`.

**Default-Parallel doctrine MANDATORY at E5.** Multiple Engineer agents at different audit points = parallel `Agent` calls with `run_in_background: true`. Multi-file disjoint edits = parallel `Edit` blocks. Spawn 3+ agents background-only.

**AskUserQuestion is BANNED this session.** Every decision below is pre-committed by Jonathan as part of approving this handoff. If you hit a genuinely-new design question NOT covered here: file `FU-2026-05-15-OVERNIGHT-{slug}`, pick the safer default, document in `## Decisions`, continue. Do NOT block.

**Auto-commit / auto-PR / auto-merge:**
- Per-phase auto-commit via `CheckpointPerISC.hook.ts` (already wired — see Algorithm doctrine §🪢 CHECKPOINTS).
- Push to `feat/f2-predicate-fills` after each green phase.
- Cut PR when R5 (dry-run review) is green.
- **Auto-merge:** allowed IF Engineer-as-Cato verdict ≠ `fail-critical` AND integration tests pass AND dora-staging dry-run shows expected SQL preview. If any of these gates fail, leave PR open with comment + Telegram alert ("overnight session hit blocker — see PR comments").
- After merge: cherry-pick the merge commit to set V5.2.0 release tag with detailed annotation.

**Voice:** Algorithm voice announcements at every phase header. Pulse picks up; Jonathan's notification stream catches a stop-and-listen if anything goes catastrophic.

**Telegram heartbeats:** emit `[overnight refresh_bench]` STARTING + FINISHED-WITH-EXIT-CODE for every shell-out cron-like operation. Silence is diagnostic per gotcha #81.

---

## State at the start of this session

**Branch:** `feat/f2-predicate-fills` (commit `ef7789d` — "fix(forward-test): replace phantom is_flat + lp.instrument_id with real schema (issue #259)"). Pushed to origin. NOT yet merged to main.

**Issue #259:** Open. 7 phantoms documented. THIS handoff closes the issue when all are resolved.

**Migrations applied to dora prod:** `v5.2.0` (forward_test_bench schema + sim_accounts.role) + `v5.2.0a` (sim_accounts role-update guard) + `v5.2.0b` (prop_farm_accounts bench-master trigger). Verified live via `pg_trigger` + `pg_proc` queries.

**Codex / Cato:** UNAVAILABLE until 2026-05-16T18:47 MDT. Engineer-as-Cato substitutes. **DO NOT WAIT.**

**ralph-live:** healthy and untouched. 16 active strategies. DO NOT MUTATE source files under `engine/src/live/` or `engine/src/coordinator.py` — operational rule.

**Active context references the next agent needs:**
- `~/.claude/PAI/MEMORY/WORK/20260515-023300_forward-test-pipeline-p1-p2/ISA.md` — last session, full Gate-E audit trail
- `~/.claude/PAI/MEMORY/WORK/20260515-f2-predicate-fills/ISA.md` — 6 predicate fills; ISC-20 was structurally false and is corrected
- `~/.claude/PAI/MEMORY/WORK/20260515-forward-testing-pipeline-impl/ISA.md` — F1 schema + F3 cron staging
- `~/.claude/PAI/MEMORY/WORK/20260514-forward-testing-pipeline-design/ISA.md` — original PRD design (72 ISCs)
- `docs/forward-testing/PRD.md` — the spec, with known drift (§8.2 + §9 are wrong about column names — fix as part of R1)

---

## Pre-committed design decisions (do NOT re-ask)

### Phantom 2 — P&L source

**Decision:** Rewrite `observeSim` to compute fully against the real `nt_executions` + `live_positions` schema:

```typescript
async function observeSim(sql: Sql, row: BenchRow): Promise<SimObservation> {
  const rows = await sql<{...}[]>`
    WITH bench_fills AS (
      SELECT lp.realized_pnl,
             lp.closed_at,
             DATE(lp.closed_at) AS trade_date
      FROM live_positions lp
      JOIN live_strategies ls ON lp.live_strategy_id = ls.id
      WHERE ls.sim_account_id = ${row.sim_account_id}
        AND lp.closed_at IS NOT NULL
        AND lp.closed_at >= ${row.enrolled_at}
    ),
    session_dates AS (
      SELECT DISTINCT DATE(e.nt_time) AS session_date
      FROM nt_executions e
      JOIN sim_accounts sa ON sa.tradovate_account_id = e.account
      WHERE sa.id = ${row.sim_account_id}
        AND e.nt_time >= ${row.enrolled_at}
    )
    SELECT
      COUNT(*)::int                                                  AS sim_trade_count,
      COALESCE(SUM(realized_pnl), 0)::numeric                        AS sim_total_pnl,
      CASE WHEN COUNT(*) = 0 THEN NULL
           ELSE SUM(realized_pnl) / COUNT(*) END::numeric            AS sim_expectancy_per_trade,
      COUNT(DISTINCT trade_date)::int                                AS sim_session_count,
      (SELECT COUNT(*) FROM session_dates)::int                      AS sim_eligible_session_count,
      MAX(closed_at)                                                 AS last_fill_at
    FROM bench_fills
  `;
  // ... (same return shape as before)
}
```

**Rationale:** `live_positions` already has `realized_pnl` computed by `ralph-live`'s exit-handling logic. `nt_executions` is the execution event stream; `live_positions` is the trade-level rollup. Trade count = closed_position count. Session-eligibility approximation = distinct execution-dates (gives reasonable cardinality without needing the absent `signal_events` table; see Phantom 6 below for fuller fix path).

PRD §8.2 must be updated to match. Edit it as part of R1.

### Phantom 3 — `live_strategies.role`

**Decision:** Add via new migration `engine/migrations/v5.2.0c_add_live_strategies_role.sql`. Don't try to gate via `sim_accounts.role` JOIN — explicit column is cleaner, mirrors `forward_test_bench.status` model, and makes future race-protection clauses (`AND ls.role = 'bench'`) trivial.

Migration body:

```sql
BEGIN;

ALTER TABLE live_strategies
    ADD COLUMN role VARCHAR(20) NOT NULL DEFAULT 'live'
        CHECK (role IN ('live','bench','test'));

-- Backfill existing rows. Any live_strategies row whose sim_account_id maps
-- to a sim_accounts.role='bench' seat is a bench row; everything else is live.
UPDATE live_strategies ls
   SET role = 'bench'
  FROM sim_accounts sa
 WHERE sa.id = ls.sim_account_id
   AND sa.role = 'bench';

UPDATE live_strategies ls
   SET role = 'test'
  FROM sim_accounts sa
 WHERE sa.id = ls.sim_account_id
   AND sa.role = 'test';

CREATE INDEX idx_live_strategies_role ON live_strategies(role);

COMMIT;
```

**Apply procedure (overnight, autonomous):**
1. BEGIN/ROLLBACK rehearsal first: pipe through `psql -1 -f` with the body wrapped in `BEGIN; ... ROLLBACK;` instead of `COMMIT;`.
2. Confirm exit 0 + trigger / column visible during the transaction.
3. Then `psql -f` with COMMIT. **Auto-apply.** No Jonathan gate.
4. Verify with `SELECT column_name FROM information_schema.columns WHERE table_name='live_strategies' AND column_name='role'`.

**Update L1156 + L1524 to set `role='bench'` explicitly. Update race-protection clauses in all 6 predicates to add `AND ls.role = 'bench'` for narrow filtering.**

### Phantom 4 — `ralph.rhds.dev` CF Access

**Decision:** Skip the HTTP path entirely. `refresh_bench` runs on dora; query the `winners` table directly via `postgres.js`.

```typescript
async function fetchTopCandidates(sql: Sql, firm: string, phase: Phase): Promise<Candidate[]> {
  // SCHEMA-REALITY 2026-05-15: dropped HTTP fetch in favor of direct PG query.
  // ralph.rhds.dev is behind Cloudflare Access; the public endpoint cannot be
  // called from refresh_bench without service-token gymnastics, and we run on
  // dora anyway — same Postgres connection. Single source of truth.
  return sql<Candidate[]>`
    SELECT
      w.id                                      AS winner_id,
      w.instrument_id                           AS instrument_id,
      w.strategy_type_id                        AS strategy_type_id,
      ${firm}                                   AS firm,
      ${phase}::text                            AS phase,
      w.net_profit / NULLIF(w.trials_at_discovery, 0) AS backtest_expectancy_per_trade,
      w.phase1_score                            AS backtest_pa_score_at_enrollment,
      w.phase2_score                            AS backtest_eval_score_at_enrollment,
      w.validated_at                            AS backtest_training_end_date,
      w.trades_per_tradeable_day * 7            AS expected_weekly_trades
    FROM winners w
    WHERE w.status IN ('validated','deployed')
      AND w.validated_at IS NOT NULL
      AND w.net_profit > 0
      AND w.trials_at_discovery > 0
    ORDER BY w.${ phase === 'pa' ? sql`phase1_score` : sql`phase2_score` } DESC NULLS LAST
    LIMIT 20
  `;
}
```

**Rationale:** the public API endpoint that `fetchTopCandidates` was supposed to call (`/api/categories/firm/{firm}?phase=...`) also just queries `winners` + projects. Same data, no auth surface, no network failure mode, deterministic ordering.

If the project-snapshot scoring formula differs from the public endpoint's, that's fine — refresh_bench can use its own scoring. Document the divergence in `## Decisions` of the run ISA.

### Phantom 6 — `signal_events`

**Decision:** Approximate session-eligibility via `nt_executions.nt_time` distinct-date count (already in the Phantom 2 rewrite above). Document as "approximation pending full engine writer for `session_events`."

**File `FU-2026-05-20-SESSION-EVENTS-TABLE` follow-up** specifying the eventual real fix: engine writes a `session_events` row per market-open with `(date, instrument_id, sim_account_id, session_id)` so eligibility-ratio (sessions where strategy was theoretically eligible to fire / sessions where it actually fired) can be computed precisely. Not for this overnight session.

Update PRD §9 GRADUATE_EVAL + GRADUATE_PA session-eligibility-ratio guard comment to note the approximation.

### Phantom 7 — `live_strategies.instrument_id` + `.enabled`

**Decision:** Both phantom; not on `live_strategies`. The instrument is derived via `winners.instrument_id` lookup; the column is `is_enabled` not `enabled`. The L1156 INSERT becomes:

```sql
INSERT INTO live_strategies (
  winner_id, sim_account_id, is_enabled, role,
  contract_size, max_positions, session_start, session_end,
  trading_days, daily_loss_limit, max_drawdown,
  created_at, updated_at
)
SELECT
  ${cand.winner_id}, ${seat}, true, 'bench',
  -- contract_size, session_start, session_end, etc. derived from instrument's
  -- INSTRUMENT_CONFIG via a lookup helper (see api/src/lib/instruments.ts if it
  -- exists; otherwise hardcode the per-instrument defaults inline)
  ...
ON CONFLICT (winner_id, sim_account_id)
  DO NOTHING  -- double-deploy guard for GRADUATE_PA-on-already-graduated rows
RETURNING id
```

Probe `api/src/db.ts` and similar to find existing helpers for INSTRUMENT_CONFIG → per-instrument defaults. If none exists, create one at `scripts/lib/instrument_defaults.ts` for refresh_bench's needs.

**Double-deploy guard:** the `ON CONFLICT (winner_id, sim_account_id) DO NOTHING` clause requires a unique index on `(winner_id, sim_account_id)` — check `pg_indexes` to confirm; if not present, add via `v5.2.0d_live_strategies_unique_winner_seat.sql` ahead of L1156 work.

---

## Phase Sequence (R1 → R7)

### Phase R1 — Schema reconciliation + observeSim rewrite (~3h)

**Goal:** Every column reference in `scripts/refresh_bench.ts` exists in dora prod schema. PRD §8.2 + §9 reconciled.

**Steps:**
1. Apply Phantom-3 design decision: write + dry-run + apply `engine/migrations/v5.2.0c_add_live_strategies_role.sql` (auto-apply via BEGIN/ROLLBACK rehearsal + COMMIT). Backfill existing rows by sim_accounts.role linkage.
2. If `pg_indexes` confirms no unique `(winner_id, sim_account_id)` index on `live_strategies`, write + apply `v5.2.0d_live_strategies_unique_winner_seat.sql` (use `CREATE UNIQUE INDEX CONCURRENTLY` if possible; otherwise inside a maintenance window — but autonomous: just `CREATE UNIQUE INDEX` since live_positions_open is 0 right now).
3. Apply Phantom-2 rewrite: replace `observeSim` per the pre-committed SQL above.
4. Apply Phantom-4 rewrite: replace `fetchTopCandidates` per pre-committed SQL.
5. Apply Phantom-7 rewrite: replace L1156 INSERT pseudocode with the real schema-matching INSERT. Add `role='bench'`, `is_enabled=true`, `ON CONFLICT DO NOTHING`.
6. Add `AND ls.role = 'bench'` to the race-protection clause in all 6 predicates (post-Phantom-3, this column now exists).
7. Update `scripts/refresh_bench.ts` predicate-shared comment to drop the schema-reality note (it'll be moot once code matches schema).
8. Edit `docs/forward-testing/PRD.md` §8.2 + §9 + §11 to match the corrected code. PRD becomes truthful again.
9. `bun tsc --noEmit scripts/refresh_bench.ts` exits 0 — if not, fix.
10. Auto-commit at phase end: `feat(forward-test): R1 schema reconciliation — phantoms 2/3/4/6/7 fixed (issue #259)`.

**R1 Engineer-as-Cato gate:** spawn an Engineer agent in parallel after R1 edits land. Prompt: "Audit `scripts/refresh_bench.ts` for any remaining column or table reference that does not exist in the dora prod schema. Compare against `information_schema.columns` for tables: forward_test_bench, live_strategies, live_positions, nt_executions, sim_accounts, winners, prop_farm_accounts. Return JSON: `{phantoms: [{column, line, severity}], verdict: pass|concerns|fail}`."

If verdict ≠ `pass`: fix in-session, re-run audit, repeat (max 3 iterations). If still failing after 3 iterations: file blocker + Telegram alert. Otherwise: continue to R2.

### Phase R2 — Schema-conformance test (~1.5h)

**Goal:** A `bun test` that fails-fast on any future phantom reintroduction.

**Steps:**
1. Write `scripts/__tests__/schema_conformance.test.ts`. Test parses every `sql\`` tagged-template in `scripts/refresh_bench.ts` via regex (`(\w+)\.(\w+)` and bare `FROM (\w+)` / `JOIN (\w+)` / `INTO (\w+)`), extracts the table/column candidates, then asserts each exists in a snapshot of `information_schema.columns`.
2. The snapshot: write `scripts/__tests__/fixtures/dora_schema_snapshot.sql` containing the literal `\COPY` output of `SELECT table_name, column_name FROM information_schema.columns WHERE table_schema = 'public'` from dora prod. Refresh weekly via a tiny cron (out of scope for this session — file `FU-2026-05-22-SCHEMA-SNAPSHOT-CRON`).
3. The test loads the snapshot, parses refresh_bench.ts, asserts zero unknown column/table refs. Allow a `// schema-conformance:ignore` line comment for intentional dynamic references.
4. `bun test scripts/__tests__/schema_conformance.test.ts` exits 0.
5. Auto-commit: `test(forward-test): schema-conformance test catches future phantoms (issue #259)`.

### Phase R3 — Fill remaining 7 TODOs (~3h)

Original handoff scope, now safely executable. Filling order:

1. **L592 `assertNoContractRoll`:** simplest. Add `instruments.next_roll_date` column via mini-migration `v5.2.0e_instruments_next_roll_date.sql` (nullable, default NULL). Query it. If NULL: `allowRollTest` decides (default behavior unchanged). Note: roll-calendar population is a separate engine concern — out of scope, file `FU-2026-05-25-INSTRUMENT-ROLL-CALENDAR`.
2. **L825 `observeSim`:** already done in R1 step 3.
3. **L1156 INSERT:** already done in R1 step 5.
4. **L1167 `fetchTopCandidates`:** already done in R1 step 4.
5. **L1188 `blownRecently`:** straightforward JOIN. Implementation:
   ```typescript
   async function blownRecently(sql: Sql, winnerId: string, days: number): Promise<boolean> {
     const rows = await sql<{ exists: boolean }[]>`
       SELECT EXISTS (
         SELECT 1
         FROM prop_farm_accounts pfa
         JOIN live_strategies ls ON ls.sim_account_id = pfa.sim_account_id
         WHERE ls.winner_id = ${winnerId}
           AND pfa.status = 'blown'
           AND pfa.blown_date >= NOW() - (${days}::text || ' days')::interval
       ) AS exists
     `;
     return rows[0]?.exists === true;
   }
   ```
   Honor gotcha #87: "blown account is blown, not permission denied." Do NOT add Rithmic Risk Manager checks.
6. **L1262 `rotateFirm` candidate-vs-worst:** uses Phantom-4 corrected `fetchTopCandidates`. Define `const ROTATE_THRESHOLD = 0.15` (PRD §9, document inline). Compare top candidate's forward-projected score (or recent rank from winners table) vs worst's `forward_score_pa`. Rotate only if delta > threshold. Same-statement `UPDATE...SET status='retired', retire_reason='rotated_out'` with race-protection clause.
7. **L1524 `--re-enroll`:** loads retired bench row, reruns all guards (assertNoLookAheadLeakage, assertNoContractRoll, assertNotLiveOnRealAccount, blownRecently, isLiveOnRealAccount, findFreeBenchSeat). INSERTs fresh `forward_test_bench` row + companion `live_strategies` row (reuse `tryEnrollOne`'s INSERT block via extraction or inline). Refuses if non-retired row for same `winner_id` exists.

Auto-commit per TODO: `feat(forward-test): R3 step N — implement {function-name} (issue #259)`.

### Phase R4 — Engineer-as-Cato audit (~1h)

Spawn `Agent(subagent_type="Engineer", description="Cross-vendor audit fallback of refresh_bench.ts post-R3", prompt="...")`. Audit prompt should cover:
- All 7 phantoms resolved
- Race-protection inlined in every mutating UPDATE/INSERT
- `assertNotLiveOnRealAccount` called before every `live_strategies` mutation
- 8 Cato hardening points preserved
- Gotcha #87 honored
- ON CONFLICT double-deploy guard works
- TypeScript types tight (no `any`, explicit return annotations)
- Error-handling: per-predicate try/catch with row-id captured

Verdict ≠ `fail-critical` → continue. Otherwise iterate (max 3) then alert + halt.

### Phase R5 — Integration tests + dry-run review (~2.5h)

**Goal:** PRD §11 acceptance scenarios all green; dry-runs against local fixture + dora staging show expected SQL.

**Steps:**
1. Resolve `bun add postgres @types/bun` — create root `package.json` (`bun init -y`, then `bun add postgres @types/bun`). Or: scripts-local `package.json`. Pick whichever bun resolves cleanly from `bun scripts/refresh_bench.ts`.
2. Write `scripts/__tests__/refresh_bench.test.ts` covering PRD §11's 7 scenarios:
   - Enrollment refusal on look-ahead leakage
   - Independent-phase graduation (eval-first-then-PA AND PA-first-then-eval)
   - Retire-decay transitions
   - Rotation when bench full + spread sufficient
   - Single-instance lock under concurrent invocation
   - Idempotency under immediate re-run
   - Race-protection: open `live_positions` blocks all six mutating predicates + L1156 INSERT
3. Fixture: spin up a local Postgres via `docker run --rm -d --name ralph-test-pg -p 55432:5432 -e POSTGRES_PASSWORD=ralph postgres:14`. Load schema via `psql -h localhost -p 55432 -U postgres -f engine/migrations/v5.2.0_forward_test_bench.sql`. Load v5.2.0a/b/c/d/e in order. Seed minimal fixture rows.
4. `bun test scripts/__tests__/` exits 0.
5. Dry-run local: `bun scripts/refresh_bench.ts full --firm apex --dry-run` against the docker fixture. Capture stdout to `MEMORY/WORK/{slug}/dry-run-local.txt`. Expected SQL appears in preview.
6. Dry-run dora staging: open SSH tunnel `ssh -L 5433:localhost:5432 dora` (background); `DATABASE_URL=postgres://ralph:ralph@localhost:5433/ralph bun scripts/refresh_bench.ts full --firm apex --dry-run`. Capture to `dry-run-dora.txt`.
7. **Telegram surface:** both dry-run outputs go to a single Telegram message (digest format — too long for raw): "Overnight R5 complete. Local + dora dry-runs green. Expected SQL: {paste first 30 lines of each}. Logs at MEMORY/WORK/{slug}/."
8. Auto-commit: `test(forward-test): R5 integration tests + dry-run review (issue #259)`.

### Phase R6 — F3 timer enable on dora (~30min)

**Goal:** scheduled refresh runs.

**Steps:**
1. SCP staged timer/service files: `scp scripts/forward-test-bench-refresh.{timer,service,wrapper.sh} dora:/tmp/`.
2. On dora: move into place, set permissions, edit service file to drop `-` prefix on `EnvironmentFile=` (fail-loud on missing .env; Cato L2 finding from parent ISA).
3. `systemctl --user daemon-reload && systemctl --user enable --now forward-test-bench-refresh.timer`.
4. Verify `systemctl --user list-timers | grep forward-test`. Expect next run at 00:00 UTC.
5. Smoke test by manually invoking the wrapper once: `bash ~/live/ralph-trades-v3/scripts/forward-test-bench-refresh-wrapper.sh`. Capture exit code + Telegram STARTING + FINISHED.
6. Auto-commit: `chore(forward-test): R6 enable F3 timer on dora (issue #259)`.

### Phase R7 — PR + merge + close-out (~30min)

1. Cut PR: `gh pr create --base main --head feat/f2-predicate-fills --title "feat(forward-test): F1-F3 + schema reconciliation + 7 phantoms fixed (closes #259)" --body-file <generated>`. Body lists: every phase R1-R6 with commit refs, every phantom resolution, every follow-up filed, the same-family-coverage caveat for Engineer-as-Cato.
2. Spawn final Engineer-as-Cato audit on the PR diff (full audit, not just refresh_bench). Verdict captured in PR comment.
3. **Auto-merge IF AND ONLY IF:** R5 dry-runs green AND R4 + R7 Engineer audits ≠ fail-critical AND CI green. Use `gh pr merge --merge --delete-branch`.
4. After merge: `gh issue close 259 -c "Resolved by PR #<n> — all 7 phantoms fixed; schema-conformance test in place; F3 timer live."`.
5. File the rollup follow-up: `FU-2026-05-17-CATO-RERUN-FORWARD-TEST` (real Cato pass after codex reset).
6. Telegram: "Overnight done. ✅ PR #<n> merged. Bench live in dry-run mode. F3 timer at 00:00 UTC. Issue #259 closed. Sleep well."
7. Mark ISA `phase: complete`. Update parent ISAs' ISC-20 correction notes if not yet shipped.

---

## Acceptance — overnight session complete when ALL of:

- [ ] R1: All 7 phantoms resolved in `scripts/refresh_bench.ts` AND PRD §8.2 + §9 reconciled
- [ ] R1: Migrations `v5.2.0c` (live_strategies.role) + `v5.2.0d` (unique winner_seat) + `v5.2.0e` (instruments.next_roll_date) applied to dora
- [ ] R1: Engineer-as-Cato audit verdict ≠ fail-critical
- [ ] R2: `scripts/__tests__/schema_conformance.test.ts` exists + exits 0
- [ ] R3: All 7 TODO markers removed from `scripts/refresh_bench.ts`
- [ ] R4: Engineer-as-Cato post-R3 audit verdict ≠ fail-critical
- [ ] R5: Root or scripts-local `package.json` exists with `postgres` + `@types/bun`
- [ ] R5: `scripts/__tests__/refresh_bench.test.ts` exists + all 7 PRD §11 scenarios pass
- [ ] R5: Local dry-run against docker fixture exits 0 with expected SQL preview
- [ ] R5: dora-staging dry-run via SSH tunnel exits 0 with expected SQL preview
- [ ] R6: `forward-test-bench-refresh.timer` enabled on dora; `list-timers` confirms; manual smoke-test wrapper invocation exits 0
- [ ] R7: PR cut, Engineer-as-Cato audit on diff captured in PR comment
- [ ] R7: PR merged to main (auto-merge IF all gates green)
- [ ] R7: Issue #259 closed with PR cross-reference
- [ ] R7: `FU-2026-05-17-CATO-RERUN-FORWARD-TEST` follow-up filed for codex-reset real-Cato pass
- [ ] R7: Telegram "overnight done" digest sent

**14 acceptance items.** Wake-up bar.

---

## What to do if blocked

You will hit blockers. Default behavior:

1. **Telegram alert** with the blocker (file path + line + error + your hypothesis) — Jonathan can wake up briefly to triage if it's that bad.
2. **File the follow-up ticket** describing the blocker.
3. **Move to the next phase that doesn't depend on the blocker.** R1-R7 have some serialized dependencies but R2 + R5's package.json work + R5's docker fixture setup are largely independent of each other. Maximize forward progress.
4. **Do NOT use `--no-verify`, `--force`, or any `git`-destructive operation** to work around. CLAUDE.md operational rule.
5. **Do NOT enable production-affecting things if their preconditions failed.** F3 timer is the obvious one — if R5 dry-runs fail, do NOT enable the timer; leave the staged files in `/tmp/`, file `FU-OVERNIGHT-R6-BLOCKED`, continue to R7 PR cut (which can still happen, just without timer enable).

## What's explicitly OUT of scope this overnight

- F4 (dashboard route at `/forward-test`) — out
- F5 (FindStrategy bench-first ranking) — out
- F6 (audit `is_bench` cohort) — out
- F7 (weekly digest cron) — out
- 50-row load test — out
- Real Cato (codex/GPT-5.4) audit — defer to FU-2026-05-17-CATO-RERUN-FORWARD-TEST
- `signal_events` table addition — defer to FU-2026-05-20-SESSION-EVENTS-TABLE
- Roll-calendar population — defer to FU-2026-05-25-INSTRUMENT-ROLL-CALENDAR
- Schema-snapshot refresh cron — defer to FU-2026-05-22-SCHEMA-SNAPSHOT-CRON

These are all R-phases F4-F7 in the prior handoff. They are followup work after the foundation is solid.

## Heartbeat cadence

Telegram every ~60 minutes with: phase, ISCs passed / total, elapsed time, ETA to wake-up bar, last-commit hash. Format:

```
[overnight refresh_bench R{N}]
Phase: R{N}
ISCs: {X}/14 passed
Elapsed: {h}h {m}m
ETA wake: {h}h {m}m
Last commit: {sha-short}
```

This buys Jonathan ambient awareness without waking him.

---

## Quick-start checklist (for the operator firing the next session)

- [ ] Confirm `feat/f2-predicate-fills` is current on origin: `git fetch && git log -3 --oneline origin/feat/f2-predicate-fills` should show `ef7789d` at HEAD.
- [ ] Confirm dora is healthy: `ssh dora 'systemctl --user is-active ralph-live ralph-engine ralph-api ralph-dashboard'`.
- [ ] Confirm 16 active strategies still alive.
- [ ] Confirm `TELEGRAM_BOT_TOKEN` + `TELEGRAM_CHAT_ID` in environment (for heartbeats).
- [ ] Confirm docker is running (for R5 local fixture).
- [ ] Fire the session with this handoff as the first message + the literal sentence "/e5 overnight autonomous — execute this handoff end-to-end. Do not block on questions. File follow-ups for anything ambiguous. Auto-merge if all gates green. Wake me only on Telegram if something catastrophic happens."

---

## Doctrine reminders

- bun/bunx always; TypeScript always; markdown over HTML.
- Algorithm v6.4.0 — Gate E live-source reads MANDATORY for every probe-able artifact named in ISCs.
- Default-Parallel doctrine — disjoint write targets dispatch in parallel.
- Per-ISC checkpointing fires automatically — do not disable.
- ISA is the system of record — write Decisions / Changelog / Verification via `Skill("ISA", "append ...")` for canonical format.
- Engineer-as-Cato is the doctrine fallback this session — do not skip the cross-vendor audit; substitute and document the same-family gap.

Sleep well, Jonathan. See you at 7. 🌙
