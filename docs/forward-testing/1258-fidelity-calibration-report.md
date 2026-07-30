# Fidelity gate calibration report (#1258)

- Corpus: `corpus_2026-07-27_43seat.jsonl` · Model: `execution_verify@f74e32c`
- Calibration row hash: `sha256:a2a6654c5b31d00090a4a4896fa32022d43dd8c7f8c41995feb32d84a2384d46`
- Gate: band ±8.0t · tail 4.0× = 32.0t · tail floor matched ≥ 20

> Judge every gate change by false-positive / false-negative rate against this labeled set, never by how many seats graduated. A change that graduates seats without moving FP/FN is a threshold weakening wearing a bug fix's clothes.

## Labels

| label | pairs |
|---|---:|
| `BRACKET_FLIP` | 78 |
| `FRAME_OFFSET` | 276 |
| `GENUINE_SLIPPAGE` | 806 |
| `UNCLASSIFIED` | 0 |

**UNCLASSIFIED population: 0.** UNCLASSIFIED is 0: every scored pair parsed cleanly and had resolvable sl_ticks/tp_ticks/tick_size. Per #1246 the size of this population is itself a finding -- zero means the classifier is not silently absorbing ill-formed pairs, NOT that the label was coerced away. The retention path is exercised by the #1256 test suite.

## Verdict against #1244's expectation

#1244 predicted roughly 4-6 of the 10 clear, and named [375, 417, 567] as seats that must stay failed.

**1 of 10 clear honestly, versus the predicted 4-6. The data does NOT support the expectation -- the corpus is more conservative than #1244 predicted. Per #1244's own guardrail, a report concluding that all ten clear should be treated as a red flag against itself; this report concludes the opposite, which is the safe direction to be wrong in but must not be used to argue the labels are too strict.**

| outcome | seats |
|---|---|
| clears honestly | [588] |
| clears ONLY by tail deactivation (not a fix) | [426] |
| stays failed | [253, 255, 375, 404, 417, 419, 563, 567] |

#1244 named [375, 417, 567] as seats that must stay failed. Confirmed: **[375, 417, 567]**. Violated: **none**.

