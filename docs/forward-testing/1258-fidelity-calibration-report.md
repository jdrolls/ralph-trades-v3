# Fidelity gate calibration report (#1258)

- Corpus: `corpus_2026-07-27.jsonl` · Model: `execution_verify@62f7f52`
- Calibration row hash: `sha256:8741dfe0d90ac5d7c17032b03a44700baaae3d172797fa51b16a88840288eaf2`
- Gate: band ±8.0t · tail 4.0× = 32.0t · tail floor matched ≥ 20

> Judge every gate change by false-positive / false-negative rate against this labeled set, never by how many seats graduated. A change that graduates seats without moving FP/FN is a threshold weakening wearing a bug fix's clothes.

## Labels

| label | pairs |
|---|---:|
| `BRACKET_FLIP` | 53 |
| `FRAME_OFFSET` | 175 |
| `GENUINE_SLIPPAGE` | 469 |
| `UNCLASSIFIED` | 0 |

**UNCLASSIFIED population: 0.** UNCLASSIFIED is 0: every scored pair parsed cleanly and had resolvable sl_ticks/tp_ticks/tick_size. Per #1246 the size of this population is itself a finding -- zero means the classifier is not silently absorbing ill-formed pairs, NOT that the label was coerced away. The retention path is exercised by the #1256 test suite.

## Verdict against #1244's expectation

#1244 predicted roughly 4-6 of the 10 clear, and named [375, 417, 567] as seats that must stay failed.

**1 of 10 clear honestly, versus the predicted 4-6. The data does NOT support the expectation -- the corpus is more conservative than #1244 predicted. Per #1244's own guardrail, a report concluding that all ten clear should be treated as a red flag against itself; this report concludes the opposite, which is the safe direction to be wrong in but must not be used to argue the labels are too strict.**

| outcome | seats |
|---|---|
| clears honestly | [588] |
| clears ONLY by tail deactivation (not a fix) | [419, 426] |
| stays failed | [253, 255, 375, 404, 417, 563, 567] |

#1244 named [375, 417, 567] as seats that must stay failed. Confirmed: **[375, 417, 567]**. Violated: **none**.

## Per-seat fix prediction

What must be fixed for each seat to clear. These are the falsifiable claims that epic #1244's children 3–5 are measured against.

| seat | verdict | matched | breaches | requires | clears? | residual p95 e/x |
|---:|---|---:|---|---|---|---|
| 253 | exec_failed | 62 | tail_entry, tail_exit | — | ❌ no | 67.9 / 122.4 |
| 255 | exec_failed | 88 | tail_entry, tail_exit | — | ❌ no | 160.1 / 1189.7 |
| 375 | exec_failed | 18 | median_entry, median_exit | — | ❌ no | 274.1 / 311.8 |
| 404 | exec_failed | 29 | tail_entry, tail_exit | — | ❌ no | 130.1 / 128.9 |
| 417 | exec_failed | 26 | median_exit, tail_entry, tail_exit | — | ❌ no | 142.8 / 469.1 |
| 419 | exec_failed | 25 | median_entry, tail_entry, tail_exit | BRACKET_FLIP, FRAME_OFFSET | ⚠️ only by deactivating tail | 41.0 / 48.9 |
| 426 | exec_failed | 25 | tail_entry, tail_exit | FRAME_OFFSET | ⚠️ only by deactivating tail | 50.1 / 217.2 |
| 563 | exec_failed | 43 | tail_entry | — | ❌ no | 35.9 / 6.1 |
| 567 | exec_failed | 12 | median_exit | — | ❌ no | 75.4 / 426.3 |
| 588 | exec_failed | 73 | tail_exit | BRACKET_FLIP | ✅ yes | 7.4 / 11.1 |

## Per-seat mechanism breakdown

Share of each seat's p95 tail carried by each mechanism. `p95 if removed` is the leave-one-out p95; `over threshold` counts pairs individually above the tail threshold.

### Seat 253 — exec_failed, 62 pairs

Labels: `BRACKET_FLIP` 8 · `FRAME_OFFSET` 15 · `GENUINE_SLIPPAGE` 39

**entry** — p95 93.69t, median +0.00t, 16 pair(s) over 32t

| mechanism | pairs | over threshold | p95 if removed | median if removed |
|---|---:|---:|---:|---:|
| `BRACKET_FLIP` | 8 | 1 | 93.39 | +0.00 |
| `FRAME_OFFSET` | 15 | 3 | 84.76 | -0.00 |
| `GENUINE_SLIPPAGE` | 39 | 12 | 123.50 | -0.00 |

**exit** — p95 151.22t, median +0.00t, 14 pair(s) over 32t

| mechanism | pairs | over threshold | p95 if removed | median if removed |
|---|---:|---:|---:|---:|
| `BRACKET_FLIP` | 8 | 7 | 112.32 | -0.83 |
| `FRAME_OFFSET` | 15 | 0 | 152.42 | -0.43 |
| `GENUINE_SLIPPAGE` | 39 | 7 | 152.54 | +0.00 |

### Seat 255 — exec_failed, 88 pairs

