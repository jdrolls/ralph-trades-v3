# PRD — Strategy Verification Pipeline Rebuild (Levels L0–L3)

> **Status:** Approved for implementation (Jonathan, 2026-06-18)
> **Owner:** Ralph Trades / NJustice Ventures
> **Version:** v1.0
> **Author:** DORA — first-principles + red-team + systems analysis grounded in live dora reads (2026-06-18)
> **Implementation Tier:** E4 (schema + engine + cron + dashboard, real-money path)
> **Supersedes:** the open phases (P2–P5) of `docs/prd/forward-test-verification-pipeline.md`; this PRD is the canonical go-forward model. The nightly-batch PRD (`docs/prd/nightly-batch-orchestration.md`) is a dependency, not superseded.
> **GitHub epic:** the issue titled "[epic] Rebuild the strategy verification pipeline: reduce 7 gates to Levels L0–L3"

> **⚠️ Update (2026-07-22 · #1174, PR #1175 — merged & deployed):** The **L2 verification gate is now fidelity-only.** Verification answers a single question — *"does live execute like the backtest?"* — and no longer scores profitability. The **#736 realized-P&L gate** (net-P&L floor #10 + edge-capture fraction #11) and the **legacy `t1_rate` tick-band gate** were **REMOVED**; a faithful-but-unprofitable seat now verifies. **Profitability moved to a separate, not-yet-built *strategy-selection* layer** (pick backtested strategies within a certified archetype by their backtest metrics).
>
> **Fidelity-vs-performance split.** L2 = *execution fidelity* (this PRD). *Performance* (is the strategy worth trading?) is a downstream selection concern, deliberately out of the verification gate.
>
> **Current L2 gate set** (source of truth = `scripts/execution_verify.py::decide_execution_verdict`):
> - **Gating:** T0 fatal (→ quarantine), min-matched, coverage (under-execution, #5), unmatched-live (over-execution, #6), median entry/exit fill-delta (#8/#9), and the **added p95 fill-delta tail guard** (#9b, `DEFAULT_FILL_DELTA_TAIL_MULT=4.0`).
> - **Demoted to recorded, non-gating diagnostics:** seat regime count (#3), session count (#4), unscorable-paired rate (#7), plus `t1_rate`, T2, `live_pnl`/`bt_pnl`/`pnl_gap`, and roll-intersection.
> - **Offline fidelity analysis (#1265):** `execution_verify.py --dump-pairs` emits `d_e_gate` / `d_x_gate` from the scorer's actual gated series. Calibration and labeling consumers must use those fields rather than reconstructing the gate from raw and adjusted deltas; the selection seam may change while the raw fields remain stable.
>
> Sections below that describe the realized-P&L gate or `t1_rate` as **gating** are **SUPERSEDED** — read them as the pre-#1174 historical design. Inline `[#1174]` notes mark where the current model differs. Small-N p95 tail-guard follow-up: **#1178**.

---

## 0. TL;DR

Ralph's "Gauntlet" is written as **7 sequential gates**, but a first-principles audit grounded in live DB reads (2026-06-18) shows **4 of the 7 are currently fiction or non-functional** and the pipeline has graduated **zero** strategies all the way through:

| Gate (as written) | Actually running? | Distinct failure class? |
|---|---|---|
| 1 BACKTEST | ✅ | F1/F2 *discovery* — not a gate |
| 2 EDGE VALIDATE | ✅ (8,623 discovered backlog) | F1/F2 *validation* — **real, high-value, free** |
| 3 FORWARD TEST | ✅ (39 seats) | None on its own — it's the fill-generation substrate for 4/5 |
| 4 EXEC VERIFY | ⚠️ runs but **wall** (p50 matched_trades = 0) | F3/F5 — **the only non-backtestable check** |
| 5 ARCHETYPE VERIFY | ❌ shadow-off, starved (pooled_matched=0) | None distinct — it's Gate 4's optimization, mislabeled as a gate |
| 6 SESSION GRID | ❌ never run (all 16,063 winners NULL) | Tuning, not a failure-class gate |
| 7 LIVE ACCOUNT | ✅ (37 seats, 1 verified) | Destination, not a gate |

**The rebuild reduces the pipeline to a 4-level model — `L0 Discovered → L1 Edge-Validated → L2 Exec-Verified → L3 Live` — where the level value IS the status (clean for queries, dashboard, and voice).** Two real gates (L1, L2) plus discovery (L0) and a destination (L3). Forward Test becomes the substrate (not numbered). Archetype Verify becomes a sub-step inside L2 (pooled evidence). Session Grid becomes off-critical-path tuning. The 14-day calendar soak is **retired outright** (operator decision 2026-06-18) — replaced by the evidence gate at L2 plus a post-promotion fidelity monitor at L3.

**The single highest-leverage change is archetype-pooled execution-verify inheritance**, activated by operator decision on 2026-07-15: it collapses the L2 evidence unit from "≥20 matched trades × ~28 seats" to "≥20 per archetype + 5 per seat," a ~4–5× compression that attacks the measured wall **without** weakening the only check backtest cannot perform (per-seat `t0==0` is never waived).

**Four issues** carry the work: (1) this epic, (2) instrument-availability + per-firm tradable matrix, (3) archetype-coverage campaign [blocked by 1], (4) dashboard/explorer L0–L3 surface [blocked by 1].

---

## 1. The Level Model (canonical terminology)

The pipeline is a **4-level progression**. The level value is the strategy's status and the canonical name used in code, DB, dashboard, voice, and issues.

| Level | Name | Table / column that holds it | What it proves | Cost |
|---|---|---|---|---|
| **L0** | **Discovered** | `winners.edge_status = 'discovered'` | A backtested edge candidate exists | backtest (done) |
| **L1** | **Edge-Validated** | `winners.edge_status = 'edge_validated'` | The edge survives out-of-sample on data after discovery — overfit (F1) and decay (F2) ruled out | **free** (backtest OOS, no sim seat) |
| **L2** | **Exec-Verified** | `live_strategies.execution_status = 'execution_verified'` | Real fills match the backtest counterfactual within tolerance (F3 fill/routing, F5 cost realism) — **the only gate backtest cannot substitute for** | sim seat + time (compressed by archetype-pooling) |
| **L3** | **Live** | `role='live' AND is_enabled AND sim_accounts.is_active` on a funded real seat | Promoted to real money; under continuous post-promotion fidelity monitoring (F4 lives here) | real money |

**Non-levels (substrate / tuning / destination):**
- **Forward Test** = the sim-seat fill-generation substrate that *produces* the evidence L2 scores. Not a level; not a gate. The act of an L1 strategy sitting on a SimRalph seat accruing fills.
- **Archetype Verify** = an evidence-pooling sub-step *inside* L2 (§7). Not a separate level.
- **Session Grid** = off-critical-path session-window tuning (§9). A strategy can reach L3 without it; it optimizes the session window post-hoc.
- **Post-Promotion Fidelity Monitor** = the always-on check on L3 rows that catches F4 (infra degradation) where it actually matters — on the live account — and auto-demotes on breach. This is L3's safety net, not a gate you pass through.

**Spoken-language examples (the point of the Level naming):**
- "We've got 50 strategies at L2 ready for live."
- "The L0 backlog is 8,623 — edge-validate is the bottleneck until nightly-batch parallelization lands."
- "This strat is at L1, waiting for a free sim seat to start accruing L2 evidence."
- "Three L3 seats breached fidelity tonight — auto-demoted back to L2."

**Optional future extension (not in this build):** `L4 Live-Verified` — an L3 strategy that has cleared a sustained post-promotion fidelity window, marking it as the steady-state "trusted" tier. Defer until the monitor has track record.

---

## 2. Problem (what's broken right now)

### 2.1 The gauntlet is partly fiction
As of 2026-06-18 (live dora reads): Archetype Verify is shadow-only and reads nothing (`INHERITANCE_ENABLED=False`, all 2,005 `archetype_shadow_verdicts` rows are `archetype_unverified` with `pooled_matched=0`). Session Grid has never run (`winners.session_verdict_kind` is NULL for all 16,063 winners). Exec Verify is alive but starving (209 bench seats `verifying`, p50 matched_trades = 0, 172 with zero, 1 at the floor). The 14-day calendar soak is still the de-facto promotion gate (retired seats averaged 22.6 days enrolled). **No strategy has reached L3 via the pipeline.**

### 2.2 The wall is L2, and it is structural, not compute
Two problems masquerade as one:
- **Compute/scheduling (mostly fixed):** `execution_verify.py`, `edge_validate.py`, `winner_refresh` were single-threaded, timing out at their caps, writing no verdicts. Nightly-batch parallelization (PRs #537–#547) addresses this; bench rows are recovering (88 updated in last 3 days, 47 with `matched_trades>0`). **This was the smaller problem.**
- **Structural trade-accrual (the real wall, unfixed):** Low-frequency strategies (donchian/orb/bb_squeeze fire a few times a week) need **weeks of calendar time to accrue 20 matched trades per seat**, and we re-pay that evidence bill ~28 times across seats that share execution paths. **This cannot be substituted by backtested data** — the entire point of L2 is to measure the gap between real fills and the backtest's idealized fill model; backtesting your way to "does the broker fill like the backtest assumed" is circular (it assumes the gap is zero, which is the assumption the gate exists to test). **The fix is not "use backtest data instead"; it is "stop re-proving the same order-path fidelity per-seat" — archetype-pooling (§7).**

### 2.3 The real-money fleet is not diversified
Of 37 live seats: orb ≈18, donchian ≈9, stoch_pop 3, trend_mtf 2, bb_squeeze 2, micro_scalp 1, heartbeat_safety 1. **Zero** mr, keltner, rsi_bounce, vwap_bands, grid_scalp, bb_fade on real money. ~73% of the funded book is two breakout strategies — a correlated-bet portfolio that dies together in non-breakout regimes (F2). The bench fleet *is* well-diversified; **promotion has no diversity cap, so score-ranked promotion re-concentrates** (§8).

### 2.4 Instruments include suspended/non-tradable families
Live seats exist on GC, SI, PL, MGC — `AGENTS.md` says Apex suspended all metals, but the operator reports Apex's fillable list has since changed (many metals now tradable). And other prop firms can trade instruments Apex cannot (and vice versa). **There is no per-firm tradable instrument matrix** driving strategy selection, so we may be verifying and promoting strategies on instruments a given firm won't pay out on. → Separate issue (instrument-availability).

---

## 3. First-Principles: What a Pre-Live Gate Is Actually For

A strategy loses money live for one of five irreducible reasons. Each maps to exactly one place that can catch it:

| Class | Failure | Caught by | Can backtest catch it? |
|---|---|---|---|
| **F1** | Edge never existed (overfit) | **L1** (OOS holdout) | **Yes** |
| **F2** | Edge decayed (regime expiry) | **L1** (OOS on post-discovery data) | **Yes** |
| **F3** | Execution translation loss (fills/routing/brackets) | **L2** (real fills vs backtest) | **No** |
| **F4** | Infrastructure/plumbing failure | **L3 post-promotion monitor** (non-stationary; belongs to always-on monitors, not a pre-live soak) | **No** |
| **F5** | Cost realism (slippage/spread) | **L2** (T2 band) | **Partly** (needs real fills to calibrate) |

**Key realization (from the prior PRD §4, carried forward):** the 14-day soak was *credited* with catching F4, but it doesn't — F4 is non-stationary and strategy-independent; a soak only *delays exposure*, it doesn't *buy down risk*. F4 belongs to the always-on post-promotion monitor on the live account, which is where it matters, with auto-demote bounding the cost. The soak's only legitimate functions were F1/F2 (→ L1) and F3/F5 (→ L2). **Retiring the soak does not remove a failure class — it relocates F4 to where it actually works.**

---

## 4. The New Pipeline

```
 L0 Discovered ──(L1 gate: OOS backtest, free, per-winner)──▶ L1 Edge-Validated
                                                                │
                                          (assign a scarce SimRalph seat = Forward Test substrate)
                                                                ▼
              L2 Exec-Verified ◀──(L2 gate: T0/T1/T2 from nt_executions, per-seat t0==0,
                                   archetype-pooled evidence, fast)── verifying
                                                                │
                                          (both gates pass + promotion diversity caps, guarded write)
                                                                ▼
              L3 Live ──▶ rolling post-promotion fidelity monitor ──▶ auto-demote on breach (back to L2)
```

**Two statuses on two tables, resolved per-row** (preserved from the prior PRD §7 — the cross-vendor design review that rejected the single-enum model still holds: edge-robustness is per-winner, execution-fidelity is per-seat):

| Column | Table | Grain | Values |
|---|---|---|---|
| `edge_status` | `winners` | per-winner | `discovered` (L0) → `edge_validated` (L1) → `edge_rejected` |
| `discovery_data_end`, `oos_trade_count`, `oos_expectancy`, `oos_ci_low` | `winners` | per-winner | L1 metrics |
| `edge_scored_at`, `edge_gate_version`, `edge_fill_model`, `edge_oos_start`, `edge_oos_end` | `winners` | per-winner | L1 verdict provenance (#1470) — every verdict is dated, incl. rejections; trailing `?` = inferred backfill |
| `execution_status` | `live_strategies` | per-seat | `pending` → `verifying` → `execution_verified` (L2) / `exec_failed` / `quarantined` |
| `t0_count`, `t1_count`, `t2_count`, `matched_trades`, `regime_buckets_covered`, `pnl_gap`, `fail_reason` | `live_strategies` | per-seat | L2 metrics |
| `archetype_key`, `archetype_status`, `inherited_status` | `live_strategies` (+ `archetype_shadow_verdicts` → promote to live) | per-seat / per-archetype | L2 pooling (§7) |

**Promotion to L3 = a per-row function of both:** a `live_strategies` row may go live only when its winner is `edge_validated` (L1) AND its own `execution_status='execution_verified'` (L2) AND the promotion-time diversity caps (§8) are satisfied.

**Design requirements preserved from the prior PRD §7 (cross-vendor-reviewed, still load-bearing):**
1. **No `'live'` in the verification vocab.** Liveness derives from `is_enabled AND sim_accounts.is_active`. Verification tops out at `execution_verified`; deployment is a separate axis.
2. **DB-level invariant:** a trigger/constraint forbids `role='live' AND is_enabled=true` unless the row is `execution_verified` (and its winner `edge_validated`). The executor predicate is defense-in-depth; the DB is the backstop.
3. **Guarded transitions:** enforce legal transitions (no L0→L3 jump; demote/reject/re-verify/quarantine edges explicit).
4. **Migration is staged + feature-flagged** with an explicit `grandfathered` state for currently-live rows, cut over deliberately (no mass-disable outage, no silent grandfathering).
5. **Single writer + advisory lock** for all promotion writes (auto-bump loop, PostMarketCheck scorer, and manual ops cannot interleave a promotion mid-60s hot-reload; a scarce seat can't be double-booked).
6. **Scoped + row-count-capped + audited writes** (memory #381): mandatory `WHERE` scoping, refuse `>M` rows/tx, audit-trigger logging, staggered re-enable.

---

## 5. L1 — Edge-Validated (per-winner, backtest, free)

- **Trigger:** a new/updated winner at `edge_status='discovered'` (L0).
- **Method:** re-score in backtest on data **strictly after** `discovery_data_end` (walk-forward with the split boundary = discovery boundary). Reuse `evaluate_strategy_v5` / the `walk_forward_validate` pattern; source the score like `refresh_winner_scores.py`. **NEVER wire this to `winner_reeval.py`** — it re-backtests on full rolling history (overlaps training) and is NOT out-of-sample (prior PRD §5.4 trap). Wiring L1 to `winner_reeval.py` would certify overfit strategies — worse than having no L1 gate.
- **Pass condition:** the OOS expectancy **confidence interval excludes zero** AND stays within a bound of discovery-time expectancy, over **≥N OOS trades** (N from the strategy's trade-level variance; floor ~20–30). Use a **conservative-fill** (worst-case spread/slippage) re-score; **fail safe** on a missing/uncomputable mark (reject/defer; never pass on worst-data bars).
- **Cost:** none — backtest only, no sim seat. Fan out across all L0 winners.
- **Bottleneck fix:** the 8,623 L0 backlog is the nightly-batch parallelization (PRs #537–#547, `edge_validate.py --workers`). Chunked persist (`--chunk-size 50`) already prevents timeout-discard.

---

## 6. L2 — Exec-Verified (per-seat, real fills, archetype-pooled)

- **Trigger:** an L1 winner assigned a free SimRalph seat (`execution_status='verifying'`). The seat trades (Forward Test substrate); L2 scores the fills.
- **Data source:** `nt_executions` ground truth — **never** derived `live_strategies` columns (`total_pnl`, `last_signal_time` drift).
- **Divergence tiers** (per trade, against the backtest counterfactual on the same bars):

  | Tier | Definition | Effect |
  |---|---|---|
  | **T0 — fatal** | extra trade live / dropped signal / wrong direction / wrong size | **BLOCKS promotion until cleared** |
  | **T1 — match** | direction + entry/exit within a basis-corrected tick band + timing-within-Y + size | counts as match |
  | **T2 — slippage breach** | matched but outside the band | counts as miss |

- **Per-seat pass condition [#1174 — fidelity-only; supersedes the #736 realized-P&L model below]:** `t0_count == 0` AND the **median entry/exit fill-delta within the ±`DEFAULT_MAX_FILL_DELTA_TICKS` band** (#8/#9) AND the **p95 fill-delta ≤ `DEFAULT_FILL_DELTA_TAIL_MULT` (4.0) × band** (the #9b tail guard), over **≥10 matched trades** (`DEFAULT_MIN_MATCHED`), plus the coverage (#5 under-exec) and unmatched-live (#6 over-exec) floors. Seat-level regime and session counts are recorded but **no longer gate** — regime diversity is enforced at the archetype layer (`archetype_verify.py: pooled_regimes ≥ 2`), the correct place for it; a single faithful seat need not span N regimes. Archetype-inherited seats retain their reduced Layer-B floor; the shared archetype proof itself retains ≥20 pooled matches.
  - **SUPERSEDED (pre-#1174 model):** the operator-update 2026-07-15 realized-P&L gate — `live net realized P&L > 0` AND `live P&L ≥ FIDELITY_FRACTION (0.70) × BT-counterfactual P&L` (the realized-`pnl_gap`/#736 gate) — was **REMOVED** by #1174: a faithful-but-unprofitable seat now verifies, and **profitability moved to the not-yet-built *strategy-selection* layer**, not the verification gate. `t1_rate` and T2 were already recorded diagnostics before #1174: #718 proved (dora, 2026-06-20) the `t1_rate ≥ 90%` tick-band was mis-specified in *both* directions — it rejected the net-profitable 15m archetypes (seat 259 +188.8/contract @ t1_rate 0.10) while a band-widen would have graduated the net-negative 5m adverse-selection losers. `live_pnl`/`bt_pnl`/`pnl_gap` stay computed and recorded (non-gating). Roll intersection is recorded, not gated (#507).
- **T0 polarity is fail-SAFE:** a T0 blocks promotion immediately; the auto-filed issue + replay only *classify* it as real-vs-measurement-artifact. A genuine fatal never rides through while "quarantined."
- **Measurement-artifact guard:** the diff tool's false-positive rate is a tracked SLO; T0s are confirmed by replay before counting as real; "match" is a basis-corrected band, never byte-equality.
- **Per-day match rate is the display heartbeat; the promotion decision is cumulative** with the min-count floor — never a per-day gate (a 1-trade day is noise).

**Evidence-supply operations (#986):** `scripts/funnel_freshness_watchdog.sh`
monitors fleet and per-seat matched trades/week, seats projected to reach 10
matches inside residence, and verdict transitions/week; it pages on rate
collapse even when timestamps remain fresh. Run
`scripts/funnel_matching_coverage_audit.sh` for a read-only attribution of
linker gaps, missing NT ground truth, unmatched-live overtrading, coverage, and
regime blockers. The audit reports current live cohorts; historical acceptance
snapshots remain frozen in its test fixture.

### 7. Archetype-Pooled Evidence (the core change — sub-step inside L2)

**The decomposition (from prior PRD §16, carried forward as the central fix):** "executes like the backtest" is two layers on different axes:

| Layer | Question | Varies by | Shareable? |
|---|---|---|---|
| **A — order-path fidelity** | does an order at price X fill / slip / bracket like the backtest assumed? | instrument × entry-mechanic × bracket-scale × regime | **YES** — a property of the execution layer, not the strategy |
| **B — signal-time consistency** | do *this* strategy's actual entries, at *its* signal moments, land inside Layer A's proven envelope? | the individual strategy's signal timing | NO — per-seat, but a **small** sample suffices once A holds |

The current per-seat ≥20 floor re-proves Layer A ~28 times. Layer A is the expensive, shareable part; Layer B is the cheap, seat-specific residual.

**Archetype key** (from columns/tags that already exist): `instrument_root | contract_scale | entry_mechanic | bracket_band`, × regime as coverage (not in the key).

**Pooled verdict + inherit-on-match:**
1. **Archetype evidence accumulator** pools matched-trade evidence across all seats sharing an exact archetype key. The active floor is `≥20` pooled matched trades, `≥2` regimes, `≥3` distinct contributing seats, `≥3` already execution-verified seats, and every contributor individually at `t0==0`. The verified-seat requirement anchors the pooled order-path proof in seats that already cleared the ordinary per-seat fidelity gate (**[#1174]** the fidelity gate — median + p95 fill-delta — not the removed realized-P&L gate). `t1_rate` remains diagnostic, not a verdict input.
2. **Inheritance:** an edge-validated L1 seat whose exact archetype is `archetype_verified` promotes `verifying → execution_verified` after `≥5` of its own matched trades, `≥1` regime, and `t0==0`, instead of re-paying the full ordinary gate. This small sample validates its individual signal wiring and fatal-error absence; strategy alpha remains winner-specific and is not inherited. **The hard per-seat `t0==0` gate is never waived.**
3. **Compression:** ≥20-per-seat → ≥20-per-archetype + ≥(2–5)-per-seat. With ~28 winners spanning ~6 archetypes, the dominant term collapses ~4–5×. This is what makes graduation physically possible.

**Activated by operator decision (2026-07-15):** inheritance is live. `archetype_verdicts` is the current authorization table; each promotion requires an exact-key, exact-winner, exact-producer-run shadow decision and passes through the scoped `inherit_archetype_bench_strategy()` database guard. Only enabled bench seats with independently earned verification can anchor a current archetype verdict; inherited descendants cannot self-authorize their source. The prior ≥20 historical inheritance-event rollout-confidence threshold was explicitly overridden; the evidence thresholds above were not. Set `RALPH_ARCHETYPE_INHERITANCE_ENABLED=0` for the fail-closed new-promotion kill switch; protective demotions remain armed. While an inherited seat remains `role='bench'`, its own T0 or loss of the source verdict revokes it to `verifying`. **Inheritance is admission-only after L3 promotion:** once the seat becomes `role='live'`, its own always-on L3 fidelity monitor supersedes the bench archetype source; `inherited_status` remains durable audit provenance and source-composition changes alone do not demote an otherwise healthy live strategy. The PreMarketCheck test-trade rig may densify Layer-A order-path coverage, but synthetic trades prove **only** mechanics and do **not** count toward real-signal verdicts.

**Added risks (from prior PRD §16.5, still load-bearing):**
- **S10 Archetype mis-grouping** — two strategies share a key but one has an execution pathology (signals cluster at the cash open where slippage is worst). Mitigation: per-seat Layer-B floor + never-waived per-seat `t0==0` + keep bracket-band/regime in the key.
- **S11 Synthetic ≠ real-signal execution** — a dense test-trade campaign proves order-path mechanics, not real signal-time conditions. Mitigation: archetype verdict counts real pooled fills only.
- **S12 Pooling masks a bad seat** — a clean archetype average hides one diverging seat. Mitigation: every contributing seat must individually pass `t0==0` and its own **per-seat fidelity gate** (median + p95 fill-delta) — **[#1174]** this was a per-seat net-positive realized-P&L floor under the now-removed #736 model; ≥M distinct contributors.

---

## 8. Promotion-Time Diversity Caps (L2 → L3)

**Problem:** the bench picker enforces diversity caps (instrument cap `ceil(0.20×target)`, strategy-type cap `ceil(0.25×target)`, `refresh_bench.ts:81-85`), but **promotion has no such cap**, so score-ranked promotion re-concentrates into orb+donchian (~73% of live seats). This is a correlated-bet portfolio that dies together in non-breakout regimes.

**Fix:** carry diversity caps into the promotion gate. A candidate is ineligible for L3 promotion if promoting it would breach a cap.

**Example caps (TUNABLE during build — calibrate against fleet size and the per-firm tradable matrix from the instrument-availability issue):**

| Cap | Example value | Rationale |
|---|---|---|
| Max fraction of live seats per strategy-type | 25% | prevents any single strategy family dominating the book |
| Max fraction of live seats per instrument-root-family | 20% | prevents instrument concentration (e.g., all equity-index) |
| Max fraction of live seats per single instrument | 10% | prevents single-contract concentration |
| Hard-exclude | instruments a firm won't pay out on (per the [tradable matrix](../prop-farming/16-INSTRUMENT-AVAILABILITY-MATRIX.md), `is_payout_safe_excluded`) | payout-risk landmine prevention |
| Minimum archetype coverage | ≥1 live seat in each `archetype_verified` archetype before a second seat in any archetype | prioritize coverage breadth over depth |

**These are starting points, not commitments.** They may need a separate calibration issue if the build surfaces a conflict (e.g., a cap that can't be satisfied given winner supply). The promotion guarded-write function (§4 requirement 5) enforces them atomically.

---

## 9. Retire the 14-Day Calendar Soak (operator decision)

**Decision (Jonathan, 2026-06-18):** retire the 14-day calendar soak **outright** — no shadow-run agreement gate, no "keep until ≥30 graduations match." The soak is replaced by the L2 evidence gate + the L3 post-promotion fidelity monitor.

**Rationale:** the soak conflated two orthogonal properties (execution fidelity + edge robustness) and was credited with catching F4 (infra degradation), which it cannot — F4 is non-stationary and strategy-independent; a soak only delays exposure. F4 belongs to the always-on post-promotion monitor on the live account (§10), with auto-demote bounding the cost. The soak's only legitimate functions (F1/F2, F3/F5) are fully covered by L1 and L2. The prior PRD's S1 circularity concern (retiring the soak removes the only proof fidelity is high enough to retire it) is accepted as a risk and mitigated by (a) the L2 evidence gate being measured, not calendar, (b) the post-promotion monitor with auto-demote, and (c) the fleet-fidelity SLA. **Recorded as an operator override of the prior PRD's P4/P5 shadow-run cutover.**

**Action:** drop the `>= 14 days` clause from the graduation predicate. Graduation is purely `forward_score ≥ threshold AND execution_status='execution_verified' AND edge_status='edge_validated' AND diversity caps satisfied`. The `forward_test_bench.enrolled_at` soak anchor is retained for diagnostics/age display but is no longer a gate.

---

## 10. L3 — Post-Promotion Fidelity Monitor (where F4 lives)

- **What:** rolling fidelity monitor runs the **same T0/T1/P&L math on live fills** for L3 rows. On breach, **auto-demote** the row back to L2 (or `quarantined`); re-verify on a TTL.
- **Why here, not pre-live:** F4 (infra degradation that appears at week 3) is non-stationary and strategy-independent. A pre-live soak only delays exposure; the monitor catches it on the live account, which is where it matters, with auto-demote bounding the cost.
- **Fleet-fidelity SLA:** an aggregate gate on the whole L3 fleet's match rate. If fleet fidelity drops, tighten the per-strategy L2 gate (the safety brake that prevents faster cycling from amplifying bad deploys before the per-strategy monitor catches them).

---

## 11. Session Grid (off-critical-path tuning)

- **What:** picks the best session window per strategy (the `session_grid_score.py` / `winners.best_session` machinery).
- **Status:** currently never run (`winners.session_verdict_kind` NULL for all). **Not a gate.** A strategy can reach L3 without it.
- **Disposition:** run it as a **post-L2 tuning step** that optimizes the session window before (or after) promotion. It must not be load-bearing for promotion — it optimizes using the same backtest whose realism is on trial, so it is a tuning input, not a proof.
- **Action in this epic:** wire it to run on L1/L2 winners as a background tuning job, surface `best_session` on the dashboard, but do NOT add it to the promotion predicate.

---

## 12. Schema / DB Changes

1. `winners.edge_status` — already exists; populate L0→L1 transitions via `edge_validate.py` (nightly-batch).
2. `winners.discovery_data_end` — **NEW** (the OOS boundary; backfill from `forward_test_bench.backtest_training_end_date` or `created_at`).
3. `winners.oos_trade_count`, `oos_expectancy`, `oos_ci_low` — **NEW** (L1 metrics).
4. `live_strategies.execution_status` + tier counts — already exist; populate via `execution_verify.py`.
5. `live_strategies.archetype_key`, `archetype_status`, `inherited_status` — **NEW** (L2 pooling).
6. `archetype_shadow_verdicts` → promote to a live `archetype_verdicts` table consumed by the executor/promotion path (or repurpose in place with `INHERITANCE_ENABLED=True`).
7. **DB trigger** forbidding `role='live' AND is_enabled=true` unless `execution_status='execution_verified'` AND winner `edge_status='edge_validated'` (§4 requirement 2).
8. **Guarded promotion function** with `pg_advisory_lock`, scoped WHERE, row-count cap, audit trigger (§4 requirement 5/6).
9. **`grandfathered` state** for currently-live rows, behind a feature flag, cut over deliberately.
10. **Drop the `>= 14 days` clause** from the graduation predicate (§9).

Every migration carries the `information_schema` existence + row-COUNT default ISC against the live `ralph` DB before merge.

---

## 13. Phased Rollout

| Phase | Deliverable | Gate to next |
|---|---|---|
| **P0** | Schema migration (split-table, DB invariant trigger, transition guard, grandfather state, archetype columns) behind a feature flag; guarded promotion-write function | migration green on a local fixture; invariant trigger rejects the illegal cross-product |
| **P1** | L1 engine (OOS re-score, CI-excludes-zero, conservative-fill) writing `winners.edge_status` — wired to `refresh_winner_scores.py`, never `winner_reeval.py`; nightly-batch parallelization clears the L0 backlog | L1 verdicts match a hand-checked sample |
| **P2** | L2 scorer (T0/T1/T2, quarantine, regime buckets) in PostMarketCheck writing `live_strategies.execution_status`; **flip `INHERITANCE_ENABLED=True`**; promote archetype table to live | scorer's false-positive rate under SLO on historical data; archetype-pooled verdicts match a hand-checked sample |
| **P3** | Promotion-time diversity caps (§8) in the guarded write; daily funnel surface (`ft_funnel.py` already exists) shows L0/L1/L2/L3 ranked by action-needed; auto-bump loop (tenure floor, slow-strategy quota) | caps enforce correctly; funnel surface accurate |
| **P4** | **Retire the 14-day soak** (drop the clause); L3 post-promotion fidelity monitor live with auto-demote; fleet-fidelity SLA monitor live | soak clause removed from graduation predicate; monitor demotes a canary breach |
| **P5** | Session Grid wired as background tuning (non-blocking); dashboard/explorer L0–L3 surface (separate issue) | — |

**P4 retires the soak on ship** (operator decision §9) — no shadow-run agreement gate. The post-promotion monitor + auto-demote + fleet SLA are the safety net.

---

## 14. Acceptance Criteria

1. **[#1174 — fidelity-only]** A `live_strategies` row reaches **L2** only on `t0_count==0 AND median entry/exit fill-delta within the ±band AND p95 fill-delta ≤ tail_mult×band` over `≥10` matched trades (or the reduced Layer-B floor for a proven inherited archetype), plus the coverage (under-exec) and unmatched-live (over-exec) floors — sourced from `nt_executions`. Seat regime/session counts, `t1_rate`, T2, and `live_pnl`/`bt_pnl`/`pnl_gap` are recorded, non-gating diagnostics. **SUPERSEDED:** the pre-#1174 realized-P&L gate (`live_pnl>0 AND live_pnl ≥ FIDELITY_FRACTION×bt_pnl`, #736) was removed — profitability is now a separate strategy-selection concern. The reusable archetype verdict retains its ≥20 pooled-match floor.
2. An archetype reaches `archetype_verified` only on `≥20` pooled matched trades, `≥2` regimes, `≥3` enabled contributing bench seats, `≥3` independently execution-verified anchors, and every contributor at `t0==0`. Inherited descendants cannot count as anchors; `t1_rate` remains diagnostic.
3. A winner reaches **L1** only on an OOS re-score (post-`discovery_data_end`) whose expectancy CI excludes zero, conservative-fill, fail-safe on missing mark — sourced from `refresh_winner_scores.py`, never `winner_reeval.py`.
4. The DB **rejects** `role='live' AND is_enabled AND NOT execution_verified` (trigger-tested).
5. A row promotes to **L3** only when L1 + L2 + promotion diversity caps all pass, through the guarded function (scoped, row-count-capped, audited, advisory-locked).
6. The **14-day calendar soak clause is removed** from the graduation predicate; `enrolled_at` retained for diagnostics only.
7. The L3 post-promotion fidelity monitor auto-demotes a canary breach back to L2.
8. Migration runs on the live fleet with **zero** unintended disables and **zero** silently-grandfathered-unverified live seats.
9. Daily surface (`ft_funnel.py`) shows L0/L1/L2/L3 counts, ranked by action-needed, with per-row blocker reasons.
10. Every SQL/migration carries the `information_schema` existence + row-COUNT probe against the live `ralph` DB before merge.

---

## 15. Open Tunables (calibrate during build)

1. **N** (pooled matched trades per archetype) — floor ~20.
2. **HARD_MIN_MATCHED** (per-seat Layer-B floor when archetype verified) — 2–5.
3. **M** (min distinct seats per archetype).
4. **K** (regime buckets) + min count each — which buckets, computed how (ATR percentile? VIX? session?).
5. ~~**T1-rate threshold**~~ — **[#1174] obsolete as a gate:** `t1_rate` is a recorded diagnostic, not a verdict input (#718). No longer calibrated for gating.
6. ~~**P&L-gap bound**~~ — **[#1174] obsolete as a gate:** the realized-P&L/#736 gate was removed (fidelity-only); profitability moved to strategy selection. `pnl_gap` stays a recorded diagnostic. (Deps #472/#473 are CLOSED.)
7. **Tolerance band** — X ticks / Y bars, per instrument, basis-corrected (`DEFAULT_MAX_FILL_DELTA_TICKS`); this median-fill-delta band is now a **core** gate (#1174, #8/#9).
8. **Fleet-fidelity SLA threshold** and how it tightens the per-strategy L2 gate.
9. **Seat-tenure floor + slow-strategy quota** for the auto-bump loop.
10. **Promotion diversity cap values** (§8) — starting points given; calibrate against fleet size + per-firm tradable matrix.
11. **`DEFAULT_FILL_DELTA_TAIL_MULT`** (p95 fill-delta tail-guard multiplier, #1174 / #9b) — **4.0** from the §6 dry-run calibration; small-N outlier-sensitivity follow-up in **#1178** (min-matched floor on the tail check).

---

## 16. Prerequisites / Dependencies

- **Nightly-batch parallelization** (`docs/prd/nightly-batch-orchestration.md` Phases 1–2) — clears the L0 backlog and makes L1/L2 verdicts accrue. PRs #537–#547 largely shipped; #548 (kill wrapper process group on timeout) outstanding.
- ~~**#472/#473 (P&L-marking fixes)**~~ — **[#1174] no longer a prerequisite:** the L2 realized-P&L gate was removed (fidelity-only), so no P&L-gap term is load-bearing in verification; `pnl_gap` is a recorded diagnostic. (Both deps are since CLOSED.)
- **Instrument-availability + per-firm tradable matrix** (#698, ✅ shipped) — prerequisite for the promotion diversity caps' hard-exclude rule and for the archetype-coverage campaign picking tradable instruments. Canonical matrix: [`docs/prop-farming/16-INSTRUMENT-AVAILABILITY-MATRIX.md`](../prop-farming/16-INSTRUMENT-AVAILABILITY-MATRIX.md), consumable API `engine/src/core/firm_instrument_matrix.py` (`is_payout_safe_excluded(firm, instrument)` for hard-excludes, `is_tradable(firm, instrument)` for candidate selection).
- **Clean-tree / primary-checkout (#443)** — prerequisite for the build epic.

---

## 17. Issue Breakdown

1. **[epic] Rebuild the strategy verification pipeline: reduce 7 gates to Levels L0–L3** (this PRD).
2. **Update instrument-availability docs + per-firm tradable matrix** (AGENTS.md Apex metals, per-firm matrix). Independent; actionable this weekend.
3. **[follow-up, blocked by 1] Archetype-coverage campaign: push as many archetypes to L2 as possible** (enroll/select new bench candidates enforcing §8 caps).
4. **[follow-up, blocked by 1] Surface L0–L3 on ralph.rhds.dev** (dashboard overview, explorer, ready-for-live view).

---

*Grounding provenance: first-principles + red-team + systems-thinking analysis grounded in live dora Postgres reads (2026-06-18) + the two prior PRDs (`forward-test-verification-pipeline.md`, `nightly-batch-orchestration.md`). No subagent/cross-vendor delegation was available in the analysis surface; the adversarial pass was conducted as the primary's own structured, evidence-grounded reasoning against live reads. Operator decision (§9, retire soak outright) recorded 2026-06-18.*
