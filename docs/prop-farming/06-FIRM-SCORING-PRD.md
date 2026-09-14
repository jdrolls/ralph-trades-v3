# 06 — Firm Scoring Automation PRD

**Version:** 1.0
**Date:** 2026-04-17
**Owner:** Jonathan
**Status:** Draft — awaiting benchmark before rollout

---

## 1. Problem

As of 2026-04-17, the multi-firm scoring system (V4.1.11) is built but **not wired up**:

| Metric | Current | Target |
|---|---|---|
| Winners scored against non-Apex firms | 158 of 6,780 (2.3%) | 100% of non-archived |
| Scoring automation | Manual CLI, top-100 default | Nightly sweep, full coverage |
| Account sizes covered | 50K only | 50K + 100K |
| Staleness detection | None — `scored_at` only tracks wall-clock | Data-range aware |
| Dashboard state for unscored winners | Invisible (INNER JOIN) | "Pending" badge |
| New firm onboarding | Ad-hoc, no runbook | Repeatable checklist |

**Consequence:** Per-firm leaderboards are survivorship-biased to Apex winners (the `--top 100 ORDER BY apex_potential_score` default). Strategies that would win under MFFU's loose rules but lose on Apex never appear on any leaderboard.

## 2. Goals

### Must have (v1)
1. **Automatic nightly catch-up** — every non-archived winner scored against every configured firm × (50K, 100K) within 7 days of discovery.
2. **Staleness invalidation** — when IBKR backfill extends history, old scores are re-computed automatically.
3. **Visible coverage on dashboard** — user can distinguish "scored poorly" from "not yet scored" from "unscorable."
4. **One-command firm onboarding** — adding a new firm requires only a code change + a single backfill command; nightly takes over from there.
5. **CPU isolation** — scorer does not starve discovery workers.

### Non-goals (explicit)
- **Real-time / on-insert scoring.** 24h turnaround is acceptable. Can be added later if a use case demands it.
- **Forward-testing under firm rules.** This is pure post-hoc simulation on historical bars.
- **Per-account-size scoring beyond 50K/100K.** 25K and 150K exist but have no active deployment plan.
- **Redesigning the scoring math.** `score_winner_for_firm()` is treated as a black box.

## 3. Architecture

### 3.1 Component diagram

```
                                                    ┌──────────────────────────┐
ralph-firm-score.timer ── 01:30 UTC ──► scorer ────►│  winner_firm_scores      │
                                         daemon     │  (score_version,         │
                                           │        │   data_end_timestamp,    │
                                           │        │   error_message added)   │
                                           ▼        └──────────────────────────┘
              ┌────────────────────────────────────┐              │
              │  Priority queue (in-memory):       │              │
              │    1. unscored (most recent wins)  │              │   LEFT JOIN
              │    2. stale (data extended)        │              │
              │    3. version mismatch (rules     │              ▼
              │       changed)                     │    ┌──────────────────┐
              │  Hard cap: --max-hours=4           │    │  /prop-farm API  │
              └────────────────────────────────────┘    │  (shows pending/  │
                                                        │   stale/error)   │
                                                        └──────────────────┘
```

### 3.2 Design decisions and why

| Decision | Rationale |
|---|---|
| **Nightly sweep, not on-insert hook** | Decouples scoring from discovery; no coupling risk; matches `winner-reeval`/`winner-refresh` pattern. 24h lag acceptable for a validation layer. |
| **Single process, not parallel** | Discovery already uses 12 workers on 16-core VPS. A parallel scorer during the 01:30–05:30 window risks CPU contention. Start single-threaded + `nice`; add parallelism only after measuring. |
| **Priority queue in the daemon, not a table** | Avoids introducing a `firm_scoring_queue` table with its own consistency issues. The priorities are derivable from existing columns. |
| **`score_version` column on rows** | Bumping the version in code triggers re-scoring next night. No manual TRUNCATE; no ad-hoc SQL. Firm-rule changes become a one-line commit. |
| **`data_end_timestamp` on rows** | Stale detection without a wall-clock heuristic. Re-score only when data actually changed. |
| **`error_message` on rows** | Parameter-schema drift failures become visible (row exists, score null, error text present) instead of silently skipped. |
| **LEFT JOIN on dashboard** | "Pending" and "error" are first-class states the user can see. |

## 4. Schema changes

**Migration:** `engine/migrations/add_firm_scoring_metadata.sql`

```sql
ALTER TABLE winner_firm_scores
  ADD COLUMN IF NOT EXISTS data_end_timestamp TIMESTAMP,
  ADD COLUMN IF NOT EXISTS score_version     SMALLINT NOT NULL DEFAULT 1,
  ADD COLUMN IF NOT EXISTS error_message     TEXT,
  ADD COLUMN IF NOT EXISTS scoring_duration_ms INTEGER;

CREATE INDEX IF NOT EXISTS idx_wfs_stale
  ON winner_firm_scores (data_end_timestamp)
  WHERE error_message IS NULL;

CREATE INDEX IF NOT EXISTS idx_wfs_version
  ON winner_firm_scores (firm, score_version);
```