Labels: `BRACKET_FLIP` 1 · `FRAME_OFFSET` 54 · `GENUINE_SLIPPAGE` 33

**entry** — p95 235.14t, median -3.94t, 46 pair(s) over 32t

| mechanism | pairs | over threshold | p95 if removed | median if removed |
|---|---:|---:|---:|---:|
| `BRACKET_FLIP` | 1 | 1 | 235.40 | -4.16 |
| `FRAME_OFFSET` | 54 | 40 | 159.07 | +0.00 |
| `GENUINE_SLIPPAGE` | 33 | 5 | 293.51 | -35.86 |

**exit** — p95 759.97t, median -0.00t, 13 pair(s) over 32t

| mechanism | pairs | over threshold | p95 if removed | median if removed |
|---|---:|---:|---:|---:|
| `BRACKET_FLIP` | 1 | 1 | 643.80 | -0.00 |
| `FRAME_OFFSET` | 54 | 0 | 1640.99 | -0.00 |
| `GENUINE_SLIPPAGE` | 33 | 12 | 0.50 | -0.00 |

### Seat 375 — exec_failed, 18 pairs

Labels: `BRACKET_FLIP` 3 · `FRAME_OFFSET` 1 · `GENUINE_SLIPPAGE` 14

**entry** — p95 276.89t, median -23.65t, 14 pair(s) over 32t

| mechanism | pairs | over threshold | p95 if removed | median if removed |
|---|---:|---:|---:|---:|
| `BRACKET_FLIP` | 3 | 3 | 273.94 | -0.00 |
| `FRAME_OFFSET` | 1 | 1 | 276.89 | -47.30 |
| `GENUINE_SLIPPAGE` | 14 | 10 | 273.51 | +86.36 |

**exit** — p95 380.74t, median -10.71t, 7 pair(s) over 32t

| mechanism | pairs | over threshold | p95 if removed | median if removed |
|---|---:|---:|---:|---:|
| `BRACKET_FLIP` | 3 | 3 | 308.76 | -11.69 |
| `FRAME_OFFSET` | 1 | 0 | 390.70 | -11.53 |
| `GENUINE_SLIPPAGE` | 14 | 4 | 509.10 | +275.22 |

### Seat 404 — exec_failed, 29 pairs

Labels: `BRACKET_FLIP` 3 · `FRAME_OFFSET` 10 · `GENUINE_SLIPPAGE` 16

**entry** — p95 140.14t, median -4.09t, 18 pair(s) over 32t

| mechanism | pairs | over threshold | p95 if removed | median if removed |
|---|---:|---:|---:|---:|
| `BRACKET_FLIP` | 3 | 2 | 144.46 | -5.15 |
| `FRAME_OFFSET` | 10 | 8 | 125.73 | -0.00 |
| `GENUINE_SLIPPAGE` | 16 | 8 | 136.30 | -55.60 |

**exit** — p95 395.67t, median -1.00t, 4 pair(s) over 32t

| mechanism | pairs | over threshold | p95 if removed | median if removed |
|---|---:|---:|---:|---:|
| `BRACKET_FLIP` | 3 | 3 | 20.98 | -6.65 |
| `FRAME_OFFSET` | 10 | 0 | 402.16 | -12.01 |
| `GENUINE_SLIPPAGE` | 16 | 1 | 394.97 | +0.00 |

### Seat 417 — exec_failed, 26 pairs

Labels: `FRAME_OFFSET` 3 · `GENUINE_SLIPPAGE` 23

**entry** — p95 140.75t, median -7.08t, 14 pair(s) over 32t

| mechanism | pairs | over threshold | p95 if removed | median if removed |
|---|---:|---:|---:|---:|
| `FRAME_OFFSET` | 3 | 2 | 142.77 | -6.89 |
| `GENUINE_SLIPPAGE` | 23 | 12 | 104.59 | -30.13 |

**exit** — p95 467.76t, median -9.45t, 3 pair(s) over 32t

| mechanism | pairs | over threshold | p95 if removed | median if removed |
|---|---:|---:|---:|---:|
| `FRAME_OFFSET` | 3 | 0 | 469.11 | -10.31 |
| `GENUINE_SLIPPAGE` | 23 | 3 | 0.63 | +0.00 |

### Seat 419 — exec_failed, 25 pairs

Labels: `BRACKET_FLIP` 1 · `FRAME_OFFSET` 5 · `GENUINE_SLIPPAGE` 19

**entry** — p95 51.85t, median -8.60t, 4 pair(s) over 32t

| mechanism | pairs | over threshold | p95 if removed | median if removed |
|---|---:|---:|---:|---:|
| `BRACKET_FLIP` | 1 | 0 | 52.79 | -8.67 |
| `FRAME_OFFSET` | 5 | 1 | 38.89 | -4.16 |
| `GENUINE_SLIPPAGE` | 19 | 3 | 44.72 | -8.85 |

**exit** — p95 129.14t, median -1.22t, 2 pair(s) over 32t