> **Realized outcome is 0 of 10, not 1 of 10.** The single "clears honestly" row above is
> *conditional on the `BRACKET_FLIP` exclusion being applied*, and it never was — #1300
> scored the flip-only counterfactual afterwards and left `--bracket-flip-exclusion` off.
> See [Realized outcome under shipped defaults](#realized-outcome-under-shipped-defaults-2026-07-29)
> below for the live re-score.

## Per-seat fix prediction

What must be fixed for each seat to clear. These are the falsifiable claims that epic #1244's children 3–5 are measured against.

**These are predictions under a counterfactual, not shipped behaviour.** The `requires`
column names a mechanism exclusion; `clears?` answers "would it clear *if* that exclusion
were applied". Neither exclusion named here ships enabled — see the realized-outcome
section below for what the gate actually returns.

| seat | verdict | matched | breaches | requires | clears? | residual p95 e/x |
|---:|---|---:|---|---|---|---|
| 253 | exec_failed | 62 | tail_entry, tail_exit | — | ❌ no | 98.7 / 155.5 |
| 255 | exec_failed | 88 | median_entry, tail_entry, tail_exit | — | ❌ no | 174.1 / 1257.7 |
| 375 | exec_failed | 18 | median_entry, median_exit | — | ❌ no | 312.9 / 569.0 |
| 404 | exec_failed | 29 | median_entry, tail_entry, tail_exit | — | ❌ no | 130.1 / 128.9 |
| 417 | exec_failed | 26 | median_exit, tail_entry, tail_exit | — | ❌ no | 142.8 / 472.9 |
| 419 | exec_failed | 38 | tail_entry, tail_exit | — | ❌ no | 123.9 / 171.4 |
| 426 | exec_failed | 25 | tail_entry, tail_exit | FRAME_OFFSET | ⚠️ only by deactivating tail | 50.1 / 254.4 |
| 563 | exec_failed | 46 | tail_entry | — | ❌ no | 47.1 / 5.9 |
| 567 | exec_failed | 12 | median_entry, median_exit | — | ❌ no | 126.8 / 475.2 |
| 588 | exec_failed | 73 | tail_exit | BRACKET_FLIP | ✅ yes¹ | 7.6 / 11.1 |

¹ Counterfactual only. `BRACKET_FLIP` exclusion did not ship enabled (#1300), so seat 588
still reads `exec_failed` in production — see the realized-outcome section.

## Realized outcome under shipped defaults (2026-07-29)

The table above is a counterfactual. This section records what the gate **actually returns**
on the deployed tree, which is the claim epic #1244 closes against.

- Box: `ralph-discovery`, deploy HEAD `fa01262` (== `origin/main` tip at time of run)
- Command, per seat, read-only: `python3 -u ../scripts/execution_verify.py --strategy-id <N> --include-failed --cross-seat-fills --dry-run`
- Scorer state on every one of the ten seats: `excl=False` — `--bracket-flip-exclusion`
  defaults off and `DEFAULT_BRACKET_FLIP_ASYMMETRY_MAX` is `None`, per #1300's evidence
  (flip-only FP 0.15 > the 0.05 SLO).

**0 of 10 seats clear. All ten remain `exec_failed`.**

| seat | verdict | matched | breach that still fires | flips | excluded? |
|---:|---|---:|---|---|---|
| 253 | exec_failed | 62 | entry p95 118.24 > 32.0 | 8/62 (TP→SL 8 / SL→TP 0) | no |
| 255 | exec_failed | 118 | median entry −23.68 > ±8.00 | 1/118 | no |
| 375 | exec_failed | 18 | median entry −84.08 > ±8.00 | 3/18 | no |
| 404 | exec_failed | 29 | median entry −29.15 > ±8.00 | 3/29 | no |
| 417 | exec_failed | 26 | median exit −9.45 > ±8.00 | 0/26 | no |
| 419 | exec_failed | 42 | entry p95 103.60 > 32.0 | 4/42 | no |
| 426 | exec_failed | 25 | entry p95 42.27 > 32.0 | 1/25 | no |
| 563 | exec_failed | 46 | entry p95 45.06 > 32.0 | 1/46 | no |
| 567 | exec_failed | 12 | median entry −12.51 > ±8.00 | 0/12 | no |
| 588 | exec_failed | 78 | exit p95 63.16 > 32.0 | 6/78 (TP→SL 3 / SL→TP 3) | no |

**This is the correct outcome, not a regression.** Epic #1244's guardrail is explicit:

> Judge every gate change by false-positive / false-negative rate against the labeled set,
> never by how many seats graduated.

#1300 measured the flip-only exclusion at FP 0.15 against a 0.05 SLO. Shipping it enabled
to graduate seats would have been precisely the "threshold weakening wearing a bug fix's
clothes" the guardrail forbids. The epic's deliverable is the *measurement* — the classifier
now identifies flips exactly (seat 588: 6 flips, TP→SL 3 / SL→TP 3, `unclass=0`) and the
scorer reports them in every reason string — while the fill-delta arrays stay untouched
until the corpus earns the exclusion.

Two observations worth carrying forward rather than re-deriving:

- **Seat 588 would still fail even if the tail cleared.** It now reads `regimes=1` against
  `min_regimes=2`. The tail breach is not its only blocker, so "exclude the flips and 588
  graduates" was never a complete claim.
- **Window drift moves the numbers.** Matched counts have shifted since the corpus snapshot
  (588: 73 → 78, 255: 88 → 118, 419: 38 → 42). Any future re-scoring of these seats should
  re-run rather than reuse the counterfactual table above.

### Re-verified at HEAD `42d32e2` (2026-07-30) — still 0 of 10, but 6 of 10 breaches moved

Three scorer commits landed between `fa01262` and `42d32e2` (+284/−25 lines in
`scripts/execution_verify.py`): #1332 (select the fidelity model from the backtest, not the
executor label), #1339/PR #1356 (attribute the residual bimodal entry offset to late
execution), and #1323 step 2/PR #1357 (score tier timing against the measured physical
envelope). The ten seats were re-scored on `ralph-discovery` at deploy HEAD `42d32e2`
(== `origin/main` tip) with the same read-only command.

