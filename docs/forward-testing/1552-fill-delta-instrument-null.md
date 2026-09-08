# Is the entry fill-delta tail an instrument property? (#1552, epic #1095)

**Date:** 2026-08-10 · **Verdict:** the hypothesis **fails its control**. Do not normalize the
fill-delta gate by instrument on this evidence. One thing does stand independently, and it is
arithmetic rather than statistical: a single absolute tick threshold is **23x** stricter on the
bench's fastest instrument than on its slowest.

## Why this was asked

Since 2026-08-09 this epic has carried an unexplained blocker. The scored `exec_failed` fleet
fails overwhelmingly on **entry fill-delta p95** — breaches at 56 / 71 / 107 / 135 / 139 / 147 /
156 / 230 / 237 ticks against a 32-tick threshold — while the corresponding entry *medians* sit
at −0.00 to −5.84 t. #1524 removed the exit-leg explanation, #1526 removed the direction-mixture
explanation, #1543 removed the centre-confound explanation. The standing note read:

> **Whatever explains that tail, it is not the direction mixture.**

The candidate tested here: the gate's unit. `band_ticks` (8) and the tail threshold (`8 x 4.0` =
32) are **absolute ticks**, applied identically to every instrument. A tick is a unit of price,
not of execution quality — the same milliseconds between signal and fill buy a different number
of ticks on NQ than on ZB. If the tail is made of that, then which archetypes can certify is
decided by which instrument they name.

## What the fleet looks like

Production bench, ralph-discovery, `execution_verify.py --dry-run --include-failed
--cross-seat-fills --dump-pairs` (70 seats, 1 verified / 16 exec_failed / 53 verifying — the
same distribution #1543 reported), 1,003 scored pairs, every one mapped to an instrument:

| inst | n | seats | ticks/min | med \|d_e\| | p95 \|d_e\| | tail >32t | 32t as minutes of movement |
|---|---:|---:|---:|---:|---:|---:|---:|
| NQ | 252 | 11 | 46.0 | 16.8 | 138.1 | 33% | **0.70** |
| MNQ | 328 | 4 | 44.0 | 34.4 | 205.8 | 52% | 0.73 |
| GC | 105 | 7 | 10.0 | 13.2 | 86.6 | 28% | 3.20 |
| YM | 81 | 3 | 9.0 | 5.3 | 46.8 | 7% | 3.56 |
| PL | 18 | 4 | 9.0 | 0.0 | 15.5 | 0% | 3.56 |
| SI | 59 | 6 | 8.0 | 2.5 | 29.5 | 3% | 4.00 |
| MCL | 16 | 3 | 6.0 | 0.0 | 7.8 | 0% | 5.33 |
| ES | 98 | 2 | 6.0 | 1.7 | 14.5 | 1% | 5.33 |
| HG | 15 | 5 | 4.0 | 0.0 | 0.8 | 0% | 8.00 |
| NG | 15 | 2 | 2.0 | 0.0 | 1.9 | 0% | **16.00** |

(`ticks/min` = median non-zero 1-minute high−low range over the trailing ~90 days of the
instrument's own stitched bars, in ticks. RTY/QM/ZB are below the 15-pair floor and are excluded
from every statistic, not merely from this table.)

Read naively that is a compelling story: the tail rate tracks tick-velocity closely across the
ten instruments above the pair floor — pearson **+0.880**, spearman **+0.879** on the
per-instrument aggregates (the same for median |d_e|: +0.870 / +0.879). It is not strictly
monotonic — MNQ out-tails the faster NQ, and SI out-tails the faster PL — but the ordering is
close enough that eyeballing the table sells the conclusion. Entry *lateness* — the obvious
rival explanation — is flat across the same instruments (median 14–52 s, with MNQ carrying the
**lowest** lateness and the **highest** tail), so it is not simply that the bad instruments are
executed more slowly.

## The control, and what it did

The story has a confound that the aggregate regression cannot see: **instrument is nested inside
seat.** All 328 MNQ pairs come from 4 seats; all 98 ES pairs come from 2. "MNQ is worse than ES"
and "these four seats are worse than those two" are the same observation until something
separates them.

`scripts/score_fill_delta_instrument_null.py` separates them with a **seat-level permutation
null**: reassign whole seats to instrument-sized buckets at random — each seat's pairs stay
together — and ask whether the observed between-instrument spread beats random bucketing of the
same seats. A pair-level shuffle would be the wrong control; it destroys the seat clustering
along with the labels and would declare almost any grouping significant.

5,000 draws, all three available statistics reported (no statistic was selected after seeing its
p-value):

| statistic | observed spread | null median | null p95 | p |
|---|---:|---:|---:|---:|
| tail rate (>32t) | 0.5152 | 0.4615 | 0.5389 | **0.157** |
| median \|d_e\| | 34.44 | 28.79 | 37.09 | **0.201** |
| p95 \|d_e\| | 204.93 | 177.43 | 209.18 | **0.079** |

The one place the null is *anti*-conservative works in the conclusion's favour: a draw in which
fewer than two buckets clear the 15-pair floor scores a spread of 0, which deflates the null and
makes significance easier to reach. The observed spread failed anyway.

**Nothing clears 0.05.** Randomly bucketing these same 70 seats into groups of these sizes
routinely produces a between-group tail-rate spread of 0.46 — against the 0.52 the real
instrument labels produce. On the evidence the bench has today, "the fill-delta tail is a
property of the instrument" is not distinguishable from "a handful of seats are bad, and they
happen to be on NQ and MNQ."

### A methodological warning worth keeping — now enforced

The first run of this analysis used a seat→instrument map truncated to 80 rows, which silently
dropped 483 of the 1,003 pairs — and reported **p = 0.0020** on the identical statistic. The
truncation removed 7 of NQ's 11 seats and most of MNQ's pairs, leaving the surviving seats
looking far more homogeneous within instrument than they are. A partial mapping does not weaken
this measurement toward null; it can manufacture significance outright.

The tool counted and printed `unmapped=` on every run from the start — and then emitted a fully
quotable verdict and exit 0 anyway. Visibility was the design intent; enforcement was not, and
the section below shows this document's own reproduction walking through the gap. Since #1577
both scored modes **refuse** a truncated population with exit 2 unless `--allow-unmapped`
acknowledges it, and the acknowledgement is stamped into the JSON as `unmapped_acknowledged`
so a quoted artifact carries it rather than a terminal nobody re-reads. `score` refuses on
unmapped dump pairs and, when a `--scale` is supplied at all, on a measured instrument missing
from it — that omission silently narrows the 23x strictness ratio below. Omitting `--scale`
entirely is not truncation: no strictness claim is made then.

## #1246's guardrail says the same thing from the other side

Scored against #1256's labeled corpus (1,160 labeled pairs, **0 unscored** — see the correction
below), replacing the absolute 32t threshold with a per-instrument one at `k x ticks-per-minute`:

