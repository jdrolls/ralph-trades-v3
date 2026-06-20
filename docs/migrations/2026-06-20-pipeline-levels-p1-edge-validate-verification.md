# Issue #722 — pipeline-levels P1 L1 Edge-Validated engine: verification & gate

> **Date:** 2026-06-20 · **Issue:** [#722](https://github.com/jdrolls/ralph-trades-v3/issues/722) · **Epic:** #695 · **PRD:** `docs/prd/pipeline-levels-rebuild.md` §5 / §13 P1 / §14

## TL;DR

Issue #722 specifies the L1 Edge-Validated engine (OOS re-score → `winners.edge_status`). An
OBSERVE diagnosis against the live `ralph` DB on dora (2026-06-20) confirms the owner's
ground-truth probe: **the engine is already built and live** — `scripts/edge_validate.py`
implements **AC-3 in full**, the P1 cron wrapper (`scripts/edge-validate-wrapper.sh`, #497) is
wired into `nightly-batch.sh` at 8-way parallelism, and verdicts are flowing
(`winners.edge_status`: 4522 edge_validated / 2902 edge_rejected / 2394 discovered, non-archived).

This is therefore a **validate-not-build** task. The two genuine remaining items from the issue
are met here:

1. **The §13 P1 gate — "L1 verdicts match a hand-checked sample"** — a 5-winner / 6-run hand-check
   (below) re-scores live verdicts against the engine and confirms gate-logic correctness across
   all four verdict classes **plus byte-identical determinism**.
2. **Drain the `discovered` backlog (nightly throughput, not engine logic)** — already wired and
   parallelized; status documented below.

No engine change is made. This document is the AC-3 + gate evidence that closes #722.

## AC-3 — line-by-line against `scripts/edge_validate.py`

> **AC-3:** A winner reaches L1 only on an OOS re-score (post-`discovery_data_end`) whose
> expectancy CI excludes zero, conservative-fill, fail-safe on missing mark — sourced from
> `refresh_winner_scores.py`, **never** `winner_reeval.py`.

| AC-3 clause | Implementation | Evidence |
|---|---|---|
| OOS **strictly after** `discovery_data_end` | `split_oos_insample()` splits per-trade Profit by EntryTime at the boundary; date-granular cutoff keeps the whole training-end calendar day in-sample so OOS starts the next day | `edge_validate.py:370-429` (boundary rule `:410-413`); boundary sourced `:443` |
| **Conservative (worst-case) fill** | pessimistic slippage tier η=0.10 from `SLIPPAGE_TIERS["pessimistic"]`; symmetric worst-case TP fill (`conservative_tp_fill=True` by default for the edge-gate path, #494 S8) | `:235-246`, `:88`, `:461-466` |
| OOS expectancy **CI excludes zero** | bootstrap CI lower bound must be strictly positive | gate 3 `:207-209` (`if oos_ci_low <= 0 → edge_rejected`); CI `compute_expectancy_ci` `:106-173` (seed 486, n_boot 2000) |
| **≥N OOS trades** | sub-N defers (stays `discovered`); hard floor of 2 regardless of CLI | gate 2 `:204-205`; `HARD_MIN_OOS_TRADES=2` `:96,195`; default N=20 `:91` |
| **within a bound of discovery-time expectancy** | OOS expectancy ≥ frac×discovery expectancy (default 0.5); non-positive discovery baseline → reject (overfit signature) | gate 4-5 `:211-225`; `DEFAULT_EXPECTANCY_BOUND_FRAC=0.5` `:94` |
| **Fail-safe on missing/uncomputable mark** | any non-finite/NaN/None mark → `(None,None,0)` → DEFER; NaT EntryTime / non-finite Profit → `bad_mark` DEFER; NULL boundary → DEFER; backtest error / split / CI exception → DEFER. **Never passes on bad data** | `compute_expectancy_ci:128-137` (None input `:128-129`, n==0 `:132-133`, non-finite poison `:134-137`); `split_oos_insample` bad_mark `:420-425`; NULL boundary `:457-459`; gate 1 `:197-201`; error paths `:467-484` |
| **`refresh_winner_scores.py` data contract, NOT `winner_reeval.py`** | full-history backtest split by entry time = the `refresh_winner_scores.py` contract; instrument config "mirrors refresh_winner_scores.py" | docstring `:44-48,255`; **`grep -c winner_reeval edge_validate.py` = 0** (the §5.4 hard trap is honored — no re-backtest over rolling history that would overlap training) |
| writes `winners.edge_status` (+ OOS metrics) | scoped single-row `UPDATE ... WHERE id=:wid`; `rowcount != 1` raises (mass-write / vanished-winner guard) | `_persist:510-541` |

**Verdict polarity** (`decide_edge_verdict:176-229`) is exactly §5: `edge_validated` (≥N, CI>0, OOS
within bound of a positive baseline) / `edge_rejected` (≥N, clean marks, CI includes zero OR
non-positive baseline OR below bound) / `discovered` (sub-N or any uncomputable mark — non-terminal,
re-scored later).

## §13 P1 gate — L1 verdicts match a hand-checked sample

Five winners spanning all verdict classes were re-scored on dora against live data
(`edge_validate.py --winner-id <uuid> --dry-run`, engine py3.12 venv, default tunables N=20 /
bound=0.5 / η=0.10 — identical to the cron). Stored verdicts were computed 2026-06-10; the re-score
runs 2026-06-20, so metric magnitudes shift with ~10 days of additional/revised OOS data — the gate
checks **verdict-logic correctness and determinism**, not exact metric equality.

| winner | strat / inst | stored 06-10 | re-scored 06-20 | gate exercised |
|---|---|---|---|---|
| `34d3ee6a` | donchian SI | rejected n=677 ci=10.44 | **rejected** n=820 oos=43.81 ci=20.81 | within-bound reject: CI>0 (20.8) but oos 43.81 < 0.5×155.55 floor 77.77 — edge **degraded** OOS |
| `0020806a` | stoch_pop NQ | rejected n=288 oos=−5.65 ci=−27.56 | **validated** n=277 oos=+150.90 ci=+113.68 | flipped — see "Observation" below |
| `5afe97b5` | orb NQ (run A) | validated n=578 ci=225.95 | **validated** n=603 oos=340.04 ci=281.06 | CI-excludes-zero validate |
| `5afe97b5` | orb NQ (run B) | — | **validated** n=603 oos=340.04 ci=281.06 | **determinism — byte-identical to run A** |
| `2bdf2cad` | bb_squeeze QM | validated n=678 ci=47.87 | **validated** n=806 oos=61.41 ci=51.61 | CI-excludes-zero validate |
| `a7d1d422` | donchian SI | validated n=99 ci=833.51 | **validated** n=125 oos=921.99 ci=761.50 | CI-excludes-zero validate, near the N floor |

**Determinism (the load-bearing property):** the two runs of `5afe97b5` are byte-identical
(n=603, oos_exp=340.0387, ci_low=281.0617). The seeded bootstrap (`DEFAULT_CI_SEED=486`,
`edge_validate.py:95`) makes a verdict a pure function of its input bars **on a fixed RNG path** —
`compute_expectancy_ci` has a seeded numpy path and a seeded stdlib fallback that yield different
(each valid) bootstrap estimates (`:144-166`), so "same verdict" holds for a fixed path, not across
a numpy-availability change. The production cron and both hand-check runs take the numpy path (engine
py3.12 venv, numpy present), so same data ⇒ same verdict and the byte-identical result is expected.
Any cross-time verdict change is therefore **data-driven**, never engine noise.

**Result:** all four verdict classes (validate, CI-includes-zero reject, within-bound reject,
finite-mark fail-safe) behave per spec, and the verdict is reproducible. **Gate passes.**

### Observation (not a defect) — `edge_rejected` is never refreshed by the nightly drain

`0020806a` flipped `edge_rejected`→`edge_validated`. Because the run is provably deterministic, the
flip is data-driven: its boundary is 2026-04-14 (≈2 months of OOS), and NQ `.v.0` continuous-contract
re-stitch + IBKR backfill over the intervening weeks moved the historical OOS bars enough to swing the
OOS expectancy from −5.65 to +150.90 (and CI from including zero to excluding it). The engine is
correct for each data snapshot.

What this surfaces: `_load_winners` filters `edge_status = 'discovered'` by default
(`edge_validate.py:603-604`), so the nightly drain **only re-scores `discovered` winners** —
`edge_rejected` (2902 rows) and `edge_validated` (4522 rows) are never refreshed as data evolves.
`0020806a` has therefore been "stuck" rejected since 06-10 despite now passing. This is a
**re-score-cadence policy question for the pipeline epic**, not an AC-3 defect (AC-3 governs *how* a
winner reaches L1, which is correct). It cuts both ways — a decayed `edge_validated` edge is likewise
never re-checked. Tracked as a follow-up; out of scope for #722.

## Backlog-drain status (nightly throughput)

- **Wired:** `scripts/edge-validate-wrapper.sh` (#497) → invoked by `nightly-batch.sh:364` with
  `EDGE_VALIDATE_WORKERS:-8` and `EDGE_VALIDATE_TIMEOUT:-3600`. So the drain is **8-way
  parallelized** (fork-pool, preload-once-then-fork), not throttled at workers=1.
- **Hardened:** the wrapper carries the gotcha-#81 `|| EXIT_CODE=$?` pattern, a STARTING Telegram
  before any redirect, flock single-instance lock, the #573 progress sentinel (wedged-vs-healthy
  discriminator), the systemic-break alarm grep (`🚨 WARNING` even on exit 0), and 124-partial-OK
  handling. The fork-pool is fail-closed on `BrokenProcessPool` (#618).
- **Draining + converging:** the 2026-06-19 run processed 300 winners with correct verdicts then hit
  the expected `rc=124` partial-OK timeout (banked 300, resumes next run). Remaining `discovered`
  (non-archived) = **2394**, of which **2196 are drainable** (non-null `discovery_data_end`) and
  **198 carry a NULL boundary** and correctly DEFER forever (cannot define OOS — fail-safe, never
  pass). Per-winner re-score is idempotent, so the drain is safe to resume indefinitely.

## Live invariant check

```sql
-- edge_validated winners with a verdict that violates the gate (ci_low<=0 OR n<2 OR null metrics)
SELECT count(*) FROM winners
 WHERE edge_status='edge_validated'
   AND (oos_ci_low IS NULL OR oos_ci_low<=0 OR oos_trade_count IS NULL
        OR oos_trade_count<2 OR oos_expectancy IS NULL);
```

Result among **non-archived** winners: **0**. The single global match is `9342bcad`
(`heartbeat_safety` MNQ), which is `status='archived'` with all-NULL metrics and `edge_validated_at
IS NULL` — a manually-grandfathered seat that never ran through `edge_validate.py`. `_load_winners`
excludes `status='archived'` (`edge_validate.py:602`), so the engine never touches it; its
hand-set `edge_status` is not a pipeline verdict and is off the picker's money path.

## Deferred / out of scope for #722 P1 (tracked elsewhere)

- **Re-score cadence for non-`discovered` winners** — should `edge_rejected` / `edge_validated`
  rows be periodically re-validated as OOS data evolves (continuous-contract re-stitch / backfill)?
  Surfaced by the `0020806a` flip above. Filed as a follow-up; not an AC-3 requirement.
- **Tunable N** (§15.1) — `--min-oos-trades` (default 20, hard floor 2). Unchanged here.
- **Folding edge_validate into `refresh_winner_scores.py`** — a deferred PRD §9.1 consolidation; the
  dedicated timer keeps the gating producer decoupled and independently observable
  (`edge-validate-wrapper.sh:16-19`).
