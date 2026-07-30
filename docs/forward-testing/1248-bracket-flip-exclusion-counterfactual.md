# Bracket-flip exclusion counterfactual (#1248, epic #1244)

- Corpus: `corpus_2026-07-27_43seat.jsonl` (#1256/#1257), relabeled in-memory with the
  current (post-#1285, 5-label) classifier — the on-disk corpus is left untouched.
- Model: `execution_verify@c9db5ae`
- Report: `scripts/__fixtures__/fidelity_calibration/bracket_flip_exclusion_counterfactual_2026-07-28.json`
- Produced by: `scripts/score_bracket_flip_exclusion.py`

## The question this answers

`execution_verify.py --bracket-flip-exclusion` (shipped off-by-default in PR #1251) removes
**only** `BRACKET_FLIP` pairs from the fill-delta arrays. #1257's FP/FN calibration
(`calibrate_fidelity_gate.py`) removes `BRACKET_FLIP`, `FRAME_OFFSET`, and `MIS_PAIRED`
together. Those are different counterfactuals — a seat's `FRAME_OFFSET`/`MIS_PAIRED` pairs
stay in the population under a flip-only exclusion and can re-weight its p95 tail
differently than the combined removal does. Scoring only the combined counterfactual does
not tell you what `--bracket-flip-exclusion` itself would do in production. This is the
"score that counterfactual before setting a threshold here or turning the exclusion on"
prerequisite `execution_verify.py` names inline at the flip-direction asymmetry gate.

> Judge every gate change by false-positive / false-negative rate against the labeled set,
> never by how many seats graduated. A change that graduates seats without moving FP/FN is
> a threshold weakening wearing a bug fix's clothes.

## Result

| counterfactual | FP rate | FP seats | FN rate |
|---|---:|---|---:|
| combined (`BRACKET_FLIP`, `FRAME_OFFSET`, `MIS_PAIRED`) — #1257's definition | 0.3158 (6/19) | 287, 311, 391, 401, 456, 588 | 0.1429 (2/14) |
| flip-only (`BRACKET_FLIP`) — what `--bracket-flip-exclusion` actually removes | **0.15 (3/20)** | 311, 401, 588 | 0.1429 (2/14) |

Both exceed the calibration SLO (`max_fp=0.05`). The flip-only counterfactual is a real
improvement over the combined one (0.32 → 0.15 — most of the combined FP rate comes from
`FRAME_OFFSET`/`MIS_PAIRED`, not flips), but it still fails the SLO on its own.

**Counterfactual disagreement:** seats 287, 391, 456 clear under the combined removal but
NOT under flip-only removal — their breach is load-bearing on `FRAME_OFFSET`/`MIS_PAIRED`
pairs, which `--bracket-flip-exclusion` never touches. Zero seats disagree in the other
direction (flip-only clearing something combined does not).

FN is identical in both rows (0.1429) — the FN counterfactual is defined on
`GENUINE_SLIPPAGE` pairs alone and does not depend on which mechanism labels the FP side
removes, so the flip-only lens carries no FN risk beyond what #1257 already measured.

## Flip-direction asymmetry (AC3)

`DEFAULT_BRACKET_FLIP_ASYMMETRY_MAX` requires a threshold "justified from the labeled set
rather than invented" (#1248), gated on `bracket_flip_asymmetry_min_flips=10` (a seat with
fewer flips does not carry evidence either way).

Only **2 of 43** seats in the corpus clear that floor:

| seat | flips | TP→SL | SL→TP | skew |
|---:|---:|---:|---:|---:|
| 287 | 13 | 5 | 8 | 0.615 |
| 311 | 15 | 7 | 8 | 0.533 |

Both are close to symmetric — neither looks like the one-sided "live hitting stops where
backtest hits targets" signature the gate exists to catch. **No seat in the corpus
demonstrates that signature**, so there is no positive example to calibrate a numeric
threshold against. Inventing one now (as opposed to reading it off a labeled case) is
exactly the #1197 mistake this epic exists to stop repeating.

The fleet-wide flip direction (78 flips across all 43 seats, `TP→SL 55 / SL→TP 23`, skew
0.705) is a real aggregate skew but is confounded — a seat with `tp_ticks > sl_ticks` is
mechanically more likely to flip `TP→SL` — and is not usable as a per-seat threshold
without conflating that confound with a genuine defect signature.

## Conclusion

- **`--bracket-flip-exclusion` stays off by default.** The evidence-favorable flip-only
  reading (0.15 FP) still exceeds the SLO. Turning it on now would be exactly the "change
  that graduates seats without moving FP/FN" pattern the epic's guardrail forbids.
- **`DEFAULT_BRACKET_FLIP_ASYMMETRY_MAX` stays `None` (inert).** Two seats clear the
  min-flips floor, both symmetric; there is no case to calibrate a threshold against yet.
- Both are **fail-closed, not permanently closed** — the labeled corpus is a snapshot
  (#1256). More flip-heavy seats accumulating over time, or a future corpus vintage, may
  change either answer; re-run `scripts/score_bracket_flip_exclusion.py` against a fresh
  corpus rather than eyeballing a number when that day comes.
- This closes the specific gap `execution_verify.py` flagged inline at the asymmetry gate
  (seat 311 was the named disagreement case; it is now scored, not just noted) and #1248's
  AC3/AC6.

## Consequence for epic #1244's ten seats

Because the exclusion stays off, **none of epic #1244's ten seats graduate**. The #1258
calibration report predicted seat 588 would clear — that prediction was conditional on this
exclusion being applied, and this document is the reason it was not. Read-only re-scores on
`ralph-discovery` at deploy HEAD `fa01262` (2026-07-29) and again at `42d32e2` (2026-07-30,
after three further scorer commits) both confirm all ten still read `exec_failed` with
`excl=False`; the per-seat tables for both HEADs are recorded in
[`1258-fidelity-calibration-report.md`](./1258-fidelity-calibration-report.md) under
"Realized outcome under shipped defaults". The 0-of-10 verdict is stable across scorer
versions even though 6 of the 10 seats changed *which* breach fires.

Read the two documents together: #1258 says what *would* clear under each mechanism
exclusion, this one says which exclusions the labeled corpus actually justifies turning on.
Citing #1258's `clears?` column on its own overstates delivered behaviour.