**Code constants** (`engine/src/core/firm_configs.py`):
```python
CURRENT_SCORE_VERSION = 1  # Bump when firm configs change
```

**No changes to existing columns** — purely additive, backward-compatible.

## 5. Components

### 5.1 Scorer daemon — `scripts/firm_score_worker.py`

**CLI contract:**
```bash
python scripts/firm_score_worker.py \
  --max-hours 4 \
  --account-sizes 50000,100000 \
  [--firm tradeify]       # optional — default all firms
  [--priority unscored]   # optional — unscored|stale|version|all
  [--dry-run]
```

**Pseudocode:**
```python
deadline = now() + max_hours_hours
latest_bar_date = query_latest_ibkr_bar()

queue = build_priority_queue(
    unscored=get_unscored_winners(),          # winners with no row for any firm/size
    stale=get_stale_rows(latest_bar_date),    # data_end < latest_bar - 1 day
    version_mismatch=get_version_mismatch(),  # score_version < CURRENT_SCORE_VERSION
)

for (winner_id, firm, account_size) in queue:
    if now() >= deadline:
        log_telegram("firm_score: time budget hit, {scored}/{total} done")
        break

    try:
        result = score_winner_for_firm(winner_id, firm, account_size, db)
        upsert(result, data_end_timestamp=latest_bar_date,
               score_version=CURRENT_SCORE_VERSION)
    except Exception as e:
        upsert_error(winner_id, firm, account_size, error_message=str(e))

log_telegram("firm_score: {scored} scored, {errors} errors, {pending} remaining")
```

**CPU isolation:**
- Wrapper script runs `nice -n 15 ionice -c 3 python scripts/firm_score_worker.py ...`
- No direct invocation in service file; wrapped in `scripts/run-firm-score.sh` for clarity.

### 5.2 Systemd units

**`scripts/systemd/ralph-firm-score.service`** (user-level):
```ini
[Unit]
Description=Ralph multi-firm winner scoring
After=network.target postgresql.service
# Don't run during data refresh window
ConditionPathExists=!/tmp/ralph-data-refresh.lock

[Service]
Type=oneshot
WorkingDirectory=/home/administrator/live/ralph-trades-v3/engine
Environment=POSTGRES_HOST=localhost
Environment=POSTGRES_PORT=5432
Environment=POSTGRES_USER=ralph
Environment=POSTGRES_PASSWORD=ralph
Environment=POSTGRES_DB=ralph
ExecStart=/home/administrator/live/ralph-trades-v3/scripts/run-firm-score.sh --max-hours 4
StandardOutput=journal
StandardError=journal
```

**`scripts/systemd/ralph-firm-score.timer`:**
```ini
[Unit]
Description=Nightly firm-score sweep

[Timer]
# 01:30 UTC — after winner-reeval (23:30) and live-eval (00:30),
# before US session prep. Randomized jitter to avoid collision.
OnCalendar=*-*-* 01:30:00 UTC
RandomizedDelaySec=300
Persistent=true

[Install]
WantedBy=timers.target
```

Reuses explicit `Environment=` pattern per CLAUDE.md gotcha #41 (weekend-refresh service).

### 5.3 One-time backfill script — `scripts/backfill_firm_scores.py`

Thin wrapper around `firm_score_worker.py` with:
- No time cap (`--max-hours 999`)
- Writes progress to `logs/firm_backfill_YYYYMMDD.log`
- Sends Telegram on completion with coverage report

### 5.4 Dashboard changes

**API (`api/src/index.ts` around line 2810):**
- Change firm leaderboard query from INNER JOIN to LEFT JOIN on `winner_firm_scores`.
- Add computed status column:
  ```sql
  CASE
    WHEN wfs.error_message IS NOT NULL     THEN 'error'
    WHEN wfs.contract_compatible = false   THEN 'incompatible'
    WHEN wfs.data_end_timestamp < (SELECT MAX(...) FROM ibkr_bars) - interval '1 day'
                                            THEN 'stale'
    WHEN wfs.id IS NULL                     THEN 'pending'
    ELSE 'scored'
  END as firm_score_status
  ```

**Frontend (`dashboard/src/app/prop-farm/page.tsx` + leaderboard):**
- Add status badge next to score column.
- Add coverage header: `Scored 2,340 of 6,780 (35%) — last sweep 2026-04-17 01:34 UTC`.
- Filter chip: "hide pending" toggle.

### 5.5 Telemetry