| k | FRAME_OFFSET newly passing | GENUINE_SLIPPAGE newly passing | FRAME_OFFSET newly breaching | GENUINE_SLIPPAGE newly breaching |
|---|---:|---:|---:|---:|
| 1.0 | 12 | **13** | 65 | 97 |
| 2.0 | 65 | **48** | 31 | 47 |

Neither setting is clean. At `k=1.0` normalization makes the gate stricter almost everywhere and
adds 65 FRAME_OFFSET breaches — frame offsets are exactly what a fill-*quality* gate should not
fire on. At `k=2.0` it corrects 65 FRAME_OFFSET breaches but **stops catching 48 GENUINE_SLIPPAGE
pairs** — real slippage the deployed gate catches today. Per #1246 the judgement is FP/FN, never
a graduation count, and on that basis neither variant earns a default flip.

### Correction (#1577): this table was first published on 987 of the 1,160 rows

The reproduction below originally built its seat map with `WHERE ls.role='bench'`. #1256's corpus
was captured on 2026-07-27 and names 42 seats, **12 of which are no longer bench seats** — so 173
of its 1,160 rows (147 of them GENUINE_SLIPPAGE, 18% of that label) had no instrument and were
counted as `unscored` rather than scored. The tool printed that column and exited 0, and the
header printed the *loaded* count of 1,160 beside counts computed on 987.

The truncation moved the number in the direction that flatters the change under test — the
detections normalization loses are exactly the rows it could not evaluate:

| k | seat map | scored | FRAME_OFFSET +pass | **GENUINE_SLIPPAGE +pass** | FRAME_OFFSET +breach | GENUINE_SLIPPAGE +breach |
|---|---|---:|---:|---:|---:|---:|
| 1.0 | `role='bench'` (as first published) | 987 | 11 | 10 | 59 | 82 |
| 1.0 | complete | 1,160 | 12 | **13** | 65 | 97 |
| 2.0 | `role='bench'` (as first published) | 987 | 64 | 40 | 26 | 38 |
| 2.0 | complete | 1,160 | 65 | **48** | 31 | 47 |

**The verdict does not change and gets stronger:** `k=2.0` loses 48 real slippage detections, not
40 — 20% more collateral than reported. Nothing here bears on decisions 1–4; it makes the case
against a default flip larger, and `execution_verify.py` remains untouched.

## What does stand

The strictness column is not a statistical claim and is unaffected by the null. Among the ten
instruments with adequate evidence, one absolute 32-tick threshold demands that a fill land
within **0.70 minutes** of ordinary movement on NQ and within **16.0 minutes** on NG — a **23x**
range in what the gate actually asks for. Including the under-floor instruments it reaches 46x
(ZB at 32.0). That is a property of the gate's design, visible without any hypothesis about the
tail, and it cuts both ways: it is a false-positive pressure on the fast instruments and an
equally real **fail-open** hole on the slow ones, where a genuinely bad fill would have to be
enormous in the instrument's own terms before it registered.

