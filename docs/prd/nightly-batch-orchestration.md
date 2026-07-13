# Nightly Batch Orchestration + Heavy-Job Parallelization — PRD

**Status:** Approved for implementation (Jonathan, 2026-06-08)
**Owner:** Ralph Trades / NJustice Ventures
**Version:** v1.0
**Author:** DORA — measured-profile design from the 2026-06-08 PostMarketCheck session
**Implementation Tier:** E4 (systemd orchestration + engine refactor + cron retirement + Claude-agent trigger)

---

## 0. How to Read This PRD

A fresh agent picking this up cold should be able to ship Phases 1→6 in order. Every number in this PRD was **measured** on dora during the 2026-06-08 session, not estimated. Where a value still needs confirming, it is an explicit task in Phase 5, not an assumption.

**Canonical artifacts referenced:**
- Heavy daily scripts: `scripts/refresh_winner_scores.py`, `scripts/edge_validate.py`, `scripts/execution_verify.py`, `scripts/post_market_audit.py`
- Existing parallel framework to reuse: `engine/src/coordinator.py` (`multiprocessing.Process`, `_spawn_*_worker`, `--workers N`)
- Coordinator pause reconciler: `scripts/coordinator-market-schedule.sh` (controls `ralph-engine.service`)
- Daily backfill: `scripts/daily-ibkr-backfill.sh`
- PostMarketCheck skill: `~/.claude/skills/PostMarketCheck/` (Claude-side)
- Current scattered timers: `ralph-daily-ibkr-backfill`, `ralph-link-roundtrip`, `ralph-execution-verify`, `ralph-edge-validate`, `ralph-archetype-verify`, `ralph-winner-refresh`, `ralph-ft-funnel`

---

## 1. Executive Summary

Ralph runs ~7 heavy daily jobs (IBKR backfill, winner-refresh, P2 execution-verify, P1 edge-validate, archetype-verify, link-roundtrip, PostMarketCheck audit) on **independent systemd timers scattered through the evening**. They collide with the always-on discovery engine (`ralph-engine`, 12 workers, ~28 GB of 31 GB), which during off-hours owns the box. The result (observed 2026-06-08): **winner-refresh timed out at its 2 h cap, execution-verify at its 1 h cap, edge-validate ran 2 h+** — all starved on CPU and memory by the coordinator, leaving the FT-pipeline soak with **no verdicts accrued** and winner scores stale.

Two root causes, both measured:
1. **Scheduling:** the jobs run *after* the coordinator's market-pause window ends (14:15 MST), so they fight the engine instead of getting a clean window.
2. **Single-threaded scripts:** `refresh_winner_scores.py`, `edge_validate.py`, `execution_verify.py` have **zero parallel primitives** — each burns ONE core (53 / 26 / 14 CPU-min respectively) while 15 cores sit idle. On a *fully freed* box winner-refresh still took ~40 min single-threaded.

This PRD specifies a **single nightly-batch orchestrator** that (a) pauses the engine, (b) runs the heavy jobs in dependency order with the heavy ones **parallelized internally across the 16 cores**, sharing one backtest pass, (c) resumes discovery on completion. It also **fixes the PostMarketCheck cron** (which has never actually run the audit — see §2.4) by folding the deterministic audit into the pipeline and firing the Claude skill as a remote session last.

**Projected impact:** nightly batch **~90 min → ~15–20 min**, zero coordinator contention, discovery reclaims ~13–15 h/night, FT-pipeline verdicts accrue reliably.