**0 of 10 still clear; all ten still `exec_failed`, all ten still `excl=False`.** The
epic's terminal verdict is unchanged.

| seat | matched | breach that fires at `42d32e2` | median e / x | p95 e / x | flips | regimes |
|---:|---:|---|---|---|---|---:|
| 253 | 69 | entry p95 68.19 > 32.0 | +0.00 / −1.20 | 68.19 / 140.37 | 6/69 (TP→SL 5 / SL→TP 1) | 3 |
| 255 | 164 | entry p95 229.74 > 32.0 | −5.84 / +4.91 | 229.74 / 406.63 | 0/164 | 3 |
| 375 | 25 | entry p95 223.05 > 32.0 | +0.00 / −3.46 | 223.05 / 310.19 | 1/25 | 2 |
| 404 | 33 | entry p95 148.07 > 32.0 | −0.00 / −6.21 | 148.07 / 284.72 | 1/33 | 2 |
| 417 | 26 | median entry −8.56 > ±8.00 | −8.56 / +2.50 | 156.68 / 430.34 | 0/26 | 2 |
| 419 | 38 | entry p95 102.05 > 32.0 | −0.00 / −0.72 | 102.05 / 120.45 | 2/38 | 1 |
| 426 | 27 | exit p95 33.58 > 32.0 | +0.00 / +0.11 | 10.52 / 33.58 | 0/27 | 1 |
| 563 | 46 | entry p95 57.34 > 32.0 | −0.00 / −0.35 | 57.34 / 89.93 | 1/46 | 1 |
| 567 | 14 | median exit −11.39 > ±8.00 | −0.00 / −11.39 | 95.49 / 240.31 | 0/14 | 2 |
| 588 | 78 | exit p95 53.14 > 32.0 | −0.16 / −0.36 | 19.70 / 53.14 | 6/78 (TP→SL 3 / SL→TP 3) | 1 |

**The verdict is stable; the attribution is not.** Six of the ten seats now fail on a
*different* leg or metric than they did one HEAD earlier:

| seat | breach at `fa01262` | breach at `42d32e2` |
|---:|---|---|
| 255 | median entry −23.68 | entry p95 229.74 (median entry now −5.84, inside band) |
| 375 | median entry −84.08 | entry p95 223.05 (median entry now +0.00) |
| 404 | median entry −29.15 | entry p95 148.07 (median entry now −0.00) |
| 417 | median exit −9.45 | median entry −8.56 |
| 426 | entry p95 42.27 | exit p95 33.58 (entry p95 now 10.52) |
| 567 | median entry −12.51 | median exit −11.39 |

This is the same instability #1244's body recorded when toggling `--no-lag-aware-fill-delta`
— *"same fills, same window, different story; the persisted `fail_reason` is not a reliable
triage input"* — now demonstrated across **scorer versions** rather than across model flags,
on 6 of 10 seats both times. The median-entry breaches that #1332's backtest-sourced model
selection dissolved on 255/375/404 were the epic's own M3 concern arriving from a different
direction: those medians were an artifact of which model scored the pair, not a measured
drift. Every one of the ten still breaches *something*, so no verdict moved — but any future
work that quotes a specific `fail_reason` from this cohort must re-score first and cite its
HEAD, exactly as this section does.