Whether that inequality should be corrected — and if so with what unit and what multiple — is
the operator decision filed alongside this note. What this run establishes is that the fleet's
current entry-tail distribution is **not** the evidence for it.

## Policy resolution (2026-09-08)

Relevance checked against main `c666e2f`: #1577 already enforces complete mapping, while the
absolute thresholds remain in `scripts/execution_verify.py`. The August 25 triage exit condition
allows explicit retention; there is no prerequisite issue to fix for that decision. The numerical
evidence below remains the August 10 study, not a fresh September fleet measurement.

The current gate is retained: an absolute 8-tick median band and 32-tick p95 tail threshold,
with the existing evidence floors and fail-closed verdict path. This is an explicit retention
decision using the corrected historical full-corpus differential above, not a claim that the absolute unit is
economically equivalent across instruments.

1. **Instrument-relative thresholds: rejected for now.** The corrected #1256 corpus contains
   1,160 scored rows. The `k=1.0` and `k=2.0` counterfactuals respectively lose 13 and 48
   `GENUINE_SLIPPAGE` detections while also changing `FRAME_OFFSET` behavior. Neither has an
   acceptable false-negative profile under #1246, so no normalization is authorized.
2. **Slow-instrument tightening: not shipped.** The low observed p95 on HG and the other slow
   instruments is evidence about this scored sample only. It does not prove that bad fills are
   missing or that a particular stricter cutoff is calibrated. No fail-closed tightening can be
   justified here without evaluating labeled slow-instrument fills and the false-positive cost.
3. **Certificate strictness metadata: retain the existing schema.** The 23x strictness range is a bounded property
   of the current absolute check, not evidence of equal economic proof. No schema migration or
   certificate field is added in this resolution; consumers should continue to interpret the
   existing verdict as satisfying the stated absolute checks.
4. **Entry-tail explanation: remains under research.** The instrument hypothesis fails its
   seat-level null. #1574's later timestamp-permutation work finds within-session drift in the
   tail, but its candidate basis models lose genuine-slippage detections on the labeled
   corpus, so none is safe to put in the gate. This does not establish that the remaining slow
   instruments have undetected bad fills; it establishes only that the tested remedies would
   launder real slippage.

This closes the policy decision for #1552 while retaining the current gate. Future changes must
bring a complete labeled-corpus differential, false-negative analysis, and a new explicit policy
decision before touching `execution_verify.py`.

## Reproducing

```bash
# on ralph-discovery, read-only, market hours are fine (nothing is persisted)
cd ~/live/ralph-trades-v3/engine
.venv/bin/python3 ../scripts/execution_verify.py --dry-run --include-failed \
    --cross-seat-fills --dump-pairs --workers 8 > /tmp/pairs.log

# seat -> instrument for EVERY seat, NOT just today's bench (a truncated map is refused with
# exit 2 since #1577, and the corpus below names seats that have since left the bench)
psql -c "SELECT ls.id, i.symbol, i.tick_size FROM live_strategies ls
           JOIN winners w ON ls.winner_id=w.id JOIN instruments i ON w.instrument_id=i.id" \
     -t -A -F',' > /tmp/seats.csv

.venv/bin/python3 ../scripts/score_fill_delta_instrument_null.py measure-scale \
    --seat-instrument /tmp/seats.csv \
    --cache ~/live/ralph-trades-v3/engine/data/nt_exports/cache > /tmp/scale.csv

.venv/bin/python3 ../scripts/score_fill_delta_instrument_null.py score /tmp/pairs.log \
    --seat-instrument /tmp/seats.csv --scale /tmp/scale.csv --draws 5000

.venv/bin/python3 ../scripts/score_fill_delta_instrument_null.py corpus \
    ../scripts/__fixtures__/fidelity_corpus/corpus_2026-07-27_43seat.jsonl \
    --seat-instrument /tmp/seats.csv --scale /tmp/scale.csv --multiple 2.0
```

**Operational note.** `--cross-seat-fills` is not optional. The nightly wrapper
(`scripts/execution-verify-wrapper.sh`) passes it by default, and omitting it changes the live
evidence pool from the winner-wide union to the seat's own fills: the same fleet drops from
1,003 scored pairs and 16 `exec_failed` to 117 pairs and 0. A dump taken without it is not the
production cohort and must not be compared against production verdicts.

## Related

- #1095 (epic) · #1552 (the operator decision this note supports)
- #835 the fill-delta gate · #1174 its tail guard · #1246 the FP/FN guardrail · #1256 the corpus
- #1523 / #1543 the centre confound · #1524 the bracket-outcome leg · #1525 / #1526 the
  per-direction basis and the first null model (`scripts/score_basis_split_null.py`)
