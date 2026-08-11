# Within-session frame drift: real, and unusable (#1574, epic #1095)

**Date:** 2026-08-10 · **Tool:** `scripts/score_basis_drift_null.py` · **Scorer touched:** none

The sixth measurement probe on the entry fill-delta tail, and the first whose *effect* survives
its control. The *remedy* does not.

---

## 1. The claim under test

`execution_verify.accumulate_window` recovers exactly one price-frame offset per
`(seat, session)`: the median of `live_entry − bt_entry` over that session's pairs. Every entry
fill-delta the fidelity gates read is measured against it.

Since 2026-08-09 the epic's blocker has been the **entry p95 tail** — the scored `exec_failed`
fleet fails at 56 / 71 / 107 / 135 / 139 / 147 / 156 / 230 / 237 ticks against a 32-tick
threshold, on entry *medians* of −0.00 … −5.84 t. Four candidate explanations have been tested
and excluded:

| run | candidate | verdict |
|---|---|---|
| #1524 | the exit leg was being scored as one fill | fixed |
| #1526 | direction mixture in the basis | fails its null (p = 0.91 on the centre) |
| #1543 | the tail gate's centre confound | fixed |
| #1552 | the instrument (tick velocity) | fails its null (p = 0.079 / 0.157 / 0.201) |

Each ended by naming the same remaining structure, in the words of the #1552 comment:

> the within-session drift of the price-frame offset: on seat 253 the session basis moves
> −33.6 → −24.3 across three weeks with a 3–8 point residual spread *inside* each session,
> which a single per-session median cannot track.

If the true offset moves during a session, every pair is measured against a stale centre and the
residual lands in the tail — the exact shape the fleet shows.

## 2. Why a control, and which one

Because "the frame drifts" is also what a basis model with **more free parameters** looks like
when it is fitted to noise. #1526 established the standing rule for this epic: fitting more basis
parameters to a session shrinks its residuals no matter what the parameters mean.

`score_basis_split_null.py` is that control for basis *partitions*. This is its sibling for basis
models that read the clock. Three candidates, chosen and coded before any of them was scored:

| candidate | model | parameters per session |
|---|---|---|
| `local` | rolling **leave-one-out** median of the *w* nearest-in-time neighbours (default 4) | one centre per pair |
| `blocks` | contiguous time blocks of *k* pairs (default 5), each carrying its own median | ⌊n/k⌋ centres |
| `linear` | Theil–Sen robust trend in time | slope + intercept |

The null is a **timestamp permutation**, not a list shuffle: within each session the pairs' own
timestamps are reassigned among them. Candidate and null therefore share the sessions, the pairs,
the raw diffs, the model, the window/floor, the fail-closed fallback to the session-wide median,
and the number of fitted parameters. The only difference is whether time means anything.

Three statistics are reported on every run — median |d_e|, p95 |d_e|, and the tail rate above 32
ticks — and none is selected after seeing its p-value.

## 3. Reproduction

```bash
# production evidence, ralph-discovery, deployed build 15d6dc2
cd ~/live/ralph-trades-v3
engine/.venv/bin/python3 scripts/execution_verify.py \
    --include-failed --cross-seat-fills --dry-run --dump-pairs > /tmp/pairs.txt
# 72 seats · 1,082 pairs · 320 sessions · 0 undated

scripts/score_basis_drift_null.py score /tmp/pairs.txt --candidate linear --draws 2000
scripts/score_basis_drift_null.py score /tmp/pairs.txt --candidate blocks --draws 2000
scripts/score_basis_drift_null.py score /tmp/pairs.txt --candidate local  --draws 2000

# #1246's guardrail
scripts/score_basis_drift_null.py corpus \
    scripts/__fixtures__/fidelity_corpus/corpus_2026-07-27_43seat.jsonl --candidate linear

# descriptive per-seat drift magnitudes (no null — see §6)
scripts/score_basis_drift_null.py drift /tmp/pairs.txt
```