Seat 426 is the one seat now sitting near the line rather than far past it (exit p95 33.58
against a 32.0 threshold, entry p95 collapsed 42.27 → 10.52). It is the seat to watch if the
cohort is revisited; it is not a graduation candidate today.

## Per-seat mechanism breakdown

Share of each seat's p95 tail carried by each mechanism. `p95 if removed` is the leave-one-out p95; `over threshold` counts pairs individually above the tail threshold.

### Seat 253 — exec_failed, 62 pairs

Labels: `BRACKET_FLIP` 8 · `FRAME_OFFSET` 15 · `GENUINE_SLIPPAGE` 39

**entry** — p95 118.24t, median -1.13t, 20 pair(s) over 32t

| mechanism | pairs | over threshold | p95 if removed | median if removed |
|---|---:|---:|---:|---:|
| `BRACKET_FLIP` | 8 | 3 | 104.40 | -1.90 |
| `FRAME_OFFSET` | 15 | 3 | 113.21 | +0.00 |
| `GENUINE_SLIPPAGE` | 39 | 14 | 124.04 | -2.19 |

**exit** — p95 155.00t, median -0.71t, 17 pair(s) over 32t

| mechanism | pairs | over threshold | p95 if removed | median if removed |
|---|---:|---:|---:|---:|
| `BRACKET_FLIP` | 8 | 8 | 155.14 | -1.11 |
| `FRAME_OFFSET` | 15 | 0 | 155.28 | -1.06 |
| `GENUINE_SLIPPAGE` | 39 | 9 | 153.00 | +0.00 |

### Seat 255 — exec_failed, 88 pairs

Labels: `BRACKET_FLIP` 1 · `FRAME_OFFSET` 54 · `GENUINE_SLIPPAGE` 33

**entry** — p95 267.91t, median -17.75t, 53 pair(s) over 32t

| mechanism | pairs | over threshold | p95 if removed | median if removed |
|---|---:|---:|---:|---:|
| `BRACKET_FLIP` | 1 | 1 | 270.29 | -17.76 |
| `FRAME_OFFSET` | 54 | 43 | 173.88 | -0.01 |
| `GENUINE_SLIPPAGE` | 33 | 9 | 318.87 | -46.40 |

**exit** — p95 764.75t, median -0.00t, 13 pair(s) over 32t

| mechanism | pairs | over threshold | p95 if removed | median if removed |
|---|---:|---:|---:|---:|
| `BRACKET_FLIP` | 1 | 1 | 673.17 | -0.00 |
| `FRAME_OFFSET` | 54 | 0 | 1789.93 | -0.00 |
| `GENUINE_SLIPPAGE` | 33 | 12 | 0.50 | -0.00 |

### Seat 375 — exec_failed, 18 pairs

Labels: `BRACKET_FLIP` 3 · `FRAME_OFFSET` 1 · `GENUINE_SLIPPAGE` 14

**entry** — p95 329.66t, median -84.08t, 15 pair(s) over 32t

| mechanism | pairs | over threshold | p95 if removed | median if removed |
|---|---:|---:|---:|---:|
| `BRACKET_FLIP` | 3 | 3 | 330.20 | -52.89 |
| `FRAME_OFFSET` | 1 | 1 | 316.89 | -52.89 |
| `GENUINE_SLIPPAGE` | 14 | 11 | 329.88 | -244.37 |

**exit** — p95 568.18t, median -10.71t, 7 pair(s) over 32t

| mechanism | pairs | over threshold | p95 if removed | median if removed |
|---|---:|---:|---:|---:|
| `BRACKET_FLIP` | 3 | 3 | 568.77 | -11.69 |
| `FRAME_OFFSET` | 1 | 0 | 568.38 | -11.53 |
| `GENUINE_SLIPPAGE` | 14 | 4 | 550.00 | +550.00 |

### Seat 404 — exec_failed, 29 pairs

Labels: `BRACKET_FLIP` 3 · `FRAME_OFFSET` 10 · `GENUINE_SLIPPAGE` 16

