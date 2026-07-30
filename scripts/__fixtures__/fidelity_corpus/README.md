# Labeled fidelity-pair corpus (#1256)

`corpus_2026-07-27_43seat.jsonl` — 1160 labeled backtest/live pairs across 42 seats.
`summary_2026-07-27_43seat.json` — label counts, per-seat breakdown, malformed/missing counters,
and the gate-provenance counters described below.

**Not to be confused with `scripts/fixtures/fidelity_eval_labeled_corpus.json`.** That is a *different* artifact — the #1097 fidelity-*evaluator* operator-labeling corpus, which is intentionally an empty array until an operator hand-labels evidence bundles. THIS directory (`scripts/__fixtures__/fidelity_corpus/`) holds the #1256 labeled backtest/live **pair** corpus. Issue #1263 was filed against the wrong path on exactly this confusion.

Produced by `scripts/label_fidelity_pairs.py` (this issue) from
`scripts/execution_verify.py --dump-pairs` output (#1245), labeled with
`scripts/fidelity_pair_classifier.py` (#1255). This is the input for the
`fidelity_evaluator_calibrations` write (2c) and the analysis report (2d) —
neither of which is in scope here.

## Gate provenance (#1265 / #1271) — read before using this corpus for calibration

Since #1271 the scorer emits `d_e_gate` / `d_x_gate`: the fill deltas it **actually gated**,
as opposed to raw diagnostics and the anchored EXIT diagnostic it also prints. Every row
carries them in a `gate` block, and the summary carries `gate_present_rows` plus a
`gate_blind` flag.

This matters because re-deriving the gated value offline (as `min(raw, adj, key=abs)`) is
what froze the #1246 calibration harness at one fill model — it produced a byte-identical
report whether or not the scorer's model had changed, so it could not score a fill-model
change at all. #1247/#1248 are fill-model changes. A `gate_blind: true` corpus cannot judge
them and 2c should refuse it rather than report a confident, blind FP/FN rate.

**Honest note on this vintage:** for all 1160 pairs here the scorer's own gate values are
identical to the min-abs re-derivation (`max|diff| = 0.0000`). That is expected — main's
scorer still uses the min-abs mixture today, so the two coincide. The `gate` block changes
no label and no finding in this corpus. It exists so that the moment #1247 lands and the
model changes, a re-harvest **shows** it instead of silently agreeing. Preventive, not
corrective.

The previous `*_2026-07-26` vintage was harvested before #1271 and carried no gate values at
all. It was removed rather than kept alongside, so 2c cannot pick up the gate-blind file by
mistake.

## What is in it

| | seats | pairs |
|---|---|---|
| `exec_failed` (the error direction #1244 names) | 22 | 825 |
| `execution_verified` (the false-negative direction) | 14 | 191 |
| `verifying` (deferred upstream — neither direction) | 6 | 144 |
| **total** | **42** | **1160** |

Labels: `GENUINE_SLIPPAGE` 806 · `FRAME_OFFSET` 276 · `BRACKET_FLIP` 78 · `UNCLASSIFIED` 0.
Zero malformed lines, zero seats missing parameters.

**Both error directions are measurable in this vintage.** The prior 15-seat corpus sampled
five seats that were `execution_verified` when it was built; all five had since failed or
deferred, leaving the false-negative denominator empty. This vintage draws its passing
seats from the live `execution_status='execution_verified' AND is_enabled` population
(30 seats at harvest time) and re-derives every verdict from the SAME run, so ground truth
matches the evidence rather than a stored historical verdict.

`UNCLASSIFIED` is 0 because every scored pair in this run parsed cleanly and had
resolvable `sl_ticks`/`tp_ticks`/`tick_size` — **not** because the label was coerced away.
The retention path is exercised by `scripts/__tests__/test_label_fidelity_pairs.py`
(malformed-line and missing-params cases both land in `UNCLASSIFIED` and are counted).

## Seat 461 is absent — and why

The issue named seat 461 as the verified-seat exemplar. It is **not** in this corpus,
and no read-only path can put it there. Probed on both the ralph-discovery engine DB and
the ralph-live money DB (identical rows):

```
id | role  | is_enabled | execution_status | execution_evidence_reset_at
461| bench | f          | verifying        | 2026-07-25 22:49:01.263039
```

461 was `role='live'` when the issue was written. The `execution_evidence_reset_at`
timestamp is the **#1253 rogue `--live-monitor --dry-run` auto-demotion**, which demoted
12 seats hours before this run. `_load_live_roundtrips()` floors fill evidence at that
epoch (`execution_verify.py:1453`, and `_effective_window_start()` at `:1365` for the
own-seat path), so 461 scores `matched=0`:

```
seat 461: verifying matched=0 ... reason=defer: no matched nt_executions ground-truth
fills in window — fill-matching coverage gap, not an execution divergence
```

The evidence exists but is epoch-fenced — 461 has **80** matched fills before the reset
stamp and **0** after it. Recovering them means clearing 461's `execution_evidence_reset_at`,
which is a production **write** and out of scope for a read-only labeling tool.

So the corpus satisfies the requirement in substance by drawing its passing seats from the live
`execution_verified` population. This vintage carries **14** such seats — 294, 323, 365, 379,
400, 416, 433, 444, 446, 462, 484, 485, 505, 620 — contributing 191 pairs. The
false-negative direction is measurable — 191 of the 1160 pairs come from seats the gate
currently calls verified, and 17 of seat 400's 17 pairs label `GENUINE_SLIPPAGE`.

**To add 461 once #1253's damage is remediated:** restore its evidence epoch, then re-run
the regeneration command below with `461` in the seat list. Nothing else changes.

## Re-labeling this vintage after a classifier change (#1285)

A classifier change does not require a fresh harvest. Every row records the `inputs` that
produced its label, so the corpus can be re-classified offline — no DB, no live box:

```bash
python3 scripts/label_fidelity_pairs.py corpus_2026-07-27_43seat.jsonl \
  --relabel-corpus --out relabeled.jsonl --summary-out relabeled_summary.json
```

Only `inputs.mis_pairing_divergence_mult`, `classification` and `label` are rewritten;
`deltas`, `gate`, `timing` and every identifier survive verbatim. At a large
`--mis-pairing-divergence-mult` the pass is label-identical across all 1160 rows, which is what
makes it safe to trust as a re-derivation rather than a rewrite.

**This file is kept at its #1284 labels on purpose.** It is the vintage #1285's evidence is
quoted against, so it is not overwritten in place. The re-labeled outcome lives as a compact
report at `../fidelity_calibration/mis_paired_relabel_2026-07-28.json`, with the analysis in
`docs/forward-testing/1285-mis-paired-label.md`.

## Regeneration

Read-only throughout. `--live-monitor` is never passed (see #1253 — it mutates production
even under `--dry-run`). `--strategy-id` is used per seat rather than the `--include-failed`
cohort, because that cohort only widens to *enabled* bench seats and both 461 and 563 are
disabled; `_load_seats()` (`execution_verify.py:2275`) honours `--strategy-id` for any row
regardless of `role`/`is_enabled`.

Run from a copy **outside** the repo so ralph-discovery's tree stays clean for the parity
check, with `engine/data`, `.env`, `engine/.env` and `engine/.venv` symlinked in:

```bash
ssh ralph-discovery
rm -rf /root/ic1256_gate && mkdir -p /root/ic1256_gate
cd /root/live/ralph-trades-v3 && git archive HEAD | tar -x -C /root/ic1256_gate
cd /root/ic1256_gate
ln -sfn /root/live/ralph-trades-v3/engine/data  engine/data
ln -sfn /root/live/ralph-trades-v3/.env         .env
ln -sfn /root/live/ralph-trades-v3/engine/.env  engine/.env
ln -sfn /root/live/ralph-trades-v3/engine/.venv engine/.venv

# 1. Dump pairs, one seat at a time. Failed seats, then verified, then verifying seats.
cd /root/ic1256_gate/engine
: > /root/ic1256_gate/pairs_all.txt
for S in 253 255 258 287 311 375 386 391 401 404 417 419 426 441 456 489 491 502 \
         563 567 588 596 294 323 365 379 400 416 433 444 446 462 484 485 505 620 \
         256 321 434 558 559 560; do
  ../engine/.venv/bin/python -u ../scripts/execution_verify.py \
    --strategy-id $S --cross-seat-fills --include-failed --dry-run --dump-pairs \
    >> /root/ic1256_gate/pairs_all.txt 2>&1
done

# 2. Label them.
../engine/.venv/bin/python ../scripts/label_fidelity_pairs.py \
  /root/ic1256_gate/pairs_all.txt --from-db \
  --out /root/ic1256_gate/corpus.jsonl --summary-out /root/ic1256_gate/summary.json
```

`--from-db` resolves `sl_ticks`/`tp_ticks` from `winners.parameters` and `tick_size` from
`edge_validate._get_instrument_config` with a single `SELECT`. For an offline/no-DB run,
pass `--params-json` with a `{"<seat_id>": {"sl_ticks":…, "tp_ticks":…, "tick_size":…}}` map
instead.

## Read-only verification (empirical, not by flag name)

`live_strategies` state for all 43 seats touched or named by this run (the 42 harvested plus
461) was snapshotted immediately before the run and diffed immediately after it. The diff was
**identical** — zero rows mutated:

```bash
# before and after the run
SELECT id, role, is_enabled, execution_status, execution_evidence_reset_at, updated_at
FROM live_strategies
WHERE id IN (253,255,256,258,287,294,311,321,323,365,375,379,386,391,400,401,404,416,417,
             419,426,433,434,441,444,446,456,462,484,485,489,491,502,505,558,559,560,563,567,
             588,596,620,461) ORDER BY id;
```

Two independent guarantees back that up, and neither relies on a flag name:

- ralph-discovery was at `3cd010c`, which contains `3835d03` — #1253's fix making `--dry-run`
  genuinely zero-write. Before that commit `--dry-run --live-monitor` **did** mutate seats;
  the trap survives only in pre-`3835d03` checkouts.
- `--live-monitor` appears nowhere in the harvest script except a comment. Verified by
  grepping non-comment lines, not by reading the invocation.

## Row shape

One JSON object per `PAIR` line, in input order. Each row carries the label, the inputs that
produced it, and the per-leg deltas — a label with no recorded inputs is not auditable:

- `seat_id`, `session_date`, `tier`, `direction`, `bt_dir`, `source_line_no`
- `inputs` — `bt_e`, `bt_x`, `lv_e`, `lv_x`, `basis`, `tick_size`, `sl_ticks`, `tp_ticks`,
  plus the effective `band_ticks` / `leg_tolerance_ticks` thresholds
- `deltas` — `d_e`, `d_x`, `d_x_adj` (raw ENTRY/EXIT values plus the anchored EXIT diagnostic)
- `gate` — `d_e_gate`, `d_x_gate` (the values the scorer actually gated, #1271), plus
  `present`. `present` distinguishes "the scorer gated 0.0" from "this dump predates gate
  emission"; conflating the two reads as agreement and understates fill-model divergence
- `timing` — `bt_t`, `lv_t`, `dt_s`
- `classification` — the full `Classification.as_dict()` from #1255
- `label` — duplicated at top level so the corpus is greppable/`jq`-able; always equals
  `classification.label`

## Note for 2d (out of scope here, but the corpus shows it)

`GENUINE_SLIPPAGE` is 67% of the corpus, and many of those pairs resolve **both** legs to
`OTHER` rather than `TP`/`SL` — a pair whose legs do not resolve can never be labeled
`BRACKET_FLIP`, since `is_bracket_flip()` requires both legs resolved. Whether that reflects
real slippage or an under-sensitive leg-resolution tolerance is a #1257/2d threshold question,
not something this labeling tool decides.
