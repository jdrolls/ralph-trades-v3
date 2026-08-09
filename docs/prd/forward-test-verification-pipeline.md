# PRD — Forward-Test → Evidence-Based Verification Pipeline

> **Status:** Draft for review · **Author:** Dora (with Jonathan) · **Date:** 2026-06-06 · **Effort to build:** multi-PR epic
> **Supersedes:** the ~2-week calendar bench soak as the pre-live gate.
> **Grounding:** every current-state claim below was verified against the live codebase / dora Postgres / dora systemd on 2026-06-06 by eight read-only research+analysis agents. File:line refs are from that read, not from memory.

> **⚠️ Update (2026-07-22 · #1174):** Two things changed since this 2026-06-06 draft. **(1)** The canonical go-forward model is now `docs/prd/pipeline-levels-rebuild.md` (Levels L0–L3), which supersedes this PRD's open phases P2–P5. **(2)** The **execution-verify gate is now fidelity-only** as of #1174 (PR #1175, merged & deployed): the realized-P&L gate (#736 net-P&L floor + edge-capture fraction) and the legacy `t1_rate ≥ 90%` tick-band gate were **REMOVED** — verification answers *"does live execute like the backtest?"* only, and **profitability moved to a separate, not-yet-built strategy-selection layer.** Current fidelity gate set (source of truth = `scripts/execution_verify.py::decide_execution_verdict`): **T0** (→ quarantine), **min-matched**, **coverage** (under-exec), **unmatched-live** (over-exec), **median entry/exit fill-delta**, and the **added p95 fill-delta tail guard** (`DEFAULT_FILL_DELTA_TAIL_MULT=4.0`). `t1_rate`, T2, seat regime/session counts, unscorable-rate, and `live_pnl`/`bt_pnl`/`pnl_gap` are recorded, **non-gating diagnostics**. §8.2 / §13 / §15 / §16 below that describe `t1_rate` or P&L-gap as **gating** are **SUPERSEDED** — see the inline `[#1174]` notes. Small-N tail-guard follow-up: **#1178**.

---

## 1. TL;DR

Ralph's pre-live gate today is a **~2-week calendar soak**: a discovered winner sits on a SimRalph bench seat for 14+ days before it's trusted for live deployment. That single timer silently does **two unrelated jobs** — proving the strategy's *edge* is real (a statistical property) and proving Ralph can *execute* it faithfully (an engineering property). We split them into a four-state pipeline:

```
discovered → edge-validated → execution-verified → live
              (backtest, free)   (sim seat, fast)
```

- **edge-validated** — re-score the strategy in **backtest** on out-of-sample data that arrived *after* its discovery date. Free, unlimited, no sim seat. Catches overfit/decay.
- **execution-verified** — on a sim seat, score live fills vs backtest-intended trades with a **divergence-tier** rule (T0 fatal / T1 match / T2 slippage). Fast (trade-count-gated, not calendar-gated). Catches plumbing/fill loss.
- **live** — promoted only when both gates pass, per-seat, through one guarded write.

**The non-obvious wins, all confirmed in code:** the backtester needs **zero changes**; the graduation gate **already counts trades** (it's the `≥14 days` clause that's the pure calendar artifact); the bench already trades **identically to live**; and **two OOS scoring mechanisms already exist**. This is ~80% re-wiring, not a ground-up build. The genuinely new pieces are: the divergence-tier scorer, the split-table state machine, a guarded promotion-write, and a **permanent fleet-fidelity SLA** that keeps the whole thing from being circular.

---

## 2. Problem

The 2-week soak conflates two orthogonal properties:

| | Property | Kind | What it catches |
|---|---|---|---|
| **A** | Execution fidelity | Engineering | Does CrossTrade→NT→broker reproduce the backtest's intended trades? (fills, contract resolution, slippage, brackets) |
| **B** | Edge robustness | Statistical | Does the edge survive out-of-sample on data it wasn't fit to? (overfit, regime decay) |

Conflation costs:
- **Throughput** — ~20+ shared bench seats held hostage for weeks; slow strategies hog seats; fast strategies that could cycle 5× can't.
- **Debuggability** — no daily view of *which* strategies are validated and *why* the rest aren't.
- **Wrong unit** — "14 days" is a proxy for "enough trades across enough conditions." That's a **statistical** requirement wearing a **calendar** mask.

---

## 3. Goals / Non-Goals

**Goals**
1. Replace the calendar gate with an **evidence gate**: matched-trade-count × condition-coverage, governed by measured fidelity tiers.
2. Make verification **fast and inspectable** — a daily surface of verified / pending(why) / failed(why), with an auto-bump loop cycling winners through seats.
3. Keep the out-of-sample robustness check — **relocated** to backtest holdout, never removed.
4. Reuse existing machinery (PostMarketCheck diff, OOS re-score, fill-truth work) wherever possible.

**Non-Goals**
- Changing the discovery engine, the winner-scoring rubric, or what makes a "winner."
- Changing the backtester's core math (confirmed: not needed).
- Changing live risk management for currently-live strategies (this governs *promotion*, not live risk).
- Any real-money behavior change at rollout — the new gate runs in **shadow** first.

---

## 4. First-Principles Framing

**A pre-live gate exists to reduce P(a strategy loses money live for a reason that was catchable in sim).** Those reasons decompose into five irreducible failure classes:

| Class | Failure | Caught by |
|---|---|---|
| **F1** | Edge never existed (overfit) | edge-validated |
| **F2** | Edge decayed (regime expiry) | edge-validated |
| **F3** | Execution translation loss (fills/routing) | execution-verified |
| **F4** | Infrastructure/plumbing failure | **continuous monitoring** (NOT the soak) |
| **F5** | Cost realism (slippage/spread) | execution-verified (T2 band) |

**The key realization:** the soak is *credited* with catching F4, but it doesn't — F4 is non-stationary and strategy-independent; a soak only *delays exposure*, it doesn't *buy down risk*. F4 belongs to the always-on monitors Ralph already runs (instrument-dark watchdog, deploy-parity cron, post-market audit). So the soak's only legitimate functions are F1/F2 (→ edge-validated) and F3/F5 (→ execution-verified).

**Soak-function verdicts** (what must stay time-based vs. become evidence-based):

| Soak function | Verdict | Replacement |
|---|---|---|
| Slippage/cost realism over calendar time | **SOFT** | accrues *per-trade*, not per-day → T2 band + matched-trade count |
| Contract-roll handling within a hold | **HARD but narrow** | not 2 weeks — just require the verify window to **intersect ≥1 roll** (or a roll-replay) |
| Broker/NT/CrossTrade degradation at week 3 | **ASSUMED** (false) | soak only delays exposure → continuous post-promotion monitor |
| Regime coverage | **SOFT** | coverage is window *content*, not *length* → explicit **≥K named regime buckets** |

**Minimal-sufficient gate:** trade-count + condition-coverage, **not** calendar. The `≥14 days` clause drops entirely. The *only* surviving time dependency is a surgical **contract-roll-observation guard**, satisfiable in hours-to-days.

---

## 5. Current-State Analysis (code-grounded)

### 5.1 Bench / forward-test mechanism
- **Enrollment:** `scripts/refresh_bench.ts` (Bun/TS picker, PR #379/#374): `runEnroll → enrollFirm → fetchTopCandidates` (top-100 winners by `apex_potential_score`) → `pickDiversifiedCandidates` → `tryEnrollOne` writes paired `forward_test_bench` (status=testing) + `live_strategies` (role=bench) rows.
- **Config/caps:** `forward_test_config` table (6 firms; per-firm `target_bench_size`, operationally 6). Diversity caps `refresh_bench.ts:81-85`: instrument cap `ceil(0.20×target)`, strategy-type cap `ceil(0.25×target)` — these bind *before* seat capacity; growing the bench needs more **unique** winners, not bigger caps.
- **Data model:** `forward_test_bench` is the lifecycle ledger; `enrolled_at` is the soak anchor; bench dates live **only** here, not on `live_strategies`. JOIN through `winners`+`runs` for strategy_type/instrument/timeframe.
- **The gate being replaced (graduation predicate):**
  `forward_score ≥ 0.70 AND sim_trade_count ≥ GREATEST(20, 6×expected_weekly) AND (CURRENT_DATE − enrolled_at) >= 14 days AND session-eligibility ≥ 70%`.
  **A trade-count component already exists.** The `>= 14 days` clause is the pure calendar artifact. Graduation only flips a status; it does **not** auto-promote to a real account — operators deploy manually via FindStrategy's bench-provisional tier with `--bypass-bench`. Graduation columns were ~0%-populated on dora.
- **Rotation/removal:** retire (decay/timeout/quarantine/dll) + rotate (threshold 0.15) predicates; auto-collapse prevented by the diversified picker + `MASS_DISABLE_THRESHOLD=10`.
- **Cron:** `forward-test-bench-refresh.{timer,service}` (00:00 UTC) → `-wrapper.sh` → `refresh_bench.ts full`.
- **Seats:** ~20+ shared `SimRalph-*` `role=bench` seats, **not firm-partitioned** (`findFreeBenchSeat` takes any free seat); firm lives only in `forward_test_bench.firm`.
- **⚠️ Critical:** the executor trades bench rows **identically** to live rows — `executor.py:820-827` filters only `is_enabled AND sim_accounts.is_active`, **no role filter**. `role='bench'` only governs sim-account routing + the refresh predicates. So "forward-testing" strategies already take real sim trades; **execution-verified is a scoring layer over an existing fill stream, not a new capability.**

### 5.2 Execution-fidelity machinery (already built)
- `post_market_audit.py` is the comparison engine — slices an absolute-date window (`:131-203`), pairs live trades to backtest-intended trades, and is the basis of PostMarketCheck's "did every live trade execute as the backtest would" attestation.
- Executor-side fill-truth already lands: #454 (exit fill = `nt_executions` truth), #458 (entry-fill band validator), #461 (basis-corrected `.v.0` mark), #466 (bar-time pairing, fixes the direction-mismatch false-positive).
- Ground-truth fills live in `nt_executions` (~89ms push via `ralph-nt-webhook`). Derived columns (`live_strategies.total_pnl`, `last_signal_time`) **drift** and must not be the source.
- **Reuse-vs-build gap:** the diff engine, pairing, and basis correction exist. New work = the **tier classifier** (T0/T1/T2) + a **per-strategy verdict** + the **false-positive quarantine**.

### 5.3 Backtester & data — **zero change needed**
- `evaluate_strategy_v5` (`engine/src/core/apex.py:2174`) and `VectorizedBacktester.run` (`engine/src/backtest/vectorized.py:345`) are **window-agnostic** — date windowing is always caller-side DataFrame slicing on the DatetimeIndex, never a parameter.
- The OOS pattern already runs in prod: `walk_forward_validate` (`main.py:923`, min-trades gate `:1039`) and `post_market_audit.py`. **Edge-validation = walk-forward with the split boundary changed from "% of bars" to `winners.created_at`.**
- Data is **fresh same-day**: daily IBKR backfill (Mon–Fri 22:30 UTC) merges into `<SYM>_stitched.parquet`, and the executor writes same-session `daily_bars` parquet. OOS re-scoring has data the same trading day.

### 5.4 OOS scoring mechanisms (already exist)
- `winners.forward_score` — re-backtest from `created_at`, via `scripts/refresh_winner_scores.py`. **This is OOS.**
- `forward_test_bench.forward_score` — real-sim expectancy ÷ frozen discovery snapshot.
- **⚠️ Trap:** `winner_reeval.py` re-backtests on **full rolling history** (overlaps training) — **NOT out-of-sample. Do not wire the edge gate to it.**

### 5.5 Schema (from `information_schema`, live `ralph` DB)
- Precedent for status enums: `prop_farm_accounts.status` (varchar + CHECK, 8 values).
- `winners` has `created_at`, `fresh_data_end` — but **no explicit discovery-data-end/training-end column** (that lives on `forward_test_bench.backtest_training_end_date`). Edge-validation needs an explicit per-winner discovery boundary.
- Per-seat reality: one winner = N `live_strategies` rows differing only by `sim_account_id`.

---

## 6. Proposed Pipeline

```
                 ┌────────────────────── winners.edge_status ──────────────────────┐
   discovered ──▶ edge_validated  (OOS backtest re-score; per-WINNER; free)          │
                 └─────────────────────────────────────────────────────────────────┘
                                  │  (assign a scarce SimRalph seat)
                                  ▼
                 ┌──────────── live_strategies.execution_status ───────────────────┐
   pending ────▶ execution_verified  (T0/T1/T2 from nt_executions; per-SEAT; fast)  │
                 └─────────────────────────────────────────────────────────────────┘
                                  │  (both gates pass, per-row, guarded write)
                                  ▼
                              promote to live  (real seat)
                                  │
                                  ▼
                 rolling post-promotion fidelity monitor → auto-demote on breach
```

**Two states on two tables, resolved per-row** (this is the corrected model — see §7).

---

## 7. Data Model (corrected after PLAN-end Advisor + Cato design review)

> ⚠️ The naïve design (one linear `winners.verification_status` enum) was **rejected at PLAN** by both the advisor and a cross-vendor design review. It collapses two differently-grained properties: edge-robustness is **per-winner** (a backtest fact), but execution-fidelity is **per-seat** (plumbing on a specific `sim_account` with its own routing/follower). Since one winner = N `live_strategies` rows, `execution_verified` on SimRalph-1 does **not** prove the same winner on SimRalph-7. A single winner-level enum literally cannot represent reality after a second-seat deploy.

**Corrected split-table model:**

| Column | Table | Grain | Values |
|---|---|---|---|
| `edge_status` | `winners` | per-winner | `discovered` → `edge_validated` → `edge_rejected` (non-terminal: re-enters on re-score) |
| `edge_validated_at`, `oos_trade_count`, `oos_expectancy`, `oos_ci_low` | `winners` | per-winner | metrics (`edge_validated_at` on a PASS only) |
| `edge_scored_at`, `edge_gate_version`, `edge_fill_model`, `edge_oos_start`, `edge_oos_end` | `winners` | per-winner | verdict provenance (#1470) — stamped on EVERY verdict incl. rejections/defers; trailing `?` = inferred backfill |
| `discovery_data_end` | `winners` | per-winner | the OOS boundary (NEW; backfill from `forward_test_bench.backtest_training_end_date` or `created_at`) |
| `execution_status` | `live_strategies` | per-seat | `pending` → `verifying` → `execution_verified` / `exec_failed` / `quarantined` |
| `execution_verified_at`, `t0_count`, `t1_count`, `t2_count`, `matched_trades`, `regime_buckets_covered`, `pnl_gap`, `fail_reason` | `live_strategies` | per-seat | metrics |

**Promotion = a per-row function of both:** a `live_strategies` row may go live only when its winner's `edge_status='edge_validated'` AND its own `execution_status='execution_verified'`.

**Design requirements baked in (from the two reviews):**

1. **No `'live'` in the verification vocab.** Liveness already derives from `is_enabled AND sim_accounts.is_active` — adding a verification `'live'` creates two sources of truth (the exact drift class we're avoiding). Verification *tops out at* `execution_verified`; deployment is a separate axis.
2. **DB-level invariant, not code-only** *(Cato critical #1)*: a trigger/constraint forbids `role='live' AND is_enabled=true` unless that row is `execution_verified` (and its winner `edge_validated`). The executor predicate is defense-in-depth; the DB is the backstop so a manual `psql`/canary/guarded-fn write can't leak an unverified strategy onto a real seat.
3. **Guarded transitions, not just a CHECK enum** *(Cato #4)*: enforce legal transitions (a trigger or app state-machine) — no DB-legal `discovered→live` jump; demotion / reject / re-verify / quarantine edges explicitly defined.
4. **Migration backfill is staged + feature-flagged** *(Cato critical #2)*: adding the columns to the running fleet must neither disable every live real seat (outage) nor silently grandfather unverified strategies. Introduce an explicit `grandfathered` state for currently-live rows, behind a feature flag, cut over deliberately.
5. **Single writer + advisory lock** *(advisor + Cato #5)*: all promotion writes go through one guarded function holding a `pg_advisory_lock` (or a single-cron-owner), so the auto-bump loop, the PostMarketCheck scorer, and manual ops cannot interleave a promotion mid-`60s` hot-reload, and a scarce seat can't be double-booked.
6. **Scoped + row-count-capped + audited writes** (memory #381): mandatory `WHERE` scoping (role/sim_account_id/winner_id), refuse `>M` rows/tx, audit-trigger logging, staggered re-enable (never mass-resubscribe — that hangs the executor).

---

## 8. Per-Gate Spec

### 8.1 edge-validated (per-winner, backtest, free)
- **Trigger:** a new/updated winner with `edge_status='discovered'`.
- **Method:** re-score in backtest on data **strictly after** `discovery_data_end` (walk-forward with the split boundary = discovery boundary). Reuse `evaluate_strategy_v5` / the `walk_forward_validate` pattern; source the score like `refresh_winner_scores.py`, **never** `winner_reeval.py`.
- **Pass condition:** the OOS expectancy **confidence interval excludes zero** AND stays within a bound of discovery-time expectancy, over **≥N OOS trades** (N from the strategy's trade-level variance; floor ~20–30). Use a **conservative-fill** (worst-case spread/slippage) re-score — and it **fails safe** on a missing/uncomputable mark (reject/defer; never pass on the worst-data bars) *(Cato #6)*.
- **Cost:** none — backtest only, no sim seat. Fan out across all discovered winners.
- **Tunables:** `N`, the expectancy-bound, the CI confidence level. (See §13.)

### 8.2 execution-verified (per-seat, sim, fast)
- **Trigger:** an `edge_validated` winner assigned a free SimRalph seat (`execution_status='verifying'`).
- **Data source:** `nt_executions` ground truth — **never** derived `live_strategies` columns.
- **Divergence tiers** (per trade, against the backtest counterfactual on the same bars):

  | Tier | Definition | Effect |
  |---|---|---|
  | **T0 — fatal** | extra trade live / dropped signal / wrong direction / wrong size | **BLOCKS promotion until cleared** |
  | **T1 — match** | direction + entry/exit within a **basis-corrected** tick band + timing-within-Y + size | counts as match |
  | **T2 — slippage breach** | matched but outside the band | counts as miss |

- **Pass condition [#1174 — fidelity-only; supersedes the `t1_rate`/P&L-gap condition below]:** `t0_count == 0` AND the **median entry/exit fill-delta within the ±band** AND the **p95 fill-delta ≤ `DEFAULT_FILL_DELTA_TAIL_MULT` (4.0) × band**, over **≥N matched trades**, plus the coverage (under-exec) and unmatched-live (over-exec) floors. Seat regime/session counts and the contract-roll intersection are **recorded, not gated** (#507).
  - **SUPERSEDED (pre-#1174):** `t0_count == 0 AND t1_rate ≥ 90% AND cumulative live-vs-backtest P&L-gap within bound`, over ≥N matched trades across ≥K named regime buckets (trend / chop / high-vol / low-vol / news) AND ≥K distinct recent sessions AND a contract-roll intersection. The `t1_rate` and P&L-gap terms were **removed** from the gate; profitability moved to strategy selection. `t1_rate` / T2 / `pnl_gap` are recorded diagnostics.
- **T0 polarity is fail-SAFE** *(Cato #3)*: a T0 **blocks** promotion immediately; the auto-filed issue + replay only **classify** it as real-vs-measurement-artifact. A genuine fatal must never ride through while "quarantined." (This reconciles "false-T0 shouldn't fail a good strategy" with "real T0 must block": promotion is held either way; the replay decides whether to clear or hard-fail.)
- **Measurement-artifact guard** (memory: 2 of 3 past fidelity alarms were analyzer/log-parser bugs — #366, #384, #466): the diff tool's **false-positive rate is a tracked SLO**; T0s are confirmed by replay before counting against a strategy as *real*; "match" is a basis-corrected band, **never** byte-equality (#461).
- **Reporting:** per-day match rate is the **heartbeat/display**; the **promotion decision is cumulative** with the min-count floor — never a per-day gate (a 1-trade day is noise).

### 8.3 promote-to-live (per-row, guarded)
- Eligible when `winner.edge_status='edge_validated' AND row.execution_status='execution_verified'`.
- Write through the single guarded function (§7.5/7.6). Executor real-seat enable predicate becomes `is_enabled AND sim_accounts.is_active AND execution_status='execution_verified'`; `--bypass-bench` forbidden on real accounts.

### 8.4 post-promotion monitor
- Rolling fidelity monitor runs the **same T0/T1/P&L math on live fills**; **auto-demote on breach**; **re-verify on a TTL**. This is where F4 (infra degradation that appears at week 3) is actually caught — on the live money account, which is where it matters, with auto-demote bounding the cost.

---

## 9. System Impact

### 9.1 Cron / timer impact (21 live timers enumerated; the relevant ones)

| Timer | Impact | Why |
|---|---|---|
| `forward-test-bench-refresh.timer` (00:00 UTC) | **MODIFY** | Drop `≥14 days` from graduation; add the per-row edge+execution gate; auto-bump with a seat-tenure floor + slow-strategy quota |
| `refresh_winner_scores.py` (OOS re-score) | **MODIFY/REUSE** | Becomes the edge-validated engine; emits `winners.edge_status` + OOS metrics |
| PostMarketCheck / `post_market_audit.py` | **MODIFY** | Becomes the per-seat execution-verify scorer (T0/T1/T2) **and** the fleet-fidelity SLA monitor |
| `ralph-live-eval.timer` (00:30 UTC, live-vs-backtest) | **REVIEW/MERGE** | Overlaps execution-verify; likely folds in |
| `winner-reeval.timer` (23:30 UTC) | **UNAFFECTED — do NOT wire the gate to it** | full-rolling, not OOS |
| **NEW** fleet-fidelity SLA monitor | **ADD** (or fold into post-market) | gates whether fast-verify is trusted |
| **NEW** daily funnel surface (Telegram) | **ADD** (or fold into the daily report) | verified / pending(why) / failed(why), ranked by action-needed |
| `ralph-schema-snapshot-refresh.timer` | **DOC FIX** | documented in CLAUDE.md but **not installed on dora** — don't trust the paper trail |

> **Gate B+ note:** this PRD documents crons; it mutates no registry. Implementation PRs that touch a timer must run `ListActiveCrons` + the existing-job collision check first.

### 9.2 PostMarketCheck — the big one
Becomes the **execution-verify scorer**: per-seat T0/T1/T2 verdict written to `live_strategies.execution_status` + tier counts, plus the fleet-fidelity aggregate. It already does live-vs-backtest pairing; we add the tier classifier, the per-strategy verdict, and the quarantine. (Also fix the known F6 bench-cohort SQL join — `tradovate_account_id` quirk — flagged in PROJECTS.md.)

### 9.3 PreMarketCheck — minor
Largely **unaffected** (it tests pipeline readiness with live test trades). Optional: add a "verified strategies ready for promotion" line to the morning surface.

### 9.4 Backtester — none
**Zero code change** (§5.3). Edge-validation is an orchestration layer calling existing scoring on a post-discovery window.

### 9.5 Backfill / forward-test method — minor
Mechanically **unaffected**. OOS data is fresh same-day (IBKR backfill + same-session `daily_bars`). The only method change: anchor the OOS slice to `winners.discovery_data_end` (new column).

### 9.6 Automation / funnel surface
- **Daily surface** (dashboard view + Telegram): `verified` / `pending (need M more matched trades OR K more regimes)` / `failed (T0 reason)`. **Ranked by action-needed**, not a status dump (SystemsThinking: operator-attention is a real constraint).
- **Auto-bump loop:** when a row hits `execution_verified` (and promotes/frees), rotate the next `edge_validated` winner into the freed seat — through the guarded write, with a **seat-tenure floor** + **slow-strategy quota** (so the loop doesn't evict a slow-but-good strategy before it reaches N; bump priority = progress-rate, not recency).

---

## 10. Risks / Red-Team

Ranked; each with mitigation (S1–S9 from red-team, C1–C2 from cross-vendor design review):

| # | Risk | Mitigation |
|---|---|---|
| **S1** | **Circular validation** — retiring the soak removes the only instrument that proves fidelity is high enough to retire it | **Shadow-run** the new pipeline alongside the 14-day soak for **≥30 graduations**; cut the soak only when pipeline verdict matches soak outcome ≥X%. Keep a **permanent fleet-fidelity SLA**. |
| **C1** | **Orthogonality is code-only** → an unverified strategy can be `is_enabled` on a real seat via any non-executor writer | **DB trigger** forbidding `role='live' AND is_enabled` unless `execution_verified` (§7.2) |
| **C2** | **Migration backfill** on the running fleet → outage or silent grandfathering | Staged feature-flagged cutover + explicit `grandfathered` state (§7.4) |
| **S2** | `execution_status` the executor doesn't read recreates the gap | Executor predicate gains `execution_status='execution_verified'` for real seats; forbid `--bypass-bench` on real accounts; canary on any real seat not verified |
| **S3** | **False T0** from a buggy diff tool fails a *good* strategy | T0 from `nt_executions` only; replay-confirm before counting as real; false-positive rate as an SLO; T0 blocks (fail-safe) but doesn't hard-fail until confirmed |
| **S4** | **N too low** → luck passes as edge | OOS expectancy **CI excludes zero** (not just "within bound"); K against **named regime buckets** with a min count each |
| **S5** | **Snapshot vs week-3 degradation** on live money | Rolling post-promotion fidelity monitor + auto-demote + re-verify TTL |
| **S6** | **Auto-bump thrash** starves slow strategies | Seat-tenure floor; slow-strategy quota; bump priority = progress-rate |
| **S7** | **Unfiltered/unaudited promotion write** (the 43-row incident) | One guarded function: scoped WHERE, row-count cap, audit trigger, advisory lock, staggered re-enable |
| **S8** | **Edge-validate still fill-optimistic** + adverse selection | Conservative-fill re-score (fail-safe on missing mark); K must include ≥1 high-vol/news bucket |
| **S9** | **Gaming N** (burst-then-stop) + **biased P&L ruler** (#472/#473) | Require ≥K *distinct recent* sessions (no stale-burst credit). **[#1174] The biased-P&L-ruler half is now moot:** the P&L-gap term was removed from the verification gate entirely (fidelity-only), so no P&L magnitude is load-bearing in verification; profitability moved to strategy selection. |

---

## 11. Systems View

- **Binding constraint is NOT seat capacity.** Two bind in sequence: **upstream** = unique-winner supply (~22 live vs a ~50 goal; diversity caps throttle yield); **downstream** (this PRD's target) = slow-strategy **seat-occupancy**, because the calendar soak decouples seat-residency from information-gain.
- **Loops:** R1 = rotation flywheel (free seat → verify → promote → free seat) — the thing to spin. B1 = the matched-trade requirement (its governor). B2 = the fleet-fidelity SLA (the safety brake; its *delay* is the danger — faster cycling amplifies bad deploys before B2 catches them, which is why the post-promotion monitor + auto-demote must be tight). R2 = churn (faster cycling → correlated deploys + diversity-cap pressure + operator load → degraded debug signal).
- **Highest-leverage single change:** replace the calendar gate with the evidence gate governed by measured fidelity tiers — it hits the system's *rules* and *information flows* at once (unbinds seat-residency from time AND converts asserted "90% fidelity" into a measured per-promotion signal).
- **Second-order:** carry diversity caps into the **promotion** gate, not just the bench; expect the upstream winner-supply constraint to surface earlier (a useful diagnostic, ties to #406).

---

## 12. Phased Rollout

| Phase | Deliverable | Gate to next |
|---|---|---|
| **P0** | Schema migration (split-table, DB invariant, transition guard, grandfather state) behind a feature flag; guarded promotion-write function | migration green on a local fixture; invariant trigger rejects the illegal cross-product |
| **P1** | edge-validated engine (OOS re-score, CI-excludes-zero, conservative-fill) writing `winners.edge_status` | edge verdicts match a hand-checked sample |
| **P2** | execution-verify scorer (T0/T1/T2, quarantine, regime buckets) in PostMarketCheck writing `live_strategies.execution_status` | scorer's false-positive rate under SLO on historical data |
| **P3** | Daily funnel surface + auto-bump loop (tenure floor, slow quota) | surface accurate; auto-bump respects guards |
| **P4** | **Shadow run** alongside the 14-day soak (≥30 graduations) | pipeline verdict matches soak outcome ≥X% |
| **P5** | **Cutover** — drop `≥14 days`; promotion uses the new gate; soak retired; fleet-SLA monitor live | — |

**Cutover criterion (explicit):** the new pipeline's promote/reject decision agrees with the 2-week soak's outcome on ≥X% of ≥30 shadowed graduations, with zero "pipeline-promoted, soak-would-have-rejected" misses. Until then the soak stays authoritative.

---

## 13. Open Questions / Tunables to Calibrate

1. **N (matched/OOS trades)** — per-strategy from trade variance, or a fleet default? Floor ~20–30.
2. **K (regime buckets) + min count each** — **[#1095] answered for "computed how": per-instrument percentile.** The buckets stay `low_vol / high_vol / trend / chop`, but `classify_session_regime` no longer applies one absolute 1m-return-std cutoff to every instrument. Measured over 120 sessions, per-session return-std p50 spans `5.6e-5` (ZF) to `8.5e-4` (CL) — a ~14× range — so the fixed `REGIME_LOW_VOL_RET_STD=0.0004` cutoff labelled **100% of ZF/ZB/MYM sessions `low_vol`** and pinned `regime_buckets_covered` at 1 forever, making the pooled `regimes ≥ 2` certification floor *unsatisfiable* for those roots regardless of evidence volume (`YM|standard|stop_breakout|wide`: 331 pooled matched, 17 seats, 7 verified, zero T0, blocked solely on `pooled regimes 1 >= 2`). The classifier now calibrates against the instrument's own trailing 120-day session-std distribution (`REGIME_LOW_VOL_PCTL=33`, `REGIME_HIGH_VOL_PCTL=90`, ≥`REGIME_BASELINE_MIN_SESSIONS=20` baseline sessions), falling back to the absolute cutoffs whenever the baseline is missing, short, or degenerate. Min-count-per-bucket remains uncalibrated. The `1 → 2` restoration rationale in `execution_verify.py` (#835, H9) assumed 2 regimes was reachable for every root; it was not.
3. ~~**T1-rate threshold**~~ — **[#1174] obsolete as a gate:** `t1_rate` is a recorded diagnostic, not a verdict input.
4. ~~**P&L-gap bound**~~ — **[#1174] obsolete as a gate:** the realized-P&L gate was removed (fidelity-only); profitability moved to strategy selection. (New live tunable: `DEFAULT_FILL_DELTA_TAIL_MULT`, the p95 fill-delta tail-guard multiplier, = 4.0; small-N follow-up #1178.)
5. **Tolerance band** — X ticks / Y bars, per instrument (basis-corrected).
6. **Shadow-run match threshold X%** and the minimum graduation count.
7. **Fleet-fidelity SLA threshold** and how it tightens the per-strategy gate.
8. **Seat-tenure floor + slow-strategy quota** values.

---

## 14. Open-Issue Triage

| Issue | Disposition | Reason |
|---|---|---|
| **#405** (funded-ranking epic, Phase 2 frozen) | **DEPENDS-ON / OVERLAPS** | the selection-criteria sibling; coordinate promotion semantics |
| **#470** (derive Apex DLL from trail type, deploy-side) | **SUBSUMED** | folds into the new guarded deploy/promotion path |
| **#472 / #473** (P&L-marking follow-ups) | **ADD-NOTE → prerequisite** | they bias the divergence/P&L-gap measurement; P&L-gap term can't be load-bearing until fixed |
| **#443** (clean-tree / primary-checkout) | **DEPENDS-ON** | clean-tree prerequisite for the build epic |
| **#406** (bench picker cross-firm dedup + `firms[]`) | **ADD-NOTE** | unique-winner supply is the upstream constraint this surfaces |
| **#409** (event-driven fill notification) | **ADD-NOTE** | faster fill detection improves verify latency, not required |
| **#424** (stale ops ticket) | **UNAFFECTED** | — |

> Note (verified 2026-06-06): of the originally-suspected candidates, **#457, #386, #387 are already CLOSED** — only 6 issues are open in the repo.

---

## 15. Acceptance Criteria (for the build epic)

1. **[#1174 — fidelity-only]** A `live_strategies` row reaches `execution_verified` **only** on `t0_count==0 AND median entry/exit fill-delta within the ±band AND p95 fill-delta ≤ tail_mult×band` over `≥N` matched trades, plus the coverage and unmatched-live floors — sourced from `nt_executions`. **SUPERSEDED:** the pre-#1174 `t1_rate≥threshold AND pnl_gap≤bound` terms were removed; `t1_rate` / `pnl_gap` and the roll intersection are recorded diagnostics.
2. A winner reaches `edge_validated` **only** on an OOS re-score (post-`discovery_data_end`) whose expectancy CI excludes zero, conservative-fill, fail-safe on missing mark.
3. The DB **rejects** `role='live' AND is_enabled AND NOT execution_verified` (trigger-tested).
4. Migration runs on the live fleet with **zero** unintended disables and **zero** silently-grandfathered-unverified live seats.
5. All promotion writes go through the guarded function (scoped, row-count-capped, audited, advisory-locked); a `>M`-row tx is refused.
6. Daily surface shows verified/pending/failed(why), ranked by action-needed.
7. Shadow run completes ≥30 graduations with the documented agreement threshold before cutover.
8. Every SQL/migration carries the `information_schema` existence + row-COUNT probe against the live `ralph` DB before merge.

---

## 16. Proposed refinement — archetype-level execution-fidelity (pooled evidence + per-seat inheritance)

> **Status: PROPOSED (not adopted).** A refinement of §8.2's verification *unit* and §11's R1 rotation flywheel, aimed squarely at the **B1 matched-trade governor** that §11 already names as the binding downstream constraint. It does **not** relax S1 (circular validation) — the §12 P4 shadow-run still gates retirement of the calendar soak. Filed for build-epic triage as a follow-up issue.

### 16.1 Motivation (code- and data-grounded)

The §8.2 verdict accumulates its evidence **per seat**: `≥N` matched trades (`DEFAULT_MIN_MATCHED=20`) across `≥K` regimes × `≥K` sessions, at `t1_rate≥0.90`, `t0==0`. On the live fleet (2026-06-07) that governor is the bottleneck, exactly as §11 predicts:

- **28 distinct winners** across 55 enabled seats — diversity is **not** the constraint.
- Verifying seats sit at **matched_trades p50 = 1**, **regimes p50 = 1**; **15 of 37 have zero matched trades**. Median seat is ~20× away from the floor.

The seats are low-frequency (donchian / orb / bb_squeeze / condor fire a few times a week), so accumulating 20 matched trades **per seat** is weeks of calendar time — and we re-pay it **28 times** for execution paths that are largely **shared**. That repetition is the waste.

### 16.2 The decomposition — two layers of "executes like the backtest"

§8.2 currently conflates two properties that vary on different axes:

| Layer | Question | Varies by | Shareable? |
|---|---|---|---|
| **A — order-path fidelity** | does an order at price X fill / slip / bracket the way the backtest assumed? | **instrument × order-type × bracket-scale × regime** | **YES** — a property of the execution layer, not the strategy |
| **B — signal-time consistency** | do *this* strategy's actual entries, at *its* signal moments, land inside Layer A's proven envelope? | the individual strategy's signal timing | NO — per-seat, but a **small** sample suffices once A holds |

The per-seat ≥20-matched floor re-proves **Layer A** 28 times. Layer A is the expensive, shareable part; Layer B is the cheap, seat-specific residual.

> **Why we cannot just "validate against the backtest" (the rejected shortcut):** the backtest's *idealized fill model* is the very thing on trial (see the repo `WRONG` entry, 2026-05-18, and the #461 `.v.0` fill mismatch that cost a ~$3,440 eval). Comparing a strategy to its own backtest assumes the live-vs-backtest gap is zero — which is the assumption this whole PRD exists to stop trusting. Archetype evidence must therefore be **real live fills vs backtest** (T0/T1/T2, basis-corrected), pooled — never the backtest validating itself, and never synthetic test trades counting toward the edge-bearing verdict.

### 16.3 Archetype signature (from real fields)

Define an execution **archetype key** from columns/tags that already exist:

- **instrument root** (ES / NQ / MNQ / GC / …) → `tick_size`, basis, liquidity, slippage profile.
- **contract scale** (full / mini / micro) via `contract_size` → `execution_verify._expected_contract_qty` (already mirrors the executor's MINI routing at `executor.py:715`).
- **entry-mechanic class** — stop-entry breakout (`donchian`, `orb`) vs limit-entry mean-revert / scalp (`bb_squeeze`, `bb_fade`, `condor`, the `slippage_tier='aggressive'` scalpers). Derive from `strategy_type` + the existing per-strategy `slippage_tier` tag.
- **bracket band** — SL/TP tick scale, bucketed (tight / mid / wide), since slippage sensitivity and fill-race behaviour scale with bracket distance.
- **× regime** — the cross-cutting axis already in the verdict (`classify_session_regime`).

### 16.4 Pooled verdict + inherit-on-match rule

1. **Archetype evidence accumulator:** `execution_verify.accumulate_window` pools matched-trade evidence **across all seats sharing an archetype key** (sum `matched`, `t1`, `t2`, regimes, sessions; pool `t1_rate`). An archetype reaches **`archetype_verified`** when the pooled evidence clears the §8.2 floor (`≥N` matched, `≥K` regimes, `≥K` sessions, `t1_rate≥0.90`) **AND** `≥M` distinct seats contributed (so it is not one seat's quirk) **AND** every contributing seat individually has `t0==0` (no fatal hides inside a pooled average).
2. **Inheritance:** an `edge_validated` seat whose archetype is `archetype_verified` is promoted `verifying → execution_verified` once it clears a **reduced Layer-B floor** — `≥HARD_MIN_MATCHED` (2–5) matched trades, `t0==0`, and its own small-sample `t1_rate≥0.90` — instead of the full `≥20`. The hard `t0==0` per-seat gate is **never** waived (a real fatal blocks regardless of archetype, preserving S3).
3. **Compression:** `≥20`-per-seat → `≥20`-per-**archetype** + `≥(2–5)`-per-seat. With ~28 winners spanning an estimated ~6 archetypes, the dominant term collapses ~4–5×.

Optional accelerator: the **PreMarketCheck** test-trade rig can densify Layer-A *order-path* coverage (force fills across price levels / brackets / regimes) to reach `archetype_verified` faster — but those synthetic trades prove **only** order-path mechanics and must **not** count toward the real-signal matched-trade verdict (§16.2 guard).

### 16.5 Added risks / red-team (extends §10)

| # | Risk | Mitigation |
|---|---|---|
| **S10** | **Archetype mis-grouping** — two strategies share a key but one has an execution pathology (e.g. signals cluster at the cash open where slippage is worst) | per-seat Layer-B consistency floor + the **never-waived** per-seat `t0==0` gate; keep bracket-band + regime in the key so pathological execution conditions land in a different archetype |
| **S11** | **Synthetic ≠ real-signal execution** — a dense test-trade campaign proves order-path mechanics, not the strategy's real signal-time conditions | archetype *verdict* counts **real** pooled fills only; synthetic campaign accelerates Layer-A coverage but is excluded from the edge-bearing count |
| **S12** | **Pooling masks a bad seat** — a clean archetype average hides one diverging seat | pooled `t1_rate` requires **every** contributing seat to individually pass `t0==0` and a per-seat min `t1_rate`; `≥M` distinct contributors |

### 16.6 Fit with the rollout (does not bypass S1)

- Slots **inside P2** as a verification-unit refinement and into P4 unchanged: the archetype-inherited verdicts are **shadow-run** against the per-seat soak outcome for `≥30` graduations and must agree at the §12 threshold before the soak is retired. The acceleration is in *how evidence is pooled*, not in *whether divergence is measured* — S1's safety brake is intact.
- Calibration tunables (extends §13): `M` (min distinct seats per archetype), the reduced Layer-B matched floor, the archetype-key granularity (how finely to bucket bracket band / instrument), and whether `slippage_tier` or a richer entry-mechanic taxonomy defines the entry class.

Status note (2026-06-07): the SHADOW phase shipped as a standalone archetype key + pooled accumulator + inherit-on-match logic + shadow recording path, read by nothing, with `INHERITANCE_ENABLED=False`. Cron wiring, the PreMarketCheck accelerator, and the `≥30`-graduation S1 shadow-run before retiring the soak remain follow-ups. Design notes: regime is pooled as coverage rather than included in the key, and the pooled-sessions floor is omitted in shadow because no persisted per-seat sessions count exists; both remain calibration tunables per §16.6.

Activation note (2026-07-15): the operator explicitly overrode the historical-event rollout-confidence threshold and activated guarded inheritance. The live implementation retains exact instrument/archetype matching, a 20-match pooled floor, a 5-match per-seat floor, never-waived T0, current-run authorization, provenance, a promotion kill switch, and automatic bench revocation. Inheritance is admission-only after L3 promotion, where the live seat's own continuous fidelity monitor becomes authoritative. See `pipeline-levels-rebuild.md` §7 for the active contract.

Fidelity-gate note (2026-07-22 · #1174): this section's per-seat and pooled floors are written against the pre-#1174 `t1_rate ≥ 0.90` model. Under the current **fidelity-only** gate, `t1_rate` is a recorded diagnostic — never a verdict input at either the per-seat or the pooled-archetype layer. The per-seat floor is now `t0==0` + median/p95 fill-delta within band (not `t1_rate`); the pooled `archetype_verified` floor (`≥20` pooled matched, `≥2` regimes, `≥3` contributing + `≥3` independently execution-verified anchor seats, every contributor `t0==0`) is the active contract in `pipeline-levels-rebuild.md` §7. Read the `t1_rate≥0.90` clauses above as historical.

---

*Grounding provenance: research agents over `~/live/ralph-trades-v3` (bench, exec-fidelity, crons, backtester, schema/issues) + first-principles/red-team/systems analysis + a PLAN-end advisor and cross-vendor design review, all 2026-06-06. The cross-vendor design review ran as an Opus substitute pre-build; a VERIFY-time Cato re-runs against this written PRD. §16 (archetype-level execution-fidelity refinement) added 2026-06-07.*