**Post-split update (2026-07-13, #1046):** the standalone market-hours reconciler now defaults to keeping discovery running 24/7 because ralph-discovery no longer shares a host with the live executor. Set `RALPH_COORDINATOR_MARKET_PAUSE=true` only to restore the legacy Mon-Fri 08:00–16:15 ET pause; nightly-batch retains its own explicit coordinator management.

---

## 2. Measured Current State (dora, 2026-06-08)

### 2.1 Machine
- **16 cores, 31 GB RAM, 0 swap.** Disk: `/dev/vda3`, 393 G (82% full). Page cache ~16 GB.
- `ralph-engine` (discovery coordinator): `python -m src.coordinator --workers 12`, `Nice=5`, targets **~28 GB** (12 × ~2 GB + ~4 GB). With 0 swap, the box has ~3 GB headroom when the engine runs → heavy jobs starve on **memory and CPU**.

### 2.2 Heavy daily-job profile (measured)

| Job | When now (MST) | CPU time | Mem peak | Wall (clean, 1-core) | Parallelized? |
|---|---|---|---|---|---|
| IBKR backfill | 16:30 | ~5 min | low | ~16 min | network/IO |
| link-roundtrip | 16:35 | ~46 s | low | ~11 min | DB-bound (light) |
| execution-verify (P2) | 16:45 | ~26 min | 958 MB | ~49 min | **NO (single-thread)** |
| edge-validate (P1) | 17:45 | ~14 min | 805 MB | ~40 min | **NO (single-thread)** |
| archetype-verify | 17:55 | ~30 s | low | ~2 min | reuses evidence (light) |
| winner-refresh | 05:00 | ~53 min | 1.0 GB | ~60 min | **NO (single-thread)** |
| PostMarketCheck audit | 14:30 | ~? (≈11 min wall) | mod | ~11 min | re-runs backtests |
| ft-funnel | 07:00 | ~12 s | tiny | ~1 min | read-only (light) |

### 2.3 The bottleneck is single-threadedness, not I/O
`grep -cE 'multiprocessing|ProcessPool|concurrent.futures|--workers'` on the three heavy scripts = **0**. winner-refresh observed at **100% of one core, 47 threads, 15 cores idle**. Its ~53 CPU-min *is* its wall floor regardless of how empty the box is. The parallel framework **already exists** in `engine/src/coordinator.py` and is unused by these scripts.

### 2.4 PostMarketCheck cron is broken (mislabeled)
The crontab line tagged `# Post-market check (6 PM ET = 22:00 UTC)` actually runs `live-trading-check.sh` (the health/reverse-check), **not** `post_market_audit.py`. **No cron has ever run the audit** — hence the manual invocations. The full audit is a Claude *skill* (classification, GitHub-issue filing, MEMORY report, forensics); a plain cron can run the deterministic script + Telegram but not the skill's intelligence.

### 2.5 Triple backtest duplication
`post_market_audit.py --run-backtests`, `execution_verify.py` (P2), and `edge_validate.py` (P1) each regenerate per-strategy backtest signals/counterfactuals on the same strategies + bars. Three independent backtest passes over the same data per night.

### 2.6 Data freshness — no settlement gate (Phase 5 — analyzed; see settle-confirm doc)
The daily IBKR backfill is a *"light-touch refresh of the `_stitched.parquet` cache"* (1-min stitched bars) — but note it fetches `useRTH=False` full **electronic-session** bars (naive-UTC), not RTH, and the engine's canonical "session close" is **16:59 ET** (`loader.py`, Apex flatten), not 14:00 MST. The 22:30 UTC backfill slot is arbitrary evening convenience, not a settle gate. Nothing in the pipeline consumes official settlement prices. **Implication:** the batch can start at **14:05 MST** — and Phase 5's timer-offset analysis shows this is safe *by construction*: the batch (20:05 UTC MDT / 21:05 UTC MST) always fires **before** the day's 22:30-UTC backfill, so it only ever reads the **prior** trading day's already-complete cache. The residual finality guarantee (a completed day's bars are stable + captured through session close) is checked by the read-only [`scripts/settle_confirm.py`](../../scripts/settle_confirm.py) — full corrected analysis + CME per-product settlement reference in [`nightly-batch-settle-confirm.md`](./nightly-batch-settle-confirm.md).

---

## 3. Goals / Non-Goals

**Goals**
- One orchestrated nightly batch starting **14:05 MST** (right after close), finishing in **~15–20 min**.
- Heavy jobs parallelized across cores; box fully utilized; engine off for the batch.
- Resume discovery on **actual completion** (event-gated), not a fixed clock.
- Fix the PostMarketCheck audit so it runs automatically; fire the Claude forensic skill **last**, after reconciled data exists.
- One backtest pass shared by P2 + P1 + audit.
- Retire the scattered timers + the mislabeled PMC crontab line.

**Non-Goals**
- No change to live-execution behavior, the executor, or the FT-pipeline cutover flag (`invariant_enforced`).
- No change to discovery algorithm; only *when* it pauses/resumes.
- Not touching the Sunday weekly re-baseline backfill (separate concern).

---

## 4. Design

### 4.1 Orchestrator (`ralph-nightly-batch`)
A single systemd `oneshot` service + timer (`Mon-Fri 14:05 MST` = 20:05 UTC; **note America/Denver DST** — timer must be `OnCalendar` in a TZ-aware form or computed in the wrapper, not a fixed UTC hour, since MST/MDT shifts the UTC offset).

Sequence (the wrapper, `scripts/nightly-batch.sh`, mirrors the manual sequence proven this session):
1. **Stop** `ralph-coordinator-schedule.timer` then `ralph-engine.service` (frees ~28 GB + 16 cores). Idempotent; fail-safe.
2. **Shared data pre-load + resample** → warm cache (one pass; avoids each job re-reading 1.1M-bar parquets cold).
3. **One backtest pass** per active strategy → shared artifact consumed by P2 / P1 / audit (§4.3).
4. **DAG pipeline** (§4.2) with each heavy job internally parallelized (§4.4), jobs run mostly sequentially to avoid oversubscribing 24 workers on 16 cores.
5. **Deterministic PMC** (`post_market_audit.py` + `send_post_market_telegram.sh`).
6. **Restart** `ralph-engine.service` + `ralph-coordinator-schedule.timer` — **in a `trap`/`finally` so discovery ALWAYS comes back, even on a job failure** (the single most important safety property; tonight a human had to remember this).
7. **Fire the Claude PMC skill** as a remote session (§4.5) — last, reading fully reconciled data.

### 4.2 Dependency DAG
```
backfill (stitched bars) ─┬─→ winner-refresh ───────────────┐
                          ├─→ edge-validate (P1) ───────────┤  (consume shared backtest)
                          ├─→ link-roundtrip → exec-verify (P2) → archetype-verify
                          └─→ PMC audit (reads P2 output; NO re-backtest) → Telegram
                                                              ↓
                                            ralph-engine RESTART (on completion)
                                                              ↓
                                            Claude PMC skill (forensics/issues/report)
```

### 4.3 Shared backtest pass (dedup §2.5)
Generate the per-strategy backtest signals/counterfactual ONCE into a shared artifact (in-memory handoff or a run-scoped parquet/table). P2 reads it for T0/T1/T2, P1 for edge, the audit for A–H. Removes triple compute and guarantees the audit and the scorer agree.

### 4.4 Heavy-job internal parallelization (the ~10× win)
Refactor `refresh_winner_scores.py`, `edge_validate.py`, `execution_verify.py` to fan their independent per-winner / per-seat backtests across a worker pool — reuse `engine/src/coordinator.py`'s `multiprocessing` pattern, or a `concurrent.futures.ProcessPoolExecutor(max_workers=N)` over the work-list. Load each instrument's bars **once** into shared memory; do not re-load per worker. Batch/serialize DB writes to avoid write contention.

Projected (CPU-min ÷ ~12 workers):

| Job | Now | Parallel |
|---|---|---|
| winner-refresh | ~60 min | **~5 min** |
| execution-verify | ~49 min | **~3 min** |
| edge-validate | ~40 min | **~2 min** |

Memory: 12 workers × ~2 GB ≈ 24 GB < ~28 GB free (engine off). Worker count configurable (`--workers`, default ~12, leave 2–4 cores for OS/DB/dashboard).

### 4.5 PostMarketCheck split
- **Deterministic layer (in orchestrator):** `post_market_audit.py` + `send_post_market_telegram.sh` — fixes "the audit never runs."
- **Intelligent layer (Claude remote session, fired last):** the full skill — classification nuance, GitHub-issue filing, MEMORY report, forensic investigation (e.g., the gold-phantom dig). Triggered after the pipeline + engine restart so it reads reconciled data. Mechanism: scheduled Claude agent / RemoteTrigger (not a plain cron — the skill needs Claude).

### 4.6 Retire the scattered surfaces
Remove/disable the 6 independent heavy-job timers + the mislabeled `# Post-market check` crontab line. The orchestrator is the single entry point. (Keep the lightweight always-on timers: nt-reconciler, canary, health-check, prop-farm-balance, etc.)

---

## 5. Phases (implementation order)

- **Phase 1 — Orchestrator skeleton.** `scripts/nightly-batch.sh` + `ralph-nightly-batch.{service,timer}`. Stop-engine → run existing jobs sequentially (unparallelized, current scripts) → **restart-engine-in-trap** → done. DST-aware 14:05 MST schedule. Ships the contention fix immediately even before parallelization. Per-job timeouts sized generously (winner-refresh 90 min etc.) as a safety net, but the trap guarantees engine restart regardless.
- **Phase 2 — Parallelize the 3 heavy scripts** (§4.4). ✅ **SHIPPED**: winner-refresh in #537/#538/#539; edge-validate + exec-verify in #544/PR #547 (fork-pool `--workers`, batch passes `${..._WORKERS:-8}`, wrappers default 1; real-data byte-identical determinism gate proven on dora). #547 also added **chunked persist** to edge_validate (`--chunk-size` 50) — live OBSERVE found batch-end persist discarded ALL computed verdicts on a timeout, so the ~9.7k `discovered` first-drain progresses durably night-by-night rather than finishing in one cap window; steady-state meets §6's <10 min. Follow-up #548: `run_one_job` must kill the wrapper's process group on timeout (orphaned grandchild scorer).
- **Phase 3 — Shared backtest pass** (§4.3) — dedup P2/P1/audit onto one pass.
- **Phase 4 — PMC split** (§4.5): deterministic in-pipeline + Claude remote session last. Retire the mislabeled crontab line.
- **Phase 5 — Settle-confirm + start-time finalize.** ✅ **Analysis + tooling shipped** (`scripts/settle_confirm.py` + `nightly-batch-settle-confirm.md`): the 14:05 start is safe *by construction* (batch fires before the day's 22:30-UTC backfill → reads prior-day-complete cache), and the read-only settle-confirm tool checks a completed day's bars are stable (bit-identical re-fetch) + complete (reach the 16:59-ET / early-close session close), fail-loud. CME per-product settlement reference table documented as source of truth. ✅ **Live-empirical confirmation done 2026-07-05** (ralph-live IB Gateway): 5/5 core instruments PASS on stability + completeness + cache-check for a clean full day (2026-07-01), early-close path exercised (2026-07-02); one isolated GC 2026-07-02 evening cache-truncation surfaced → #925 (cache-ingestion, not settlement-timing). Phase 5 empirical AC **confirmed** — see `nightly-batch-settle-confirm.md` §5.
- **Phase 6 — Retire scattered timers** (§4.6) once the orchestrator is proven for ≥3 sessions.

---

## 6. Acceptance Criteria

- [ ] Nightly batch runs Mon-Fri starting 14:05 MST (DST-correct), completes < 25 min.
- [ ] `ralph-engine` is **always** restarted at batch end (proven by killing a mid-batch job → engine still comes back).
- [ ] winner-refresh / exec-verify / edge-validate each complete < 10 min and produce **output identical** to the single-threaded version on a fixed test date.
- [ ] Peak memory across the batch stays < 28 GB (no OOM on the 0-swap box).
- [ ] PostMarketCheck audit runs automatically every weekday (Telegram delivered) + the Claude forensic session fires last.
- [ ] FT-pipeline verdicts (execution_status) accrue every weeknight (no timeouts).
- [ ] The mislabeled `# Post-market check` crontab line + the 6 scattered heavy-job timers are retired.
- [ ] Discovery resumes on completion (~15:30 MST) and runs uninterrupted overnight.

---

## 7. Risks / Open Items

- **DST:** the schedule must track America/Denver, not a fixed UTC hour (MST=UTC−7, MDT=UTC−6). Use a TZ-aware `OnCalendar` or compute in-wrapper.
- **DB write contention** under parallel workers — serialize/batch writes; the executor is live (different tables), but confirm no lock contention with `live_strategies`.
- **Determinism** — parallelized backtests must produce bit-identical scores vs single-threaded (Phase 2 gate).
- **Engine restart safety** — the `trap`-based restart is load-bearing; test the failure path explicitly.
- **Shared-backtest correctness** — P2/P1/audit have subtly different windows/filters; the shared pass must satisfy all three or fall back per-consumer.
- **Claude remote-session trigger** — needs a reliable headless-Claude mechanism on schedule (validate it fires; the current "DORA cron" path was never working for PMC).

---

## 8. Source

Designed in the 2026-06-08 PostMarketCheck session (all profiling measured live on dora). Companion memory: `reference_ralph_gold_pnl_phantom_473` (the session's other finding). The manual stop-engine → run → restart sequence proven that night is the orchestrator's reference implementation.