**entry** — p95 167.25t, median -29.15t, 19 pair(s) over 32t

| mechanism | pairs | over threshold | p95 if removed | median if removed |
|---|---:|---:|---:|---:|
| `BRACKET_FLIP` | 3 | 2 | 144.46 | -22.41 |
| `FRAME_OFFSET` | 10 | 8 | 160.36 | -6.21 |
| `GENUINE_SLIPPAGE` | 16 | 9 | 202.05 | -56.81 |

**exit** — p95 430.60t, median -1.00t, 4 pair(s) over 32t

| mechanism | pairs | over threshold | p95 if removed | median if removed |
|---|---:|---:|---:|---:|
| `BRACKET_FLIP` | 3 | 3 | 20.98 | -8.82 |
| `FRAME_OFFSET` | 10 | 0 | 432.69 | -12.53 |
| `GENUINE_SLIPPAGE` | 16 | 1 | 430.40 | +0.00 |

### Seat 417 — exec_failed, 26 pairs

Labels: `FRAME_OFFSET` 3 · `GENUINE_SLIPPAGE` 23

**entry** — p95 140.75t, median -7.08t, 14 pair(s) over 32t

| mechanism | pairs | over threshold | p95 if removed | median if removed |
|---|---:|---:|---:|---:|
| `FRAME_OFFSET` | 3 | 2 | 142.77 | -6.89 |
| `GENUINE_SLIPPAGE` | 23 | 12 | 107.06 | -30.13 |

**exit** — p95 472.44t, median -9.45t, 3 pair(s) over 32t

| mechanism | pairs | over threshold | p95 if removed | median if removed |
|---|---:|---:|---:|---:|
| `FRAME_OFFSET` | 3 | 0 | 472.93 | -10.31 |
| `GENUINE_SLIPPAGE` | 23 | 3 | 0.63 | +0.00 |

### Seat 419 — exec_failed, 38 pairs

Labels: `BRACKET_FLIP` 3 · `FRAME_OFFSET` 9 · `GENUINE_SLIPPAGE` 26

**entry** — p95 110.04t, median -7.38t, 8 pair(s) over 32t

| mechanism | pairs | over threshold | p95 if removed | median if removed |
|---|---:|---:|---:|---:|
| `BRACKET_FLIP` | 3 | 1 | 96.59 | -8.60 |
| `FRAME_OFFSET` | 9 | 1 | 125.37 | -6.16 |
| `GENUINE_SLIPPAGE` | 26 | 6 | 77.80 | -6.31 |

**exit** — p95 211.65t, median -2.19t, 8 pair(s) over 32t

| mechanism | pairs | over threshold | p95 if removed | median if removed |
|---|---:|---:|---:|---:|
| `BRACKET_FLIP` | 3 | 3 | 97.01 | -2.38 |
| `FRAME_OFFSET` | 9 | 0 | 212.21 | -2.87 |
| `GENUINE_SLIPPAGE` | 26 | 5 | 210.66 | +0.00 |

### Seat 426 — exec_failed, 25 pairs

Labels: `BRACKET_FLIP` 1 · `FRAME_OFFSET` 6 · `GENUINE_SLIPPAGE` 18

**entry** — p95 42.27t, median +0.00t, 3 pair(s) over 32t

| mechanism | pairs | over threshold | p95 if removed | median if removed |
|---|---:|---:|---:|---:|
| `BRACKET_FLIP` | 1 | 1 | 35.23 | +0.00 |
| `FRAME_OFFSET` | 6 | 0 | 50.13 | +0.00 |
| `GENUINE_SLIPPAGE` | 18 | 2 | 83.43 | +11.19 |

**exit** — p95 204.57t, median -1.65t, 4 pair(s) over 32t

