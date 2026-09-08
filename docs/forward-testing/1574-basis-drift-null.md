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

The scored population is selected on **session size alone** (`_eligible`) — never on whether the
fitted output differs from the session median, which would choose the candidate's population
using the very structure under test and hand the null a population picked for it. A permutation
preserves counts and distinct-timestamp counts exactly, so it cannot change the set.

Three statistics are reported on every run — median |d_e|, p95 |d_e|, and the tail rate above 32
ticks — none is selected after seeing its p-value, and the per-statistic threshold is
Bonferroni-corrected across the three (α = 0.0167). p-values carry the standard +1 permutation
correction, so the smallest reportable p is 1/(draws+1) rather than 0.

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
| `linear` | 90 | 633 | 149.28t | **111.70t** | 145.55t | **0.0005** |
| `blocks` | 13 | 166 | 283.42t | 139.23t | 211.70t | **0.0060** |
| `local` | 90 | 633 | 149.28t | 150.75t | 172.11t | **0.0035** |

All three clear the Bonferroni-corrected threshold (0.0167). The centre and the tail *rate* are
indistinguishable from the null everywhere:

| candidate | median p | tail-rate p |
|---|---:|---:|
| `linear` | 0.1079 | 0.2614 |
| `blocks` | 0.9720 | 0.8856 |
| `local` | 0.4803 | 0.3433 |

Parameter sweep, 2,000 draws each:

| configuration | sessions | pairs | p95 p | verdict |
|---|---:|---:|---:|---|
| `linear --linear-min-pairs 5` | 90 | 633 | 0.0005 | beats null |
| `local --window 4` | 90 | 633 | 0.0035 | beats null |
| `blocks --block-size 5` | 13 | 166 | 0.0060 | beats null |
| `local --window 8` | 17 | 202 | 0.0270 | not at α/3 |
| `blocks --block-size 8` | 2 | 38 | 0.1204 | uninformative (2 sessions) |
| `linear --linear-min-pairs 8` | 20 | 226 | 0.1784 | not significant |

The stricter settings do not reproduce the finding — but they also score a **3–45× smaller and
different** population, so the loss of significance is confounded with the loss of power and is
not evidence against the effect. `blocks --block-size 8` needs 16 pairs in a session and finds
two such sessions on the whole fleet; it measures nothing either way. The honest statement is
that the finding holds on the widest scored population and cannot be resolved on the narrow ones.

Session spans rule out the obvious rival: the p50 fitted session spans 4.5 h and the longest
9.3 h. **Nothing here is a cross-day or contract-roll artifact** — it is movement inside a
session. (#1523's roll hypothesis was separately tested as `session_half` in the sibling tool and
failed its null.)

## 5. Result — and no remedy for it can ship

#1246's standing rule: judge a gate change by FP/FN against #1256's labeled corpus, never by how
many seats graduate. 1,160 labeled pairs, 0 undated.

| candidate | FRAME_OFFSET breach→pass (intended) | **GENUINE_SLIPPAGE breach→pass (lost detections)** | GENUINE_SLIPPAGE pass→breach (new FPs) | BRACKET_FLIP moved | FRAME_OFFSET pass→breach (manufactured) | collateral ratio |
|---|---:|---:|---:|---:|---:|---:|
| `blocks` | 10 | 8 | 15 | 4 | 0 | **2.70** |
| `linear` | 18 | **23** | 40 | 7 | 1 | **3.94** |
| `local` | 2 | 4 | 82 | 10 | 1 | **48.50** |

The last column is charged as collateral here and is *not* in the sibling split tool — a model
that manufactures new breaches on the very label it exists to fix must be paid for them. A
divergence in the fail-closed direction only.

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
- `scripts/__tests__/test_score_basis_drift_null.py` — 26 tests, including a planted-drift
  positive control, a scrambled-time negative control, and the population-adequacy refusals
  of §8c.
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

## 8b. What the cross-vendor review changed

An independent GPT-5.6-Terra review of the diff returned four findings. Three were real and were
fixed before merge; all three make the tool **harder** to get a finding out of, and the finding
survived all three:

1. **The scored population was selected using the observed time structure** — `fitted_sessions`
   asked "does the fit differ from the session median?", which consults the very thing under
   test. Selection is now `_eligible`: session size and distinct-timestamp count only, both
   invariant under the permutation. This re-scoped `blocks` from 55 sessions to 13 (it now
   requires two full blocks), and its p moved 0.0025 → 0.0060 — still significant.
2. **The permutation p-value could report 0** — no +1 correction, so a run reported more evidence
   than 2,000 draws can resolve. Now `(1 + k) / (1 + draws)`; `linear` moved 0.0000 → 0.0005.
3. **Three statistics were each tested at α** — a family-wise error inflation, in the one tool
   whose entire job is to stop this epic believing free wins. The per-statistic threshold is now
   Bonferroni-corrected (0.0167) and reported in the verdict. `local --window 8` (p = 0.0270)
   drops below the bar as a result.

The fourth — that adding `bt_t` to the shared `load_corpus` would let the sibling tool's
`session_half` candidate split corpus rows by real timestamps — is refuted: the split tool's
`--corpus` path returns before `CANDIDATES` is consulted, so `_session_half_labeler` never sees a
corpus row. The differential in §7 shows byte-identical corpus JSON either way.

