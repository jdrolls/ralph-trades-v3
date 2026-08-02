# #1393 — median fill-delta sample noise

**Date:** 2026-08-02  
**Base commit:** `f6f2d78e41cf7f1987f7784d6ed5d20f5852e7e3`

This records the reproducible calibration for the per-seat, P&L-orthogonal median
fill-delta gate. It changes the median gate's evidence floor, not the fill-delta band
or which pairs enter the gate.

## Corpus and command

Corpus: `scripts/__fixtures__/fidelity_corpus/corpus_2026-07-27_43seat.jsonl` (43 seats,
1,160 pairs), relabeled through the current five-label classifier:

```bash
python3 scripts/label_fidelity_pairs.py \
  scripts/__fixtures__/fidelity_corpus/corpus_2026-07-27_43seat.jsonl \
  --relabel-corpus --out /tmp/fidelity-1393-relabeled.jsonl
python3 scripts/score_median_gate_min_matched.py \
  /tmp/fidelity-1393-relabeled.jsonl \
  --report-json scripts/__fixtures__/fidelity_calibration/median_min_matched_1393_2026-08-02.json
```

The scorer is read-only and deterministic (`--seed 1393`, 4,000 bootstrap trials). The
committed JSON is the machine-readable receipt.

## Result 1 — dispersion attribution

Entry and exit gate deltas were pooled (2,320 leg observations):

| label | n | median | p25 | p75 | p95 \|x\| | min | max |
|---|---:|---:|---:|---:|---:|---:|---:|
| GENUINE_SLIPPAGE | 1490 | -0.58 | -4.29 | 0.01 | 83.33 | -1896.04 | 1308.00 |
| FRAME_OFFSET | 552 | -0.00 | -16.90 | 0.00 | 181.47 | -621.11 | 340.36 |
| BRACKET_FLIP | 156 | 2.97 | -17.64 | 138.00 | 411.00 | -313.83 | 1782.00 |
| MIS_PAIRED | 122 | -59.31 | -216.75 | -6.59 | 567.60 | -2054.63 | 470.00 |
| **ALL** | **2320** | **-0.45** | **-7.40** | **0.15** | **206.48** | **-2054.63** | **1782.00** |

| threshold | n tail | MIS_PAIRED | FRAME_OFFSET | BRACKET_FLIP | GENUINE_SLIPPAGE |
|---|---:|---:|---:|---:|---:|
| >8t | 861 | 103 (12.0%) | 250 (29.0%) | 117 (13.6%) | 391 (45.4%) |
| >16t | 655 | 97 (14.8%) | 199 (30.4%) | 105 (16.0%) | 254 (38.8%) |
| >32t | 524 | 86 (16.4%) | 162 (30.9%) | 96 (18.3%) | 180 (34.4%) |
| >50t | 399 | 79 (19.8%) | 133 (33.3%) | 66 (16.5%) | 121 (30.3%) |
| >100t | 255 | 62 (24.3%) | 73 (28.6%) | 54 (21.2%) | 66 (25.9%) |

**Answer to the issue's step 1:** only **25.9%** of the >100-tick tail is
`GENUINE_SLIPPAGE`; **74.1%** is mechanism-explained. `MIS_PAIRED` is 5.3% of the
corpus but 24.3% of the >100t tail, a 4.6x enrichment.

## Result 2 — point-median bootstrap noise

A "truth = pass" seat has its full-sample entry median inside ±8 ticks; a bootstrap
fire on it is sampling noise. The twelve full-sample breaches supply power.

| matched N | FP, point median | power, point median |
|---:|---:|---:|
| 6 | 24.96% | 72.75% |
| 8 | 21.07% | 71.04% |
| 10 | 18.70% | 69.81% |
| 12 | 16.62% | 70.01% |
| 15 | 13.78% | 68.60% |
| 20 | 12.40% | 71.02% |
| 25 | 10.19% | 72.02% |
| 30 | 9.95% | 73.08% |
| 40 | 8.33% | 75.18% |

Twenty pairs is the selected floor: 10 → 20 reduces observed false fires by 6.3
percentage points while power rises 1.2 points. It is also parity with #1178's
existing tail-floor, so both fill-delta gates use one evidence floor. The production
semantic is deliberately fail-closed: a median breach below 20 **DEFERS**, rather than
being skipped, because a skip would certify a 10–19-pair seat without any fill-delta
gate.

## Result 3 — **REFUTED** distribution-free CI counterfactual

Failing only when a 95% order-statistic median CI lies wholly outside the band controls
false positives, but destroys the gate's detection power:

| N | FP point | FP CI-rule | power point | power CI-rule |
|---:|---:|---:|---:|---:|
| 6 | 24.96% | 0.34% | 72.75% | 3.37% |
| 8 | 21.07% | 0.06% | 71.04% | 1.06% |
| 10 | 18.70% | 0.14% | 69.81% | 2.91% |
| 12 | 16.62% | 0.27% | 70.01% | 5.36% |
| 15 | 13.78% | 0.20% | 68.60% | 5.70% |
| 20 | 12.40% | 0.24% | 71.02% | 7.86% |
| 25 | 10.19% | 0.18% | 72.02% | 9.19% |
| 30 | 9.95% | 0.18% | 73.08% | 10.21% |
| 40 | 8.33% | 0.14% | 75.18% | 12.17% |

This is **REFUTED**, not a proposed replacement: it removes roughly 85–95% of the
point-median gate's power. At N=20, even seat 256 (full median -29.0t) fires under the
CI rule only 12.6% of the time.

## Result 4 — labeled FP/FN, scored against #1257's corpus

The bootstrap above measures noise against each seat's own full-sample median. The
stronger test is #1257's labeled definition — FP = a seat the gate fails whose breach is
entirely explained by `BRACKET_FLIP`/`FRAME_OFFSET`/`MIS_PAIRED` pairs; FN = a seat the
gate passes whose `GENUINE_SLIPPAGE` pairs alone would breach. `calibrate_fidelity_gate.py`
gained `--median-min-matched` so the floor can be scored that way rather than eyeballed:

```bash
# floor-free (the harness default — reproduces #1285's recorded evidence exactly)
python3 scripts/calibrate_fidelity_gate.py /tmp/fidelity-1393-relabeled.jsonl \
  --verdicts-json scripts/__fixtures__/fidelity_calibration/gate_verdicts_2026-07-27_43seat.json
# with the #1393 floor engaged
python3 scripts/calibrate_fidelity_gate.py /tmp/fidelity-1393-relabeled.jsonl \
  --verdicts-json scripts/__fixtures__/fidelity_calibration/gate_verdicts_2026-07-27_43seat.json \
  --median-min-matched 20
```

| | floor-free (default) | `--median-min-matched 20` |
|---|---|---|
| FP | 6/19 = **0.3158** `[287, 311, 391, 401, 456, 588]` | 4/19 = **0.2105** `[287, 311, 391, 588]` |
| FN | 2/14 = 0.1429 `[416, 505]` | 0/14 = 0.0 `[]` — **artifact, see below** |
| replication disagreements | 0 | 8 |
| calibration_state | observe_only | observe_only |

**The FP move is a real result.** Seats 401 and 456 carry `matched` 18 and 13 — both are
below-floor breaches that now defer instead of exec_failing, and both were labeled false
positives under #1257's definition. **The floor removes 2 of the 6 labeled false
positives on this corpus**, which is corpus-derived evidence rather than an invented
threshold.

**The FN move to zero is an ARTIFACT and must not be quoted as an improvement.** FN is
computed on a counterfactual restricted to each seat's `GENUINE_SLIPPAGE` pairs, which is
a strictly smaller sample than the full set. Seat 505's genuine-only sample is 10 pairs
and seat 416's is 10 — both below the floor, so the counterfactual defers instead of
breaching and the seat drops out of the FN numerator. Nothing about real divergence
detection improved. Seat 505 remains the known false negative #1285 recorded.

**8 replication disagreements are expected, not a defect.** The recorded verdicts in
`gate_verdicts_2026-07-27_43seat.json` predate #1393; 8 of 42 seats change verdict when
the floor engages. That count is the honest measure of the change's blast radius on this
corpus.

The harness's own default stays floor-free precisely so #1257's and #1285's recorded rows
keep reproducing byte-identically (`replication_disagreements=0` above). A calibration row
that silently re-scored itself under a later gate would stop describing the run that
produced it.

## What this does NOT settle

The 20-pair floor is a partial mitigation, not a 5% false-fire SLO solution: observed
point-median FP remains 12.40% at N=20. Excluding mechanism-labeled pairs is a
comparable second lever, but changes what reaches the gate arrays and is out of scope;
it needs its own labeled FP/FN scoring. The remaining defect is the pairing/linkage
layer, where the majority of extreme dispersion originates.

`DEFAULT_MAX_FILL_DELTA_TICKS` (8.0), `DEFAULT_FILL_DELTA_TAIL_MULT` (4.0),
`DEFAULT_FILL_DELTA_TAIL_MIN_MATCHED` (20), and `DEFAULT_MIN_MATCHED` (10) are
unchanged and pinned by regression test.