Each nightly run writes one row to a new table `firm_score_runs`:
```sql
CREATE TABLE firm_score_runs (
  id           SERIAL PRIMARY KEY,
  started_at   TIMESTAMP NOT NULL,
  finished_at  TIMESTAMP,
  scored       INTEGER DEFAULT 0,
  errors       INTEGER DEFAULT 0,
  skipped      INTEGER DEFAULT 0,
  time_budget_hit BOOLEAN DEFAULT false,
  unscored_remaining INTEGER
);
```

Dashboard shows sparkline of nightly throughput. Health check alerts if `unscored_remaining` doesn't trend down week-over-week.

## 6. Rollout

### Phase 0 — Benchmark (before writing any code)
**Goal:** ground-truth the compute estimate before committing architecture.

```bash
ssh ralph-discovery 'cd ~/live/ralph-trades-v3/engine && \
  time python ../scripts/score_winners_for_firms.py --top 20 --account-size 50000 --dry-run'
```

- Record: seconds/winner/firm × firms × sizes.
- Expected: 1–5 s/op based on existing script output.
- Extrapolate to full universe (non-archived × 5 firms × 2 sizes).
- **Decision gate:** if full run > 20 h single-threaded, add `--workers N` parallelism to v1 spec.

### Phase 1 — Migration + code
1. Write migration → apply on VPS.
2. Build `firm_score_worker.py`.
3. Test locally? No — local venv broken (memory confirms). Test on VPS with `--dry-run --max-hours 0.1`.

### Phase 2 — Backfill
1. Stop nothing. Run `scripts/backfill_firm_scores.py` on VPS in `tmux`.
2. Monitor Telegram for errors/progress.
3. Acceptance: `unscored_remaining = 0` for all non-archived winners × all firms × {50K, 100K}.

### Phase 3 — Automation on
1. Install + enable `ralph-firm-score.timer`.
2. Let it run for one week; verify nightly sweeps catch new winners within 24h.
3. Add health check to alert on `time_budget_hit=true` three nights running.

### Phase 4 — Dashboard
1. Ship LEFT JOIN + status column + coverage header.
2. Verify "pending" count shrinks as nightly sweeps run.

## 7. Risks and mitigations

| Risk | Likelihood | Mitigation |
|---|---|---|
| Nightly run CPU-steals from discovery | Medium | `nice -n 15 ionice -c 3`; run at 01:30 UTC (low discovery load window); hard 4h cap |
| Parameter-schema drift crashes scorer mid-run | Medium | try/except per op; write `error_message`; continue |
| Firm config change invalidates thousands of rows overnight | Low | `score_version` re-score staggered over multiple nights via `--max-hours` cap |
| IBKR data ending early produces bad scores (gotcha: Jan-29 incident) | Medium | `data_end_timestamp` records actual data range used; stale check re-scores when extended |
| Backfill blocks engine during RTH | Low | Backfill runs in `tmux` manually; user controls timing; `nice`'d anyway |
| `winner_firm_scores` grows unbounded (6,780 × 5 × 2 = 67,800 rows; plus re-scores over versions) | Low | Single row per (winner, firm, account_size) — upsert not append. Max ~100k rows. Irrelevant. |
| Scoring math non-deterministic | Unknown | **Phase 0 verification:** run same winner twice, compare. If non-deterministic, freeze `np.random.seed()` at call site. |
| Dashboard LEFT JOIN slow on 67k+ rows | Low | Existing indexes `idx_wfs_firm_score (firm, eval_score DESC)` cover the query. Add `EXPLAIN ANALYZE` check. |

## 8. Success metrics

- **Coverage:** ≥99% of non-archived winners scored against every configured firm within 7 days of discovery.
- **Freshness:** 0 winners with `data_end_timestamp < latest_bar_date - 2 days` during steady state.
- **Onboarding time:** new firm → full coverage in ≤3 days without manual intervention after code merge.
- **No discovery regression:** worker throughput (runs/hour) unchanged week-over-week after Phase 3.

## 9. Open questions

1. Is `score_winner_for_firm()` deterministic? (Phase 0 answers this.)
2. Do we score `apex` (the Apex firm row) into `winner_firm_scores` for consistency, or keep it in `winners.apex_potential_score`? **Recommendation:** score Apex too, so the leaderboard query is uniform across firms.
3. Do we re-score archived winners if un-archived later? **Recommendation:** yes — archival is recoverable; the scorer skips only `status='archived'` at query time.
4. What happens when a firm is *removed* (firm shuts down)? **Recommendation:** keep historical rows, stop writing new ones; dashboard filters by `firm IN (active_firms)`.

## 10. Out of scope (for later)

- **Real-time on-insert scoring.** Add when a user story requires < 24h turnaround.
- **Per-strategy-family firm scoring** (e.g., Tradeify rejects all ORB; skip them entirely). Current design scores everything, dashboard filters.
- **Firm-specific discovery loops** (run the bandit against Tradeify rules directly). Much bigger project.
- **Payout projection / ROI dashboard.** Separate feature.
