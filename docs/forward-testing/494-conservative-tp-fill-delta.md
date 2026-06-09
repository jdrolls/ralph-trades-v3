# #494 — Conservative-TP fill: change + validated-set delta (PRD §10 risk S8)

## What changed

The shared `VectorizedBacktester` (`engine/src/backtest/vectorized.py`) applied adverse
volatility slippage to **entries** (`:193/:201`), **stop exits** (`:225/:251`), and
**session/data-end exits** (`:240/:266/:304/:308`), but filled **take-profit exits at the
exact target with no slippage**. So the pessimistic-tier "conservative fill" was worst-case
only on the losing side — winners filled optimistically, making `edge_validate`'s OOS
expectancy a mild **over-estimate** of the true conservative edge. The TP fill is now
flag-gated at `:232/:234` (long) and `:258/:260` (short), with the legacy
`VectorizedBacktesterLegacy` mirrored at `:690/:692` and `:716/:718`.

The fix adds a `conservative_tp_fill` instrument-config flag, threaded into both the primary
numba engine (`run_backtest_numba`) and the legacy debug engine (`VectorizedBacktesterLegacy`):

| Side | Optimistic (flag OFF, default) | Adverse (flag ON) |
|------|-------------------------------|-------------------|
| Long TP  | `exit = target` | `exit = target × (1 − eta·vol)` |
| Short TP | `exit = target` | `exit = target × (1 + eta·vol)` |

**Default is OFF** — every existing caller (weekly refresh, discovery, `execution_verify`,
`revalidate_winners`) constructs the config without the key, so `dict.get("conservative_tp_fill",
False)` keeps them **byte-identical** (no global re-pricing; PRD §5.3 / §9.4). Only
`scripts/edge_validate.py` opts in: `_get_instrument_config(...)` and `run_full_backtest(...)`
take a `conservative_tp_fill` param (default `False`), and `compute_winner_verdict` passes
`True` by default. `--tp-optimistic-fill` (with `--dry-run`) reverts to the legacy fill so the
churn below is reproducible.

### Per-trade magnitude (exact, from the unit tests)

With `eta = 0.10`, `vol = 0.01` → `impact = 0.001`. A long TP at `target = 110.1`:
- optimistic exit `= 110.1`
- adverse exit `= 110.1 × (1 − 0.001) = 109.99001`

i.e. the winner gives back `target × impact = 110.1 × 0.001 = 0.110 pts` per TP exit
(`0.110 × point_value` in dollars). Exit/profit are strictly lower; SL / session / data-end
exits and MAE are untouched (asserted in `engine/tests/test_conservative_tp_fill.py`).

## Validated-set delta (measured 2026-06-09, dry-run, isolated copy)

**Sample:** `--limit 80` (the 80 highest `apex_potential_score` discovered winners, the order
`_load_winners` returns) plus 6 of the oldest-discovery winners (`discovery_data_end`
2026-01-29). Both modes, `--dry-run` (zero DB writes). Cohort = 15,983 discovered winners.

| Mode | edge_validated | edge_rejected | discovered/defer | churn vs other mode |
|------|---------------|---------------|------------------|---------------------|
| adverse-TP (new default) | 0 | 0 | 80 | — |
| TP-optimistic (legacy)   | 0 | 0 | 80 | **0 winners flip** |

**Finding: zero validated-set churn on the currently-reachable cohort.** No discovered winner
in the sample reaches a *terminal* verdict (`edge_validated`/`edge_rejected`) under **either**
fill mode — every one DEFERs on insufficient OOS trades (`n < 20`). The TP-fill direction only
moves a verdict when a winner crosses the ≥20-OOS-trade threshold, so until the scorer soak
accumulates terminal verdicts, the change has **no churn**. This matches the FT-pipeline state
(only a handful of terminal verdicts accumulated so far).

**Caveat (sample is not the full cohort):** the isolated run resolved backtest data from a
parquet cache ending **2026-01-22**, before the oldest winners' 2026-01-29 boundaries, so those
winners produced 0 OOS trades by data limitation, not by edge. A definitive full-cohort delta
requires a double re-score of all 15,983 winners against **fresh** NT data — a multi-hour batch,
deferred. The reproducible command:

```bash
cd ~/live/ralph-trades-v3/engine
python ../scripts/edge_validate.py --dry-run                       > /tmp/ev_adverse.txt
python ../scripts/edge_validate.py --dry-run --tp-optimistic-fill  > /tmp/ev_optimistic.txt
# diff the per-winner "-> <verdict>" lines; winners that flip edge_validated→edge_rejected
# are the churn. Expected direction: adverse-TP can only DROP a marginal winner out of
# edge_validated (never the reverse), since it lowers OOS expectancy.
```

## Follow-up

Read the full-cohort churn (above command, fresh data) **before** the #490 / #524 edge-gate
cutover adopts adverse-TP as the broader default. This PR makes only `edge_validate` opt in;
the shared engine default stays optimistic, so no other consumer is re-priced.
