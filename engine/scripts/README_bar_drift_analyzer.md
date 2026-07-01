# `bar_drift_analyzer.py` — live vs BT bar-data divergence investigator

**Issue:** #309 (parent #301). Reusable forensic tool — point it at tomorrow's
PMC F_BUG_EXTRA_TRADES findings (#357–#362) or any future execution-fidelity
divergence audit.

## What it does

Given a `(live_strategies.id, MT-business-date)` pair, the tool produces a
side-by-side diff of the bar data the **live executor** saw vs the bar data
the **backtester** used, plus EMA crossover and HTF-state divergence maps
with per-divergence classifications.

Output is a:

- Human-readable summary on stdout (default) with `[FAIL]` markers grep-able
  by the operator
- Machine-parsable JSON either to stdout (`--json`) or to a persisted file at
  `engine/reports/bar_drift/bar_drift_<sid>_<date>.json` (always written)

## Acceptance criteria coverage (ISC #1-8 from issue body)

| ISC | Status |
|-----|--------|
| 1. Bar fetch (1m + HTF) for both sides | covered — live from `live_bars`, BT from per-day parquet, with `ssh ralph-live cat` remote fallback |
| 2. Per-bar Close delta + timestamp alignment + bar count | covered |
| 3. EMA params from `winners.parameters` JSONB (not hardcoded) | covered — per-strategy-type adapter in `adapt_params()` |
| 4. Crossover map per side | covered — `detect_crossovers()` mirrors `trend_mtf.generate_signals` |
| 5. HTF state map at each crossover | covered — `htf_state_at()` + ffill onto crossover timestamps |
| 6. Classification per divergence | covered — 5 kinds (LIVE_ONLY_CROSSOVER / BT_ONLY_CROSSOVER / HTF_STATE_DIVERGENCE / BAR_DATA_DELTA / UNKNOWN) |
| 7. Output formats | covered — human default, `--json`, persisted file at predictable path |
| 8. CLI signature | covered — `--strategy-id`, `--date`, `--json`, `--out` |

## CLI

```bash
# Today, strategy 85
python3 engine/scripts/bar_drift_analyzer.py --strategy-id 85

# Specific date
python3 engine/scripts/bar_drift_analyzer.py --strategy-id 85 --date 2026-05-20

# JSON to stdout (in addition to persisted file)
python3 engine/scripts/bar_drift_analyzer.py --strategy-id 85 --date 2026-05-20 --json

# Custom output path
python3 engine/scripts/bar_drift_analyzer.py --strategy-id 85 --date 2026-05-20 \
    --out /tmp/sid85_drift.json

# Synthetic-fixture self-test (no DB, no parquet)
python3 engine/scripts/bar_drift_analyzer.py --self-test
```

## Exit codes

| Code | Meaning |
|------|---------|
| 0 | Ran successfully — divergence may or may not be present |
| 1 | Missing data on one or both sides (live_bars empty AND/OR parquet absent). Partial report still emitted. |
| 2 | Internal error (PG connect failure, params malformed, etc.) |

## Best-effort caveat (live bar persistence gap)

**`live_bars` captures what the IBKR feed PERSISTED, not necessarily what the
executor's in-memory `md_feed` buffer EVALUATED at signal-decision time.**

Per the 2026-05-21 follow-up comment on issue #309 (after PR #344 shipped):
the 2026-05-20 `trend_mtf` Strategy 85 run showed **88.4% EMA crossover
divergence** between `live_bars` and parquet despite **0% divergence between
signal logs and parquet** for the same day. That delta is consistent with
the executor reading from a different snapshot of the bar buffer than what
later gets written to `live_bars`.

**Implication for this tool:** divergences localized to crossover bars MAY be
explained by md_feed-vs-live_bars sampling drift, not real bar divergence.
A future `executor_bars` table (proposed in the #309 follow-up comment, not
yet shipped) would close that gap. Until then, treat `live_bars` as
"best-effort live reconstruction" — useful for quantifying daily-scale
drift, not necessarily a forensic source for individual signal decisions.

## Strategy-type coverage

The tool's per-strategy param adapter handles:

| strategy_type | EMA logic | HTF analysis | Bar diff |
|---------------|-----------|--------------|----------|
| `trend_mtf`   | yes (fast/slow) | yes (`htf_ema_period`, 15m) | yes |
| `trend`       | yes (fast/slow) | no — degrades to 1m-only | yes |
| `orb`         | no — bar-diff portion only | n/a | yes |
| `bb_squeeze` / `bb_fade` / `vwap_bands` / `rsi_bounce` / `mr` / `donchian` / `keltner` / `grid_scalp` / `micro_scalp` / `session_mom` / `stoch_pop` / `va` | no — bar-diff portion only | n/a | yes |

Adding a new strategy type: extend `adapt_params()` with the canonical EMA
parameter mapping.

## Related tools

- `scripts/diff_live_vs_bt_bars.py` — original bar OHLCV diff (this tool generalizes it)
- `scripts/diff_ema_inputs.py` — EMA-input divergence for `trend_mtf` specifically (this tool generalizes that too, adds classification)
- `scripts/post_market_check.py` (referenced in PMC skill) — daily audit that flags divergences which feed into this tool's investigation queue

## Self-test

The `--self-test` flag injects a synthetic 120-bar fixture where the "live"
series has a 40-bar 25-point dip that the "BT" series doesn't have. The
analyzer must report:

- ≥1 `BAR_DATA_DELTA` divergence from the dip
- ≥1 `LIVE_ONLY_CROSSOVER` divergence from the EMA crossover the dip creates

Run before any refactor:

```bash
python3 engine/scripts/bar_drift_analyzer.py --self-test
```

Exit 0 = analyzer correctly reports the synthetic divergences.
