# #1376 — the L3 fleet match rate measures a population the per-seat scorer already refused to judge

**Date:** 2026-08-01
**Artifact:** `scripts/execution_verify.py --live-monitor --dry-run --dump-pairs`, run on **ralph-live** against prod at `7be8929`
**Verdict:** the issue's headline mechanism (*systematic favorable entry-fill drift*) is **REFUTED**. The fleet SLA breach is a **denominator-population defect** in the aggregate metric.

---

## 1. What the fleet match rate actually measures

```python
fleet_match_rate = sum(matched) / sum(matched + unmatched_bt)
```

`unmatched_bt` is a **backtest signal the live seat never traded**. The scorer's own constant block says so (issue #507, `execution_verify.py` ~line 98):

> A backtest signal the live seat never traded (`unmatched_bt`) is a **COVERAGE GAP, not an execution divergence**.

So the fleet "match rate" is a *backtest-coverage* number. It carries no fill-fidelity information whatsoever. Entry-fill drift cannot move it in either direction.

## 2. The measured contamination

19 live seats, 2026-08-01:

| population | seats | matched | unmatched_bt | rate |
|---|---|---|---|---|
| **all seats** (current code) | 19 | 120 | 395 | **0.233** — breaches the 0.50 SLA |
| **verdict-scored seats only** | 10 | 100 | 20 | **0.833** — passes comfortably |
| deferred (`verifying`) seats | 9 | 20 | 375 | — |

Three seats carry it almost single-handedly:

| seat | status | matched | unmatched_bt |
|---|---|---|---|
| 462 | `verifying` | 0 | **206** |
| 784 | `verifying` | 0 | **76** |
| 757 | `verifying` | 0 | **72** |

**354 of the 395 denominator (90%) comes from three seats the monitor itself declared unscorable** — `defer: matched trades 0 below minimum 10 within 90d staleness window`.

### Why a deferred seat's denominator is unbounded

`unmatched_bt` is normally clipped to the seat's evidence span (`session_date >= span_start_date`, #589). But `span_start_date` is derived from the sessions holding a **selected pair**:

```python
span_start_date = min(selected_session_dates) if selected_session_dates else None
```

A seat with `matched=0` has no selected pair → `span_start_date is None` → the `None` branch (~line 1305) adds **every** session's `unmatched_bt` across the whole 90-day load window. A seat that has never traded therefore donates its entire 90-day backtest signal population to the fleet denominator and nothing to the numerator.

A seat that is not executing is a **liveness** problem (already covered by the `verifying`/unmonitorable counter and #1278's winner-freshness watchdog). Charging it against a *fidelity* SLA is a category error, and it is the whole of the observed 0.11–0.18 collapse: the rate tracks how many freshly-enrolled non-trading seats happen to be in the fleet that night, which is exactly why it swings 0.11 → 0.31 → 0.18 day to day with no corresponding change in fill quality.

## 3. Why "systematic favorable entry drift" is refuted

120 scored pairs across the live fleet, signed adverse-oriented basis-corrected entry delta (`d_e_gate`, ticks — positive = adverse):

```
n=120  median=0.0000  mean=+4.31  p25=-3.09  p75=+7.51  min=-98.12  max=+138.10
favorable (< -0.5t): 41    adverse (> +0.5t): 41    flat: 38
```

**The distribution is centered on exactly zero and split 41/41.** There is no directional bias in the fleet's entry fills.

The demote history says the same thing once you read all of it rather than the favorable subset the issue quoted — `l3_fidelity_events` median-gate fires since 2026-07-20:

| direction | seats |
|---|---|
| favorable (negative median) | 596 (−10.36), 407 (−19.00), 505 (−27.28), 503 (−49.91), 561 (−8.06 exit) |
| adverse (positive median) | 256 (+9.02), 449 (+8.63), 473 (+9.56) |

5 favorable / 3 adverse is a coin flip, not a systematic drift.

**What is real is the dispersion.** The interquartile range is ~10.6 ticks and the tails run to ±100+ ticks, while the median gate is ±8 ticks over a sample of `min_matched = 10` pairs. The standard error of a 10-sample median drawn from that distribution is comfortably larger than the band, so the per-seat median gate trips on sampling noise and lands on whichever side the draw fell. That is the same small-N sensitivity #1178 already recognised and fixed **for the p95 tail guard** (`DEFAULT_FILL_DELTA_TAIL_MIN_MATCHED = 20`); the median gate carries no equivalent floor.

That is a real, separate finding — but it is a **per-seat gate calibration** question on money-path code, it requires a labeled corpus to set a defensible threshold (the discipline #1197/#1248 were burned by inventing one without), and #1377 has already made `demote_live_strategy` structurally unable to remove a money seat, so the acute harm is contained. It is out of scope here and is filed separately rather than tuned on one day's sample.

## 4. The entry-model discrepancy (acceptance criterion 3)

Already resolved. Issue **#1359** (PR **#1364**, merged 2026-07-30, live on both boxes at `7be8929`) removed the lag-adjusted entry model outright — `engine/src/backtest/vectorized.py` has exactly one fill behaviour, `opens[i + entry_offset]`, the next bar's open:

```python
BT_ENTRY_NEXT_BAR_OPEN = "next_bar_open"

def _backtest_entry_semantic(strategy_type_id, params) -> str:
    ...
    return BT_ENTRY_NEXT_BAR_OPEN
```

The `entry=lag_adjusted` verdicts quoted in the issue body predate that deploy. `test_backtest_entry_semantic_is_next_bar_open_only` pins it so the removed model cannot be resurrected from git.

## 5. The fix

Score the fleet match rate over the population the SLA claims to describe — seats that produced an actual fidelity verdict (`execution_verified` / `exec_failed` / `quarantined`) — and exclude deferred ones, naming the excluded population in the breach reason so the liveness signal is not lost.

**Fail-closed guard:** narrowing a population creates an empty-input-set fail-open. If *every* seat defers, the verdict-scored population is empty, `fleet_match_rate` is `None`, and the SLA branch would silently do nothing at the exact moment the fleet produced no fidelity evidence at all. That case now audits an explicit `UNMEASURABLE` `sla_breach` instead of passing in silence — and deliberately does **not** tighten the L2 multiplier, because there is no measured rate to act on.

### Blast radius of the bug being fixed

`ft_pipeline_config.l2_gate_tighten_multiplier` is at **1.1 — its hard cap**. Every fleet SLA breach raised it 2%, and it has been pinned at maximum tightness by a metric that was measuring non-trading seats. That throttles every future bench graduation candidate. Restoring the metric to 0.833 stops the ratchet; the multiplier itself is left alone here (winding it back is an operator decision on separate evidence).
