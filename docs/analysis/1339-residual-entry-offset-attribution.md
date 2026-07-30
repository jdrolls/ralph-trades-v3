# #1339 — Residual bimodal entry offset: attribution

**Verdict: case (b) — genuinely late executions, correctly paired. NOT mispairs.**

Evidence collected 2026-07-29 against ralph-live, read-only. Probe scripts:
`scripts/diagnostics/probe_1339*.py`.

---

## Dataset

The issue's `n=42` sample was too small to separate the modes (it is the same
directional-sample trap #1323 documented). This attribution uses the fleet
`--dump-pairs` artifact from the #1323 flip verification instead:

| Artifact | What it is |
|---|---|
| `/tmp/ev_pairs_1323_after.log` | `execution_verify --historical-rescore --dump-pairs --dry-run --cross-seat-fills --window-days 30`, htf entry-index fix **ON** — 8,898 scored pairs / 397 seats |
| `live_orders` | every filled order's `created_at` (submit) and `filled_at` |
| `journalctl -u ralph-live.service --since -30d` | 4,985 `signal_emit` lines carrying `bar_time` + `bars_ago` |

`RALPH_HTF_ENTRY_INDEX_FIX` is no longer pinned in `engine/.env` on either box, so
`htf_entry_index_fix` runs at its `default=True` (`engine/src/config.py:152`). The fix
is live.

## Offset expressed in ENTRY-BAR units

Raw `dt_s` is not comparable across seats — a 15m seat's "one bar" is 900s. Normalising
by the seat's entry-bar period (`_expected_entry_lag_secs`' own rule: `trend_mtf` enters
on its finest tf, 1m; everything else on `base_timeframe`) collapses the whole fleet onto
one axis:

| band | n | share |
|---|---|---|
| `< -0.25` bars | 249 | 2.8% |
| `[-0.25, 0.25)` **on time** | 6567 | 73.8% |
| `[0.25, 0.75)` | 1258 | 14.1% |
| `[0.75, 1.25)` **Mode 2 / one bar late** | 573 | **6.4%** |
| `>= 1.25` | 251 | 2.8% |

Mode 2 is real and fleet-wide, not a 7-seat artifact. It exists at every timeframe
(1m 9.7%, 5m 6.4%, 15m 5.6%) and concentrates by instrument (ES 10.3%, MCL 9.2%,
SI 9.0% vs CL 1.3%, ZB 0.0%) and by strategy (`trend_mtf` 10.5%, `orb` 6.6% vs
`donchian` 3.1%, `bb_fade` 0.0%). Per the issue's own heuristic, that concentration
points at (b).

## Test 1 — where does the lateness live: submit, or fill?

Joining every scored pair to the `live_orders` row whose `filled_at` matches its live
open (within 3s; 8342 of 8898 resolved):

| band | n | median(submit − bt) | median(fill − submit) | median(dt_s) |
|---|---|---|---|---|
| on time | 6217 | **14.1s** | 1.05s | 15.4s |
| `[0.25,0.75)` | 1156 | 30.5s | 1.05s | 31.3s |
| **Mode 2** | 513 | **269.6s** | **0.95s** | 271.7s |
| `>= 1.25` | 235 | 136.0s | 0.68s | 134.6s |

Broker/copier round-trip is ~1 second in **every** band. The whole Mode-2 offset is
already present at ORDER SUBMIT. That is the issue's decisive test outcome **#3**:
*"if submit is itself a bar late → executor dispatch bug (real slippage, executor-side)"*.
Branch #2 (broker-side latency) is refuted by the 0.95s fill latency.

## Test 2 — did the executor and the backtest signal on the SAME bar?

This is the (a)-vs-(b) discriminator. Both sides' signal bar is recoverable:

* the backtest resamples HTF buckets with `label="right"` (`engine/src/data/loader.py:296`),
  so post-#1323 its entry stamp **is** the bucket's right edge;
* the live executor resamples with pandas defaults — `df.resample(offset).agg(...)`
  (`engine/src/live/executor.py:2822`), i.e. `label="left"` — so the `bar_time` it logs
  in `signal_emit` is the bucket's **left** edge.

Comparable quantity: `signal_bar_right_edge = bar_time + bar_period`. Chaining
pair → order → `signal_emit` (2,948 of 8,898 pairs resolve; the journal only reaches
back 30d while the pairs span 90d):

| band | n | offset 0 (same bar) | offset +1 bar |
|---|---|---|---|
| on time | 2349 | **99.5%** | 0% |
| `[0.25,0.75)` | 273 | 98.9% | 1.1% |
| **Mode 2** | 162 | **82.7%** | 17.3% |
| `>= 1.25` | 94 | 87.2% | 5.3% |

**82.7% of Mode-2 pairs have `signal_bar_right_edge − bt_t = 0.0s` exactly** — the
executor and the backtest agree, to the second, on which bar produced the signal. The
executor simply acted on it a bar later (`bars_ago=1`). The pair is correct; the trade
was late. Representative rows:

```
seat=255 sess=2026-07-24 per=300 dt_s=+314.5 bars_ago=1 sig_bar_right-bt_t=+0.0s  submit-bt=+313.2s fill-submit=1.24s
seat=253 sess=2026-07-06 per=900 dt_s=+857.3 bars_ago=1 sig_bar_right-bt_t=+0.0s  submit-bt=+855.5s fill-submit=1.80s
```

The 17.3% remainder emitted a *fresh* signal (`bars_ago=0`) on the bucket one after the
backtest's:

