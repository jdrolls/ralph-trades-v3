# Labeled fidelity-pair corpus (#1256)

`corpus_2026-07-26.jsonl` — 697 labeled backtest/live pairs across 15 seats.
`summary_2026-07-26.json` — label counts, per-seat breakdown, malformed/missing counters.

Produced by `scripts/label_fidelity_pairs.py` (this issue) from
`scripts/execution_verify.py --dump-pairs` output (#1245), labeled with
`scripts/fidelity_pair_classifier.py` (#1255). This is the input for the
`fidelity_evaluator_calibrations` write (2c) and the analysis report (2d) —
neither of which is in scope here.

## What is in it

| | seats | pairs |
|---|---|---|
| `exec_failed` (the error direction #1244 names) | 253, 255, 375, 404, 417, 419, 426, 563, 567, 588 | 401 |
| `execution_verified` (the false-negative direction) | 256, 287, 311, 321, 449 | 296 |
| **total** | **15** | **697** |

Labels: `GENUINE_SLIPPAGE` 469 · `FRAME_OFFSET` 175 · `BRACKET_FLIP` 53 · `UNCLASSIFIED` 0.
Zero malformed lines, zero seats missing parameters.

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

So the corpus satisfies the requirement in substance by sampling **five** currently
`execution_verified` seats instead, spanning 461's own profile and beyond: 449 (`role='live'`,
NQ `trend_mtf`), 311/287 (ES `trend_mtf`), 256 (MNQ `donchian`), 321 (RTY `orb`). The
false-negative direction is measurable — 296 of the 697 pairs come from seats the gate
currently calls verified, and 21 of seat 449's 22 pairs label `GENUINE_SLIPPAGE`.

**To add 461 once #1253's damage is remediated:** restore its evidence epoch, then re-run
the regeneration command below with `461` in the seat list. Nothing else changes.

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
rm -rf /root/ic1256 && mkdir -p /root/ic1256
cd /root/live/ralph-trades-v3 && git archive HEAD | tar -x -C /root/ic1256
cd /root/ic1256
ln -sfn /root/live/ralph-trades-v3/engine/data  engine/data
ln -sfn /root/live/ralph-trades-v3/.env         .env
ln -sfn /root/live/ralph-trades-v3/engine/.env  engine/.env
ln -sfn /root/live/ralph-trades-v3/engine/.venv engine/.venv

# 1. Dump pairs, one seat at a time. Failed seats then verified seats.
cd /root/ic1256/engine
: > /root/ic1256/pairs_all.txt
for S in 253 255 375 404 417 419 426 563 567 588 \
         449 311 256 321 287; do
  ../engine/.venv/bin/python -u ../scripts/execution_verify.py \
    --strategy-id $S --cross-seat-fills --include-failed --dry-run --dump-pairs \
    >> /root/ic1256/pairs_all.txt 2>&1
done

# 2. Label them.
../engine/.venv/bin/python ../scripts/label_fidelity_pairs.py \
  /root/ic1256/pairs_all.txt --from-db \
  --out /root/ic1256/corpus.jsonl --summary-out /root/ic1256/summary.json
```

`--from-db` resolves `sl_ticks`/`tp_ticks` from `winners.parameters` and `tick_size` from
`edge_validate._get_instrument_config` with a single `SELECT`. For an offline/no-DB run,
pass `--params-json` with a `{"<seat_id>": {"sl_ticks":…, "tp_ticks":…, "tick_size":…}}` map
instead.

## Read-only verification (empirical, not by flag name)

`live_strategies` state for all 11 originally-named seats was snapshotted before the run and
diffed after it. Both the mid-run and end-of-run diffs were **identical** — zero rows mutated:

```bash
# before and after each run
SELECT id, role, is_enabled, execution_status, execution_evidence_reset_at, updated_at
FROM live_strategies WHERE id IN (253,255,375,404,417,419,426,563,567,588,461) ORDER BY id;
```

## Row shape

One JSON object per `PAIR` line, in input order. Each row carries the label, the inputs that
produced it, and the per-leg deltas — a label with no recorded inputs is not auditable:

- `seat_id`, `session_date`, `tier`, `direction`, `bt_dir`, `source_line_no`
- `inputs` — `bt_e`, `bt_x`, `lv_e`, `lv_x`, `basis`, `tick_size`, `sl_ticks`, `tp_ticks`,
  plus the effective `band_ticks` / `leg_tolerance_ticks` thresholds
- `deltas` — `d_e`, `d_x`, `d_e_adj`, `d_x_adj` (raw and #1166 lag-adjusted, both legs)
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
