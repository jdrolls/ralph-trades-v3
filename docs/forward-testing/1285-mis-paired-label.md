# `MIS_PAIRED` — splitting pairing artifacts out of `GENUINE_SLIPPAGE` (#1285)

Companion to [`1258-fidelity-calibration-report.md`](1258-fidelity-calibration-report.md).
Machine-readable evidence:
[`scripts/__fixtures__/fidelity_calibration/mis_paired_relabel_2026-07-28.json`](../../scripts/__fixtures__/fidelity_calibration/mis_paired_relabel_2026-07-28.json).

**No gate change.** `max_fill_delta_ticks` (8.0), `fill_delta_tail_mult` (4.0) and the #1178
`fill_delta_tail_min_matched` floor (20) are byte-identical to `main` and pinned by a
regression test. #1285 explicitly forbids lowering the floor on the strength of raw p95
numbers; nothing here does.

## What #1285 observed, reproduced

Every claim in the issue body was reproduced against the in-repo 43-seat corpus before any
code was written:

| Claim | Verdict |
|---|---|
| 14 currently-passing seats, all `matched` in 11..17 | CONFIRMED (min 11, max 17) |
| `tail_active` is `False` for the entire passing population | CONFIRMED (0 of 14 active) |
| 10 of the 14 carry `p95_exit` above the 32-tick threshold | CONFIRMED, all ten values match the issue to 2dp |
| Those ten carry 2–7 over-threshold pairs each, 24 of 28 labeled `GENUINE_SLIPPAGE` | CONFIRMED (2,2,2,2,2,3,3,3,7,2; 24 `GENUINE_SLIPPAGE`, 4 `BRACKET_FLIP`) |
| A subset of the 24 are mis-pairings, seat 505 carrying five, seat 462 the 373t worst case | CONFIRMED |

The issue's 11/13 split reproduces exactly under a flat **>100-tick** divergence bound. That
bound was **not** adopted — see below.

## The change

A fifth label, `MIS_PAIRED`, on the pure classifier: a well-formed, non-flip,
non-frame-offset pair whose internal-move divergence exceeds

```
mult * (sl_ticks + tp_ticks)          # mult defaults to 1.0
```

### Why the bracket span, and not a flat tick count

A bracketed trade's internal move lives in `[-sl_ticks, +tp_ticks]`. The widest divergence two
*same-trade* sides can therefore show is the full span `sl_ticks + tp_ticks` — and that maximal
case is exactly `BRACKET_FLIP`, already resolved at higher precedence. Beyond the span, at
least one side ran outside its own bracket, which indicts the pairing rather than the fill.

The issue's implied flat 100-tick bound was rejected because it is **instrument-blind**. Tick
sizes in this corpus range 0.1 to 1.0, so a fixed tick count means a 10x different dollar bound
across seats. Concretely, seat 485 (`sl=244, tp=40`, span 284) carries a 206-tick divergence: a
flat bound calls it a mis-pairing, the geometric bound correctly leaves it as slippage inside
the seat's own bracket. A regression test pins that case by name.

Precedence is now total and fixed:
`UNCLASSIFIED → BRACKET_FLIP → FRAME_OFFSET → MIS_PAIRED → GENUINE_SLIPPAGE`.
`FRAME_OFFSET` can never be mis-paired — its clause 2 already bounds the divergence by
`leg_tolerance_ticks`.

The multiplier is a free parameter so #1257's sweep can move it, and every well-formed row
records `mis_pairing_bound_ticks` alongside its label. A label with no recorded inputs is not
auditable.

## The re-run

`label_fidelity_pairs.py` gained `--relabel-corpus`, so an already-harvested corpus can be
re-labeled offline after a classifier change without a live DB or a fresh dump:

```bash
python3 scripts/label_fidelity_pairs.py \
  scripts/__fixtures__/fidelity_corpus/corpus_2026-07-27_43seat.jsonl \
  --relabel-corpus --out relabeled.jsonl --summary-out relabeled_summary.json

python3 scripts/calibrate_fidelity_gate.py relabeled.jsonl \
  --verdicts-json scripts/__fixtures__/fidelity_calibration/gate_verdicts_2026-07-27_43seat.json \
  --report-json after.json
```

**61 of 806** `GENUINE_SLIPPAGE` pairs (7.6%) reclassify. Zero `BRACKET_FLIP` or `FRAME_OFFSET`
pairs move — the new label is strictly a refinement of `GENUINE_SLIPPAGE`, which is what the
precedence order predicts and what a re-label at a huge multiplier round-trips back to,
byte-identically, across all 1160 rows.

| | before (4 labels) | after (5 labels) | control¹ |
|---|---|---|---|
| FP | 2/19 = 0.1053 `[456, 588]` | 6/19 = 0.3158 `[287, 311, 391, 401, 456, 588]` | 2/19 `[456, 588]` |
| FN | 1/14 = 0.0714 `[416]` | **2/14 = 0.1429 `[416, 505]`** | **2/14 `[416, 505]`** |

¹ control = the same relabeled corpus scored with `MIS_PAIRED` **not** counted explanatory.

Replication disagreements: 0 in every run. The three tail-deactivated seats
(`426, 489, 491`) stay excluded from the FP denominator in all runs — no seat clears by having
its evidence switched off.

## Findings

**1. FN moved, and it is a data result.** The control column shows FN = 2/14 whether or not
`MIS_PAIRED` counts as explanatory, so the move is not an artifact of that choice. Seat 505's
genuine-only `median_entry` goes from **0.9447 → 17.6024 ticks** once its five mis-paired pairs
are removed — more than double the 8-tick median gate. The artifacts were diluting the median
toward zero. Real entry-fill divergence was hidden on a seat the gate currently passes.

**2. But the #1178 floor is not what was masking it — and this refines the issue's
hypothesis.** #1285 framed the test as "if FN moves, the floor is genuinely masking." FN moved,
yet `tail_active` is still `False` on all 14 passing seats both before and after: the newly
exposed breach on 505 arrives through the **median** gate, which the floor does not govern at
all. The masking was real; the pairing layer, not the floor, was doing it. That is the
"pairing layer was the whole story" branch of the issue's own decision rule, reached by a route
the issue did not anticipate. **The floor should not be lowered on this evidence.**

**3. The FP move is definitional and carries zero data.** FP 0.1053 → 0.3158 is entirely a
consequence of adding `MIS_PAIRED` to `EXPLANATORY_LABELS`; the control run over the identical
relabeled corpus returns the identical 2/19 with the identical seat list. Seats
`287, 311, 391, 401` appear as false positives only because a pair class that was previously
counted as fill evidence is now counted as a mechanism. **This number must not be used to argue
the gate is too strict.** It is reported here precisely so that nobody can quote the 0.3158
without also seeing the control.

## What this does not settle

- The pairing/linkage defect itself is untouched. `MIS_PAIRED` measures and quarantines it; it
  does not fix it. The fix belongs at the layer that links a backtest trade to a live trade.
- The multiplier is set at the geometric bound (1.0) by argument, not by a sweep. Calibrating
  it against the labeled set is #1257 scope.
- Seat 505 is now a known false negative. Acting on that is a gate question and deliberately
  out of scope here.