| mechanism | pairs | over threshold | p95 if removed | median if removed |
|---|---:|---:|---:|---:|
| `BRACKET_FLIP` | 1 | 1 | 31.48 | -1.39 |
| `FRAME_OFFSET` | 5 | 0 | 155.89 | -2.55 |
| `GENUINE_SLIPPAGE` | 19 | 1 | 115.48 | +0.00 |

### Seat 426 — exec_failed, 25 pairs

Labels: `BRACKET_FLIP` 1 · `FRAME_OFFSET` 6 · `GENUINE_SLIPPAGE` 18

**entry** — p95 42.27t, median +0.00t, 3 pair(s) over 32t

| mechanism | pairs | over threshold | p95 if removed | median if removed |
|---|---:|---:|---:|---:|
| `BRACKET_FLIP` | 1 | 1 | 35.03 | +0.00 |
| `FRAME_OFFSET` | 6 | 0 | 50.13 | +0.00 |
| `GENUINE_SLIPPAGE` | 18 | 2 | 83.43 | +11.19 |

**exit** — p95 178.25t, median -0.33t, 3 pair(s) over 32t

| mechanism | pairs | over threshold | p95 if removed | median if removed |
|---|---:|---:|---:|---:|
| `BRACKET_FLIP` | 1 | 1 | 34.41 | -0.34 |
| `FRAME_OFFSET` | 6 | 0 | 217.17 | -0.33 |
| `GENUINE_SLIPPAGE` | 18 | 2 | 150.32 | +0.00 |

### Seat 563 — exec_failed, 43 pairs

Labels: `BRACKET_FLIP` 1 · `FRAME_OFFSET` 7 · `GENUINE_SLIPPAGE` 35

**entry** — p95 35.11t, median +0.00t, 6 pair(s) over 32t

| mechanism | pairs | over threshold | p95 if removed | median if removed |
|---|---:|---:|---:|---:|
| `BRACKET_FLIP` | 1 | 0 | 35.23 | +0.00 |
| `FRAME_OFFSET` | 7 | 3 | 35.45 | +0.00 |
| `GENUINE_SLIPPAGE` | 35 | 3 | 34.37 | -10.29 |

**exit** — p95 6.85t, median -1.40t, 2 pair(s) over 32t

| mechanism | pairs | over threshold | p95 if removed | median if removed |
|---|---:|---:|---:|---:|
| `BRACKET_FLIP` | 1 | 1 | 5.65 | -1.52 |
| `FRAME_OFFSET` | 7 | 0 | 27.79 | -2.11 |
| `GENUINE_SLIPPAGE` | 35 | 1 | 125.00 | +0.00 |

### Seat 567 — exec_failed, 12 pairs

Labels: `FRAME_OFFSET` 2 · `GENUINE_SLIPPAGE` 10

**entry** — p95 95.80t, median +0.00t, 4 pair(s) over 32t

| mechanism | pairs | over threshold | p95 if removed | median if removed |
|---|---:|---:|---:|---:|
| `FRAME_OFFSET` | 2 | 1 | 75.40 | +0.00 |
| `GENUINE_SLIPPAGE` | 10 | 3 | 82.28 | -55.16 |

**exit** — p95 413.34t, median -14.19t, 2 pair(s) over 32t

| mechanism | pairs | over threshold | p95 if removed | median if removed |
|---|---:|---:|---:|---:|
| `FRAME_OFFSET` | 2 | 0 | 426.26 | -14.71 |
| `GENUINE_SLIPPAGE` | 10 | 2 | 0.00 | +0.00 |

### Seat 588 — exec_failed, 73 pairs

Labels: `BRACKET_FLIP` 4 · `FRAME_OFFSET` 8 · `GENUINE_SLIPPAGE` 61

**entry** — p95 8.21t, median +0.00t, 0 pair(s) over 32t

| mechanism | pairs | over threshold | p95 if removed | median if removed |
|---|---:|---:|---:|---:|
| `BRACKET_FLIP` | 4 | 0 | 7.37 | +0.00 |
| `FRAME_OFFSET` | 8 | 0 | 6.24 | +0.00 |
| `GENUINE_SLIPPAGE` | 61 | 0 | 19.49 | -0.32 |

**exit** — p95 44.00t, median -0.00t, 5 pair(s) over 32t

| mechanism | pairs | over threshold | p95 if removed | median if removed |
|---|---:|---:|---:|---:|
| `BRACKET_FLIP` | 4 | 4 | 11.13 | -0.00 |
| `FRAME_OFFSET` | 8 | 0 | 46.38 | +0.00 |
| `GENUINE_SLIPPAGE` | 61 | 1 | 63.00 | -0.53 |

## 20-pair hand verification

Labels re-derived from the #1246/#1255 SPEC in this module, not by calling fidelity_pair_classifier. Verifying the classifier by running the classifier would measure nothing; a disagreement here means spec and implementation diverge.

**20/20 agreement (100.00%)**, seed `1258`.

No disagreements. Every sampled machine label reproduced from the spec independently. The full 20-row check table is in the JSON companion under `hand_verification.checks`, so the claim is auditable rather than asserted.

