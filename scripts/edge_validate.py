#!/usr/bin/env python3
"""
Edge-Validated Engine — OOS backtest re-score (issue #486, PRD §8.1)

The edge-robustness gate of the Forward-Test → Evidence-Based Verification Pipeline.
Re-scores a discovered winner in BACKTEST on out-of-sample data that arrived strictly
AFTER its discovery boundary (`winners.discovery_data_end`); passes (`edge_validated`)
only if the edge demonstrably generalizes — the OOS expectancy confidence interval
excludes zero AND stays within a bound of the discovery-time expectancy, over ≥N OOS
trades, scored with a worst-case (conservative) fill.

Properties (PRD §8.1):
  * Per-WINNER, backtest-only — NO sim seat consumed (fan out freely across all winners).
  * Conservative fill: pessimistic slippage tier (worst-case spread/slippage).
  * Fail-SAFE: a missing / uncomputable / non-finite / NaT mark, a backtest error, a
    NULL discovery boundary, or a split/CI exception DEFERS (stays 'discovered') — it
    never passes on bad data.
  * Writes per-winner `winners.edge_status` + OOS metrics through a scoped, single-row
    UPDATE (WHERE id=:wid). There is NO trigger on `winners`; the guarded
    promote_live_strategy() function gates per-SEAT live promotion, not per-winner edge.

Verdict polarity:
  * edge_validated  — ≥N OOS trades, CI lower bound > 0, AND OOS expectancy within a bound
                      of a POSITIVE discovery-time expectancy.
  * edge_rejected   — ≥N OOS trades, clean marks, but CI includes zero, OR the discovery
                      baseline was non-positive (overfit signature), OR OOS below the bound.
  * discovered (DEFER) — sub-N OOS trades, OR any missing/uncomputable/NaT/non-finite mark,
                          OR an uncomputable discovery baseline (re-scores later; edge_status
                          is non-terminal).

CONSERVATIVE-TP FILL (PRD §10 risk S8 — issue #494, FIXED behind a flag): the shared
`VectorizedBacktester` historically applied adverse slippage to entries / stop exits /
session exits but filled take-profit exits at the exact target (no slippage), making the
"conservative fill" worst-case on the losing side but mildly optimistic on TP exits → a
slight OVER-estimate of the true conservative edge. edge_validate now opts into a symmetric
worst-case fill via the `conservative_tp_fill` instrument-config flag (long TP fills at
target*(1 - eta*vol), short at target*(1 + eta*vol)). The flag defaults OFF in the shared
engine, so every OTHER backtest consumer (weekly refresh, execution_verify, discovery) is
unchanged — no global re-pricing (PRD §5.3 / §9.4). Pass `--tp-optimistic-fill` (with
`--dry-run`) to reproduce the legacy TP-optimistic verdicts for delta measurement. Using
the pessimistic tier (η=0.10) remains strictly more conservative than the weekly refresh's
standard tier (η=0.05).

CAUSALITY ASSUMPTION: OOS trades are produced by running the strategy over full history and
splitting by entry time (same data contract as scripts/refresh_winner_scores.py). This is
correct ONLY if every strategy's signal generation is causal (no centered windows, future-bar
labels, or full-frame normalization). That property is inherited from the existing strategies
and the proven template — it is not re-established here.

NOTE — only stdlib is imported at module top. pandas / numpy / sqlalchemy / src.* are
imported LAZILY inside the functions that need them so the pure decision/CI logic
(`decide_edge_verdict`, `compute_expectancy_ci`) is importable and unit-testable without
the engine venv (and immune to sibling-test sys.modules pollution).

Usage:
    cd ~/live/ralph-trades-v3/engine
    python ../scripts/edge_validate.py                       # all discovered winners
    python ../scripts/edge_validate.py --winner-id <uuid>    # single winner
    python ../scripts/edge_validate.py --strategy-id 243     # winner behind a live strategy id
    python ../scripts/edge_validate.py --limit 20 --dry-run  # compute, do NOT write
    python ../scripts/edge_validate.py --min-oos-trades 30 --expectancy-bound-frac 0.5
"""

import sys
import os
import argparse
import math
import random
import multiprocessing
from concurrent.futures import ProcessPoolExecutor, as_completed
from concurrent.futures.process import BrokenProcessPool
from datetime import datetime
from functools import partial
from typing import Optional

# Worker-pool start method = "fork" by design: the parent pre-loads each
# instrument's 1m bars ONCE into DataLoader._global_cache (a class-level dict)
# and then forks, so workers inherit the populated cache copy-on-write and get
# cache hits instead of concurrently loading the same parquets. Fork safety:
# main() closes all DB sessions, disposes the SQLAlchemy pool, and does no
# threaded work before forking, so no held lock / open fd is inherited.
# Module-level so the determinism test can pin it.
_MP_START_METHOD = "fork"

# Conservative fill = the worst-case slippage tier. Kept as a literal fallback so the
# decision/CI path never needs src.config (which would drag the engine venv into tests).
# Cross-checked against engine/src/config.py SLIPPAGE_TIERS["pessimistic"] = 0.10 at write time.
CONSERVATIVE_SLIPPAGE_ETA_FALLBACK = 0.10

# Defaults (tunables — PRD §13). Overridable on the CLI.
DEFAULT_MIN_OOS_TRADES = 20          # floor ~20–30 (PRD §8.1)
DEFAULT_CI_CONFIDENCE = 0.95
DEFAULT_CI_BOOTSTRAP = 2000
DEFAULT_EXPECTANCY_BOUND_FRAC = 0.5  # OOS expectancy must be ≥ frac × discovery expectancy
DEFAULT_CI_SEED = 486                # deterministic bootstrap (reproducible verdicts)
HARD_MIN_OOS_TRADES = 2              # never validate on fewer than this, regardless of CLI

# A mass run where >this fraction of winners DEFER due to ERROR/uncomputable marks (not
# benign "no OOS data yet") signals a systemic break (config/loader/data) → loud alarm.
ERROR_DEFER_ALARM_FRACTION = 0.25

# ── #1472 Change A: regime-anomaly DEFER (epic #1469) ────────────────────────
# L1 verdicts are calendar-stamped: every winner scored in a window shares that window's
# regime, so a hostile month rejects entire discovery cohorts regardless of strategy
# quality (#1469: 35.0% → 98.3% rejection cliff between adjacent cohorts). When the OOS
# window's regime is anomalous relative to the winner's own discovery period, the verdict
# is a property of the calendar, not of the strategy — so it WAITS (non-terminal DEFER,
# re-scored as the window grows) rather than minting a terminal verdict.
#
# DATA SOURCE — the issue body named `regimes`/`regime_history`; that is REFUTED against
# the live DB (2026-08-06: `regime_history` has 0 rows, `regimes` holds 4 static
# classification definitions with no per-date series). The regime features are therefore
# derived from the SAME 1m bar frame the verdict itself is computed on — strictly
# in-house, no new producer dependency, and guaranteed to cover exactly the windows being
# compared. See engine/src/data/loader.py (Open/High/Low/Close/Volume, DatetimeIndex).
#
# THRESHOLDS ARE DELIBERATELY CONSERVATIVE — this gate must fire on genuinely hostile
# windows only. Widening it starves the funnel further (the #1469 complaint); narrowing
# it re-admits calendar-stamped verdicts.
#
# CALIBRATION (measured, not assumed — 377 live winners with usable windows, sampled from
# the top-apex 400, ralph-discovery 2026-08-06):
#     vol percentile of the OOS median:  min 30.0  p50 51.7  max 80.8   → 0 outside [p5,p95]
#     eff percentile of the OOS median:  min  6.7  p50 23.2  max 51.7   → 0 outside [p5,p95]
# So the gate is QUIET on the current population (0 false fires) while remaining REACHABLE
# — the most extreme live window sits 1.7 points from the p5 bound, so a genuinely hostile
# month trips it. A gate that can never fire would be worse than no gate; a gate that fires
# on the normal population would starve the funnel. Re-measure with the probe in the PR
# body if these bounds are ever retuned.
REGIME_MIN_DAYS = 5                    # distinct bar-days required on EACH side to compare
REGIME_MIN_BARS_PER_DAY = 30           # a day thinner than this is a holiday/stub, not a session
# The in-sample side is the bar-days IMMEDIATELY PRECEDING the discovery boundary, not all
# of history. Both features drift monotonically over a multi-year frame — measured on the
# live parquet cache (ralph-discovery, 2026-08-06), MGC's median normalized efficiency ran
# 6.24 (2025-H2) → 2.27 (2026-H1) → 0.97 (2026-H2) and MNQ's median daily range ran
# 0.00296 → 0.01493 → 0.02106 over the same spans. Scoring a ~47-day OOS window against a
# multi-year distribution therefore reads SECULAR DRIFT as a regime shift: it fired on
# 38 of 60 live winners, every one in the same direction. A recency-matched baseline is
# also the faithful reading of the issue ("the winner's DISCOVERY PERIOD"), which is the
# optimizer's training tail — not the entire history the parquet happens to hold.
REGIME_BASELINE_DAYS = 120             # ≈6 months of sessions; extended to match a longer OOS
REGIME_VOL_PCTL_LOW = 5.0              # OOS median daily range below baseline p5  → anomalous
REGIME_VOL_PCTL_HIGH = 95.0            # OOS median daily range above baseline p95 → anomalous
# Trend/chop uses the SAME statistic shape as vol — the percentile of the OOS MEDIAN inside
# the baseline distribution — deliberately. The first cut instead used "fraction of OOS days
# above the baseline median, vs a 0.5 null", which reads as conservative (|shift| > 0.35 ⇒
# <15% or >85% of days on one side) but is not: efficiency is strongly right-skewed, so a
# modest median shift flips most of the mass across it. Measured live on the same 60 winners
# (ralph-discovery, 2026-08-06) that statistic fired 35–38 times regardless of which feature
# fix was applied, always in one direction; the median-percentile statistic is robust to the
# skew and leaves normal windows alone.
REGIME_EFF_PCTL_LOW = 5.0              # OOS median efficiency below baseline p5  → anomalous
REGIME_EFF_PCTL_HIGH = 95.0            # OOS median efficiency above baseline p95 → anomalous
REGIME_ANOMALY_REASON = "oos_regime_anomalous"   # distinct, greppable defer reason