| mechanism | pairs | over threshold | p95 if removed | median if removed |
|---|---:|---:|---:|---:|
| `BRACKET_FLIP` | 1 | 1 | 35.41 | -1.74 |
| `FRAME_OFFSET` | 6 | 0 | 254.41 | -2.01 |
| `GENUINE_SLIPPAGE` | 18 | 3 | 226.70 | +0.00 |

### Seat 563 — exec_failed, 46 pairs

Labels: `BRACKET_FLIP` 1 · `FRAME_OFFSET` 8 · `GENUINE_SLIPPAGE` 37

**entry** — p95 45.06t, median -0.45t, 7 pair(s) over 32t

| mechanism | pairs | over threshold | p95 if removed | median if removed |
|---|---:|---:|---:|---:|
| `BRACKET_FLIP` | 1 | 0 | 45.26 | -0.56 |
| `FRAME_OFFSET` | 8 | 3 | 46.82 | +0.00 |
| `GENUINE_SLIPPAGE` | 37 | 4 | 39.36 | -10.78 |

**exit** — p95 6.65t, median -1.76t, 2 pair(s) over 32t

| mechanism | pairs | over threshold | p95 if removed | median if removed |
|---|---:|---:|---:|---:|
| `BRACKET_FLIP` | 1 | 1 | 5.59 | -1.88 |
| `FRAME_OFFSET` | 8 | 0 | 20.29 | -2.44 |
| `GENUINE_SLIPPAGE` | 37 | 1 | 115.60 | -0.00 |

### Seat 567 — exec_failed, 12 pairs

Labels: `FRAME_OFFSET` 2 · `GENUINE_SLIPPAGE` 10

**entry** — p95 123.53t, median -12.51t, 5 pair(s) over 32t

| mechanism | pairs | over threshold | p95 if removed | median if removed |
|---|---:|---:|---:|---:|
| `FRAME_OFFSET` | 2 | 1 | 126.84 | +0.00 |
| `GENUINE_SLIPPAGE` | 10 | 4 | 82.28 | -55.16 |

**exit** — p95 473.10t, median -14.19t, 2 pair(s) over 32t

| mechanism | pairs | over threshold | p95 if removed | median if removed |
|---|---:|---:|---:|---:|
| `FRAME_OFFSET` | 2 | 0 | 475.15 | -14.71 |
| `GENUINE_SLIPPAGE` | 10 | 2 | 0.00 | +0.00 |

### Seat 588 — exec_failed, 73 pairs

Labels: `BRACKET_FLIP` 4 · `FRAME_OFFSET` 8 · `GENUINE_SLIPPAGE` 61

**entry** — p95 8.21t, median -0.10t, 0 pair(s) over 32t

| mechanism | pairs | over threshold | p95 if removed | median if removed |
|---|---:|---:|---:|---:|
| `BRACKET_FLIP` | 4 | 0 | 7.59 | +0.00 |
| `FRAME_OFFSET` | 8 | 0 | 6.89 | -0.10 |
| `GENUINE_SLIPPAGE` | 61 | 0 | 19.49 | -0.44 |

**exit** — p95 63.00t, median -0.74t, 5 pair(s) over 32t

| mechanism | pairs | over threshold | p95 if removed | median if removed |
|---|---:|---:|---:|---:|
| `BRACKET_FLIP` | 4 | 4 | 11.13 | -0.74 |
| `FRAME_OFFSET` | 8 | 0 | 63.00 | -0.74 |
| `GENUINE_SLIPPAGE` | 61 | 1 | 64.51 | -0.53 |

## 20-pair hand verification

Labels re-derived from the #1246/#1255 SPEC in this module, not by calling fidelity_pair_classifier. Verifying the classifier by running the classifier would measure nothing; a disagreement here means spec and implementation diverge.

**20/20 agreement (100.00%)**, seed `1258`.

No disagreements. Every sampled machine label reproduced from the spec independently. The full 20-row check table is in the JSON companion under `hand_verification.checks`, so the claim is auditable rather than asserted.

