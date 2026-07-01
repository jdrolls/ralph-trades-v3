# CrossTrade order-format A/B on detection lag (issue #660, AC-4)

**Parent:** #654 (event-driven fill detection). PR #659 shipped the dual-path fill detector and
its `fast_poll_entry_fill_detected` telemetry (`detect_lag_s`, `detect_method=db|ct_rest`).

AC-4 asks: does the CrossTrade bracket-order **format** (single atomic webhook vs sequential
entry+bracket calls) change `detect_lag_s` (placed_at → first NT fill seen)? Compare the
distributions; A/B the two formats on a sim seat if the difference is material.

## TL;DR — the order-format A/B is blocked; here is the baseline + a ready harness

The order-format comparison **cannot be run from existing data** — there is only ONE CrossTrade
order format in production (the atomic `crosstrade.trading.place_bracket` webhook), and the
telemetry carries no `order_format=` tag, so there is no second distribution to compare. This
PR ships the measurement + A/B harness, characterizes the current single-format baseline, and
documents the prerequisite to actually run the order-format A/B.

## What's measurable today

`detect_lag_s` lives **only in the `ralph-live` journal** (not the DB). Fetch + analyze:

```bash
ssh ralph-live "journalctl -u ralph-live --no-pager --since '14 days ago' \
          | grep fast_poll_entry_fill_detected" > detect_lag.log
python3 engine/scripts/analyze_detect_lag.py detect_lag.log                       # baseline + order_format gate
python3 engine/scripts/analyze_detect_lag.py detect_lag.log --compare-by detect_method   # db vs ct_rest A/B
```

The tool reports the `detect_lag_s` distribution (overall + by `detect_method` + by instrument)
and runs a real two-sample **Mann-Whitney U** test (tie-corrected normal approximation,
continuity correction, stdlib only) across the `--compare-by` dimension. A difference is called
**material** only when it is both statistically significant (p<0.05) AND practically significant
(`|median delta| ≥ --material-threshold`, default 0.25 s). For `order_format` (one group today)
it prints a GATE notice instead of a fabricated result.

### Baseline (ralph-live journal, 14 days to 2026-06-21 — 1535 samples)

| group | n | p50 | p90 | p99 | max |
|-------|---|-----|-----|-----|-----|
| overall | 1535 | 2.59 s | 10.26 s | 27.20 s | 84.60 s |
| detect_method=db | 249 | 0.85 s | 1.83 s | 6.36 s | 9.62 s |
| detect_method=ct_rest | 236 | 3.60 s | 9.54 s | 13.87 s | 14.61 s |
| (no detect_method — pre-#659) | 1050 | 3.30 s | 12.35 s | 43.35 s | 84.60 s |

Bonus finding (exercising the A/B engine on the dimension that *does* exist): the event-driven
**`db` path is materially faster than `ct_rest`** — median delta +2.75 s, Mann-Whitney
U=2751, z=17.3, p<0.0001, MATERIAL. This corroborates PR #659's design intent (#654 AC-3).

## To actually run the order-format A/B (prerequisite — follow-up)

1. Implement a **sequential order format** in `engine/src/crosstrade/trading.py` (entry order,
   then a separate bracket call) alongside the existing atomic `place_bracket`.
2. **Tag** the `fast_poll_entry_fill_detected` log line with `order_format=atomic|sequential`.
3. Run both formats on a sim seat, then:
   `python3 engine/scripts/analyze_detect_lag.py detect_lag.log --compare-by order_format`
   — the harness already does the distribution comparison + materiality verdict.

Persisting `detect_lag_s` (+ `order_format`) to the DB would also enable ongoing/historical
distribution analysis without journal scraping. Both are out of scope for a "compare existing
data" issue and warrant a separate follow-up.