# ── #1472 Change B: cohort mass-rejection tripwire (epic #1469) ──────────────
# The #1469 evidence (98–99.8% rejection for three consecutive discovery cohorts) went
# unnoticed for weeks because no single run's shape was ever alarmed on. A run whose
# DECIDED verdicts are overwhelmingly rejections is a cohort-level event, not N independent
# strategy verdicts — page on it. Marker lines are prefixed so the wrapper captures the
# whole block with one grep; the token is distinct from the '🚨 WARNING' systemic-break
# marker so the two alerts never collide.
MASS_REJECTION_MIN_DECIDED = 100       # ignore small runs (a 3-winner run proves nothing)
MASS_REJECTION_FRACTION = 0.80         # >this share of DECIDED verdicts being rejections pages
MASS_REJECTION_MARKER = "🚨 MASS-REJECTION"


# ─────────────────────────────────────────────────────────────────────────────
# Pure logic — no heavy deps, fully unit-testable in isolation.
# ─────────────────────────────────────────────────────────────────────────────
def compute_expectancy_ci(
    profits,
    confidence: float = DEFAULT_CI_CONFIDENCE,
    n_boot: int = DEFAULT_CI_BOOTSTRAP,
    seed: int = DEFAULT_CI_SEED,
):
    """Percentile-bootstrap CI of the per-trade expectancy (mean profit).

    Returns (expectancy, ci_low, n). Returns (None, None, 0) when uncomputable so the
    caller fail-safes. A bootstrap (vs a t-interval) is robust to the heavy-tailed,
    skewed per-trade P&L distributions futures strategies produce.

    Fail-safe inputs: an empty list, or any non-finite (NaN/inf/None) value, yields
    (None, None, 0) — a missing/uncomputable mark must DEFER, never pass. A single trade
    yields (mean, None, 1): ci_low=None forces the fail-safe path in ANY caller, so the
    function is safe-by-construction rather than safe-by-caller-discipline.

    Production scale (~9,600 winners): a seeded numpy path is used when numpy is importable;
    a deterministic stdlib path is the fallback for minimal/test envs. Both are seeded and
    correctness-equivalent (a different RNG stream → a different but equally-valid bootstrap
    estimate); the tests assert determinism + sign, never an exact cross-path value.
    """
    if profits is None:
        return (None, None, 0)
    vals = list(profits)
    n = len(vals)
    if n == 0:
        return (None, None, 0)
    # Any non-finite mark poisons the whole sample → fail-safe (never pass on bad bars).
    for v in vals:
        if v is None or not math.isfinite(v):
            return (None, None, 0)

    mean = sum(vals) / n
    if n == 1:
        # A single trade cannot bound a CI → ci_low=None forces the caller to fail-safe.
        return (mean, None, 1)

    boot_list = None
    try:
        import numpy as np  # type: ignore
        arr = np.asarray(vals, dtype=np.float64)
        rng_np = np.random.default_rng(seed)
        # Chunk the (n_boot, n) index draw to bound memory for very high trade counts.
        chunk = max(1, min(n_boot, 2_000_000 // max(1, n)))
        boot_means = np.empty(n_boot, dtype=np.float64)
        done = 0
        while done < n_boot:
            take = min(chunk, n_boot - done)
            idx = rng_np.integers(0, n, size=(take, n))
            boot_means[done:done + take] = arr[idx].mean(axis=1)
            done += take
        boot_means.sort()
        boot_list = boot_means
    except Exception:
        # Correctness-equivalent stdlib fallback (slower, no numpy). NOT a degraded path —
        # it computes the same statistic, only with a different seeded stream.
        rng = random.Random(seed)
        boot_list = sorted(
            sum(vals[rng.randrange(n)] for _ in range(n)) / n for _ in range(n_boot)
        )

    alpha = (1.0 - confidence) / 2.0
    lo_idx = int(alpha * n_boot)
    if lo_idx >= n_boot:
        lo_idx = n_boot - 1
    ci_low = float(boot_list[lo_idx])
    return (mean, ci_low, n)


def decide_edge_verdict(
    oos_expectancy: Optional[float],
    oos_ci_low: Optional[float],
    oos_n: Optional[int],
    insample_expectancy: Optional[float],
    min_oos_trades: int,
    expectancy_bound_frac: float,
):
    """Pure edge verdict. Returns (edge_status, reason). Never raises.

    Gate order (falls through only on success):
      1. fail-safe   — any uncomputable/non-finite OOS metric → DEFER ('discovered').
      2. sub-N       — fewer than max(HARD_MIN, min_oos_trades) OOS trades → DEFER.
      3. CI>0        — CI lower bound must exclude zero → else 'edge_rejected'.
      4. baseline    — uncomputable discovery expectancy → DEFER; non-positive → 'edge_rejected'
                       (overfit signature: didn't work in-sample); positive → the bound gate.
      5. within-bound— OOS expectancy ≥ frac × discovery expectancy → else 'edge_rejected'.
      6. pass        → 'edge_validated'.
    """
    effective_min = max(HARD_MIN_OOS_TRADES, int(min_oos_trades))

    # 1. Fail-safe: uncomputable mark → DEFER, never pass.
    if oos_expectancy is None or oos_ci_low is None or oos_n is None:
        return ("discovered", "defer: OOS metrics uncomputable (missing/NaN mark) — fail-safe, never pass")
    if not (math.isfinite(oos_expectancy) and math.isfinite(oos_ci_low)):
        return ("discovered", "defer: non-finite OOS metric — fail-safe, never pass")

    # 2. Sub-N → DEFER (stay discovered; NOT rejected — more data may arrive).
    if oos_n < effective_min:
        return ("discovered", f"defer: {oos_n} OOS trades < min {effective_min}")

    # 3. CI must exclude zero (lower bound strictly positive).
    if oos_ci_low <= 0:
        return ("edge_rejected", f"reject: OOS expectancy CI includes zero (ci_low={oos_ci_low:.4f} <= 0)")

    # 4. Discovery-time baseline. An uncomputable baseline can't anchor the bound → DEFER.
    #    A non-positive baseline (lost/break-even money in-sample) but positive OOS is the
    #    signature of overfit-to-OOS / a data artifact, NOT generalization → REJECT.
    if insample_expectancy is None or not math.isfinite(insample_expectancy):
        return ("discovered", "defer: discovery-time (in-sample) expectancy uncomputable — fail-safe, never pass")
    if insample_expectancy <= 0:
        return ("edge_rejected",
                f"reject: non-positive discovery-time expectancy ({insample_expectancy:.4f}) — overfit signature")

    # 5. Within a bound of the (positive) discovery-time expectancy.
    floor = expectancy_bound_frac * insample_expectancy
    if oos_expectancy < floor:
        return ("edge_rejected",
                f"reject: OOS expectancy {oos_expectancy:.4f} < "
                f"{expectancy_bound_frac:.2f}×discovery {insample_expectancy:.4f} (floor {floor:.4f})")

    # 6. Edge generalizes.
    return ("edge_validated",
            f"validated: ci_low={oos_ci_low:.4f}>0, n={oos_n}, oos_exp={oos_expectancy:.4f}")


def _percentile_rank(sample, x: float) -> Optional[float]:
    """Percentile rank (0–100) of ``x`` within ``sample``. None if uncomputable.

    Midrank convention: ties contribute half-weight, so an x equal to every sample value
    scores 50.0 rather than 0 or 100 — a flat in-sample distribution must NOT read as an
    extreme.
    """
    vals = [float(v) for v in sample if v is not None and math.isfinite(float(v))]
    if not vals or x is None or not math.isfinite(float(x)):
        return None
    below = sum(1 for v in vals if v < x)
    equal = sum(1 for v in vals if v == x)
    return 100.0 * (below + 0.5 * equal) / len(vals)


def _median(vals):
    ordered = sorted(float(v) for v in vals)
    n = len(ordered)
    if n == 0:
        return None
    mid = n // 2
    return ordered[mid] if n % 2 else 0.5 * (ordered[mid - 1] + ordered[mid])


def decide_regime_anomaly(insample_vol, oos_vol, insample_eff, oos_eff):
    """Pure regime-anomaly verdict (#1472). Returns (is_anomalous, reason_or_None).

    Never raises; stdlib only (unit-testable without the engine venv).

    Two independent axes, either of which is sufficient — they catch different hostilities.
    Both use the SAME robust statistic: where the OOS window's MEDIAN day sits inside the
    recency-matched baseline distribution. Using the OOS *median* (not its max, and not a
    fraction-of-days count) keeps a single shock day from tripping the gate and is stable
    under the heavy right skew of both features.

      1. REALIZED-VOL DISTANCE. The typical OOS day being more violent than 95% (or calmer
         than 95%) of baseline days means the strategy is being scored on a market it never
         saw.
      2. TREND-VS-CHOP COMPOSITION. Same test on directional efficiency
         (|net move| / Σ|move| × √n_bars): an OOS window whose typical day is far more
         one-way — or far choppier — than the baseline is the regime shift a
         trend/mean-reversion strategy is most sensitive to.

    Callers must have already enforced REGIME_MIN_DAYS on both sides; an empty/uncomputable
    input here returns anomalous=True (fail-safe — never certify a window as normal on
    evidence we don't have).
    """
    if not insample_vol or not oos_vol or not insample_eff or not oos_eff:
        return (True, "regime features uncomputable (empty window) — fail-safe, never pass")

    for label, baseline, oos, lo, hi in (
        ("daily range", insample_vol, oos_vol, REGIME_VOL_PCTL_LOW, REGIME_VOL_PCTL_HIGH),
        ("directional efficiency", insample_eff, oos_eff, REGIME_EFF_PCTL_LOW, REGIME_EFF_PCTL_HIGH),
    ):
        pctl = _percentile_rank(baseline, _median(oos))
        if pctl is None:
            return (True, f"regime {label} percentile uncomputable — fail-safe, never pass")
        if pctl < lo or pctl > hi:
            return (True,
                    f"OOS median {label} sits at p{pctl:.1f} of the discovery-period "
                    f"distribution (outside [p{lo:.0f}, p{hi:.0f}])")

    return (False, None)


def split_regime_days(daily_regime, boundary, baseline_days: int = REGIME_BASELINE_DAYS):
    """Split per-day regime rows at the discovery boundary. Pure; stdlib only.

    ``daily_regime`` is the list of ``(day_iso, vol_pct, efficiency)`` triples produced by
    ``_daily_regime_rows``. Returns ``(insample_vol, oos_vol, insample_eff, oos_eff)``.

    BOUNDARY RULE MIRRORS ``split_oos_insample`` EXACTLY, including its midnight test —
    keeping the two splits identical is load-bearing, because a regime window that
    disagreed with the trade window would characterise a period the verdict was not
    computed on:
      * MIDNIGHT boundary (the shape a ``DATE::timestamp`` backfill produces) → the ENTIRE
        discovery-end calendar day is in-sample and OOS starts the next day.
      * SUB-DAY boundary (an actual instant) → ``split_oos_insample`` splits EXACTLY, so
        the boundary day's OOS portion is genuinely out-of-sample. A whole-day rule would
        mis-attribute that day. This is NOT a corner case: 27,794 of 27,813 non-archived
        winners carry a sub-day ``discovery_data_end`` (live probe, 2026-08-06), so the
        exact-split branch is the one virtually every winner takes.
    A per-DAY feature cannot be split mid-day, so a sub-day boundary assigns the boundary
    day to whichever side owns the majority of it — and, conservatively, drops it entirely
    when that would be arbitrary (see below). Dropping one day costs nothing: the baseline
    is ~120 days and REGIME_MIN_DAYS guards the OOS side.

    RECENCY-MATCHED BASELINE: the in-sample side is trimmed to the LAST
    ``max(baseline_days, len(oos))`` bar-days before the boundary. Both features drift
    monotonically over a multi-year frame (see REGIME_BASELINE_DAYS), so an all-history
    baseline turns secular drift into a permanent false "regime shift". Extending the
    baseline to at least the OOS length keeps a long OOS window from being judged against
    a shorter comparison period.
    """
    bound_txt = str(boundary)
    bound_day = bound_txt[:10]
    # Midnight iff there is no time component or it is exactly 00:00(:00).
    time_part = bound_txt[11:19] if len(bound_txt) > 10 else ""
    is_midnight = time_part in ("", "00:00", "00:00:00")

    ins, oos = [], []
    for day, vol, eff in daily_regime or []:
        day = str(day)[:10]
        if day > bound_day:
            oos.append((day, vol, eff))
        elif day < bound_day:
            ins.append((day, vol, eff))
        elif is_midnight:
            # Whole boundary day is in-sample — matches split_oos_insample's day rule.
            ins.append((day, vol, eff))
        # else: sub-day boundary — the boundary day straddles the split and cannot be
        # divided at day granularity, so it is dropped from BOTH sides rather than
        # attributed to one. Silently mis-assigning it is the failure mode this mirrors
        # away from; losing one day of a 120-day baseline is immaterial.

    ins.sort(key=lambda r: r[0])
    window = max(int(baseline_days), len(oos)) if baseline_days else len(ins)
    if window > 0:
        ins = ins[-window:]

    return ([r[1] for r in ins], [r[1] for r in oos],
            [r[2] for r in ins], [r[2] for r in oos])


def evaluate_regime_anomaly(daily_regime, boundary):
    """Should this winner's terminal verdict be held as a regime-anomaly DEFER? (#1472)

    Returns ``(defer: bool, reason: Optional[str], is_error: bool)``.

    ``is_error`` marks the ERROR/uncomputable class the existing systemic-break alarm
    counts (``ERROR_DEFER_ALARM_FRACTION``) — reserved for "we could not produce regime
    features at all" (missing bars, loader/compute failure). A window that is simply too
    SHORT to compare is a benign, self-healing data condition (the OOS window grows every
    night), so it defers WITHOUT inflating the systemic-break rate — otherwise a fleet of
    short-window winners would page nightly for a non-break.
    """
    if not daily_regime:
        return (True,
                f"defer: {REGIME_ANOMALY_REASON}: regime features unavailable for this "
                f"instrument — fail-safe, never pass",
                True)

    ins_v, oos_v, ins_e, oos_e = split_regime_days(daily_regime, boundary)
    if len(ins_v) < REGIME_MIN_DAYS or len(oos_v) < REGIME_MIN_DAYS:
        return (True,
                f"defer: {REGIME_ANOMALY_REASON}: insufficient regime history to compare "
                f"(in-sample {len(ins_v)}d, OOS {len(oos_v)}d, need {REGIME_MIN_DAYS}d each) "
                f"— re-scored as the OOS window grows",
                False)

    anomalous, why = decide_regime_anomaly(ins_v, oos_v, ins_e, oos_e)
    if anomalous:
        return (True,
                f"defer: {REGIME_ANOMALY_REASON}: {why} "
                f"(in-sample {len(ins_v)}d vs OOS {len(oos_v)}d) — verdict would be a property "
                f"of the calendar, not the strategy; re-scored as the window grows",
                False)
    return (False, None, False)


def decide_mass_rejection(validated: int, rejected: int):
    """Pure cohort mass-rejection tripwire (#1472 Change B). Returns (fires, frac).

    Denominator is DECIDED verdicts only (validated + rejected) — defers are the
    non-terminal population and would dilute the exact signal we are watching for.
    """
    decided = int(validated) + int(rejected)
    if decided < MASS_REJECTION_MIN_DECIDED:
        return (False, (rejected / decided) if decided else 0.0)
    frac = rejected / decided
    return (frac > MASS_REJECTION_FRACTION, frac)


# ─────────────────────────────────────────────────────────────────────────────
# Backtest + DB — heavy deps imported lazily here, not at module top.
# ─────────────────────────────────────────────────────────────────────────────
def _conservative_slippage_eta() -> float:
    """The worst-case slippage tier from config; literal fallback ONLY on ImportError.

    Narrow except (ImportError) by design: a KeyError/TypeError from a changed config
    schema must surface loudly, not silently fall back to a possibly-stale (and less
    conservative) literal — that would quietly undermine the worst-case-fill guarantee.
    """
    try:
        from src.config import SLIPPAGE_TIERS  # type: ignore
    except ImportError:
        return CONSERVATIVE_SLIPPAGE_ETA_FALLBACK
    return float(SLIPPAGE_TIERS["pessimistic"])


def _get_instrument_config(
    symbol: str,
    slippage_eta: float,
    conservative_tp_fill: bool = False,
    tod_slippage: bool = False,
) -> Optional[dict]:
    """Backtester instrument config (mirrors refresh_winner_scores.py) with the conservative eta.

    conservative_tp_fill defaults False so the shared caller execution_verify.py
    (which doesn't pass it) stays byte-identical (#494 S8). tod_slippage also
    defaults OFF for byte-identical existing callers (#598).
    """
    from src.core.apex import ApexPhaseSimulator  # type: ignore

    base = symbol.split(".")[0]
    apex_cfg = ApexPhaseSimulator.INSTRUMENT_CONFIG.get(base, {})
    if not apex_cfg:
        return None
    return {
        "symbol": base,
        "tick_size": apex_cfg["tick_value"] / apex_cfg["point_value"],
        "point_value": apex_cfg["point_value"],
        "fee": apex_cfg["fee"],
        "slippage_eta": slippage_eta,
        "conservative_tp_fill": conservative_tp_fill,
        "tod_slippage": tod_slippage,
    }


def mask_signals_to_entry_session(signals, index, entry_session, boundary_grace_secs=0,
                                  entry_offset_secs=60):
    """#1089: mask entry signals to the bars a session-gated live seat could actually enter.

    `index` is the backtest's 1m DatetimeIndex (naive-UTC by project convention);
    `entry_session` is a `src.live.session.SessionConfig`.

    `signals` is what `strategy.generate_signals` returns — in production a DataFrame whose
    `entry_long` / `entry_short` columns are the only ones `VectorizedBacktester.run` reads.
    ONLY the `entry_*` columns are masked: EXITS ARE NOT TOUCHED, because a position opened
    in-session must still exit whenever the simulator exits it. A bare boolean Series is also
    accepted (the simple shape used by tests and any single-signal caller). A DataFrame with
    no `entry_*` column raises, so `run_full_backtest`'s fail-safe reports a loud WARN rather
    than silently returning an unmasked frame that only LOOKS gated.

    `entry_offset_secs` (default 60 = one 1m bar) is why the gate is evaluated at the bar the
    simulator actually ENTERS on, not the signal bar. `VectorizedBacktester` enters at the NEXT
    bar's open (`entry_idx = i + 1` on the 1m frame), so gating the signal bar admits entries the
    live executor would refuse: a 15:54 ET signal under RTH passes `can_enter`, but its 15:55
    entry is inside `no_new_entries_minutes` and the live seat would never take it. Evaluating at
    `bar + entry_offset_secs` closes that hole at the session-END boundary.

    `boundary_grace_secs` keeps #590's open-boundary pairing intact. #590 deliberately did
    NOT pre-filter entries because a signal forming just before the open (09:28) that the live
    seat executes just after it (09:31) is a LEGITIMATE pair; dropping the backtest side would
    orphan that live trade into `unmatched_live`. A bar is therefore kept when `can_enter` is
    true at the bar itself OR `boundary_grace_secs` later, so pre-open boundary signals survive
    while genuinely overnight ones (03:00 ET) still do not. Pass the caller's timing tolerance.

    `SessionConfig.can_enter` is a pure function of (weekday, wall-clock ET time): the
    maintenance-halt gate (`in_cme_maintenance_halt`) and the end-of-session cutoff both
    compare ET wall-clock only, and CME holidays are deliberately not modelled. So we
    evaluate `can_enter` once per DISTINCT (weekday, hour, minute) — at most 10,080 keys —
    instead of once per bar, which keeps a multi-year 1m frame cheap.

    Raises on a malformed session/index; `run_full_backtest` owns the fail-safe.
    """
    import pandas as pd  # type: ignore
    from datetime import datetime as _dt, timedelta as _td
    from zoneinfo import ZoneInfo  # type: ignore

    et = ZoneInfo("America/New_York")
    grace = _td(seconds=max(0, int(boundary_grace_secs or 0)))
    step = _td(seconds=max(0, int(entry_offset_secs or 0)))
    idx = pd.DatetimeIndex(index)
    if len(signals) != len(idx):
        raise ValueError(
            f"signals length {len(signals)} != index length {len(idx)}; masking is positional")
    if idx.tz is None:
        idx_et = idx.tz_localize("UTC").tz_convert(et)
    else:
        idx_et = idx.tz_convert(et)

    keys = pd.DataFrame({"dow": idx_et.dayofweek, "h": idx_et.hour, "m": idx_et.minute})
    # A representative ET datetime per distinct key. 2026-06-01 is a Monday, so adding
    # `dow` days lands on the matching weekday; the date itself is irrelevant to can_enter.
    allowed = {}
    for dow, h, m in keys.drop_duplicates().itertuples(index=False):
        # Probe the bar the simulator ENTERS on (bar + one 1m step), not the signal bar.
        probe = _dt(2026, 6, 1 + int(dow), int(h), int(m), tzinfo=et) + step
        ok = bool(entry_session.can_enter(probe))
        if not ok and grace:
            # Open-boundary grace only: after the end-of-session cutoff can_enter stays False
            # for the rest of the session, so this can never re-admit a late entry.
            ok = bool(entry_session.can_enter(probe + grace))
        allowed[(int(dow), int(h), int(m))] = ok

    mask = pd.Series([allowed[k] for k in zip(keys["dow"], keys["h"], keys["m"])], index=idx)

    if hasattr(signals, "columns"):
        entry_cols = [c for c in signals.columns if str(c).startswith("entry")]
        if not entry_cols:
            raise ValueError(
                f"signals frame has no entry_* column to gate (columns={list(signals.columns)})")
        out = signals.copy()
        for col in entry_cols:
            out[col] = out[col].to_numpy().astype(bool) & mask.to_numpy()
        return out

    values = signals.to_numpy() if hasattr(signals, "to_numpy") else list(signals)
    return pd.Series([bool(v) and m for v, m in zip(values, mask.to_numpy())], index=idx)


def _zero_trade_diag(df_1m, signals) -> dict:
    """Why did a clean backtest produce zero trades? (#1366)

    Returns {"entry_signals": int, "session_blocked": int} — total entry-signal bars, and how
    many of them sit on bars the Apex session-close mask blocks (the backtester can NEVER
    enter on those, so a fully-blocked signal set is a PERMANENTLY dead parameter combo, not
    a transient miss). Best-effort: any failure returns {} so a diagnostic problem can never
    turn a benign zero-trade result into an error.
    """
    try:
        import numpy as np  # type: ignore
        from src.backtest.vectorized import session_close_mask  # type: ignore

        # Cast BEFORE the OR: an object-dtype signal column makes `|` raise, and a raised
        # diagnostic (caught below) would silently degrade the persisted reason to "no diagnostic".
        ent = signals["entry_long"].values.astype(bool) | signals["entry_short"].values.astype(bool)
        mask = session_close_mask(df_1m)
        if len(ent) != len(mask):
            return {}
        return {
            "entry_signals": int(np.count_nonzero(ent)),
            "session_blocked": int(np.count_nonzero(ent & mask)),
        }
    except Exception:
        return {}


def _daily_regime_rows(df_1m):
    """Per-calendar-day regime features from the 1m bar frame (#1472). Best-effort.

    Returns a list of ``(day_iso, vol_pct, efficiency)`` triples, or ``None`` on ANY
    failure — a `None` propagates to ``evaluate_regime_anomaly`` as the fail-safe
    "features unavailable" DEFER, so a diagnostic problem can never silently certify a
    window as normal (contrast ``_zero_trade_diag``, whose failure is genuinely benign).

      vol_pct    — (day high − day low) / |day close|. An ATR-like realized-range measure
                   that is unit-free, so it is comparable across price levels within an
                   instrument's history.
      efficiency — the RANDOM-WALK-NORMALIZED efficiency ratio:
                       (|day close − day open| / Σ|1m close-to-close move|) × √n_bars
                   ≈1.25 for a pure random walk, higher for a one-way trend day, lower for
                   chop. **The √n_bars factor is load-bearing, not cosmetic.** The raw
                   ratio |net| / Σ|move| falls as ~1/√n, so it is a function of how many
                   minutes the day traded — and bar density is not stationary across a
                   multi-year history. Measured on 60 live winners (ralph-discovery,
                   2026-08-06): the raw ratio put 37 of 60 OOS windows at 3–14% of days
                   above the in-sample median — a 62% fire rate, ALL in the same
                   direction. That is secular drift in bar density being read as a regime
                   shift, which would have converted most terminal verdicts into DEFERs
                   and starved the funnel the epic is trying to unstarve. Normalizing
                   makes the axis scale-free in n and drops the rate to the tail it is
                   supposed to measure.

    Days with fewer than REGIME_MIN_BARS_PER_DAY bars (holidays, half-sessions, a stub
    roll day) are dropped: the normalized ratio is dominated by noise at tiny n and would
    inject false composition shifts.

    Days whose features are non-finite (zero traded range, a single bar, a zero close)
    are dropped rather than coerced — a fabricated feature is worse than a shorter window,
    and REGIME_MIN_DAYS already guards a window that shrinks too far.
    """
    try:
        import pandas as pd  # type: ignore
        import numpy as np  # type: ignore

        if df_1m is None or len(df_1m) == 0:
            return None
        needed = ("Open", "High", "Low", "Close")
        if not all(c in df_1m.columns for c in needed):
            return None

        idx = pd.to_datetime(df_1m.index)
        day = pd.Series(idx, index=df_1m.index).dt.normalize()

        grouped = df_1m.groupby(day.values)
        high = grouped["High"].max()
        low = grouped["Low"].min()
        first = grouped["Open"].first()
        last = grouped["Close"].last()
        abs_move = df_1m["Close"].diff().abs().groupby(day.values).sum()
        n_bars = grouped["Close"].size()

        with np.errstate(divide="ignore", invalid="ignore"):
            vol = (high - low) / last.abs()
            # √n normalization — see the docstring; without it this axis measures bar
            # density, not trend-vs-chop.
            eff = ((last - first).abs() / abs_move) * np.sqrt(n_bars.astype(float))

        rows = []
        for d, v, e, nb in zip(vol.index, vol.values, eff.values, n_bars.values):
            fv, fe = float(v), float(e)
            # vol <= 0 means the day never moved — a stitched-parquet warmup artifact, not
            # a session (live: MGC's 2025-H1 rows carry vol_med 0.00000 / eff_med 0.000).
            # Leaving them in drags the baseline's low tail down and manufactures shifts.
            if (int(nb) >= REGIME_MIN_BARS_PER_DAY and fv > 0.0
                    and math.isfinite(fv) and math.isfinite(fe)):
                rows.append((str(pd.Timestamp(d).date()), fv, fe))
        return rows or None
    except Exception:
        return None


def run_full_backtest(
    strategy_type_id: str,
    instrument_id: str,
    params: dict,
    slippage_eta: float,
    conservative_tp_fill: bool = False,
    tod_slippage: bool = False,
    *,
    entry_session=None,
    entry_session_grace_secs: int = 0,
    trading_day_entries: bool = False,
    with_regime_features: bool = False,
) -> dict:
    """Run ONE full-history backtest with conservative fill.

    Returns {"trades_df": DataFrame} (cols incl. EntryTime, Profit) or {"error": str}.
    Any failure path returns {"error": ...} so the caller fail-safes (DEFER), never passes.

    with_regime_features (#1472, keyword-only, default False → byte-identical for every
    existing caller incl. execution_verify.py): also return "daily_regime", the per-day
    (day, realized-range, directional-efficiency) series derived from the SAME 1m frame
    this backtest ran on. Computed here because df_1m is already in hand — recomputing it
    in the caller would mean a second full load, and deriving it from a DIFFERENT frame
    would characterise a period the verdict was not computed on.

    entry_session (#1089, keyword-only, default None → byte-identical to the pre-#1089
    behaviour for every existing caller): a `SessionConfig` restricting which bars the
    counterfactual may ENTER on. #590 filtered off-session backtest *entries* out of the
    coverage gap AFTER the simulation, which removed their count but never their
    OCCUPANCY — the simulator still opened overnight positions and held them into RTH, so
    the counterfactual was stuck in a trade while the RTH-gated live seat was flat and took
    the in-session entry. That live trade then had no counterpart and was booked as
    `unmatched_live` "possible overtrading" (issue #1089: 66-81% of the unmatched-live
    trades on the blocked MNQ donchian seats occurred while the counterfactual was already
    in a position). Gating entries BEFORE the simulation makes the counterfactual's position
    state mirror what the live executor could actually have held.

    conservative_tp_fill defaults False so the shared caller execution_verify.py
    stays byte-identical; edge_validate's own verdict path passes True for the
    worst-case (adverse-TP) fill (#494 S8). tod_slippage defaults OFF for
    byte-identical existing callers (#598).
    """
    import pandas as pd  # type: ignore
    from src.data.loader import DataLoader  # type: ignore
    from src.strategies import get_strategy  # type: ignore
    from src.backtest.vectorized import VectorizedBacktester  # type: ignore
    from src.backtest.signal_align import align_signals_to_1m  # type: ignore

    symbol = instrument_id.split(".")[0]
    inst_config = _get_instrument_config(
        symbol, slippage_eta, conservative_tp_fill, tod_slippage
    )
    if not inst_config:
        return {"error": f"No instrument config for {symbol}"}

    try:
        strategy = get_strategy(strategy_type_id)
    except ValueError as e:
        return {"error": f"Strategy not found: {e}"}

    loader = DataLoader()
    params_copy = dict(params or {})
    params_copy.pop("contract_size", None)

    base_tf = params_copy.get("base_timeframe", "1m")
    is_mtf = hasattr(strategy, "required_timeframes") and len(strategy.required_timeframes) > 1

    try:
        if is_mtf or base_tf != "1m":
            tfs = list(set((strategy.required_timeframes if is_mtf else [base_tf]) + ["1m"]))
            data = loader.get_multi_timeframe_data(symbol, tfs)
            df_1m = data.get("1m", pd.DataFrame())
        else:
            df_1m = loader.get_data(symbol)
            data = df_1m
    except Exception as e:
        return {"error": f"Data load: {e}"}

    if df_1m is None or df_1m.empty:
        return {"error": f"No data for {symbol}"}

    try:
        signals = strategy.generate_signals(data, params_copy)
    except Exception as e:
        return {"error": f"Signal gen: {e}"}

    signals, entry_offset_bars = align_signals_to_1m(
        signals, df_1m.index, base_timeframe=base_tf
    )

    # #1089: gate ENTRIES to the live seat's session BEFORE simulating, so the
    # counterfactual's occupancy mirrors the live seat's.
    #
    # A mask failure DEFERS (returns {"error": ...}), it does not fall back to the ungated
    # counterfactual. Falling back looked safe — ungated is the pre-#1089 behaviour — but it
    # is not uniformly stricter: on seat 255 the ungated run scored HIGHER coverage (0.286 vs
    # 0.233) and only unmatched_live moved the other way, so "ungated" is a different verdict,
    # not a conservative one. Silently scoring a seat against a counterfactual the caller did
    # not ask for is exactly the failure this module's contract forbids; insufficient or
    # untrustworthy evidence DEFERS. (Cross-vendor review of PR #1141, HIGH.)
    #
    # An all-False mask is NOT a failure — a strategy that only fires off-session legitimately
    # produces no in-session entries, and the caller already handles an empty trades_df.
    if entry_session is not None:
        try:
            signals = mask_signals_to_entry_session(
                signals, df_1m.index, entry_session, entry_session_grace_secs)
        except Exception as e:
            print(f"WARN: #1089 entry-session mask failed for {symbol}: {e} — DEFERRING")
            return {"error": f"entry-session mask failed: {e}"}

    tp_ticks = int(params.get("tp_ticks", 40))
    sl_ticks = int(params.get("sl_ticks", 20))

    # The caller owns entry-model provenance.  Pass the resolved per-run value directly
    # into the instrument config rather than relying on the process environment, which
    # cannot safely represent mixed calendar/trading-day seats in one worker pool.
    inst_config = dict(inst_config)
    inst_config["trading_day_entries"] = bool(trading_day_entries)
    bt = VectorizedBacktester(inst_config)
    try:
        trades_df = bt.run(
            df_1m, signals, tp_ticks=tp_ticks, sl_ticks=sl_ticks,
            entry_offset_bars=entry_offset_bars,
        )
    except Exception as e:
        return {"error": f"Backtest: {e}"}

    # #1472: derived from the frame this backtest just ran on, so the regime window and
    # the trade window are the same period by construction.
    regime = {"daily_regime": _daily_regime_rows(df_1m)} if with_regime_features else {}

    if trades_df is None or len(trades_df) == 0:
        return {"trades_df": trades_df, "zero_trade_diag": _zero_trade_diag(df_1m, signals), **regime}
    return {"trades_df": trades_df, **regime}


def _coerce_boundary_for_index(boundary, entry_series):
    """Make `boundary` comparable to an EntryTime Series (tz-localize if the series is tz-aware)."""
    import pandas as pd  # type: ignore

    ts = pd.Timestamp(boundary)
    try:
        tz = getattr(entry_series.dt, "tz", None)
    except Exception:
        tz = None
    if tz is not None and ts.tz is None:
        ts = ts.tz_localize(tz)
    elif tz is None and ts.tz is not None:
        ts = ts.tz_localize(None)
    return ts


def split_oos_insample(trades_df, boundary, date_granular_boundary: bool = True):
    """Split per-trade Profit by EntryTime at the discovery boundary.

    Returns (oos_profits: list[float], insample_profits: list[float], bad_mark: bool).

    OOS purity (ISC-2): when the boundary is date-granular (midnight, the shape a
    DATE::timestamp backfill produces), the ENTIRE training-end calendar day is in-sample and
    OOS starts the next day — otherwise same-training-day intraday trades leak into OOS and can
    inflate the verdict to a false edge_validated (Forge C1). A sub-day boundary splits exactly.

    date_granular_boundary (default True) keeps that calendar-day rule for a `discovery_data_end`
    cutoff. Pass FALSE when the boundary is a precise INSTANT (e.g. the #598 session-grid
    train/select-validation quantile, which is an actual EntryTime): an exact-midnight instant
    must then split EXACTLY (`EntryTime <= boundary`), NOT pull the whole day in-sample — else
    same-day-after-midnight trades wrongly land on the train side of a nested holdout (Forge HIGH).

    bad_mark is True if ANY trade (either window) has a non-finite Profit OR a NaT EntryTime —
    such a trade cannot be trusted or placed relative to the boundary, so the whole split is
    untrustworthy → the caller DEFERS (fail-safe, never pass on bad data).
    """
    import pandas as pd  # type: ignore

    if trades_df is None or len(trades_df) == 0:
        return ([], [], False)
    if "EntryTime" not in trades_df.columns or "Profit" not in trades_df.columns:
        # Unexpected shape → uncomputable (fail-safe DEFER).
        return ([], [], True)

    df = trades_df
    # Normalize EntryTime to naive (via UTC) so a column mixing tz-aware/naive never raises.
    entry = pd.to_datetime(df["EntryTime"], errors="coerce", utc=True)
    try:
        entry = entry.dt.tz_convert(None)
    except (TypeError, AttributeError):
        pass
    profit = pd.to_numeric(df["Profit"], errors="coerce")

    bound_ts = _coerce_boundary_for_index(boundary, entry)
    nat_mask = entry.isna()

    if date_granular_boundary and bound_ts == bound_ts.normalize():
        # Date-granular boundary → whole training-end calendar day is in-sample.
        oos_mask = (~nat_mask) & (entry.dt.normalize() > bound_ts.normalize())
        insample_mask = (~nat_mask) & (entry.dt.normalize() <= bound_ts.normalize())
    else:
        # Exact instant: split strictly at the boundary (used for the session-grid val boundary,
        # where a midnight EntryTime must NOT pull its whole day to the in-sample/train side).
        oos_mask = (~nat_mask) & (entry > bound_ts)
        insample_mask = (~nat_mask) & (entry <= bound_ts)

    # ANY NaT entry or ANY non-finite Profit (either window) → fail-safe DEFER.
    bad_mark = bool(
        nat_mask.any()
        or profit.isna().any()
        or profit.map(lambda x: not math.isfinite(x)).any()
    )

    oos_profits = [float(x) for x in profit.loc[oos_mask].tolist() if x is not None and math.isfinite(x)]
    insample_profits = [float(x) for x in profit.loc[insample_mask].tolist() if x is not None and math.isfinite(x)]
    return (oos_profits, insample_profits, bad_mark)


def compute_winner_verdict(winner: dict, args, slippage_eta: float) -> dict:
    """Compute the edge verdict for one winner with no DB access.

    Every fail-safe DEFER that stems from an ERROR/uncomputable condition (NULL boundary,
    backtest error, bad mark, split/CI exception) sets result['is_error_defer']=True so the
    orchestrator can distinguish a systemic break from a benign 'no OOS data yet' DEFER.
    """
    wid = str(winner["id"])
    stype = winner["strategy_type_id"]
    instrument = winner["instrument_id"]
    params = winner["parameters"]
    boundary = winner.get("discovery_data_end")

    result = {
        "winner_id": wid, "strategy_type": stype, "instrument": instrument,
        "edge_status": None, "reason": None, "oos_expectancy": None,
        "oos_ci_low": None, "oos_trade_count": None, "error": None,
        "is_error_defer": False,
    }

    def _defer(reason, n=0, error=None, is_error=True):
        result.update(edge_status="discovered", oos_trade_count=n, reason=reason,
                      error=error, is_error_defer=is_error)
        return result

    # Fail-safe: no discovery boundary → cannot define OOS → DEFER (never pass).
    if boundary is None:
        return _defer("defer: NULL discovery_data_end — cannot define OOS boundary")

    # #494 (S8): edge_validate opts into the worst-case adverse-TP fill by default.
    # --tp-optimistic-fill reverts to the legacy TP-optimistic fill — used ONLY to
    # measure the validated-set delta, never as the edge-gate default.
    tp_optimistic = bool(getattr(args, "tp_optimistic_fill", False))
    conservative_tp_fill = not tp_optimistic
    bt = run_full_backtest(stype, instrument, params, slippage_eta, conservative_tp_fill,
                           with_regime_features=True)
    if "error" in bt:
        return _defer(f"defer: {bt['error']}", error=bt["error"])

    try:
        oos_profits, insample_profits, bad_mark = split_oos_insample(bt["trades_df"], boundary)
    except Exception as e:
        return _defer(f"defer: split error: {e}", error=str(e))

    if bad_mark:
        return _defer("defer: non-finite Profit / NaT EntryTime (in-sample or OOS) — fail-safe, never pass",
                      n=len(oos_profits))

    try:
        oos_exp, oos_ci_low, oos_n = compute_expectancy_ci(
            oos_profits, confidence=args.ci_confidence, n_boot=args.ci_bootstrap, seed=args.ci_seed
        )
    except Exception as e:
        return _defer(f"defer: CI error: {e}", n=len(oos_profits), error=str(e))

    insample_exp = (sum(insample_profits) / len(insample_profits)) if insample_profits else None

    status, reason = decide_edge_verdict(
        oos_exp, oos_ci_low, oos_n, insample_exp, args.min_oos_trades, args.expectancy_bound_frac
    )

    # #1472 Change A — regime-anomaly hold, applied ONLY to a TERMINAL verdict.
    #
    # Ordering rationale (the issue says "before deciding a verdict"; this runs after
    # decide_edge_verdict but before the verdict is returned, which is the same gate with
    # strictly better diagnostics): decide_edge_verdict's own DEFERs carry specific,
    # actionable reasons ("sub-N", "uncomputable baseline"). Overwriting those with a
    # regime reason would destroy information and mislabel a data-thin winner as a regime
    # event. So the regime check only intercepts verdicts that would otherwise be minted
    # as terminal — which is exactly the population #1469 is about.
    #
    # It intercepts a would-be PASS as well as a would-be REJECT. That is deliberate and
    # is the module's standing fail-safe contract ("never pass on data we cannot trust"):
    # an anomalous window makes the verdict uninformative in BOTH directions, and holding
    # a pass costs a promotion delay while minting one on a hostile window puts a
    # calendar artifact in front of real money.
    if status in ("edge_validated", "edge_rejected"):
        regime_defer, regime_reason, regime_is_error = evaluate_regime_anomaly(
            bt.get("daily_regime"), boundary
        )
        if regime_defer:
            result.update(edge_status="discovered", reason=regime_reason,
                          oos_expectancy=oos_exp, oos_ci_low=oos_ci_low,
                          oos_trade_count=oos_n, is_error_defer=regime_is_error)
            return result

    # A DEFER that came out of the verdict logic (sub-N / empty-OOS / uncomputable baseline)
    # is a benign data condition, NOT a systemic error.
    result.update(edge_status=status, reason=reason, oos_expectancy=oos_exp,
                  oos_ci_low=oos_ci_low, oos_trade_count=oos_n, is_error_defer=False)
    return result


def validate_winner(db, winner: dict, args, slippage_eta: float) -> dict:
    """Compute the edge verdict for one winner and (unless dry-run) persist it."""
    r = compute_winner_verdict(winner, args, slippage_eta)
    if not args.dry_run:
        _persist(
            db, r["winner_id"], r["edge_status"], r["oos_expectancy"],
            r["oos_ci_low"], r["oos_trade_count"], dry_run=False,
        )
    return r


def _persist(db, wid, status, oos_exp, oos_ci_low, oos_n, dry_run: bool):
    """Scoped single-row write of the verdict + OOS metrics. No-op under dry_run.

    edge_validated_at is set ONLY on a pass. A PK-scoped UPDATE must touch exactly one row:
    rc != 1 raises (the mass-write / vanished-winner guard); an unknown rowcount (None — some
    drivers) cannot be verified, so it warns loudly rather than silently trusting the write.
    """
    if dry_run or db is None:
        return
    from sqlalchemy import text  # type: ignore

    validated_at = datetime.now().replace(tzinfo=None) if status == "edge_validated" else None
    res = db.execute(text("""
        UPDATE winners SET
            edge_status       = :s,
            edge_validated_at = :va,
            oos_expectancy    = :e,
            oos_ci_low        = :c,
            oos_trade_count   = :n
        WHERE id = :wid
    """), {
        "s": status, "va": validated_at, "e": oos_exp,
        "c": oos_ci_low, "n": oos_n, "wid": wid,
    })
    rc = getattr(res, "rowcount", None)
    if rc is None:
        print(f"⚠ edge_validate: UPDATE on winner {wid} returned unknown rowcount — "
              f"cannot verify single-row write")
    elif rc != 1:
        raise RuntimeError(
            f"edge_validate: scoped UPDATE on winner {wid} touched {rc} rows (expected exactly 1)"
        )


# ─────────────────────────────────────────────────────────────────────────────
# Progress sentinel (#573) — wedged-run vs healthy-drain discriminator
# ─────────────────────────────────────────────────────────────────────────────
# edge_validate is a partial-OK backlog drainer: a clean rc=124 timeout is an
# EXPECTED nightly outcome (it banks chunk progress and resumes), so nightly-batch
# classifies it PARTIAL, not a failure (#535). But a WEDGED run (hung in
# preload/compute, deadlocked, crash-looping before the first chunk commits) looks
# IDENTICAL to a healthy drain — both hit the cap and surface rc=124. To tell them
# apart we write the count of winners whose verdict has been COMMITTED this run to a
# sentinel file, incrementally, after each chunk's commit. nightly-batch reads it
# after a clean rc=124: count>0 → healthy drain (PARTIAL); count==0 → WEDGED
# (escalate loudly). The path comes from $EDGE_VALIDATE_PROGRESS_FILE (set by the
# wrapper / exported by nightly-batch); unset → the sentinel is disabled (a manual
# run that doesn't need batch classification is a clean no-op).
def _write_progress(path: Optional[str], n: int) -> None:
    """Atomically write the per-run committed-winner count ``n`` to ``path``.

    Best-effort but LOUD on failure: a silently-unwritten sentinel reads as zero
    progress downstream and would FALSE-escalate an otherwise-healthy drain, so a
    write error must never crash the run (it would convert a banked-progress night
    into a hard failure) yet must be visible in the log. Writes via a temp file +
    os.replace so a concurrent reader never sees a half-written count.
    """
    if not path:
        return
    try:
        tmp = f"{path}.tmp"
        with open(tmp, "w") as fh:
            fh.write(f"{n}\n")
        os.replace(tmp, path)
    except Exception as e:
        print(f"⚠ edge_validate: could not write progress sentinel {path} (n={n}): {e} "
              f"— the nightly-batch wedged-run detector may false-escalate this run")


# ─────────────────────────────────────────────────────────────────────────────
# CLI / orchestration
# ─────────────────────────────────────────────────────────────────────────────
def cohort_verdict_breakdown(winners: list, computed: list) -> dict:
    """Per-discovery-cohort verdict counts for the #1472 tripwire. Pure; never raises.

    Cohort key = ``winners.created_at`` month (YYYY-MM). That column — not
    ``discovery_data_end`` — is the one that reproduces the #1469 evidence table exactly
    against the live DB (verified 2026-08-06: 2026-03 246/644 … 2026-07 16/6400);
    ``discovery_data_end`` matches it but carries NULLs, which would silently drop rows
    into an unlabelled bucket.

    ``computed[i]`` corresponds to ``winners[i]`` (results are placed at their INPUT index
    and appended in chunk order); zip truncates if a run aborted mid-way.
    """
    out: dict = {}
    for w, r in zip(winners or [], computed or []):
        created = w.get("created_at")
        cohort = str(created)[:7] if created else "unknown"
        bucket = out.setdefault(cohort, {"validated": 0, "rejected": 0, "deferred": 0})
        status = r.get("edge_status")
        if status == "edge_validated":
            bucket["validated"] += 1
        elif status == "edge_rejected":
            bucket["rejected"] += 1
        else:
            bucket["deferred"] += 1
    return out


def _print_mass_rejection_tripwire(winners: list, computed: list, validated: int, rejected: int,
                                   latch: Optional[dict] = None) -> bool:
    """Emit the #1472 mass-rejection block when the run's shape trips the tripwire.

    Returns whether it fired (so callers/tests can assert on it). Printing is the transport:
    edge-validate-wrapper.sh greps MASS_REJECTION_MARKER and pages through scripts/notify.sh
    (the alert chokepoint — never a raw curl, #1310).

    Called after EVERY chunk, not only at the end (``latch`` makes it fire once). A clean
    rc=124 timeout is an EXPECTED nightly outcome — the wrapper documents it as a healthy
    backlog drain — so a tripwire that only printed after the whole loop completed would be
    silently lost on the most common non-clean path: 100+ rejections could commit and the
    run then die at the timeout with no cohort alert. That is precisely the "went unnoticed
    for weeks" failure #1472 exists to end. Emitting as soon as the threshold is crossed
    means the block is already in the run output when the SIGTERM arrives.
    """
    if latch is not None and latch.get("fired"):
        return False
    fires, frac = decide_mass_rejection(validated, rejected)
    if not fires:
        return False
    if latch is not None:
        latch["fired"] = True

    decided = validated + rejected
    print(f"\n{MASS_REJECTION_MARKER} TRIPWIRE: {rejected}/{decided} ({frac * 100:.1f}%) of this "
          f"run's DECIDED verdicts are rejections — exceeds the "
          f"{MASS_REJECTION_FRACTION * 100:.0f}% threshold over ≥{MASS_REJECTION_MIN_DECIDED} "
          f"decided winners. A cohort/window-wide rejection is a property of the scoring "
          f"window, NOT of {decided} independent strategies (epic #1469). Investigate the OOS "
          f"window's regime and the fill-model version before trusting these verdicts.")
    for cohort, b in sorted(cohort_verdict_breakdown(winners, computed).items()):
        c_decided = b["validated"] + b["rejected"]
        pct = f"{b['rejected'] / c_decided * 100:.1f}%" if c_decided else "n/a"
        print(f"{MASS_REJECTION_MARKER} | cohort {cohort}: decided={c_decided} "
              f"validated={b['validated']} rejected={b['rejected']} ({pct}) "
              f"deferred={b['deferred']}")
    return True


def _load_winners(db, args):
    from sqlalchemy import text  # type: ignore

    cols = ["id", "strategy_type_id", "instrument_id", "parameters",
            "created_at", "discovery_data_end", "edge_status", "status",
            "apex_potential_score"]
    sel = ("id, strategy_type_id, instrument_id, parameters, created_at, "
           "discovery_data_end, edge_status, status, apex_potential_score")

    if args.winner_id:
        rows = db.execute(text(f"SELECT {sel} FROM winners WHERE id = :wid"),
                          {"wid": args.winner_id}).fetchall()
    elif args.strategy_id:
        sel_w = ", ".join("w." + c for c in cols)
        rows = db.execute(text(f"""
            SELECT {sel_w}
            FROM winners w JOIN live_strategies ls ON ls.winner_id = w.id
            WHERE ls.id = :sid
        """), {"sid": args.strategy_id}).fetchall()
    else:
        where = "WHERE status != 'archived'"
        if not args.include_all_statuses:
            where += " AND edge_status = 'discovered'"
        rows = db.execute(text(f"""
            SELECT {sel} FROM winners
            {where}
            ORDER BY apex_potential_score DESC NULLS LAST
        """)).fetchall()

    winners = [dict(zip(cols, row)) for row in rows]
    if args.limit:
        winners = winners[: args.limit]
    return winners


def _compute_error_defer(winner: dict, error) -> dict:
    wid = str(winner["id"])
    return {
        "winner_id": wid,
        "strategy_type": winner.get("strategy_type_id"),
        "instrument": winner.get("instrument_id"),
        "edge_status": "discovered",
        "reason": f"defer: compute exception: {error}",
        "oos_expectancy": None,
        "oos_ci_low": None,
        "oos_trade_count": None,
        "error": str(error),
        "is_error_defer": True,
    }


def preload_bars(winners: list[dict]) -> None:
    """Load each distinct instrument once before fork so workers inherit the cache."""
    from src.data.loader import DataLoader  # type: ignore

    symbols = sorted({str(w["instrument_id"]).split(".")[0].upper() for w in winners})
    loader = DataLoader()
    loaded = 0
    for sym in symbols:
        try:
            df = loader.get_data(sym)
            if df is not None and not df.empty:
                loaded += 1
        except Exception as e:
            print(f"  ⚠ preload {sym} failed ({e}) — worker will load on demand")
    try:
        mb = DataLoader.get_cache_stats().get("memory_mb", "?")
    except Exception:
        mb = "?"
    print(f"  preloaded {loaded}/{len(symbols)} instruments into shared cache ({mb} MB)")
    if symbols and loaded == 0:
        print(f"🚨 WARNING: preload loaded 0/{len(symbols)} instruments — "
              f"{len(symbols)} workers will cold-load parquets concurrently "
              f"(the #537 hang class); investigate DataLoader/data paths")


def _prepare_for_fork(winners: list[dict]) -> None:
    from src.database.connection import sync_engine  # type: ignore

    sync_engine.dispose()
    preload_bars(winners)


def _compute_all_winner_verdicts_with_executor(
    winners: list[dict], args, slippage_eta: float, executor, *, broke_out=None
) -> list[dict]:
    """Compute one chunk across the worker pool, placing each result at its INPUT index.

    FAIL-CLOSED on a pool break (#618). If the pool dies (``BrokenProcessPool``), the
    completed pool results are KEPT and every unfilled slot is ERROR-DEFERRED
    (``is_error_defer=True``) in the parent — NEVER recomputed inline. A ``BrokenProcessPool``
    is most often a worker dying, and that death can be a deterministic per-item native
    crash/OOM; recomputing the poison winner INLINE in the parent would re-crash the parent
    (a native segfault is uncatchable by the surrounding ``try/except``) and zero the whole
    live-cron run. Deferred gap items re-score next cron and feed the systemic-break alarm.
    When a break is observed and ``broke_out`` is provided, ``True`` is appended to it so
    ``main()`` can null the (dead) executor and route subsequent chunks down the clean serial
    path — one "degraded to serial" signal, no per-chunk re-warn (#614 fix 1)."""
    n = len(winners)
    results: list = [None] * n
    compute_one = partial(compute_winner_verdict, args=args, slippage_eta=slippage_eta)
    pool_broke = False

    try:
        fut_to_idx = {}
        for i, w in enumerate(winners):
            try:
                fut_to_idx[executor.submit(compute_one, w)] = i
            except BrokenProcessPool:
                pool_broke = True
                break
            except Exception as e:
                results[i] = _compute_error_defer(w, f"worker: {e}")
        for fut in as_completed(fut_to_idx):
            i = fut_to_idx[fut]
            try:
                results[i] = fut.result()
            except BrokenProcessPool:
                pool_broke = True
                break
            except Exception as e:
                results[i] = _compute_error_defer(winners[i], f"worker: {e}")
    except BrokenProcessPool:
        pool_broke = True

    # Fail-closed (#618): keep completed pool results; error-defer every unfilled slot.
    # NEVER inline-recompute a gap item — a deterministic worker-killing input would
    # re-crash the parent and zero the run. Gap items only exist when pool_broke is True.
    if pool_broke:
        print("🚨 WARNING: worker pool broke (BrokenProcessPool) — error-deferring affected "
              "winners (fail-closed, #618); later chunks degrade to single-process")
        if broke_out is not None:
            broke_out.append(True)
        for i, w in enumerate(winners):
            if results[i] is None:
                results[i] = _compute_error_defer(
                    w, "pool_broke: gap item error-deferred (fail-closed, #618)")

    assert all(r is not None for r in results), "compute_all_winner_verdicts: result gap"
    return results


def compute_all_winner_verdicts(
    winners: list[dict], args, slippage_eta: float, workers: int
) -> list[dict]:
    """Compute verdicts in INPUT ORDER, optionally across worker processes."""
    if workers <= 1:
        results = []
        for w in winners:
            try:
                results.append(compute_winner_verdict(w, args, slippage_eta))
            except Exception as e:
                results.append(_compute_error_defer(w, e))
        return results

    eff = max(1, min(workers, os.cpu_count() or 1))
    mp_ctx = multiprocessing.get_context(_MP_START_METHOD)
    # Own the executor lifecycle explicitly (not a `with` block) so a BrokenProcessPool
    # raised on shutdown/teardown can't discard the helper's completed-results-plus-deferred-
    # gaps return value. The helper localizes any break internally (fail-closed, #618); the
    # outer except only catches a break the helper could not localize (e.g. construction) and
    # ALSO error-defers — it never inline-recomputes in the parent.
    executor = ProcessPoolExecutor(max_workers=eff, mp_context=mp_ctx)
    try:
        return _compute_all_winner_verdicts_with_executor(winners, args, slippage_eta, executor)
    except BrokenProcessPool:
        print("🚨 WARNING: worker pool broke (BrokenProcessPool) before any verdict — "
              "error-deferring all winners (fail-closed, #618)")
        results = [_compute_error_defer(w, "pool_broke: error-deferred (fail-closed, #618)")
                   for w in winners]
        assert all(r is not None for r in results), "compute_all_winner_verdicts: result gap"
        return results
    finally:
        try:
            executor.shutdown(wait=True)
        except BrokenProcessPool:
            pass  # broken-pool teardown noise; the break is already handled fail-closed above


def main():
    parser = argparse.ArgumentParser(description="Edge-validated engine — OOS backtest re-score (#486)")
    parser.add_argument("--winner-id", type=str, default=None, help="Single winner UUID")
    parser.add_argument("--strategy-id", type=int, default=None, help="Single live_strategies.id → its winner")
    parser.add_argument("--limit", type=int, default=None, help="Max winners to process")
    parser.add_argument("--include-all-statuses", action="store_true",
                        help="Re-score winners regardless of current edge_status (default: only 'discovered')")
    parser.add_argument("--min-oos-trades", type=int, default=DEFAULT_MIN_OOS_TRADES)
    parser.add_argument("--ci-confidence", type=float, default=DEFAULT_CI_CONFIDENCE)
    parser.add_argument("--ci-bootstrap", type=int, default=DEFAULT_CI_BOOTSTRAP)
    parser.add_argument("--ci-seed", type=int, default=DEFAULT_CI_SEED)
    parser.add_argument("--expectancy-bound-frac", type=float, default=DEFAULT_EXPECTANCY_BOUND_FRAC)
    parser.add_argument("--dry-run", action="store_true", help="Compute verdicts but do NOT write to the DB")
    parser.add_argument("--workers", type=int, default=1, help="Backtest compute worker processes")
    parser.add_argument("--chunk-size", type=int, default=50,
                        help="Winners per compute/persist chunk")
    parser.add_argument("--tp-optimistic-fill", action="store_true",
                        help="Revert to the LEGACY TP-optimistic fill (no slippage on take-profit "
                             "exits). For measuring the #494 validated-set delta ONLY — pair with "
                             "--dry-run. Default is the worst-case adverse-TP fill.")
    args = parser.parse_args()
    if args.workers < 1:
        parser.error("--workers must be >= 1")
    if args.chunk_size < 1:
        parser.error("--chunk-size must be >= 1")

    slippage_eta = _conservative_slippage_eta()
    tp_fill_mode = "TP-optimistic (legacy)" if args.tp_optimistic_fill else "adverse-TP (conservative)"

    print("=" * 80)
    print(f"EDGE-VALIDATED ENGINE (#486) — conservative fill eta={slippage_eta}, tp_fill={tp_fill_mode}, "
          f"min_oos_trades={max(HARD_MIN_OOS_TRADES, args.min_oos_trades)}, ci={args.ci_confidence}, "
          f"bound_frac={args.expectancy_bound_frac}{'  [DRY-RUN]' if args.dry_run else ''}")
    print("=" * 80)

    # Progress sentinel (#573): reset to 0 BEFORE any DB query / bar preload, so a
    # wedge anywhere from here on (hung loader, deadlocked pool, crash-loop before the
    # first commit) leaves a 0 the nightly-batch classifier reads as WEDGED. Each
    # committed chunk bumps it; a clean rc=124 after real progress reads >0 → PARTIAL.
    progress_file = os.environ.get("EDGE_VALIDATE_PROGRESS_FILE")
    persisted = 0
    _write_progress(progress_file, persisted)

    from src.database.connection import get_db  # type: ignore

    with get_db() as db:
        winners = _load_winners(db, args)

    # ---- winners-query DB session is now CLOSED ----
    if not winners:
        print("No winners to process.")
        return

    print(f"Processing {len(winners)} winner(s)...\n")
    counts = {"edge_validated": 0, "edge_rejected": 0, "discovered": 0}
    errors = 0
    error_defers = 0
    computed = []
    # #1472 one-shot latch — the tripwire is evaluated after every chunk (so a timeout
    # cannot swallow it) but must page exactly once per run.
    mass_rejection_latch: dict = {"fired": False}
    executor = None
    if args.workers > 1:
        # READ is complete and the winners-query session is closed. Dispose + preload before
        # fork so workers inherit only clean DB state and the shared bar cache.
        _prepare_for_fork(winners)
        eff = max(1, min(args.workers, os.cpu_count() or 1))
        mp_ctx = multiprocessing.get_context(_MP_START_METHOD)
        import gc
        gc.freeze()
        executor = ProcessPoolExecutor(max_workers=eff, mp_context=mp_ctx)

    try:
        for offset in range(0, len(winners), args.chunk_size):
            chunk = winners[offset: offset + args.chunk_size]
            if executor is None:
                chunk_results = compute_all_winner_verdicts(chunk, args, slippage_eta, 1)
            else:
                broke: list = []
                chunk_results = _compute_all_winner_verdicts_with_executor(
                    chunk, args, slippage_eta, executor, broke_out=broke
                )
                if broke:
                    # Pool died mid-run: null the (dead) executor so EVERY later chunk takes
                    # the clean serial path. Without this the dead pool is reused and each
                    # chunk's submit re-raises BrokenProcessPool → re-warns → silently degrades
                    # with no single signal (#614 fix 1). One "degraded to serial" line, then quiet.
                    print("⚠️ worker pool degraded to serial — remaining chunks run single-process")
                    try:
                        executor.shutdown()  # release the dead pool's management thread/queues
                    except Exception:
                        pass
                    executor = None

            # Chunk boundaries depend only on input order + chunk size. Compute completes
            # before this chunk's persist session opens (#533), so a timeout preserves all
            # prior committed chunks.
            for j, r in enumerate(chunk_results, 1):
                i = offset + j
                wid_short = str(r["winner_id"])[:8]
                if r.get("is_error_defer") and str(r.get("reason", "")).startswith("defer: compute exception:"):
                    errors += 1
                    print(f"[{i}/{len(winners)}] {wid_short} ERROR: {r.get('error')}")
                computed.append(r)
                counts[r["edge_status"]] = counts.get(r["edge_status"], 0) + 1
                if r.get("is_error_defer"):
                    error_defers += 1
                exp = r["oos_expectancy"]
                ci = r["oos_ci_low"]
                exp_s = f"{exp:.3f}" if exp is not None else "—"
                ci_s = f"{ci:.3f}" if ci is not None else "—"
                stype = str(r.get("strategy_type") or "?")
                instrument = str(r.get("instrument") or "?")
                print(f"[{i}/{len(winners)}] {wid_short} {stype:>12} {instrument:<8} "
                      f"-> {r['edge_status']:<14} n={r['oos_trade_count']} exp={exp_s} ci_low={ci_s}")
                print(f"            {r['reason']}")

            if not args.dry_run:
                chunk_committed = 0
                with get_db() as db:
                    for r in chunk_results:
                        try:
                            # SAVEPOINT per winner: a single winner's DB error rolls back ONLY that
                            # winner, keeping the shared transaction usable. Without it, one persist
                            # error poisons the transaction ("current transaction is aborted, commands
                            # ignored ...") so every later winner's execute also fails and the final
                            # commit silently discards the good rows — a partial-loss footgun on data
                            # that gates live promotion.
                            with db.begin_nested():
                                _persist(
                                    db, r["winner_id"], r["edge_status"], r["oos_expectancy"],
                                    r["oos_ci_low"], r["oos_trade_count"], dry_run=False,
                                )
                            chunk_committed += 1
                        except Exception as e:
                            print(f"  ERROR: persist {str(r['winner_id'])[:8]} failed: {e}")
                            errors += 1
                            continue

                    try:
                        db.commit()
                    except Exception as e:
                        print(f"  🚨 CRITICAL: edge_validate commit FAILED — 0 of {len(chunk_results)} "
                              f"verdicts in current chunk persisted: {e}")
                        raise
                # Count ONLY winners whose verdict actually persisted (savepoint did not roll
                # back) AND survived the chunk commit — NOT len(chunk_results). A chunk that
                # banks zero real verdicts (every per-winner persist failed yet db.commit didn't
                # raise — a systemic per-row write bug) must read as ZERO progress, else it masks
                # a wedge as a healthy drain — the exact fail-open #573 exists to close (Forge HIGH).
                chunk_progress = chunk_committed
            else:
                # --dry-run: nothing persists, but the compute completed for the whole chunk —
                # count it so a dry-run still reflects forward progress.
                chunk_progress = len(chunk_results)

            # Bump the sentinel so a later rc=124 timeout is read as a healthy drain, not a
            # wedge (#573). A commit failure raises before here, so a poisoned chunk is never
            # counted; a zero-banked chunk contributes 0 and stays WEDGED if nothing else banked.
            persisted += chunk_progress
            _write_progress(progress_file, persisted)

            # #1472: evaluate the tripwire per chunk so it survives the EXPECTED rc=124
            # partial-drain timeout (the block is flushed to stdout before the kill).
            # The latch keeps it to one emission per run.
            _print_mass_rejection_tripwire(winners, computed,
                                           counts.get("edge_validated", 0),
                                           counts.get("edge_rejected", 0),
                                           latch=mass_rejection_latch)
            sys.stdout.flush()
    finally:
        if executor is not None:
            executor.shutdown()

    print("\n" + "=" * 80)
    print(f"SUMMARY{'  [DRY-RUN — no writes]' if args.dry_run else ''}")
    print(f"  edge_validated : {counts.get('edge_validated', 0)}")
    print(f"  edge_rejected  : {counts.get('edge_rejected', 0)}")
    print(f"  discovered/defer: {counts.get('discovered', 0)}  (of which error/uncomputable defers: {error_defers})")
    print(f"  errors         : {errors}")

    # Systemic-break alarm: a config/loader/data bug breaking many winners looks identical
    # to a benign "no OOS data yet" run unless we surface the error-defer rate loudly.
    total = len(winners)
    if total and (error_defers / total) > ERROR_DEFER_ALARM_FRACTION:
        print(f"\n🚨 WARNING: {error_defers}/{total} ({error_defers / total * 100:.0f}%) winners "
              f"DEFERRED due to ERROR/uncomputable marks — exceeds "
              f"{ERROR_DEFER_ALARM_FRACTION * 100:.0f}% threshold. Suspect a systemic break "
              f"(config/loader/data), NOT benign 'no OOS data yet'. Investigate before trusting this run.")

    # #1472 Change B — cohort mass-rejection tripwire. A run whose DECIDED verdicts are
    # overwhelmingly rejections is a cohort/window event (the #1469 signature: 98–99.8%
    # rejection for three consecutive discovery cohorts, unnoticed for weeks), not N
    # independent strategy verdicts. Every line of the block carries MASS_REJECTION_MARKER
    # so edge-validate-wrapper.sh captures the whole breakdown with a single grep.
    _print_mass_rejection_tripwire(winners, computed,
                                   counts.get("edge_validated", 0),
                                   counts.get("edge_rejected", 0),
                                   latch=mass_rejection_latch)
    print("=" * 80)


if __name__ == "__main__":
    main()
