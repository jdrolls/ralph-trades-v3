# #1246 — Labeled fidelity-pair set and the first `fidelity_evaluator_calibrations` row

**Status:** complete · **Run date:** 2026-07-25 · **Scorer commit:** `d541412` (the #1245 merge)
**Parent:** [#1244](https://github.com/jdrolls/ralph-trades-v3/issues/1244) · **Depends on:** [#1245](https://github.com/jdrolls/ralph-trades-v3/issues/1245) (`--dump-pairs`, merged as PR #1250)
**Blocks:** children 3, 4 and 5 — no fill-delta threshold may change until it is judged against this set.

## The guardrail (carry this into children 3, 4 and 5)

> Judge every gate change by **false-positive / false-negative rate against this labeled set**,
> never by how many seats graduated. A change that graduates seats without moving FP/FN is a
> threshold weakening wearing a bug fix's clothes.

## What was built

| Artifact | Path |
|---|---|
| Classifier + labeling tool (read-only) | `scripts/label_fidelity_pairs.py` |
| Unit tests (hermetic, no DB/network) | `scripts/test_label_fidelity_pairs.py` |
| Labeled corpus — 835 pairs, one JSON object per pair | `scripts/fixtures/fidelity_pair_labels_2026-07-25.jsonl` |
| Calibration report (per-seat histograms, counterfactuals, FP/FN) | `scripts/fixtures/fidelity_pair_label_report_2026-07-25.json` |
| 20-pair hand-verification record | `scripts/fixtures/fidelity_pair_label_review_2026-07-25.json` |

## How the corpus was collected

Read-only, `--dry-run` (which short-circuits `_persist()` at `execution_verify.py:1301`), one
invocation per seat, run from a scratch copy outside the repo so ralph-discovery's tree stayed
clean for the parity check:

```bash
PYTHONPATH=$REPO/scripts:$REPO/engine $REPO/engine/.venv/bin/python execution_verify.py \
  --dry-run --dump-pairs --include-failed --cross-seat-fills --strategy-id <SEAT>
```

**835 pairs across 21 seats**: the 10 `exec_failed` seats named in #1244
(253, 255, 375, 404, 417, 419, 426, 563, 567, 588), seat 461, and a 10-seat sample of seats
that were `execution_verified` in the DB at collection time (254, 256, 287, 321, 400, 434, 462,
490, 505, 596).

Labels are then derived offline:

```bash
python3 scripts/label_fidelity_pairs.py --dump s<seat>.out ... \
  --geometry-json geometry.json --report-json report.json --pairs-jsonl pairs.jsonl \
  --sample-for-review 20 --sample-seed 1246 --scorer-commit d541412
python3 scripts/label_fidelity_pairs.py --apply-review review.json --report-json report.json \
  --persist-calibration --database-url "$DBURL"
```

## Gate replication is exact — for the fill model you select

The tool reconstructs the series the scorer actually gates on from the `PAIR` line and
re-implements `_median` / `_percentile` / the three-step fail order verbatim. On all 21 seats
the reconstructed medians and p95s match the scorer's own reported values to 4 decimal places,
and the replicated verdict matches the scorer's verdict for **21/21** seats
(`replication_disagreements: []`). Any seat where replication disagreed would be excluded from
both FP/FN denominators rather than silently coerced.

**The selection is a parameter, not a constant (#1265).** It was originally hardcoded to
`min(d_e, d_e_adj, key=abs)` / `min(d_x, d_x_adj, key=abs)` — the scorer's pre-#1247 mixture —
which made the replicated verdict byte-identical whether the scorer ran with or without
`--no-evidence-based-fill-model`. The calibration gate therefore could not score a fill-model
change at all, and would equally have masked a genuine regression. Pick the model that actually
produced the dump with `--gate-fill-model`:

| `--gate-fill-model` | Replicated gate values |
|---|---|
| `min-abs` (default) | `min(d_e, d_e_adj, key=abs)` / `min(d_x, d_x_adj, key=abs)` — the pre-#1247 mixture |
| `raw` | `d_e` / `d_x` |
| `lag-adjusted` | `d_e_adj` / `d_x_adj` |
| `dump` | the scorer's own gated values, read verbatim from the `PAIR` line's `d_e_gate` / `d_x_gate` |

`dump` is the faithful option once `execution_verify.py` emits `d_e_gate` / `d_x_gate` (it does
not today); until then it fails loudly rather than silently falling back to a mixture the scorer
may not have used. The chosen model is recorded on every label record and at the top level of the
report, so it feeds `content_hash` — two fill models can never collide onto one
`fidelity_evaluator_calibrations` row.

## The three classifiers

Tolerance `TOL = 2` ticks, band 8 ticks, `dir = +1` long / `-1` short.

```
bt_move_ticks   = (bt_x - bt_e) * dir / tick_size
live_move_ticks = (lv_x - lv_e) * dir / tick_size
leg(m) = TP if |m - tp_ticks| <= TOL ; SL if |m + sl_ticks| <= TOL ; else OTHER
```

| Label | Predicate |
|---|---|
| `BRACKET_FLIP` | `bt_leg != live_leg` and both ∈ {TP, SL} |
| `FRAME_OFFSET` | same price offset on both legs (`<= TOL*tick`) **and** identical internal move (`<= TOL` ticks) **and** the offset survives the session basis (`|lv_e - bt_e - basis| > band*tick`) |
| `GENUINE_SLIPPAGE` | `bt_leg == live_leg` (same bracket leg, or both `OTHER`) |
| `UNCLASSIFIED` | `missing_geometry`, or `leg_mismatch_partial` — exactly one side resolved a bracket leg |

Both of the issue's worked examples are locked as unit-test fixtures and reproduce exactly:
seat 588 (ES, `sl=31`, `tp=32`) `bt_move=+32.00` (TP) vs `live_move=-31.00` (SL) → `BRACKET_FLIP`
with a 63-tick exit round-trip; seat 253 (GC, `sl=52`, `tp=100`) both legs TP with an identical
`+12.7333` offset against a `0.545` basis → `FRAME_OFFSET`, `frame_offset_source=contract_frame`.

The consequence the issue calls out is confirmed in the data: a flip always yields
`|exit delta| ≈ tp_ticks + sl_ticks`, and seat 588's pure-anchored exit p95 is exactly `63.0`.

## Corpus-level result

| | |
|---|---|
| Pairs labeled | **835** |
| `BRACKET_FLIP` / `FRAME_OFFSET` / `GENUINE_SLIPPAGE` / `UNCLASSIFIED` | 51 / 279 / 255 / 250 |
| Gate-fail cohort (fresh re-score) | 14 seats |
| Gate-pass cohort | 5 seats |
| Deferred (`verifying`, excluded from both rates) | 2 seats (256, 321) |
| **false_positive_rate** | **0.1429** (2 of 14 — seats 419, 588) |
| **false_negative_rate** | **0.2000** (1 of 5 — seat 505) |
| Hand-verification agreement | **18/20 = 0.90** (2 disagreements, listed below) |
| Calibration state | `observe_only`, reason `slo_exceeded` (FP > 0.05, FN > 0.10) |

### Per-seat labels, verdict and prediction

| seat | sym | sl/tp | pairs | fresh gate verdict | FLIP | FRAME | GENUINE | UNCL | clears via | prediction |
|---|---|---|---|---|---|---|---|---|---|---|
| 253 | GC | 52/100 | 31 | FAIL `p95/entry` | 6 | 8 | 9 | 8 | — | fails on p95/entry; no mechanism removal clears it without dropping matched below the tail floor (20) — breach is not attributable to BRACKET_FLIP or FRAME_OFFSET |
| 254 | MNQ | 1216/100 | 136 | FAIL `p95/entry` | 2 | 82 | 26 | 26 | — | fails on p95/entry; no mechanism removal clears it — breach is genuine |
| 255 | MNQ | 1682/100 | 88 | FAIL `p95/entry` | 1 | 54 | 20 | 13 | — | fails on p95/entry; no mechanism removal clears it — breach is genuine |
| 256 | MNQ | 2500/100 | 72 | FAIL `p95/entry` | 0 | 51 | 15 | 6 | — | fails on p95/entry; no mechanism removal clears it — breach is genuine |
| 287 | ES | 34/13 | 82 | FAIL `p95/exit` | 13 | 8 | 44 | 17 | — | fails on p95/exit; no mechanism removal clears it — breach is genuine |
| 321 | RTY | 12/126 | 34 | FAIL `p95/entry` | 3 | 2 | 7 | 22 | — | fails on p95/entry; no mechanism removal clears it without dropping matched below the tail floor (20) — breach is not attributable to BRACKET_FLIP or FRAME_OFFSET |
| 375 | NQ | 250/299 | 18 | FAIL `median/entry` | 3 | 1 | 4 | 10 | — | fails on median/entry; no mechanism removal clears it — breach is genuine |
| 400 | UB | 30/8 | 13 | PASS | 0 | 0 | 13 | 0 | — | passes the gate; GENUINE_SLIPPAGE subpopulation is within band — no action |
| 404 | NQ | 216/214 | 29 | FAIL `p95/entry` | 3 | 10 | 3 | 13 | — | fails on p95/entry; no mechanism removal clears it — breach is genuine |
| 417 | MNQ | 50/416 | 26 | FAIL `median/exit` | 0 | 3 | 4 | 19 | — | fails on median/exit; no mechanism removal clears it — breach is genuine |
| 419 | MYM | 50/160 | 25 | FAIL `median/entry` | 1 | 5 | 6 | 13 | BRACKET_FLIP+FRAME_OFFSET | fails on median/entry; removing BRACKET_FLIP+FRAME_OFFSET pairs clears it — fix BRACKET_FLIP+FRAME_OFFSET |
| 426 | YM | 80/243 | 25 | FAIL `p95/entry` | 1 | 6 | 10 | 8 | — | fails on p95/entry; no mechanism removal clears it without dropping matched below the tail floor (20) — breach is not attributable to BRACKET_FLIP or FRAME_OFFSET |
| 434 | MYM | 50/100 | 18 | PASS | 1 | 5 | 6 | 6 | — | passes the gate; GENUINE_SLIPPAGE subpopulation is within band — no action |
| 461 | MNQ | 265/100 | 34 | FAIL `p95/entry` | 4 | 18 | 3 | 9 | — | fails on p95/entry; no mechanism removal clears it without dropping matched below the tail floor (20) — breach is not attributable to BRACKET_FLIP or FRAME_OFFSET |
| 462 | MNQ | 243/112 | 13 | PASS | 1 | 1 | 5 | 6 | — | passes the gate; GENUINE_SLIPPAGE subpopulation is within band — no action |
| 490 | YM | 41/90 | 31 | FAIL `p95/entry` | 4 | 7 | 9 | 11 | — | fails on p95/entry; no mechanism removal clears it — breach is genuine |
| 505 | NQ | 45/137 | 17 | PASS | 2 | 0 | 4 | 11 | — | passes the gate but its GENUINE_SLIPPAGE-only subpopulation fails on median/exit — masked divergence (false negative) |
| 563 | YM | 62/128 | 43 | FAIL `p95/entry` | 1 | 7 | 14 | 21 | — | fails on p95/entry; no mechanism removal clears it — breach is genuine |
| 567 | NQ | 124/325 | 12 | FAIL `median/exit` | 0 | 2 | 2 | 8 | — | fails on median/exit; no mechanism removal clears it — breach is genuine |
| 588 | ES | 31/32 | 73 | FAIL `p95/exit` | 4 | 8 | 50 | 11 | BRACKET_FLIP | fails on p95/exit; removing BRACKET_FLIP pairs clears it — fix BRACKET_FLIP |
| 596 | MNQ | 50/283 | 15 | PASS | 1 | 1 | 1 | 12 | — | passes the gate; GENUINE_SLIPPAGE subpopulation is within band — no action |

### Per-mechanism share of the breaching p95 tail, and the counterfactual p95

| seat | breach | p95 (live) | tail set | FLIP share | FRAME share | GENUINE share | UNCL share | p95 excl. FLIP+FRAME | verdict excl. |
|---|---|---|---|---|---|---|---|---|---|
| 253 | `p95/entry` | 110.26 | 9 | 0.11 | 0.33 | 0.00 | 0.56 | 51.52 | PASS |
| 254 | `p95/entry` | 215.10 | 71 | 0.01 | 0.70 | 0.03 | 0.25 | 219.45 | FAIL |
| 255 | `p95/entry` | 235.14 | 46 | 0.02 | 0.87 | 0.00 | 0.11 | 160.07 | FAIL |
| 256 | `p95/entry` | 283.23 | 40 | 0.00 | 0.95 | 0.03 | 0.03 | 45.11 | FAIL |
| 287 | `p95/exit` | 43.89 | 16 | 0.69 | 0.00 | 0.00 | 0.31 | 36.72 | FAIL |
| 321 | `p95/entry` | 34.96 | 3 | 0.00 | 0.33 | 0.33 | 0.33 | 33.22 | FAIL |
| 404 | `p95/entry` | 140.14 | 18 | 0.11 | 0.44 | 0.00 | 0.44 | 130.06 | FAIL |
| 426 | `p95/entry` | 42.27 | 3 | 0.33 | 0.00 | 0.00 | 0.67 | 38.04 | PASS |
| 461 | `p95/entry` | 126.67 | 12 | 0.17 | 0.67 | 0.00 | 0.17 | 61.89 | FAIL |
| 490 | `p95/entry` | 59.93 | 5 | 0.00 | 0.40 | 0.00 | 0.60 | 73.82 | FAIL |
| 563 | `p95/entry` | 35.11 | 6 | 0.00 | 0.50 | 0.00 | 0.50 | 35.93 | FAIL |
| 588 | `p95/exit` | 44.00 | 5 | 0.80 | 0.00 | 0.00 | 0.20 | 11.87 | PASS |

### Median-gate breaches

| seat | breach | median entry | median exit | median excl. FLIP+FRAME (entry/exit) | verdict excl. |
|---|---|---|---|---|---|
| 375 | `median/entry` | -23.65 | -10.71 | -23.65 / -11.89 | FAIL |
| 417 | `median/exit` | -7.08 | -9.45 | -6.89 / -10.31 | FAIL |
| 419 | `median/entry` | -8.60 | -1.22 | -4.45 / -2.72 | PASS |
| 567 | `median/exit` | +0.00 | -14.19 | +0.00 / -14.71 | FAIL |

## Findings

**1. Only 2 of 14 failing seats are false positives — the honest outcome is more conservative
than #1244 expected.** #1244 predicted "roughly 4–6 of the 10 clear". Against the labeled set
only **seat 588** (removing 4 `BRACKET_FLIP` pairs drops exit p95 from 44.00 → 11.13) and
**seat 419** (removing `BRACKET_FLIP` + `FRAME_OFFSET` moves median entry −8.60 → −4.45) clear.
Of the original ten #1244 seats that is **2 of 10**, not 4–6. The remaining twelve breaches are
not attributable to either mechanism.

**2. #1244's "these must stay failed" prediction is confirmed.** Seats **375, 417 and 567**
carry median breaches that survive removal of every flip and frame-offset pair
(375: −23.65 entry unchanged; 417: −9.45 → −10.31 exit; 567: −14.19 → −14.71 exit). The gate is
doing its job on all three.

**3. The tail-deactivation trap is real and it fires on three of the fourteen failing seats.**
Seats **253, 426 and 461** *appear* to clear when flip and frame-offset pairs are removed — but
removal drops `matched` below the `fill_delta_tail_min_matched = 20` floor, which switches the
tail guard **off** rather than removing the tail. (Seat **321** flags the same way but sits in the
deferred cohort, so it is outside the FP denominator either way.) The tool flags this as
`clears_only_because_tail_deactivated` and **excludes those seats from the false-positive count**.
Without that flag the FP rate would read 5/14 = 0.36 instead of 2/14 = 0.14 — a 2.5× overstatement
that would have argued for weakening the threshold. Children 3–5 must keep this flag honest.

**4. `FRAME_OFFSET` is the single largest mechanism (279 of 835 pairs, 33%) and it dominates the
MNQ seats.** Seat 256 is 95% frame-offset in its breaching tail, seat 255 is 87%, seat 254 is 70%.
None of them clear on removal, because the residual tail is still above the threshold — the frame
offset is pervasive rather than tail-concentrated. The `frame_offset_source` diagnostic separates
a genuine contract-frame offset from a mis-applied session basis; both occur.

**5. Seat 461 no longer passes at all.** #1244 recorded 461 as `execution_verified` with
`exit Δ +0.00t (raw −25.06t)`. On a fresh re-score at `d541412` it is `exec_failed` on
`p95/entry = 126.67`, and its DB row had already moved to `verifying` by the time the corpus was
collected — 11 seats were re-scored by the money-path controller at 22:48–22:49 UTC mid-run. Seat
statuses drift; the cohorts above are therefore taken from each seat's **freshly computed** verdict,
not from a DB snapshot.

**6. The false negative is seat 505, not 461.** 505 passes the live gate but its
`GENUINE_SLIPPAGE`-only subpopulation fails on `median/exit` — a masked divergence of exactly the
shape #1244 was looking for.

## Hand verification — 18/20, with both disagreements recorded

Twenty pairs were sampled deterministically (`--sample-for-review 20 --sample-seed 1246`) and every
predicate was re-derived by hand from the raw prices. Eighteen agreed. The two disagreements share
one root cause:

| # | Seat | Machine label | Why the reviewer disagreed |
|---|---|---|---|
| 0 | 255 | `GENUINE_SLIPPAGE` | `bt_move=-1702.00t` vs `live_move=-1038.00t` — **664 ticks apart**. Both legs are `OTHER`, so the spec routes it to `GENUINE_SLIPPAGE`, but a 664-tick internal divergence is a mismatched pairing, not fill quality. |
| 17 | 461 | `GENUINE_SLIPPAGE` | `bt_move=-216.80t` vs `live_move=-173.20t` (43.6t apart) with `off_e=-0.90` but `off_x=+10.00` — the legs do not share a coherent exit geometry. |

**The labels were NOT changed** — the predicates are the ones #1246 specified, and forcing a
relabel would break the contract children 3–5 are measured against. Instead the tool now records
`internal_move_divergence_ticks` on every pair and a per-seat / corpus `genuine_slippage_divergence`
rollup so the sub-population is visible:

| | |
|---|---|
| `GENUINE_SLIPPAGE` pairs | 255 |
| …of which both legs are `OTHER` | 54 |
| …of those, internal divergence > 32t (the tail threshold) | **20** |
| p95 / max internal divergence over the both-`OTHER` set | 515.32t / 1462.40t |

**This is the highest-value follow-up for children 3–5:** the both-`OTHER` branch of
`GENUINE_SLIPPAGE` absorbs badly-matched pairings, which inflates the population the gate is
"supposed to measure" and therefore *understates* the false-positive rate. Tightening it is a
labeling-precision change, not a threshold change, so it does not violate the guardrail.

## Calibration row

`fidelity_evaluator_calibrations` had **zero rows** before this run (claim confirmed). Grants were
probed rather than assumed: the table is **owned by `ralph`, which holds `INSERT`** — the
owner-migration route `evidence_velocity_*` needed in #1216 is **not** required here.

Two append-only receipts now exist (the table is content-addressed with
`ON CONFLICT (calibration_hash) DO NOTHING`, and the `ralph` role holds no `UPDATE`/`DELETE`):

| id | `calibration_hash` | state | labeled | FP | FN | note |
|---|---|---|---|---|---|---|
| 1 | `sha256:4f3114c3…` | `observe_only` | 835 | 0.1429 | 0.2 | superseded — pre-correction `prediction` wording |
| 2 | `sha256:39cbe301…` | `observe_only` | 835 | 0.1429 | 0.2 | **canonical** — matches the committed report byte-for-byte |

Rows carry `report.schema_version = "fidelity-gate-calibration/v1"`, which distinguishes them from
`scripts/fidelity_evaluator_calibrate.py`'s `"fidelity-evaluator-calibration/v1"` rows in the same
table. `calibration_state` is `observe_only` / `slo_exceeded` because both measured rates exceed
their SLOs (FP 0.143 > 0.05, FN 0.200 > 0.10) — the gate is **not** calibrated, and this row is the
baseline every child-3/4/5 change must be re-measured against.

## Reproducing

The raw `--dump-pairs` captures are not committed (the per-pair JSONL carries every input field).
Re-collect them with the command at the top of this document, then re-run the two
`label_fidelity_pairs.py` invocations. Both are deterministic — the report contains no timestamps,
so the same inputs produce the same `calibration_hash`.