```
seat=255 sess=2026-07-27 per=300 dt_s=+286.8 bars_ago=0 sig_bar_right-bt_t=+300.0s submit-bt=+285.6s fill-submit=1.20s
seat=253 sess=2026-07-08 per=900 dt_s=+850.9 bars_ago=0 sig_bar_right-bt_t=+900.0s submit-bt=+850.2s fill-submit=0.64s
```

Those are still real divergences (live signalled where the backtest did not), and they
are still correctly paired: only **3.1%** of Mode-2 live fills have *any* nearer
same-direction backtest entry available, so there is no better counterpart for the
pairing to have chosen. Rejecting them would move a real divergence from `T2` into
`unmatched_live` — visible problem into silent one.

## Test 3 — executor lateness measured without the pairing at all

`signal_emit` alone (3,214 lines / 14d) gives `emit_time − bar_time` with no reference
to `execution_verify`:

```
p10=1.003  p50=1.083  p75=1.373  p90=2.100  p95=2.977  max=28.650   (entry-bar units)
bars_ago=0  n=2773  median=1.050 bars
bars_ago=1  n=282   median=2.177 bars
bars_ago=2  n=76    median=3.300 bars
```

The constant `+1` offset is the left-edge label convention (a bucket opening at `t` is
only knowable at `t + period`), and `median(lateness) = bars_ago + 1.05` is exact. So
`bars_ago` is a faithful, self-reported count of whole bars of executor lateness, and it
is enriched **3.4×** in Mode 2 (37.2% vs 11.0% on time).

## Measured physical latency

Restricting to pairs that are provably on time — same signal bar **and** `bars_ago=0`
(n=2694):

| entry bar | n | p50 | p90 | p95 | p99 |
|---|---|---|---|---|---|
| 60s | 538 | 11.3s | — | 51.8s | 59.5s |
| 300s | 1067 | 8.8s | — | 110.4s | 192.6s |
| 900s | 1089 | 10.4s | — | 162.2s | 630.6s |
| all | 2694 | **9.6s** | 60.8s | 111.6s | 234.9s |

**The median is flat at ~10s across a 15× range of bar periods.** Physical latency is
not bar-proportional — which is the premise `_expected_entry_lag_secs` gets wrong
(it returns the entry bar period, 300s/900s). Its tail *is* bar-proportional, because a
coarse bucket can complete late, but its centre is not.

## Consequence for the `_lag` clamp — and one refuted issue-body claim

`accumulate_window` clamps the lag-price-move credit to
`expected_lag_secs + timing_tol_secs` — 480s for a 5m seat, 1080s for a 15m one. A Mode-2
pair would therefore receive price-move credit for a whole extra bar of drift: the
reference price advanced to where the market actually was when the late fill happened, so
the gate would see ~0 slippage on a trade that was a full bar late.

**But that clamp is currently INERT, fleet-wide.** The issue body asserts "the `_lag`
clamp then converts their offset into apparent price drift" as a live mechanism. It is
not one today:

* `_lag_adjust_active` requires `_backtest_entry_semantic(...) == BT_ENTRY_SIGNAL_CLOSE`
  whenever #1323's `htf_entry_index_fix` path is on (`execution_verify.py:1012`);
* `_backtest_entry_semantic` returns `BT_ENTRY_NEXT_BAR_OPEN` unconditionally
  (`execution_verify.py:367`) — `vectorized.py` has no signal-close fill path;
* so `_lag_adjust_active` is False for every seat, and the whole
  `if _lag_adjust_active:` block — including the `_lag` clamp — never executes.

Confirmed on the artifact: `entry_model_selected` is `"raw"` for **416 of 416** scored
seats in `/tmp/ev_hist_1323_after.jsonl`; zero `"lag_adjusted"`. #1323 step 3 (PR #1332)
disabled the entry lag-adjustment fleet-wide as a side effect.

Two consequences:

1. **A Mode-2 pair's drift already lands in the fill delta as raw slippage today.** The
   "never clamped into a price delta" acceptance criterion is satisfied by the current
   `raw` model; the clamp hardening below keeps it satisfied if the lag model is ever
   re-enabled, and must land *before* `_expected_entry_lag_secs` is retuned.
2. **The live masking mechanism is the tier classifier, not the clamp.**
   `classify_trade_tier` scores `timing_ok` as
   `_lag_interval_distance(dt, expected_lag=300) <= 180`, and `_lag_interval_distance` is
   flat 0 across the whole `[0, expected_lag]` plateau — so a +270s one-bar-late entry
   reads as perfectly on time and still classifies **T1**. Nothing counts it, nothing
   names it. That is the real gap, and it is what the `late_entry_*` diagnostics added
   here close.

Tightening the tier window is deliberately NOT done here: it would move ~6.4% of fleet
pairs T1→T2 and is the `_expected_entry_lag_secs` correction the issue scopes to #1323
step 2 ("only then").

## What this unblocks

* Mode 2 is **(b)**. Pairing must keep matching them (they stay visible); scoring must
  stop absorbing them.
* `_expected_entry_lag_secs`' bar-period return is now measured wrong at the centre
  (~10s, not 300/900s) — the #1323 step-2 correction is unblocked. It must be split from
  the **pairing** window, which has to stay bar-wide or late executions vanish into
  `unmatched_live`.
* `post_market_audit._lag_interval_distance` (L568) carries the same `KEEP IN SYNC`
  contract and moves with it.
