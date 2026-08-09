# #1525 — the per-direction fill-delta basis, and the null model that refutes it

**Verdict: do not enable.** The lever ships behind `--per-direction-basis`, OFF by default, and
is off on a **measured refutation of its own headline**, not merely for want of calibration.

Measured 2026-08-09 on ralph-discovery (`v2202606374065475836`) against the production bench —
1,094 scored pairs, deployed build `43d57d1` — and against #1256's frozen labeled corpus.

---

## The claim

`execution_verify.accumulate_window` recovers one market-frame offset per session, the median of
`live_entry − bt_entry` over that session's pairs, and every fill-delta gate is measured against
it. #1525 observed that long and short entry slippage enters that median with **opposite price
signs**, so in a direction-mixed session it reports the direction mixture rather than the frame,
and reported that re-deriving `basis` per direction cuts the median |entry delta| of mixed
sessions **16.06t → 9.10t (−43%)** and the p95 **154.26t → 113.04t (−27%)**.

The mechanism is real. The measurement of it is not.

## Why the headline is an artifact

Fitting **two** medians to a session instead of **one** shrinks the residuals no matter what the
split means, because it spends an extra degree of freedom on the same data. Any "split the basis
by X" proposal produces a number like −43% for free.

`scripts/score_basis_split_null.py` is the control that separates the two. It scores the
candidate against a **size-matched random relabeling** of the same sessions — identical
sessions, identical group counts, identical group sizes, identical small-N floor and fallback.
The null differs from the candidate in exactly one respect: what the groups *mean*.

```
scripts/score_basis_split_null.py <dump> --candidate direction --floor 3 --draws 2000
```

Production bench, 144 direction-mixed sessions / 744 pairs, 2,000 draws:

| floor | candidate median | null median | p (median) | candidate p95 | null p95 | p (p95) |
|---|---:|---:|---:|---:|---:|---:|
| 1 | 8.40t | 8.50t | 0.4495 | 109.56t | 125.50t | **0.0030** |
| 2 | 11.93t | 12.60t | 0.2010 | 123.55t | 129.24t | 0.0660 |
| **3** *(default)* | 12.52t | 11.86t | **0.9120** | 128.55t | 141.74t | **0.0050** |
| 5 | 13.11t | 12.95t | 0.9305 | 140.57t | 144.48t | 0.0580 |

**The centre gain is chance at every floor** — and at floors ≥ 3 the direction split is *worse*
than a coin flip. The whole −43% came from direction groups of size 1–2, which is the
self-fitting case the floor now forbids (below).

**The tail is real**: p95 128.55t against a 141.74t null (p = 0.005, deployed 139.01t). So the
mechanism exists, is roughly **3× smaller than filed**, and lives where the median gate never
looks.

### And direction is not a proxy for a contract roll

#1523 named contract-roll frames as the other candidate contaminant. Scored the same way
(`--candidate session_half`, the shape a mid-session frame shift takes) it is indistinguishable
from the null on **both** statistics — median p = 0.8365, p95 p = 0.0745. Neither split explains
the centre; only direction has a tail signal.

## What the labeled corpus says (#1246's guardrail)

#1246's standing rule is to judge a gate change by FP/FN against #1256's labeled set, never by
how many seats graduated. `--corpus` reads that verdict straight off the labels:

```
scripts/score_basis_split_null.py --corpus scripts/__fixtures__/fidelity_corpus/corpus_2026-07-27_43seat.jsonl
```

| label | n | median before → after | breach → pass | pass → breach |
|---|---:|---:|---:|---:|
| FRAME_OFFSET *(the intended fix)* | 276 | 53.50t → 47.40t | **23** | 0 |
| GENUINE_SLIPPAGE *(must not move)* | 806 | 3.03t → 2.75t | **20** | **24** |
| BRACKET_FLIP *(must not move)* | 78 | 17.22t → 14.22t | 5 | 0 |

- It **barely fixes the class it exists for**: FRAME_OFFSET's median moves 53.50t → 47.40t, an
  11% dent in a 53-tick offset.
- It **injects 20 false negatives**: real slippage the fidelity gate caught before and now
  passes — nearly as many as the 23 frame offsets it corrects.
- **Collateral ratio 2.13** — 49 crossings on labels that must not move per intended fix. The
  scorer exits non-zero on any ratio ≥ 1.0.

## Production differential (deployed `43d57d1` vs this branch, same DB, same bars)

| comparison | result |
|---|---|
| deployed vs branch, flag OFF — verdict lines | **0 differing lines** (identical) |
| deployed vs branch, flag OFF — 1,094 PAIR lines | **identical** after stripping the two appended diagnostic fields |
| `basis_src` with the flag OFF | 1094/1094 `session` |
| `basis_src` with the flag ON | 485 `dir` / 609 `session` |
| fleet tier counts, OFF → ON | T1 **359 → 357**, T2 735 → 737 (moves *against* the split) |
| seat status changes, OFF → ON | **exactly one**: seat 907 `verifying` → `execution_verified` |

Seat 907's promotion is not a point in the split's favour. It clears on **10 matched trades**,
through a median entry delta of −12.90t → −4.54t — a **favourable**-direction median, the same
class #1523 flagged as 20/20 favourable, shrunk below the ±8.00t band rather than an adverse
fill corrected.

## The floor is a safety property, not hygiene

`basis` is the band **centre**. A direction group of size 1 sets the centre to that pair's own
entry diff, so its scored delta becomes exactly **0.0 by construction** and it passes the band
unconditionally, whatever the fill was — a fail-open hole in a fidelity gate, reachable only
through this feature.

`DEFAULT_PER_DIRECTION_BASIS_MIN_PAIRS = 3`, and `accumulate_window` **clamps any requested
floor to ≥ 2**, so an explicit `--per-direction-basis-min-pairs=1` cannot open it. Below the
floor a direction keeps the session-wide basis — the deployed behaviour, i.e. fail-closed.
Pinned by `test_a_singleton_direction_never_scores_its_own_delta_to_zero` and
`test_a_floor_below_two_is_clamped_so_the_singleton_hole_is_unreachable`.

## Reproducing

```bash
# 1. capture the production pairs (ralph-discovery, engine venv)
engine/.venv/bin/python3 scripts/execution_verify.py \
    --include-failed --cross-seat-fills --dry-run --dump-pairs > /tmp/pairs.txt

# 2. the degrees-of-freedom null
python3 scripts/score_basis_split_null.py /tmp/pairs.txt --candidate direction --draws 2000

# 3. #1246's FP/FN guardrail
python3 scripts/score_basis_split_null.py \
    --corpus scripts/__fixtures__/fidelity_corpus/corpus_2026-07-27_43seat.jsonl
```

## For the next basis-split proposal

Epic #1095 has shipped five measurement fixes in a day (#1516, #1518, #1520, #1522, #1524), and
"split the measurement by X" is the shape most of them take. Every one of those splits makes the
numbers look better on contact. **Run it through the null first.** A candidate that cannot beat
a size-matched random relabeling of its own sessions has demonstrated nothing about the market,
however large its headline percentage.

Refs #1095, #1525, #1523, #1524, #1246, #1256, #835, #1174, #1393.