`--cross-seat-fills` is not optional: without it the same fleet reports 117 pairs instead of
1,003–1,082 (#1552's operational note).

## 4. Result — the effect is real

2,000 draws each. `sessions` is the subset the model fits differently from the deployed median;
the deployed baseline is recomputed on that same subset, so all three arms score one population.

| candidate | sessions | pairs | deployed p95 | candidate p95 | null p95 (median draw) | p |
|---|---:|---:|---:|---:|---:|---:|
| `linear` | 90 | 633 | 149.28t | **111.70t** | 145.55t | **0.0000** |
| `blocks` | 55 | 444 | 168.84t | 139.23t | 164.63t | **0.0025** |
| `local` | 90 | 633 | 149.28t | 150.75t | 172.11t | **0.0030** |

The centre and the tail *rate* are indistinguishable from the null everywhere:

| candidate | median p | tail-rate p |
|---|---:|---:|
| `linear` | 0.1075 | 0.2610 |
| `blocks` | 0.9970 | 0.9695 |
| `local` | 0.4800 | 0.3430 |

Parameter sweep (6 configurations × 3 statistics = 18 tests; Bonferroni α = 0.0028):

| configuration | sessions | pairs | p95 p |
|---|---:|---:|---:|
| `linear --linear-min-pairs 5` | 90 | 633 | 0.0000 |
| `blocks --block-size 5` | 55 | 444 | 0.0025 |
| `local --window 4` | 90 | 633 | 0.0030 |
| `local --window 8` | 17 | 202 | 0.0265 |
| `linear --linear-min-pairs 8` | 20 | 226 | 0.1780 |
| `blocks --block-size 8` | 16 | 192 | 0.5170 |

`linear` and `blocks` at their default settings clear Bonferroni; `local` misses it by 0.0002.
The stricter settings do not reproduce the finding — but they also score a **3× smaller and
different** population (only sessions with ≥ 8 pairs), so the loss of significance is confounded
with the loss of power and is not evidence against the effect. The honest statement is that the
finding holds on the widest scored population and cannot be resolved on the narrow one.

Session spans rule out the obvious rival: the p50 fitted session spans 4.5 h and the longest
9.3 h. **Nothing here is a cross-day or contract-roll artifact** — it is movement inside a
session. (#1523's roll hypothesis was separately tested as `session_half` in the sibling tool and
failed its null.)

## 5. Result — and no remedy for it can ship

#1246's standing rule: judge a gate change by FP/FN against #1256's labeled corpus, never by how
many seats graduate. 1,160 labeled pairs, 0 undated.

| candidate | FRAME_OFFSET breach→pass (intended) | **GENUINE_SLIPPAGE breach→pass (lost detections)** | GENUINE_SLIPPAGE pass→breach (new FPs) | BRACKET_FLIP moved | collateral ratio |
|---|---:|---:|---:|---:|---:|
| `blocks` | 10 | 8 | 15 | 4 | **2.70** |
| `linear` | 18 | **23** | 40 | 7 | **3.89** |
| `local` | 2 | 4 | 82 | 10 | **48.00** |

Every model moves more pairs it must not touch than pairs it exists to fix. `linear` — the model
that best survives the null — would stop catching **23 real slippage pairs** the deployed gate
catches today, the same trade #1526 refused at 20 and #1552 refused at 40.

This is not a tuning failure, and the reason is the durable finding:

> A basis model with enough freedom to track a moving frame has exactly enough freedom to
> launder sustained slippage. Re-centring the band on the local frame and absorbing a run of
> genuinely bad fills into the frame are the same arithmetic operation on the same numbers.
> Nothing inside the fill-delta measurement can distinguish them, because the only thing that
> differs between them lives outside the price series.

`local` shows the extreme of it: the most responsive model is the most dangerous one (48× ratio,
82 clean fills newly flagged), because a 4-neighbour centre is both fast enough to chase the
frame and noisy enough to invent one.

**No gate change is proposed. `execution_verify.py` is untouched by this work.**

## 6. Descriptive: how big is the drift

`drift` mode, deployed basis, whole fleet. **Descriptive only** — a seat-level table of "drift"
against "tail" is exactly the confounded shape #1552 showed can manufacture significance, since
both columns are properties of the same seats. `score` is what tests the claim.

- 28 of 59 seats have at least one fittable per-session drift (≥ 3 pairs, ≥ 2 distinct stamps).
- Per-seat median drift: **p50 = 27.0 t**, p90 = 90.4 t, max = 116.4 t (seat 772).
- The median seat's frame therefore walks ~27 ticks inside a session, against a 32-tick gate.
- Seat 253 — the seat the #1552 comment named: 20 sessions, 63 pairs, median session drift
  **20.1 t**, deployed p95 86.6 t, tail rate 36.5%. Its *within-session* movement is of the same
  order as the three-week walk (−33.6 → −24.3) that made it worth noticing.

## 7. What shipped

- `scripts/score_basis_drift_null.py` — the control (`score`), #1246's guardrail (`corpus`), and
  the descriptive report (`drift`). Read-only; no DB, no pandas, no verdict writes.
- `scripts/__tests__/test_score_basis_drift_null.py` — 19 tests, including a planted-drift
  positive control and a scrambled-time negative control.
- `scripts/score_basis_split_null.py` — `load_corpus` now carries the optional `timing.bt_t`, so
  the two tools share one corpus loader. Behaviour-neutral: byte-identical JSON on the production
  dump for both `--candidate direction` and `--candidate session_half`, and on the labeled corpus.

## 8. Two defects this run hit in its own instrument

Both are now regression tests; both are the kind that produce a *publishable-looking* number.

1. **A null that could not reject.** The first cut permuted each session's **list order**. That
   blinds a model reading position (`local`, `blocks`) but not one reading each pair's own
   timestamp (`linear`) — the timestamp travels with the pair, so every null draw was
   bit-identical to the candidate and `linear` scored **p = 1.0000 on all three statistics by
   construction**. It was caught only because 1.0000 across the board is not a plausible
   measurement. The null now permutes timestamps, which blinds every model whichever axis it
   reads; `test_null_is_blind_to_time_for_every_model` fails if it regresses.
2. **A "p95" below its own median.** The shared `_p95` is an index-based order statistic with no
   interpolation, so on two values it returns the *smaller*. The per-seat drift report printed
   `drift med 32.4t / drift p95 0.7t` for a 2-session seat. It now withholds the p95 below 5
   fitted sessions rather than print a number that is not a tail.

## 9. Limits

- Time structure is established; **mechanism is not**. The drift could be a market-frame walk, a
  session-long trend in entry lateness, or the strategies' own intra-session behaviour. This
  measurement does not separate them, and the next probe should be lateness (`entry_lateness_s`
  is dumped per pair). "Flat across instruments" in #1552 does not imply flat within a session.
- 633 of 1,082 fleet pairs (58%) sit in sessions large enough to fit; the other 42% are scored by
  the deployed model in both arms and say nothing either way.
- The corpus is the 2026-07-27 43-seat snapshot. A model rejected on it is rejected on the
  evidence available; it is not a claim about all future fills.
- The p-values are permutation p-values on one production capture. They are not out-of-sample.
