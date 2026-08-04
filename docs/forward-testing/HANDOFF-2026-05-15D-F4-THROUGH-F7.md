# Handoff — Forward-Test Pipeline F4 → F7 + 50-row load test + follow-ups

> **Filed 2026-05-15T12:30Z.** F1+F2+F3 shipped via PR #260 + PR #266. Bench is seeded with 18 rows. F3 timer is live. **F4-F7 + load test remain.** This handoff is designed for autonomous execution by another agent.
>
> **Predecessor handoffs (read order):**
> 1. `docs/forward-testing/HANDOFF-2026-05-15C-RECONCILIATION.md` — what F1+F2+F3 actually shipped
> 2. `~/.claude/PAI/MEMORY/WORK/20260515-overnight-reconciliation/ISA.md` — Changelog + Verification + bonus work
> 3. `docs/forward-testing/PRD.md` §7.5-§7.9 — F4-F7 specs (already reconciled with code reality)

---

## Operating doctrine for the next session

**Effort:** E4 — Deep. Total ~8-12h across F4-F7 + load test + 4 open follow-ups (#261, #262, #263, #265). Cut scope on F7 first if time-pressed (the weekly digest is the lowest-blast-radius item).

**Mode:** ALGORITHM throughout. Read `~/.claude/PAI/ALGORITHM/v6.4.0.md` first.

**Cato substitution:** Codex/GPT-5.4 quota resets 2026-05-16T18:47 MDT. **After that time, prefer real Cato over Engineer-as-Cato substitution** for E4 cross-vendor audit. Before that time, Engineer-as-Cato fallback per `~/.claude/projects/-Users-jdrolls-live-ralph-trades-v3/memory/feedback_cato_engineer_fallback.md`. Issue #261 ALREADY EXISTS for the post-PR-#260 real-Cato re-audit — do that as the first task once quota resets, separate from this session's audit gates.

**Default-Parallel doctrine MANDATORY at E4.** F4 + F5 + F6 + F7 have disjoint write targets — they CAN run as 4 parallel agents (different files: `dashboard/src/app/forward-test/`, `~/.claude/skills/FindStrategy/`, `~/.claude/skills/PostMarketCheck/`, `scripts/forward_test_weekly_digest.ts`). Spawn 4+ agents background-only per CLAUDE.md operational rule.

**AskUserQuestion** — fine to use at this tier, but every design decision below is pre-committed; only ask if a genuinely-new question surfaces.

**Auto-merge:** allowed IF Engineer-as-Cato (or real Cato post-quota-reset) verdict ≠ `fail-critical` AND integration tests pass AND dora-staging verification succeeds. Use `gh pr merge --merge --delete-branch`.

---

## State at the start of this session

**Branch:** `main` (PR #260 + #266 already merged). Cut a new branch `feat/f4-through-f7-finishline` (or similar) for this work.

**Open issues (file IDs):** #261, #262, #263, #265, #258, #253. The #258 + #253 are legacy bugs unrelated to forward-test; **leave them alone unless they directly block** (they shouldn't).

**Dora prod state:**
- Migrations v5.2.0 → v5.2.0g all applied.
- `forward-test-bench-refresh.timer` enabled, firing daily 00:00 UTC.
- `forward_test_bench`: 18 rows (3 per firm × 6 firms), all `status='testing'`.
- `forward_test_config`: 6 firms enabled, `target_bench_size=3, target_pa_slots=2, target_eval_slots=1` per firm (notes column documents path to restore to 5/firm after F8 seat provisioning).
- `instrument_roll_calendar`: 424 rows across 31 instruments through 2028-12-07.
- `ralph-live` healthy; 16 active live strategies.

**Codex / Cato:** UNAVAILABLE until 2026-05-16T18:47 MDT. After that, prefer real Cato.

**Pre-existing bug to be aware of:** the `enrollFirm` two-phase-loops design (eval pass, then PA pass) is a structural mismatch with PRD §8.5 ("single seat scores both phases"). PR #266 shipped a tactical `already_enrolled_for_firm` guard; the strategic refactor lands with F5 work below.

---

## Pre-committed design decisions (do NOT re-ask)

### F4 — Dashboard route at `/forward-test`

**Decision:** Two-tier surface — top half is per-firm summary cards, bottom half is full bench-row table with sorting/filtering.

**Files to create:**
- `api/src/routes/forward-test.ts` — new Hono router mounted at `/api/forward-test/*`
- `dashboard/src/app/forward-test/page.tsx` — Next.js server-component page
- `dashboard/src/app/forward-test/loading.tsx` — Suspense loading state

**API endpoints:**
- `GET /api/forward-test/summary` → per-firm rollups: `[{firm, testing_n, graduated_n, retired_n, failed_n, avg_fwd_score, target_bench_size}, ...]`
- `GET /api/forward-test/bench` → full bench rows with JOIN to winners (instrument_id, strategy_type_id, name): `[{bench_row_id, winner_id, firm, sim_account_id, status, forward_score_pa, forward_score_eval, sim_trade_count, sim_session_count, enrolled_at, retired_at, retire_reason, instrument_id, strategy_type_id, winner_name}, ...]`
- `GET /api/forward-test/scoring-history/:bench_row_id` → time-series from a new `forward_test_score_history` table that gets a row appended each time `runUpdate` writes a new score (deferred to followup if too complex this session — fall back to just current score)

**Page layout:**
```
┌─────────────────────────────────────────────────────────────────┐
│ Forward Test Bench                            [refresh] [last:HH:MM] │
│ ─────────────────────────────────────────────────────────────── │
│ ┌─ apex ──────┐ ┌─ bulenox ───┐ ┌─ goat ──────┐                │
│ │ 3 testing   │ │ 3 testing   │ │ 3 testing   │   ... 6 cards   │
│ │ 0 grad'd    │ │ 0 grad'd    │ │ 0 grad'd    │                │
│ │ avg fwd: -- │ │ avg fwd: -- │ │ avg fwd: -- │                │
│ │ 3/3 seats   │ │ 3/3 seats   │ │ 3/3 seats   │                │
│ └─────────────┘ └─────────────┘ └─────────────┘                │
│ ─────────────────────────────────────────────────────────────── │
│ Bench rows (18)                                  [sort by ▾]     │
│ firm   | winner       | inst | status   | fwd_pa | trades | days │
│ apex   | Cosmic Dragon| NQ   | testing  | --     | 0      | 0    │
│ apex   | ...                                                       │
│ ...                                                                │
└─────────────────────────────────────────────────────────────────┘
```

**Styling:** Match existing dashboard pages (`live/`, `prop-farm/`). Tailwind classes consistent with the rest. Server-side rendering (Next.js 14 RSC pattern). Polls API every 60s on client side via SWR or use `revalidate=60` on the page.

**Auth:** Read-only endpoints, no bearer required (matches `leaderboard.ts` pattern). Page sits behind the existing Cloudflare Access auth at `ralph.rhds.dev/forward-test`.

**Deploy procedure (per CLAUDE.md dashboard build flow):**
1. `rsync` to dora (exclude `.env`, `node_modules`)
2. `ssh dora 'cd ~/live/ralph-trades-v3/dashboard && pgrep -f next-build && echo "BUILD IN PROGRESS — ABORT" || true'` to guard
3. `ssh dora 'cd ~/live/ralph-trades-v3/dashboard && export PATH=$HOME/.bun/bin:$PATH && nohup ./node_modules/.bin/next build --no-lint > /tmp/build.log 2>&1 & echo "PID: $!"'`
4. Poll `/tmp/build.log` until `Compiled successfully` appears or error
5. `systemctl --user restart ralph-dashboard`
6. `Skill("Interceptor")` to screenshot `https://ralph.rhds.dev/forward-test` for verification

### F5 — FindStrategy bench-first ranking

**Decision:** Modify `~/.claude/skills/FindStrategy/Tools/Recommend.ts` (or the actual ranking source — locate via `Read` of the SKILL.md) to query `forward_test_bench` FIRST. Tiered output: "✅ Forward-tested winners (recommended)" before "⚠️ Backtest-only winners".

**Files to touch:**
- `~/.claude/skills/FindStrategy/Tools/Recommend.ts`
- `~/.claude/skills/FindStrategy/Workflows/RecommendEval.md`
- `~/.claude/skills/FindStrategy/Workflows/RecommendPA.md`

**Ranking SQL** (verbatim from PRD §7.6):
```sql
SELECT b.winner_id, b.firm, b.forward_score_pa, b.forward_score_eval,
       b.graduated_pa_at, b.graduated_eval_at, b.sim_trade_count, b.enrolled_at,
       w.instrument_id, w.strategy_type_id, w.name
FROM forward_test_bench b
JOIN winners w ON w.id = b.winner_id
WHERE b.firm = $1
  AND (
    ($2 = 'pa'   AND b.graduated_pa_at   IS NOT NULL) OR
    ($2 = 'eval' AND b.graduated_eval_at IS NOT NULL)
  )
ORDER BY CASE WHEN $2='pa' THEN b.forward_score_pa ELSE b.forward_score_eval END DESC
LIMIT 20
```

If zero graduated rows for the firm: flag loudly with "⚠️ NO FORWARD-TESTED STRATEGIES FOR <firm>. Bench is empty. Use --bypass-bench --reason=<text>." Today (2026-05-15) all firms have zero graduated rows — graduation needs ≥14d and ≥20 trades. So bypass-bench will be the dominant path for at least 2 weeks.

**Strategic refactor opportunity:** while in `refresh_bench.ts`, fix the `enrollFirm` two-phase-loops design (PR #266 LEARN entry). Merge into a single pass with phase tagging derived from config. NEW filed test scenario: "Same firm receives 3 distinct winners in one enroll pass, no duplicates."

### F6 — Audit `is_bench` cohort

**Decision:** Modify PostMarketCheck workflows to use `sim_accounts.role` as the discriminator. Bench fills are tracked but excluded from "did live match backtest?" fidelity alarms.

**Files to touch:**
- `~/.claude/skills/PostMarketCheck/SKILL.md` (or sub-workflows under `Workflows/`)
- Any SQL query in PostMarketCheck that aggregates fills — add `AND sa.role <> 'bench'` to fidelity-alarm cohort, OR `CASE WHEN sa.role='bench' THEN 'is_bench' ELSE 'is_live' END AS cohort` for split-reporting.

**Test:** spawn a synthetic post-market run after F6 ships; confirm a bench-only fill (when one eventually appears) does NOT trigger a fidelity alarm but DOES appear in the bench cohort summary.

### F7 — Weekly digest cron

**Decision:** New TS script `scripts/forward_test_weekly_digest.ts` + systemd-user timer `forward-test-weekly-digest.timer` firing Mon 12:00 UTC.

**Files to create:**
- `scripts/forward_test_weekly_digest.ts` — reads `~/.pai/MEMORY/LEARNING/forward_test/forward_test_learnings.jsonl` for the last 7 days, aggregates per PRD §7.8, POSTs Telegram digest + writes Markdown summary to `~/.pai/MEMORY/LEARNING/forward_test/weekly/YYYY-MM-DD.md`.
- `scripts/systemd/forward-test-weekly-digest.timer` — `OnCalendar=Mon *-*-* 12:00:00`
- `scripts/systemd/forward-test-weekly-digest.service` — invokes a wrapper.sh
- `scripts/forward-test-weekly-digest-wrapper.sh` — gotcha #81 EXIT_CODE pattern + STARTING/FAILED Telegram lines

**Schedule chosen** to clear the daily refresh (00:00 UTC) and ralph-winner-refresh (Mon 11:00 UTC, see existing `systemctl --user list-timers`).

**First firing:** Mon 2026-05-18 12:00 UTC. Will be a near-no-op (only 4 days of bench history, no graduations/retirements yet). Confirm STARTING line lands in Telegram.

### 50-row load test

**Decision:** Synthetic seed of 50 bench rows in the docker fixture (NOT dora prod) → time `bun scripts/refresh_bench.ts full --firm=all` end-to-end → must complete in <60s.

**Steps:**
1. Spin up docker postgres:16 + load dora schema-only dump (procedure documented in `scripts/__tests__/schema_conformance.test.ts` header).
2. Seed 50 rows via direct SQL INSERTs (use a helper script `scripts/__tests__/fixtures/seed_50_bench.sql` — generate winners + runs + sim_accounts + forward_test_bench rows in bulk).
3. Run `time DATABASE_URL=postgres://ralph:ralph@127.0.0.1:55432/ralph bun scripts/refresh_bench.ts full`.
4. Confirm <60s (per PRD §11 ISC).
5. Capture timing + output to `~/.claude/PAI/MEMORY/WORK/{slug}/load-test-result.txt`.

If >60s: profile via `--prof` or add CTE optimization to the predicates. File as MEDIUM finding in the audit report.

---

## Phase sequence (R1 → R6)

### R1 — F4 dashboard route (~3h)

**Order:** API route first, then page, then deploy + verify via Interceptor.
**Auto-commit per file:** `feat(forward-test): F4 R1 — {file} (closes related followup)`.
**Engineer-as-Cato (or real Cato) audit gate** after R1: read the deployed page via Interceptor, verify against the layout spec above.

### R2 — F5 FindStrategy bench-first (~2h)

**Order:** Modify Recommend.ts → update Workflow docs → test with Telegram-side invocation against current empty-bench state (expect "⚠️ NO FORWARD-TESTED STRATEGIES" output for every firm).
**Strategic side-task:** refactor `enrollFirm` two-phase-loops bug per PR #266 LEARN entry.

### R3 — F6 audit cohort (~1.5h)

**Order:** Modify PostMarketCheck SQL → synthetic post-market test with one bench-fill row → confirm fidelity-alarm cohort excludes bench but split-report includes it.

### R4 — F7 weekly digest cron (~2h)

**Order:** Write digest TS → wrapper.sh → timer/service unit files → SCP + enable on dora → manual smoke-test invocation → confirm STARTING/FINISHED Telegram lines.

### R5 — 50-row load test (~1h)

**Order:** Docker fixture spin-up → seed 50 rows → time full pipeline → capture results.

### R6 — Real-Cato re-audit (FU #261, ~1h, calendar gate)

**Earliest fire:** 2026-05-16T18:47 MDT (codex quota reset). Spawn `Agent(subagent_type="Cato", description="Real-Cato re-audit of PR #260 + #266", prompt="...")`. Audit prompt identical to the Engineer-as-Cato prompt from the original session (`HANDOFF-2026-05-15C` final-audit text). Capture verdict as a comment on PR #260 (or open a fresh follow-up issue if critical findings surface). Close #261 on completion.

---

## Acceptance — session complete when ALL of:

- [ ] R1: F4 dashboard route deployed to dora; `https://ralph.rhds.dev/forward-test` returns 200 + renders 6 firm cards + bench table; Interceptor screenshot captured
- [ ] R2: F5 FindStrategy queries `forward_test_bench` first; tiered "Forward-tested vs Backtest-only" output verified via Telegram invocation
- [ ] R2 strategic: `enrollFirm` refactored to single-pass; new integration test "same firm receives 3 distinct winners, no duplicates" green
- [ ] R3: F6 PostMarketCheck excludes bench fills from fidelity-alarm cohort + reports bench cohort separately
- [ ] R4: `forward-test-weekly-digest.timer` enabled on dora; next firing Mon 2026-05-18 12:00 UTC; manual smoke-test exits 0 with STARTING + FINISHED Telegram lines
- [ ] R5: 50-row load test exits <60s; timing captured in ISA
- [ ] R6: real-Cato re-audit of PR #260+#266 verdict captured; #261 closed
- [ ] PR (or PRs) merged to main; CHANGELOG / PROJECTS.md updated; Telegram digest sent

---

## What's explicitly OUT of scope (queue for later)

- F8 sim_account provisioning (SimRalph-21..30) — **operator task**, requires Tradovate-side seat creation
- Bumping `forward_test_config.target_*` back to 5/firm — wait for F8
- `session_events` table writer (#262) — wait for 1+ graduation cycle of real data
- Schema-snapshot refresh cron (#263) — low priority, file after first month of timer firings
- Dedupe redundant unique index (#265) — pure tech-debt cleanup

---

## Heartbeat cadence

Telegram every ~60 minutes with: phase, ISCs passed / total, elapsed time, last-commit hash. Use the same `ssh dora 'set -a; source ~/live/ralph-trades-v3/.env; ...'` pattern from PR #260 work.

Sleep well, Jonathan. Wake up to F4-F7 done. 🌙