## 8c. The gap the follow-up pass closed: a truncated population was quotable

The original cut counted the pairs it could not time (`undated_pairs_excluded` in `score`,
`undated_rows` in `corpus`) and printed the count on every run. It did not refuse. That is the
#1552 partial-mapping failure mode, arriving in this tool's own instrument, and it reaches the
guardrail — the half of the tool that decides whether a basis model may be enabled at all.

Reproduced against the merged build (`9f57377`), same fixture, only `timing` removed from the
labels that are *charged* as collateral:

| corpus input | intended fixes | collateral | ratio | exit | reads as |
|---|---:|---:|---:|---:|---|
| 43-seat fixture, 0 undated | 18 | 71 | **3.94** | 1 | rejected — laundering |
| same, `timing` stripped from GENUINE_SLIPPAGE + BRACKET_FLIP | 5 | 1 | **0.20** | **0** | **safe to enable** |

The undated rows are precisely the detections the model would have been charged for, so dropping
them buys `linear` a pass on #1246's guardrail. `score` fails the same way in the amplifying
direction: 480 of 504 pairs undated printed *"BEATS the time-shuffled null — the frame really
moves"* at p = 0.0005 with a candidate p95 of **0.00t**, against **5.68t** on the same population
fully dated. Truncation did not weaken the measurement; it made it look stronger.

All three modes now refuse a truncated population with **exit 2** unless `--allow-undated`
acknowledges it, and the acknowledgement is stamped into the JSON as `undated_acknowledged` so a
quoted artifact carries it. Exit 2 is deliberate: a refusal must not be confusable with 0
("finding") or 1 ("no finding").

**The gate is inert on every number in this document.** Pre/post differential on the merged
build: all three candidates on the 43-seat corpus are unchanged (`linear` 3.94 / `local` 48.50 /
`blocks` 2.70, exit 1 in each case), and every fully-dated `score` input returns bit-identical
p-values, `pairs_scored` and `sessions_scored`. Test count 22 → 26.

## 9. Policy resolution (2026-09-08)

The issue remains relevant as a policy record, but its measurement and fail-closed input checks
are already on main. This review checked base `877c874`. Rerunning the July 27 historical
1,160-row corpus (not a September fleet capture) reproduces the published guardrail result:
`linear` would lose 23 `GENUINE_SLIPPAGE` detections (18 intended fixes; collateral ratio 3.94),
`blocks` would lose 8 (10; 2.70), and `local` would lose 4 (2; 48.50). The current absolute
certificate gate is therefore retained. None of the tested basis models may change the gate
without a fresh full-corpus FP/FN review. `execution_verify.py` remains untouched.

The three open decisions are resolved as follows:

1. **Diagnostic drift metadata: retain the existing certificate schema and offline diagnostics.**
   As with the instrument strictness question resolved in #1552, this study does not justify
   changing the schema. Drift may continue to be investigated in read-only reports; any future
   informational field must be designed together with instrument strictness metadata.
2. **High-drift sessions: score them under the existing rule.** Excluding sessions based on their
   fitted drift selects evidence using the structure under test and withdraws substantial labeled
   evidence. The 461/1,160 withdrawn pairs and 245 withdrawn `GENUINE_SLIPPAGE` rows are from
   the historical August 11 issue-comment analysis, not this September review
   ([comment](https://github.com/jdrolls/ralph-trades-v3/issues/1574#issuecomment-5248816775)).
   That is not a defensible certification rule. A drift filter is not shipped.
3. **Tail explanation: partial finding only.** The timestamp null establishes within-session time
   structure, but it does not distinguish frame movement from entry lateness or strategy behavior.
   Lateness remains the next research probe; no causal explanation or execution change is claimed.

The reported minimum-session concern remains a tool limitation with an explicit policy disposition.
`blocks --block-size 8` has only two eligible sessions and is correctly described as uninformative.
Its exploratory p-value does not establish fleet adequacy or authorize deployment, so no arbitrary
floor is added. The scorer selects sessions by arrangement-invariant size and timestamp counts and
refuses untimed populations by default (an operator may explicitly use `--allow-undated`, which
marks the artifact as acknowledged). A future floor requires a specified estimand and
corpus-backed adequacy threshold.

Validation: `python3 -m pytest -q scripts/__tests__/test_score_basis_drift_null.py` — **26 passed**.

## 10. Limits

- Time structure is established; **mechanism is not**. The drift could be a market-frame walk, a
  session-long trend in entry lateness, or the strategies' own intra-session behaviour. This
  measurement does not separate them, and the next probe should be lateness (`entry_lateness_s`
  is dumped per pair). "Flat across instruments" in #1552 does not imply flat within a session.
- 633 of 1,082 fleet pairs (58%) sit in sessions large enough to fit; the other 42% are scored by
  the deployed model in both arms and say nothing either way.
- The corpus is the 2026-07-27 43-seat snapshot. A model rejected on it is rejected on the
  evidence available; it is not a claim about all future fills.
- The p-values are permutation p-values on one production capture. They are not out-of-sample.
