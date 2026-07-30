#!/usr/bin/env python3
"""session_grid_score.py — #598 [FT-pipeline][P1] CORE: score the session as a
discovered, OOS-validated per-strategy parameter (sub-task 2 + the scoring engine).

EPIC #595. For each winner, run ONE full-history backtest, then for each window in the
shared SESSION_GRID (RTH / NY_EXT / LONDON / OVERLAP / ASIA + the GLOBEX 24/5 baseline):
  * filter the trade set to the window by PURE ET time-of-day (`et_in_window` — NOT the
    live executor's can_enter, whose day-of-week + close-cutoff terms are correlated with
    the session dimension and would make window-vs-baseline an apples-to-oranges compare;
    #598 adversarial-review / Forge MED-1),
  * split OOS / in-sample at `winners.discovery_data_end` (the EXACT `edge_validate`
    primitives — same boundary-day rule, same bootstrap CI), and
  * compute per-trade expectancy + CI (NEVER sharpe*40 — windowing changes n /
    annualization / trades_per_day, so a v5-style score is not comparable across windows).

THIRD NEVER-TOUCHED HOLDOUT (#598 sub-task — three-way nested split). The pre-discovery
in-sample slice is carved into TRAIN (earlier) + SELECT-VALIDATION (later) at ONE shared
time boundary (the `--validation-frac` quantile of the 24/5 baseline's in-sample entry times
— shared across ALL windows so the carve is NOT a per-window population-asymmetry confound,
#598 / Forge #604). The window is SELECTED on TRAIN only, must then CONFIRM on the
SELECT-VALIDATION slice (positive AND beats the 24/5 baseline there — catches a TRAIN-lucky
pick before any OOS data is spent), and is finally CERTIFIED on FINAL-OOS (post-discovery —
never touched by selection NOR validation). `--validation-frac 0.0` disables the holdout and
reverts EXACTLY to the prior 2-way split (TRAIN = full in-sample, SELECT-VALIDATION empty,
the confirm gate inactive). FINAL-OOS being untouched by both selection and validation is the
rigor the third holdout adds: it removes the in-sample↔OOS correlation that lets a
selected-on-in-sample window look slightly lucky on the same-era OOS.

SELECTION-AWARE OOS GATE (the statistical crux, sub-task 2). The best window is selected
on the TRAIN slice only (OOS never touches selection), then certified FINAL-OOS with:
  (e) the windowed backtest independently reaches `edge_validated` (its OWN in-sample
      anchor, CI>0, >= --min-windowed-oos-trades, default 50), AND
  (a) its OOS CI is Šidák-widened by K = number of windows tried (multiple-comparison
      correction — picking the best of K inflates the winner; widen the CI accordingly), AND
  (c) its OOS expectancy >= frac × the 24/5 GLOBEX *in-sample* expectancy (anchor the floor
      to the baseline, NOT to the winning window — a cherry-picked window must not set its
      own low bar), AND
  (d) its OOS expectancy beats the 24/5 GLOBEX *OOS* expectancy (delta gate — windowing
      must actually help vs just trading everything).
If all hold → best_session = that window; else best_session = 'GLOBEX' (the 24/5 baseline
stands — no window beats it under the gate). Writes best_session / session_scored_at /
sessions_tried (K) / session_grid_version / session_verdict_kind.

#612: (part 2) session_verdict_kind ∈ {discovered, baseline, sentinel} distinguishes a real
verdict (the grid was evaluated; a window won = 'discovered', or the 24/5 baseline won =
'baseline') from the #610 permanent <2-in-sample 'sentinel' (best_session=GLOBEX written WITHOUT
evaluating the grid). (part 1) a genuinely low-frequency winner that perma-defers at
baseline-OOS<min is backed off via session_defer_count / session_last_attempt_at + an exponential
cohort cooldown, so it stops re-burning the oldest-first head every night (head-of-line starvation
the #610 sentinel could not touch — that defer is transient/OOS-growth).

SCOPE — this is a FOCUSED FIRST INCREMENT of the multi-day P1 (Jonathan, 2026-06-14):
RE-RANK / RESEARCH ONLY. Standalone script; NOT cron-wired; NO picker / leaderboard /
auto_bump / promotion / executor path reads these columns; nothing deployed; additive only.
Zero live-trading behavior change.

IMPLEMENTED (sub-task 3): per-bar time-of-day eta multiplier (src.live.session.SESSION_SLIPPAGE_BANDS), default-OFF elsewhere.
IMPLEMENTED (this increment): the THIRD never-touched holdout (TRAIN / SELECT-VALIDATION /
  FINAL-OOS three-way split), default-ON at --validation-frac 0.3, --validation-frac 0.0 reverts.

IMPLEMENTED (#625): block-level BH-FDR (q=0.05) across the a-priori candidate family (every
  scored K>=1 winner) via the separate `--bh-fdr` finalizer — composes WITH the per-winner
  Šidák-by-K (which is applied at scoring time). Run after a full re-score completes.

RESOLVED (#629): ASIA cross-midnight BT<->live PAIRING keying landed in execution_verify via the
  shared src.live.session.session_date helper. This grid scorer NEVER excluded ASIA and needs no
  change: it filters a single continuous backtest frame by ET time-of-day (et_in_window handles the
  wrap correctly), with no BT-vs-live per-day pairing. Grid output is therefore unchanged for every
  winner -> SESSION_GRID_VERSION stays at 3 (no re-score is forced by #629).

DEFERRED (filed as follow-ups, NOT in this increment):
  * Vintage-gated picker consumption (sub-task 4b). This script WRITES session_grid_version;
    a future vintage-aware picker is the consumer.

Pure core (sidak_confidence / select_best_window / decide_session_verdict) is
dependency-INJECTED so it unit-tests on a depless Mac py3.9. The driver runs the engine
backtester on dora.

Usage (on dora):
  engine/.venv/bin/python scripts/session_grid_score.py --limit 8 --dry-run          # inspect
  engine/.venv/bin/python scripts/session_grid_score.py --winner-id <uuid>           # one winner
  engine/.venv/bin/python scripts/session_grid_score.py --strategy-id <ls.id>        # a live seat
  engine/.venv/bin/python scripts/session_grid_score.py --rescore --limit 50         # batch
"""

from __future__ import annotations

import argparse
import gc
import json
import math
import multiprocessing
import os
import sys
from concurrent.futures import ProcessPoolExecutor, as_completed
from concurrent.futures.process import BrokenProcessPool
from datetime import datetime, timezone
from functools import partial
from typing import Callable, Optional

# scripts/ on path so `import edge_validate` (sibling) reuses its exact OOS primitives;
# engine/ on path so `from src.live.session import ...` resolves.
sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "engine"))


# Defaults (tunable on the CLI).
DEFAULT_MIN_INSAMPLE_TRADES = 20      # a window needs >= this many TRAIN trades to be a
                                      # selection candidate (a meaningful train mean).
DEFAULT_VALIDATION_FRAC = 0.3         # fraction of the pre-discovery in-sample (by the 24/5
                                      # baseline's entry-time quantile) reserved as the
                                      # SELECT-VALIDATION holdout. 0.0 -> no third holdout
                                      # (TRAIN = full in-sample, pure 2-way split).
DEFAULT_MIN_SELVAL_TRADES = 20        # a window needs >= this many SELECT-VALIDATION trades for
                                      # the confirm gate to apply; fewer -> cannot validate ->
                                      # conservative fall-back to the 24/5 baseline.
DEFAULT_MIN_WINDOWED_OOS_TRADES = 50  # window OOS certification floor (issue sub-task 3: >=50).
DEFAULT_MIN_BASELINE_OOS_TRADES = 50  # the 24/5 baseline needs this many OOS trades to anchor.
DEFAULT_CI_CONFIDENCE = 0.95
DEFAULT_CI_BOOTSTRAP = 2000
DEFAULT_CI_SEED = 486
DEFAULT_EXPECTANCY_BOUND_FRAC = 0.5

BASELINE_SESSION = "GLOBEX"           # the 24/5 no-filter baseline (and the safe fallback).

# #612 part 1 — defer-backoff cooldown. A benign baseline-OOS<min defer (decide_session_verdict
# :246) leaves the winner UNSCORED (session_scored_at NULL) and re-eligible. For a genuinely
# low-frequency winner whose total OOS will NEVER reach min_baseline_oos_trades, that defer is
# permanent: it re-enters the oldest-first cohort head every night and re-burns a full backtest
# (head-of-line starvation #610 could not touch). The cohort query backs such a winner off via an
# EXPONENTIAL cooldown keyed on session_defer_count: cooldown_days = min(cap, base * 2^(count-1)).
# A still-growing winner is delayed by at most the current cooldown, then retries (and scores once
# its OOS crosses the floor); a perma-deferrer's cooldown saturates at the cap (~once/cap-days),
# so the bounded nightly head stops re-burning it and the real backlog strictly drains.
DEFAULT_DEFER_BACKOFF_BASE_DAYS = 1.0  # cooldown after the 1st defer (count=1 -> 2^0 = 1 day).
DEFAULT_DEFER_BACKOFF_CAP_DAYS = 64.0  # max cooldown (count>=7 saturates: 2^6 = 64 days).

# >this fraction of processed winners ERROR-deferring (not benign "no OOS data yet") signals
# a systemic break (config/loader/data). Standalone script -> loud stdout alarm (not Telegram).
ERROR_DEFER_ALARM_FRACTION = 0.25

# Worker-pool start method = "fork" by design (mirrors edge_validate / refresh_winner_scores,
# #537/#544): the parent pre-loads each instrument's bars into the process-wide DataLoader cache
# and disposes the SQLAlchemy engine BEFORE forking, so workers inherit a populated cache
# copy-on-write and hold no DB lock / open fd. --workers 1 stays byte-identical (the serial path).
_MP_START_METHOD = "fork"

# Number of atomic persistence passes retried after a dead DB connection. Reset by main() so
# embedded/repeated runs do not report reconnects from an earlier invocation.
_PERSIST_RECONNECTS = 0


# --------------------------------------------------------------------------- #
# Pure core — no DB, no pandas, no engine. Dependency-injected. Unit-tested.
# --------------------------------------------------------------------------- #

def sidak_confidence(base_confidence: float, k: int) -> float:
    """Šidák per-window confidence for a family-wise confidence of `base_confidence`
    across K compared windows: conf_pc = base ** (1/K). Higher confidence -> a LOWER CI
    lower bound -> a STRICTER CI-excludes-zero test, which is the correct direction for a
    multiple-comparisons correction (selecting the best of K inflates the winner).

    K is floored at 1 (a single comparison applies no correction).
    """
    k_eff = max(1, int(k))
    return float(base_confidence) ** (1.0 / k_eff)


def oos_pvalue(profits: list) -> Optional[float]:
    """One-sided p-value for H0: mean(profits) <= 0 (the selected window's OOS edge is
    spurious), via the CLT normal approximation of the sample mean: p = P(Z >= t) = Φ(-t)
    with t = mean / (sd/sqrt(n)), sd = sample stdev (ddof=1).

    Returns None when uncomputable (n < 2, degenerate/zero variance, non-finite) — the caller
    leaves session_oos_pvalue NULL and that winner is excluded from the BH block. The normal
    approximation is justified by the >= min_windowed_oos_trades (default 50) OOS floor every
    'discovered' window must clear, so n is firmly in the CLT regime; a t survival-fn would
    shift p < 1% at n>=50 and needs scipy/an approximation — not worth the dependency for a
    research-only re-rank. Pure stdlib (math.erfc) -> deterministic, depless, NO bootstrap seed
    (unlike compute_expectancy_ci's CI). The CI gate and this p-value test the SAME H0 from two
    angles; BH only needs a valid, well-ordered p across the block."""
    xs = [x for x in (profits or []) if x is not None]
    n = len(xs)
    if n < 2:
        return None
    mu = sum(xs) / n
    var = sum((x - mu) ** 2 for x in xs) / (n - 1)   # sample variance (ddof=1)
    if not math.isfinite(mu) or not math.isfinite(var) or var <= 0.0:
        return None
    se = math.sqrt(var / n)
    if not math.isfinite(se) or se <= 0.0:
        return None
    t = mu / se
    p = 0.5 * math.erfc(t / math.sqrt(2.0))          # upper-tail normal p for H0: mean <= 0
    return min(1.0, max(0.0, p))                       # guard fp underflow at large |t|


def sidak_adjust_pvalue(p: Optional[float], k: int) -> Optional[float]:
    """Šidák-correct ONE p-value for having selected the best of K windows:
    p_adj = 1 - (1 - p)^K. This composes the WITHIN-winner best-of-K correction INTO the
    p-value so the block-level BH-FDR then operates on already-K-corrected p-values (Šidák
    handles best-of-K per winner; BH handles the family across winners — the two compose,
    they do not double-count). K floored at 1 (a single comparison -> no correction). Returns
    None when p is None; clamped to [0,1]."""
    if p is None:
        return None
    k_eff = max(1, int(k))
    pa = 1.0 - (1.0 - float(p)) ** k_eff
    return min(1.0, max(0.0, pa))


def bh_fdr_significant(pvalues: list, q: float) -> list:
    """Benjamini–Hochberg FDR control at level q across a family of p-values.

    Returns a bool mask aligned to `pvalues`: True = REJECT H0 (discovery confirmed -> KEEP the
    discovered window); False = fail to reject (possibly spurious -> the caller DEMOTES
    best_session to GLOBEX / verdict_kind 'fdr_rejected'). FDR among the True set is bounded by q.

    Procedure: sort p ascending p_(1)..p_(m); find the largest rank i with p_(i) <= (i/m)*q;
    reject every hypothesis with rank <= i (the BH step-up). Deterministic (stable sort; the
    rank threshold handles ties). Empty input -> []. q clamped to (0,1] (q<=0 -> nothing
    significant). A None / non-finite p is treated as 1.0 (never significant) so a degenerate
    row can never be falsely kept."""
    m = len(pvalues)
    if m == 0:
        return []
    qq = float(q)
    if qq <= 0.0:
        return [False] * m
    if qq > 1.0:
        qq = 1.0
    clean = []
    for p in pvalues:
        # bool is an int subclass — exclude it so a stray True/False hits the non-significant
        # sentinel (1.0) rather than coercing to 0.0/1.0 numerically.
        if p is None or isinstance(p, bool) or not isinstance(p, (int, float)) \
                or not math.isfinite(p):
            clean.append(1.0)
        else:
            clean.append(min(1.0, max(0.0, float(p))))
    order = sorted(range(m), key=lambda i: clean[i])     # ascending p; stable
    max_rank = 0
    for rank, idx in enumerate(order, start=1):
        if clean[idx] <= (rank / m) * qq:
            max_rank = rank
    sig = [False] * m
    for rank, idx in enumerate(order, start=1):
        if rank <= max_rank:
            sig[idx] = True
    return sig


def _mean(xs: list) -> Optional[float]:
    return (sum(xs) / len(xs)) if xs else None


def _zero_trade_detail(diag) -> str:
    """Render edge_validate's best-effort zero-trade diagnostic for the terminal reason."""
    if not isinstance(diag, dict) or not diag:
        return "no diagnostic"
    n = diag.get("entry_signals")
    b = diag.get("session_blocked")
    if n == 0:
        return "0 entry signals"
    if n is not None and n > 0 and b == n:
        return f"all {n} entry signals blocked by the 16:59-ET session-close mask"
    return f"{n} entry signals, {b} session-blocked, 0 completed trades"


def select_best_window(
    insample_by_session: dict, baseline_name: str, min_insample_trades: int
) -> tuple:
    """TRAIN-select on the IN-SAMPLE slice only (no OOS leak by construction).

    insample_by_session = {name: list[float]}. A windowed session (NOT the baseline) is a
    candidate iff it has >= min_insample_trades in-sample trades. Returns
    (best_name | None, K) where K = number of candidate windows (sessions_tried) and
    best_name is the candidate with the highest in-sample per-trade expectancy (None if K==0).
    Ties broken deterministically by name (sorted) so re-scores are reproducible.
    """
    candidates = {}
    for name in sorted(insample_by_session):
        if name == baseline_name:
            continue
        in_list = insample_by_session.get(name) or []
        if len(in_list) >= min_insample_trades:
            mu = _mean(in_list)
            if mu is not None and math.isfinite(mu):
                candidates[name] = mu
    k = len(candidates)
    if not candidates:
        return (None, 0)
    # max by expectancy; deterministic tie-break by name (sorted() above fixes iteration order,
    # and max keeps the FIRST max under equal values -> the alphabetically-first window).
    best_name = max(candidates, key=lambda n: candidates[n])
    return (best_name, k)


def _session_slices(s: dict) -> tuple:
    """Normalize one session's dict to (train, selval, insample, oos) supporting BOTH shapes:
      * three-way: {"train": [...], "selval": [...], "oos": [...]}  (the third-holdout driver)
      * two-way:   {"insample": [...], "oos": [...]}                 (legacy / --validation-frac 0)
    `insample` is always TRAIN + SELECT-VALIDATION (the full pre-discovery slice) — the anchor
    the baseline floor and the window's edge_validate in-sample bound are computed on, so the
    OOS-certification semantics are byte-identical to the 2-way when selval is empty."""
    s = s or {}
    if "train" in s or "selval" in s:
        train = s.get("train") or []
        selval = s.get("selval") or []
    else:
        train = s.get("insample") or []
        selval = []
    # train / selval / oos are returned by REFERENCE (do NOT copy) so an injected ci_fn that
    # keys on object identity sees the SAME list the caller passed; `insample` is a fresh
    # train+selval concat used only for _mean anchors (never identity-keyed).
    return (train, selval, train + selval, s.get("oos") or [])


def decide_session_verdict(
    sessions: dict,
    *,
    baseline_name: str = BASELINE_SESSION,
    min_insample_trades: int = DEFAULT_MIN_INSAMPLE_TRADES,
    min_windowed_oos_trades: int = DEFAULT_MIN_WINDOWED_OOS_TRADES,
    min_baseline_oos_trades: int = DEFAULT_MIN_BASELINE_OOS_TRADES,
    base_ci_confidence: float = DEFAULT_CI_CONFIDENCE,
    expectancy_bound_frac: float = DEFAULT_EXPECTANCY_BOUND_FRAC,
    validation_enabled: bool = False,
    min_selval_trades: int = DEFAULT_MIN_SELVAL_TRADES,
    ci_fn: Callable = None,
    edge_verdict_fn: Callable = None,
) -> dict:
    """The selection-aware, three-way-holdout session verdict. PURE — all engine/stat deps injected.

    sessions = {name: {"train": list, "selval": list, "oos": list}} for every grid name
    (incl. baseline_name = GLOBEX = the 24/5 unfiltered set). The legacy 2-way shape
    {name: {"insample": list, "oos": list}} is also accepted (treated as train=insample,
    selval=[], validation gate inactive) so existing callers/tests are unchanged.

    Three-way holdout (when validation_enabled): SELECT the best window on TRAIN; the selected
    window must then CONFIRM on SELECT-VALIDATION (positive expectancy AND beats the 24/5
    baseline on the same slice, with >= min_selval_trades; too few -> conservative baseline
    fall-back); only then is it CERTIFIED on FINAL-OOS (never touched by selection/validation).

    ci_fn(profits, confidence) -> (exp, ci_low, n)   [inject edge_validate.compute_expectancy_ci]
    edge_verdict_fn(oos_exp, oos_ci_low, oos_n, insample_exp, min_oos, bound_frac)
        -> (status, reason)                          [inject edge_validate.decide_edge_verdict]

    Returns a dict:
      scored: bool          — True -> caller writes the 4 columns; False -> DEFER (leave NULL).
      best_session: str|None
      sessions_tried: int|None
      reason: str
      is_error_defer: bool  — (always False here; ERROR defers are raised by the caller).
      + diagnostics (baseline_oos_exp/_n, best_window, best_window_oos_exp/_n, sidak_conf,
        best_window_selval_exp/_n).
    """
    def _defer(reason: str) -> dict:
        # verdict_kind=None: a DEFER is not a verdict (the winner is left unscored / re-eligible).
        # The only scored=False, is_error_defer=False defer here is baseline-OOS<min (:246), which
        # #612 part 1 backs off via session_defer_count rather than persisting a verdict_kind.
        return {"scored": False, "best_session": None, "sessions_tried": None,
                "reason": reason, "is_error_defer": False, "verdict_kind": None}

    # Normalize every session to (train, selval, insample, oos) up front.
    slices = {name: _session_slices(s) for name, s in sessions.items()}
    base_train, base_selval, base_in, base_oos = slices.get(
        baseline_name, ([], [], [], []))
    base_in_exp = _mean(base_in)
    base_oos_exp, base_oos_ci, base_oos_n = ci_fn(base_oos, base_ci_confidence)

    # Baseline must be computable to anchor + delta-compare. Too few OOS trades overall =
    # the winner is simply too fresh -> benign DEFER (re-scores when more OOS data accrues).
    if base_oos_exp is None or base_oos_n is None or base_oos_n < min_baseline_oos_trades:
        n_str = base_oos_n if base_oos_n is not None else 0
        return _defer(f"defer: 24/5 baseline OOS uncomputable / {n_str} < min "
                      f"{min_baseline_oos_trades} — too few OOS trades to anchor")

    # SELECT on the TRAIN slice only (never selval, never OOS).
    best_name, k = select_best_window(
        {n: sl[0] for n, sl in slices.items()},   # sl[0] = train
        baseline_name, min_insample_trades,
    )

    # verdict_kind defaults to 'baseline' (#612 part 2): EVERY scored return below except the
    # final discovered one sets best_session=baseline_name (the grid WAS evaluated and the 24/5
    # GLOBEX baseline stood — a REAL verdict). The final return overrides to 'discovered'. This is
    # a real evaluation either way, distinct from the #610 'sentinel' (set in compute_session_score
    # when the grid could NOT be evaluated). decide_session_verdict NEVER produces 'sentinel'.
    diag = {"scored": True, "sessions_tried": k, "is_error_defer": False,
            "verdict_kind": "baseline",
            "baseline_oos_exp": base_oos_exp, "baseline_oos_n": base_oos_n,
            "best_window": best_name, "best_window_oos_exp": None,
            "best_window_oos_n": None, "sidak_conf": None,
            "best_window_selval_exp": None, "best_window_selval_n": None,
            # oos_pvalue: the selected window's one-sided OOS p-value, Šidák-adjusted by K.
            # ONLY set on a 'discovered' verdict (the BH-FDR block reads it); NULL otherwise.
            "oos_pvalue": None}

    # No windowed candidate had enough in-sample data to select on -> baseline stands.
    if best_name is None:
        diag.update(best_session=baseline_name,
                    reason=f"scored: K=0 (no window had >= {min_insample_trades} in-sample "
                           f"trades) -> 24/5 baseline")
        return diag

    # The baseline-anchored floor needs a POSITIVE baseline in-sample expectancy; a
    # non-positive 24/5 in-sample edge is an overfit signature and can't anchor a window
    # (a non-positive floor would be trivially satisfied). -> baseline stands.
    if base_in_exp is None or not math.isfinite(base_in_exp) or base_in_exp <= 0:
        diag.update(best_session=baseline_name,
                    reason="scored: 24/5 baseline in-sample expectancy non-positive — "
                           "cannot anchor a window -> baseline")
        return diag

    win_train, win_selval, win_in, win_oos = slices.get(best_name, ([], [], [], []))
    # win_in is TRAIN+SELVAL (the full discovery-era slice). DELIBERATE: the FINAL-OOS edge gate
    # anchors to all pre-discovery data, so SELVAL informs BOTH the confirm gate (above) and the
    # discovery anchor (below). This is NOT a FINAL-OOS leak — OOS is never touched by selection
    # or validation — just a richer in-sample anchor; at validation_frac=0 it equals the 2-way
    # in-sample, preserving byte-identical revert (Forge LOW/doc).
    win_in_exp = _mean(win_in)

    # (b) SELECT-VALIDATION confirm gate (the third never-touched holdout). The window was
    #     SELECTED on TRAIN; before spending any OOS, it must still hold on the SELECT-VALIDATION
    #     slice — positive expectancy AND beating the 24/5 baseline there. This catches a
    #     TRAIN-lucky pick that does not generalize even WITHIN the discovery era, removing the
    #     selection↔OOS correlation that a 2-way split leaves. Inactive when validation is off.
    if validation_enabled:
        win_selval_exp = _mean(win_selval)
        base_selval_exp = _mean(base_selval)
        diag.update(best_window_selval_exp=win_selval_exp, best_window_selval_n=len(win_selval))
        if len(win_selval) < min_selval_trades or win_selval_exp is None \
                or not math.isfinite(win_selval_exp):
            diag.update(best_session=baseline_name,
                        reason=f"scored: best window {best_name} has "
                               f"{len(win_selval)} < {min_selval_trades} SELECT-VALIDATION "
                               f"trades — cannot confirm -> 24/5 baseline")
            return diag
        if win_selval_exp <= 0:
            diag.update(best_session=baseline_name,
                        reason=f"scored: best window {best_name} SELECT-VALIDATION expectancy "
                               f"{win_selval_exp:.4f} <= 0 (TRAIN-lucky) -> 24/5 baseline")
            return diag
        # The baseline SELECT-VALIDATION expectancy MUST be computable to run the beat-baseline
        # check; if it is not (no baseline selval), we cannot validate the window against the
        # baseline on this slice -> conservative baseline fall-back (never certify against an
        # absent comparison). In the driver this is unreachable — a window's selval is a strict
        # subset of the full-set (GLOBEX) baseline selval, so base_selval_n >= win_selval_n >=
        # min_selval_trades whenever the length gate passes — but decide_session_verdict is a
        # pure function callable with arbitrary inputs, so it fail-safes here too.
        if base_selval_exp is None or not math.isfinite(base_selval_exp):
            diag.update(best_session=baseline_name,
                        reason=f"scored: best window {best_name} — 24/5 baseline has no "
                               f"SELECT-VALIDATION data to validate against -> 24/5 baseline")
            return diag
        if win_selval_exp <= base_selval_exp:
            diag.update(best_session=baseline_name,
                        reason=f"scored: best window {best_name} SELECT-VALIDATION "
                               f"{win_selval_exp:.4f} does not beat 24/5 baseline "
                               f"{base_selval_exp:.4f} there -> 24/5 baseline")
            return diag

    # (a) Šidák-widen the window's OOS CI by K before certifying.
    sidak_conf = sidak_confidence(base_ci_confidence, k)
    win_oos_exp, win_oos_ci, win_oos_n = ci_fn(win_oos, sidak_conf)
    diag.update(best_window_oos_exp=win_oos_exp, best_window_oos_n=win_oos_n,
                sidak_conf=sidak_conf)

    # (e) The windowed backtest must INDEPENDENTLY reach edge_validated on its OWN in-sample
    #     anchor (this enforces CI>0, n >= min_windowed_oos_trades, and win_oos >= frac×win_in).
    edge_status, edge_reason = edge_verdict_fn(
        win_oos_exp, win_oos_ci, win_oos_n, win_in_exp,
        min_windowed_oos_trades, expectancy_bound_frac,
    )

    if edge_status != "edge_validated":
        diag.update(best_session=baseline_name,
                    reason=f"scored: best window {best_name} not edge_validated ({edge_reason}) "
                           f"-> 24/5 baseline")
        return diag

    # (c) Baseline-anchored floor: window OOS expectancy >= frac × 24/5 in-sample expectancy.
    floor = expectancy_bound_frac * base_in_exp
    if win_oos_exp is None or win_oos_exp < floor:
        diag.update(best_session=baseline_name,
                    reason=f"scored: best window {best_name} OOS {win_oos_exp} < "
                           f"{expectancy_bound_frac}×baseline-in-sample {base_in_exp} "
                           f"(floor {floor}) -> baseline")
        return diag

    # (d) Delta gate: window must beat the 24/5 baseline OOS expectancy.
    if win_oos_exp <= base_oos_exp:
        diag.update(best_session=baseline_name,
                    reason=f"scored: best window {best_name} OOS {win_oos_exp} does not beat "
                           f"24/5 baseline OOS {base_oos_exp} -> baseline")
        return diag

    # Record the selected window's one-sided OOS p-value, Šidák-adjusted by K, for the
    # block-level BH-FDR finalizer (#625). Computed here (not at the CI gate) on win_oos so it
    # exists only for an actual 'discovered' verdict; None -> the caller persists NULL and the
    # winner is excluded from the FDR block (cannot be a false discovery if it has no p-value).
    win_oos_p = sidak_adjust_pvalue(oos_pvalue(win_oos), k)
    diag.update(best_session=best_name, verdict_kind="discovered", oos_pvalue=win_oos_p,
                reason=f"scored: {best_name} edge_validated (Šidák conf={sidak_conf:.4f}, K={k}, "
                       f"p={'NA' if win_oos_p is None else f'{win_oos_p:.4g}'}), "
                       f"OOS {win_oos_exp:.4f} > baseline OOS {base_oos_exp:.4f} and "
                       f">= floor {floor:.4f}")
    return diag


def _coerce_bound_naive(dt):
    """Drop tz keeping WALL-CLOCK if aware (== pandas tz_localize(None) ==
    edge_validate._coerce_boundary_for_index against a naive entry series); naive -> as-is.
    Pure (no pandas) so assert_no_oos_leak stays depless-importable. Using wall-clock-drop
    (NOT a UTC-convert) is what keeps this check CONSISTENT with split_oos_insample on a
    tz-aware boundary (Forge MED-1)."""
    if dt is None:
        return None
    if getattr(dt, "tzinfo", None) is not None:
        return dt.replace(tzinfo=None)
    return dt


def assert_no_oos_leak(insample_entry_times: list, boundary) -> None:
    """Defense-in-depth: the in-sample slice the scorer selects on must contain NO trade
    past the discovery boundary. Mirrors split_oos_insample's boundary-day rule EXACTLY so it
    checks the SAME slice _insample_et derives (not a stricter one): a date-granular (midnight)
    boundary makes the WHOLE boundary calendar day in-sample (leak iff entry's DATE is after
    the boundary's date); a sub-day boundary splits exactly (leak iff entry > boundary).

    Without the boundary-day branch a legit boundary-day in-sample trade (e.g. 14:00 on a
    midnight `discovery_data_end`) is falsely flagged -> AssertionError -> error-defer -> the
    winner never scores (Forge HIGH re-verify). Pure (no pandas) — stays depless-importable.
    Boundary coerced the SAME way (wall-clock-drop) the derivation + split use."""
    if boundary is None:
        raise ValueError("no discovery boundary -> cannot define an in-sample slice")
    b = _coerce_bound_naive(boundary)
    # Date-granular iff the boundary is exactly midnight (== split's `bound == bound.normalize()`).
    date_granular = (b.hour == 0 and b.minute == 0 and b.second == 0 and b.microsecond == 0
                     and getattr(b, "nanosecond", 0) == 0)  # exact == split's bound==normalize()
    bad = []
    for t in insample_entry_times:
        if t is None:
            continue
        tt = _coerce_bound_naive(t)
        leaked = (tt.date() > b.date()) if date_granular else (tt > b)
        if leaked:
            bad.append(t)
    if bad:
        raise AssertionError(
            f"OOS leak in selection slice: {len(bad)} in-sample trades past boundary {boundary}"
        )


# --------------------------------------------------------------------------- #
# Driver — engine-coupled, runs on dora. Lazy imports so the pure core imports
# on a depless Mac.
# --------------------------------------------------------------------------- #

def _val_boundary_from(insample_entry_times: list, validation_frac: float):
    """The SHARED train/select-validation time boundary: the (1 - validation_frac) quantile of
    the 24/5 baseline's in-sample entry times, so the EARLIEST (1 - frac) fraction is TRAIN and
    the latest `frac` is SELECT-VALIDATION. Computed ONCE on the full (GLOBEX) in-sample set so
    EVERY window is carved at the SAME calendar time — a per-window count-quantile would make
    each window's holdout a different time span (a population-asymmetry confound, #598 / #604).

    Returns the last-TRAIN entry datetime (entries <= it are TRAIN), or None when validation is
    off / there is too little in-sample data to carve. Pure (stdlib) -> unit-testable depless."""
    if validation_frac is None or validation_frac <= 0:
        return None
    xs = sorted(t for t in (insample_entry_times or []) if t is not None)
    n = len(xs)
    if n < 2:                      # need >= 1 train AND >= 1 selval to define a holdout
        return None
    idx = int(math.floor((1.0 - validation_frac) * n)) - 1   # index of the last TRAIN entry
    idx = max(0, min(idx, n - 2))  # guarantee >= 1 train and (modulo ties) >= 1 selval
    return xs[idx]


def _split_trades_by_session(trades_df, boundary, validation_frac: float = 0.0):
    """For each SESSION_GRID name, filter the trade set to the window by PURE ET window and
    produce the THREE-WAY holdout (TRAIN / SELECT-VALIDATION / FINAL-OOS), reusing
    edge_validate.split_oos_insample for BOTH the discovery boundary and the shared
    train/select-validation boundary (so the boundary-day rule is never re-implemented).

    Returns (sessions, bad_mark, val_boundary) where
      sessions = {name: {"train": list, "selval": list, "oos": list, "insample_et": list}}
      bad_mark = True if ANY trade has a non-finite Profit or NaT EntryTime (fail-safe DEFER).
      val_boundary = the shared train/selval cut (None when validation off / too little to carve).
    When validation_frac <= 0: train = full in-sample, selval = [] (the prior 2-way behavior)."""
    import pandas as pd  # type: ignore
    import edge_validate as ev  # type: ignore
    from collections import Counter
    from src.live.session import SESSION_GRID, SESSION_GRID_NAMES, et_in_window  # type: ignore

    # One full-frame split first to surface a poisoned mark (NaT/non-finite) ONCE.
    _, _, bad_mark = ev.split_oos_insample(trades_df, boundary)
    if bad_mark:
        return ({}, True, None)

    # ET entry-time series (tz-aware, America/New_York) for the window filter.
    et = pd.to_datetime(trades_df["EntryTime"], errors="coerce", utc=True)
    et_ny = et.dt.tz_convert("America/New_York")

    # SHARED train/select-validation boundary from the FULL (24/5) in-sample entry set — one
    # calendar time applied to every window. None when validation is off / too little data.
    full_ins_et = _insample_et(et_ny, boundary)
    val_boundary = _val_boundary_from(full_ins_et, validation_frac)

    sessions = {}
    for name in SESSION_GRID_NAMES:
        window = SESSION_GRID[name]
        if window is None:  # GLOBEX -> no filter (the 24/5 baseline = the full set).
            sub = trades_df
            sub_et = et_ny
        else:
            start_t, end_t = window
            mask = et_ny.map(
                lambda x: (x is not None and not pd.isna(x)
                           and et_in_window(x.to_pydatetime(), start_t, end_t))
            )
            sub = trades_df.loc[mask.values]
            sub_et = et_ny[mask.values]
        oos, insample, _ = ev.split_oos_insample(sub, boundary)
        if val_boundary is None:
            train, selval = insample, []
        else:
            # TRAIN = entries <= the shared val boundary, split as an EXACT instant
            # (date_granular_boundary=False): val_boundary is an actual EntryTime, so an
            # exact-midnight one must NOT pull its whole calendar day into TRAIN (Forge HIGH).
            # SELECT-VALIDATION = in-sample \ train as a profit MULTISET — exact because
            # {<= val_boundary} is a strict subset of {<= discovery boundary} (val precedes
            # discovery), so count_insample(v) >= count_train(v) for every profit value v.
            _, train, _ = ev.split_oos_insample(sub, val_boundary, date_granular_boundary=False)
            selval = list((Counter(insample) - Counter(train)).elements())
        # in-sample ET entry times (for the OOS-leak assertion) — boundary-day rule mirrors
        # split_oos_insample: naive-UTC compare, with the whole boundary calendar day in-sample.
        ins_et = _insample_et(sub_et, boundary)
        sessions[name] = {"train": train, "selval": selval, "oos": oos, "insample_et": ins_et}
    return (sessions, False, val_boundary)


def _insample_et(et_ny_series, boundary):
    """Naive-UTC entry datetimes in the in-sample slice (EntryTime <= boundary,
    boundary-day-inclusive), for the no-leak assertion. Uses the IDENTICAL entry
    representation (naive-UTC) + boundary coercion (edge_validate._coerce_boundary_for_index)
    + boundary-day branch as split_oos_insample, so the leak check verifies the SAME slice
    split actually used. A hand-rolled UTC-convert here disagreed with split's tz_localize
    wall-clock-drop on a tz-aware boundary and could check only a subset (Forge MED-1).
    Robust to tz/NaT."""
    import edge_validate as ev  # type: ignore
    if et_ny_series is None or len(et_ny_series) == 0:
        return []
    naive_utc = et_ny_series.dt.tz_convert("UTC").dt.tz_localize(None)
    bound = ev._coerce_boundary_for_index(boundary, naive_utc)  # the SAME helper split uses
    if bound == bound.normalize():
        mask = naive_utc.dt.normalize() <= bound.normalize()
    else:
        mask = naive_utc <= bound
    valid = mask.values & naive_utc.notna().values
    return [t.to_pydatetime() for t in naive_utc[valid]]


def compute_session_score(winner: dict, args, slippage_eta: float) -> dict:
    """Score ONE winner across the session grid. No DB access.

    ERROR conditions (NULL boundary, backtest error, bad mark) -> DEFER with
    is_error_defer=True (feeds the systemic-break alarm). A benign 'not enough OOS data'
    DEFER (from the verdict) has is_error_defer=False.
    """
    import edge_validate as ev  # type: ignore

    wid = str(winner["id"])
    base = {"winner_id": wid, "instrument": winner.get("instrument_id"),
            "strategy_type": winner.get("strategy_type_id")}

    def _err_defer(reason: str) -> dict:
        return {**base, "scored": False, "best_session": None, "sessions_tried": None,
                "reason": reason, "is_error_defer": True, "verdict_kind": None}

    boundary = winner.get("discovery_data_end")
    if boundary is None:
        return _err_defer("defer: NULL discovery_data_end — cannot define OOS boundary")

    bt = ev.run_full_backtest(
        winner["strategy_type_id"], winner["instrument_id"], winner.get("parameters") or {},
        slippage_eta, conservative_tp_fill=True, tod_slippage=True,
    )
    if "error" in bt:
        return _err_defer(f"defer: {bt['error']}")

    trades_df = bt.get("trades_df")
    if trades_df is None or "EntryTime" not in getattr(trades_df, "columns", []):
        return _err_defer("defer: unexpected backtest shape — no EntryTime column")

    # The backtest ran clean and returned zero trades, so there is no trade population from which
    # to build a session grid. For a FIXED parameter set this cannot resolve by waiting: the
    # dominant observed cause is every entry signal landing on a bar the 16:59-ET session-close
    # mask blocks, so the simulator can NEVER enter (the diagnostic counts below explain it).
    # Left a NULL error-defer it re-enters the oldest-first cohort and re-burns a full backtest
    # forever (head-of-line starvation), AND pollutes the >25% ERROR_DEFER_ALARM_FRACTION
    # systemic-break alarm with a non-break. Persist a TERMINAL sentinel instead:
    # best_session=GLOBEX is the safe "no discovered session → trade 24/5" verdict (= current live
    # behaviour; research-only column), sessions_tried=0 (no window was ever a candidate), and
    # verdict_kind='sentinel' (#612 part 2) marks "could NOT evaluate the grid" as distinct from
    # a real evaluated GLOBEX 'baseline'. scored=True routes it through persist_chunk →
    # session_scored_at is set → the winner LEAVES the cohort and the backlog STRICTLY drains.
    if len(trades_df) == 0:
        detail = _zero_trade_detail(bt.get("zero_trade_diag"))
        return {**base, "scored": True, "best_session": BASELINE_SESSION, "sessions_tried": 0,
                "verdict_kind": "sentinel", "is_error_defer": False,
                "reason": f"sentinel: zero-trade backtest ({detail}) — no trade population to "
                          "build a session grid from; permanent for a fixed parameter set "
                          "-> terminal GLOBEX"}

    validation_frac = getattr(args, "validation_frac", 0.0)
    try:
        sessions, bad_mark, val_boundary = _split_trades_by_session(
            trades_df, boundary, validation_frac)
    except Exception as e:
        return _err_defer(f"defer: session split error: {e}")
    if bad_mark:
        return _err_defer("defer: non-finite Profit / NaT EntryTime — fail-safe, never score")

    # Validation requested but the in-sample is too small to carve the SELECT-VALIDATION holdout
    # (<2 in-sample trades). #610: this is a PERMANENT benign condition — the in-sample slice is
    # bounded ABOVE by the FIXED discovery boundary, so <2 in-sample trades can NEVER grow on this
    # winner (unlike the OOS-growth defer in decide_session_verdict, which DOES resolve as more
    # OOS data accrues). Left a NULL defer it re-enters the oldest-first cohort every night and
    # re-burns a full backtest forever (head-of-line starvation; no progress cursor). Persist a
    # TERMINAL sentinel instead: best_session=GLOBEX is the safe "no discovered session → trade
    # 24/5" verdict (= current live behavior; research-only column), sessions_tried=0 (no window
    # was ever a candidate). scored=True routes it through persist_chunk → session_scored_at is
    # set → the winner LEAVES the cohort and the backlog STRICTLY drains. is_error_defer stays
    # False (no systemic break — never trips the alarm and never retries). DISTINCT from the
    # TRANSIENT baseline-OOS<min defer, which is intentionally kept a NULL benign defer so it
    # re-scores when OOS data accrues (#610 care note: never stamp an OOS-growth defer terminal).
    if validation_frac > 0 and val_boundary is None:
        # #612 part 2: verdict_kind='sentinel' makes this #610 terminal-GLOBEX DISTINGUISHABLE from
        # a real K=0 GLOBEX-fallback (decide_session_verdict -> 'baseline'). Both write
        # best_session=GLOBEX, sessions_tried=0; only verdict_kind tells the vintage-gated picker
        # "could NOT evaluate the grid, defaulted to GLOBEX" from "evaluated, baseline won".
        return {**base, "scored": True, "best_session": BASELINE_SESSION, "sessions_tried": 0,
                "verdict_kind": "sentinel",
                "reason": "sentinel: validation requested but <2 in-sample trades — cannot carve "
                          "the SELECT-VALIDATION holdout on a fixed discovery boundary (permanent) "
                          "-> terminal GLOBEX", "is_error_defer": False}

    # Defense-in-depth: selection slice must be OOS-clean (split_oos_insample guarantees it).
    # insample_et covers the FULL pre-discovery slice (TRAIN + SELECT-VALIDATION), so this
    # equally guards both selection (TRAIN) and the validation holdout against OOS leak.
    try:
        for name, s in sessions.items():
            assert_no_oos_leak(s.get("insample_et") or [], boundary)
    except AssertionError as e:
        return _err_defer(f"defer: {e}")

    verdict = decide_session_verdict(
        {n: {"train": s["train"], "selval": s["selval"], "oos": s["oos"]}
         for n, s in sessions.items()},
        baseline_name=BASELINE_SESSION,
        min_insample_trades=args.min_insample_trades,
        min_windowed_oos_trades=args.min_windowed_oos_trades,
        min_baseline_oos_trades=args.min_baseline_oos_trades,
        base_ci_confidence=args.ci_confidence,
        expectancy_bound_frac=args.expectancy_bound_frac,
        validation_enabled=(validation_frac > 0),
        min_selval_trades=args.min_selval_trades,
        ci_fn=lambda profits, confidence: ev.compute_expectancy_ci(
            profits, confidence=confidence, n_boot=args.ci_bootstrap, seed=args.ci_seed),
        edge_verdict_fn=ev.decide_edge_verdict,
    )
    return {**base, **verdict}


# Every migration-added `winners` column this scorer READS or WRITES: the session-grid set
# (#598 foundation / #612 / #625) plus discovery_data_end (#869 — the OOS split boundary read
# by _load_winners; the newest non-session column and the one plausibly at future deploy-drift
# risk). If the deployed code is AHEAD of the applied schema (the #753 class: version bump +
# persist shipped, migration not run), every per-winner persist fails with `column X does not
# exist`. That failure is only SURFACED if the run reaches the persist chunk — a slow bar-load
# hitting the nightly `timeout` (rc=124) kills the run FIRST, the persist-anomaly 🚨 never fires,
# and the whole fleet re-drain stalls SILENTLY (the exact #753 incident: 0 winners at v3 for
# ~3 weeks). The preflight below checks this set BEFORE any bar-load and fails loud. Bedrock
# columns (id/instrument_id/parameters/strategy_type_id/status) are omitted — they predate every
# session migration and are not the code-ahead-of-migration class this guard exists for.
REQUIRED_WINNER_COLUMNS = (
    "best_session",
    "session_scored_at",
    "sessions_tried",
    "session_grid_version",
    "session_verdict_kind",
    "session_oos_pvalue",
    "session_selected_window",
    "session_defer_count",
    "session_last_attempt_at",
    "discovery_data_end",
)


def _missing_required_columns(present_columns, required=REQUIRED_WINNER_COLUMNS):
    """Pure core of the deploy-drift preflight: given the set of column names PRESENT on
    `winners`, return the required session-grid columns that are MISSING (order-preserved,
    empty list = contract satisfied). No DB / no sqlalchemy — unit-testable on a depless host."""
    present = set(present_columns)
    return [c for c in required if c not in present]


def preflight_schema_contract(get_db_fn, *, required=REQUIRED_WINNER_COLUMNS):
    """Deploy-drift guard (#753): return the REQUIRED `winners` columns missing from the live
    DB (empty = OK). Mirrors the real persist's dependency on these columns by reading the same
    catalog the driver resolves against (`information_schema.columns`), so a code/migration split
    is caught here instead of as a silent mid-fleet persist failure hidden behind a bar-load
    timeout. Read-only; any DB/connection error propagates (a broken DB is itself a hard failure)."""
    from sqlalchemy import text  # type: ignore  (lazy: keep module importable on a depless host)

    with get_db_fn() as db:
        # table_schema='public' qualifier: the unqualified `UPDATE winners` in the persist path
        # resolves to public.winners on this DB, so scope the catalog read to the same schema.
        # Without it, a same-named table in another schema on the search_path would UNION its
        # columns into the present-set and could MASK a genuinely missing public.winners column
        # (a fail-OPEN — the exact drift this guard must catch). Cross-vendor + in-house review
        # both flagged this.
        rows = db.execute(text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'winners' AND table_schema = 'public'"
        )).fetchall()
    return _missing_required_columns((r[0] for r in rows), required)


def _persist_session(db, wid, best_session, sessions_tried, grid_version, dry_run: bool,
                     *, verdict_kind=None, oos_pvalue=None, selected_window=None):
    """Scoped single-row write of the session columns. No-op under dry_run.

    Mirrors edge_validate._persist's rowcount==1 guard: a PK-scoped UPDATE must touch
    exactly one row; rc!=1 raises (mass-write / vanished-winner guard), unknown rc warns.

    #612 part 2: also writes session_verdict_kind (discovered|baseline|sentinel) so a consumer
    can distinguish a real verdict from the #610 sentinel-GLOBEX.
    #612 part 1: a SCORED winner leaves the cohort (session_scored_at set), so its defer-backoff
    state is reset (session_defer_count=0, session_last_attempt_at cleared) — this gives a clean
    retry budget if a later grid-version bump re-enters the winner into the cohort.
    #625: also writes session_oos_pvalue (the selected window's Šidák-adjusted one-sided OOS
    p-value; NULL except on a 'discovered' verdict) and session_selected_window (the PRE-FDR
    picked window, preserved so the --bh-fdr finalizer can demote/restore best_session
    idempotently — it overwrites best_session=GLOBEX on FDR failure without losing the window).
    """
    if dry_run or db is None:
        return
    from sqlalchemy import text  # type: ignore

    # UTC-naive stamp (the column is TIMESTAMP WITHOUT TIME ZONE) — consistent with the rest
    # of the fleet + the project's UTC-in-DB convention; a naive *local* stamp would mislead a
    # future consumer comparing against CURRENT_DATE / UTC (the documented TZ-cast trap).
    scored_at = datetime.now(timezone.utc).replace(tzinfo=None)
    res = db.execute(text("""
        UPDATE winners SET
            best_session            = :bs,
            session_scored_at       = :sa,
            sessions_tried          = :k,
            session_grid_version    = :gv,
            session_verdict_kind    = :vk,
            session_oos_pvalue      = :pv,
            session_selected_window = :sw,
            session_defer_count     = 0,
            session_last_attempt_at = NULL
        WHERE id = :wid
    """), {"bs": best_session, "sa": scored_at, "k": sessions_tried,
           "gv": grid_version, "vk": verdict_kind, "pv": oos_pvalue,
           "sw": selected_window, "wid": wid})
    rc = getattr(res, "rowcount", None)
    if rc is None:
        print(f"⚠ session_grid_score: UPDATE on winner {wid} returned unknown rowcount — "
              f"cannot verify single-row write")
    elif rc != 1:
        raise RuntimeError(
            f"session_grid_score: scoped UPDATE on winner {wid} touched {rc} rows (expected 1)")


def _persist_defer_backoff(db, wid, dry_run: bool):
    """#612 part 1 — record one benign baseline-OOS<min defer: bump session_defer_count and stamp
    session_last_attempt_at. Does NOT touch session_scored_at, so the winner stays UNSCORED and
    re-eligible — but the cohort query now skips it until its exponential cooldown elapses, so a
    perma-deferring low-frequency winner stops re-burning the oldest-first head every night.

    Same rowcount==1 guard as _persist_session (mass-write / vanished-winner). No-op under dry_run.
    """
    if dry_run or db is None:
        return
    from sqlalchemy import text  # type: ignore

    now = datetime.now(timezone.utc).replace(tzinfo=None)   # UTC-naive (the column has no tz)
    res = db.execute(text("""
        UPDATE winners SET
            session_defer_count     = COALESCE(session_defer_count, 0) + 1,
            session_last_attempt_at = :now
        WHERE id = :wid
    """), {"now": now, "wid": wid})
    rc = getattr(res, "rowcount", None)
    if rc is None:
        print(f"⚠ session_grid_score: defer-backoff UPDATE on winner {wid} returned unknown "
              f"rowcount — cannot verify single-row write")
    elif rc != 1:
        raise RuntimeError(
            f"session_grid_score: defer-backoff UPDATE on winner {wid} touched {rc} rows "
            f"(expected 1)")


def _is_connection_error(exc) -> bool:
    """True only when SQLAlchemy says the transaction/connection is unusable.

    Per-row data errors must remain SAVEPOINT-isolated. Import lazily because the pure-core
    tests intentionally import this module without the engine dependency installed.

    The asymmetry between OperationalError and InterfaceError is DELIBERATE (cross-vendor review,
    #1241). `OperationalError` requires `connection_invalidated` because it is the ordinary
    server-side error class — a deadlock or serialization failure must stay SAVEPOINT-isolated
    rather than abort a whole chunk. `InterfaceError` matches unconditionally because it means the
    DBAPI *connection object itself* is unusable ('connection already closed'), which SQLAlchemy
    does not always pair with `connection_invalidated` when the error surfaces outside statement
    execution. The costs are asymmetric too: over-firing now costs one provably-safe pre-commit
    retry, while under-firing reproduces the #1241 outage (42 derivative PendingRollbackErrors and
    a red nightly batch).
    """
    try:
        from sqlalchemy import exc as sa_exc  # type: ignore
    except ImportError:
        return False
    if isinstance(exc, sa_exc.PendingRollbackError):
        return True
    if isinstance(exc, sa_exc.DBAPIError) and getattr(exc, "connection_invalidated", False):
        return True
    return isinstance(exc, sa_exc.InterfaceError)


class _RetryablePassLoss(Exception):
    """Internal marker: the session died BEFORE the pass committed (#1241).

    Carries the original driver exception. Only this class is retried — a connection lost DURING
    commit leaves an in-doubt transaction and propagates untouched.
    """

    def __init__(self, original):
        super().__init__(str(original))
        self.original = original


def _persist_atomic_pass(get_db_fn, items: list, persist_one, anomaly_kind: str,
                         commit_failure: str) -> tuple:
    """Run one all-or-nothing persistence pass on one session.

    A SAVEPOINT can isolate a bad row, but cannot repair a lost outer connection. Connection
    death therefore escapes immediately so the caller can retry this entire atomic pass on a
    new session; ordinary row failures retain the established isolate-and-continue behavior.

    WHERE the connection dies decides whether a retry is legal, so the two sites are NOT
    symmetric (cross-vendor review, #1241):
      * BEFORE commit → nothing can have been persisted (releasing a SAVEPOINT does not commit),
        so the pass is provably re-runnable. Raised as _RetryablePassLoss. This is the class the
        real 2026-07-29 outage fell into: the FIRST item's UPDATE raised
        'SSL connection has been closed unexpectedly'.
      * DURING commit → the outcome is IN DOUBT. The server may have committed before the
        acknowledgement was lost, so re-running would apply _persist_defer_backoff's
        non-idempotent `session_defer_count + 1` a second time. That is NEVER retried: it fails
        loud and re-raises, which is the correct handling of an in-doubt transaction.
    """
    persisted = failures = 0
    with get_db_fn() as db:
        for r in items:
            try:
                with db.begin_nested():
                    persist_one(db, r)
                persisted += 1
            except Exception as e:
                if _is_connection_error(e):
                    # Pre-commit: provably nothing durable yet → safe to retry the whole pass.
                    raise _RetryablePassLoss(e) from e
                failures += 1
                print(f"  🚨 session_grid_score: {anomaly_kind} anomaly winner "
                      f"{str(r['winner_id'])[:8]}: {e}", flush=True)
                continue
        try:
            db.commit()
        except Exception as e:
            if _is_connection_error(e):
                # In-doubt commit — deliberately NOT retried (see the docstring).
                print(f"  🚨 CRITICAL: {commit_failure} — connection lost DURING commit, so the "
                      f"outcome is IN DOUBT and the pass is deliberately NOT retried: {e}",
                      flush=True)
                raise
            print(f"  🚨 CRITICAL: {commit_failure}: {e}", flush=True)
            raise
    return (persisted, failures)


def _persist_with_one_reconnect(get_db_fn, items: list, persist_one, anomaly_kind: str,
                                commit_failure: str, item_noun: str) -> tuple:
    """Retry one atomic persistence pass once when its session has died (#1241).

    WHY RETRYING THE WHOLE PASS IS SAFE even though _persist_defer_backoff's
    `session_defer_count + 1` is NOT idempotent: the pass is atomic. Every per-item SAVEPOINT
    lives inside ONE outer transaction, and exiting `db.begin_nested()` only RELEASEs the
    savepoint — it does not commit — so an aborted pass leaves nothing durable and the retry
    applies each bump exactly once. Verified empirically against real Postgres + SQLAlchemy: after
    three savepointed bumps and an outer rollback the counters read 0, and after the retry they
    read 1.

    An IN-DOUBT commit is NOT retried and never reaches this driver's retry branch: if the
    connection dies *during* `db.commit()` the server may already have committed, so re-running
    would double-apply the counter bump. `_persist_atomic_pass` prints a CRITICAL naming the
    in-doubt outcome and re-raises. Only `_RetryablePassLoss` (pre-commit) is retryable — which is
    the class the real outage fell into, so the fix still covers the production failure.
    """
    global _PERSIST_RECONNECTS
    for attempt in range(2):
        try:
            return _persist_atomic_pass(get_db_fn, items, persist_one, anomaly_kind,
                                        commit_failure)
        except _RetryablePassLoss as loss:
            # Only a PRE-COMMIT loss reaches here; an in-doubt commit propagates untouched.
            if attempt == 0:
                _PERSIST_RECONNECTS += 1
                print(f"  🚨 ALARM: session_grid_score connection lost during {anomaly_kind} "
                      f"pass: {loss} — retrying the atomic pass on a fresh session", flush=True)
                continue
            print(f"  🚨 CRITICAL: session_grid_score connection lost twice during "
                  f"{anomaly_kind} pass — {len(items)} {item_noun} in current chunk NOT "
                  f"persisted: {loss}", flush=True)
            raise loss.original from loss
    raise AssertionError("unreachable persistence retry state")


def persist_chunk(get_db_fn, computed: list, grid_version: int) -> tuple:
    """Persist the SCORED winners of one chunk, mirroring edge_validate's proven chunk
    persist: a SAVEPOINT (db.begin_nested) per winner so a single winner's DB error
    (e.g. the rowcount!=1 RuntimeError on a vanished/archived winner) rolls back ONLY that
    winner and the rest still commit — one anomaly never discards a whole chunk or aborts
    the batch (code-reviewer HIGH / silent-failure-hunter MED). A commit failure is loud +
    re-raises (the chunk is lost, never silently dropped). Returns (persisted, failures).

    Extracted as a seam so it is unit-testable with a fake db (the rowcount==1 guard
    otherwise has zero coverage — dry-run skips persist entirely).

    #1241: a lost CONNECTION is not a per-winner failure and a SAVEPOINT cannot isolate it, so
    that class aborts the pass at the first error and retries the whole atomic pass once on a
    fresh session — see _persist_with_one_reconnect.
    """
    scored_items = [r for r in computed if r.get("scored")]
    if not scored_items:
        return (0, 0)

    def persist_one(db, r):
        # selected_window = the PRE-FDR pick: only a discovered verdict picked a window.
        sw = r["best_session"] if r.get("verdict_kind") == "discovered" else None
        _persist_session(db, r["winner_id"], r["best_session"], r["sessions_tried"],
                         grid_version, dry_run=False, verdict_kind=r.get("verdict_kind"),
                         oos_pvalue=r.get("oos_pvalue"), selected_window=sw)

    return _persist_with_one_reconnect(
        get_db_fn, scored_items, persist_one, "persist",
        f"session_grid_score commit FAILED — {len(scored_items)} verdicts in current chunk NOT persisted",
        "verdicts",
    )


def persist_defer_backoff(get_db_fn, computed: list) -> tuple:
    """#612 part 1 — record the benign baseline-OOS<min defers of one chunk (bump the backoff
    counter so the cohort query can cool them down). ONLY scored=False AND is_error_defer=False
    items qualify (the single benign defer at decide_session_verdict :246): a SCORED winner left
    the cohort already, and an ERROR defer must keep retrying + alarming (never backed off).

    Mirrors persist_chunk's per-winner SAVEPOINT + loud-and-reraise commit so one winner's DB
    error never discards the chunk. Kept SEPARATE from persist_chunk (which counts SCORED verdicts)
    so the summary's `persisted` stays "verdicts durably committed". Returns (backoff_persisted,
    backoff_failures).

    #1241: this is the function whose swallowed 'SSL connection has been closed unexpectedly'
    reddened the whole nightly batch on 2026-07-29 — the connection-death class now aborts the
    pass at the first error and retries the atomic pass once on a fresh session.
    """
    backoff_items = [r for r in computed
                     if not r.get("scored") and not r.get("is_error_defer")]
    if not backoff_items:
        return (0, 0)

    def persist_one(db, r):
        _persist_defer_backoff(db, r["winner_id"], dry_run=False)

    return _persist_with_one_reconnect(
        get_db_fn, backoff_items, persist_one, "defer-backoff",
        f"session_grid_score defer-backoff commit FAILED — {len(backoff_items)} backoff bumps in current chunk NOT persisted",
        "backoff bumps",
    )


# --------------------------------------------------------------------------- #
# #625 — block-level Benjamini–Hochberg FDR finalizer.
# A SEPARATE `--bh-fdr` pass run AFTER a full re-score: the per-winner scorer records each
# 'discovered' winner's Šidák-by-K-adjusted one-sided OOS p-value (session_oos_pvalue) + its
# picked window (session_selected_window). This pass reads the WHOLE candidate block at the
# current grid version and applies BH at q (default 0.05); a winner whose discovery does NOT
# survive the block FDR is demoted to best_session=GLOBEX / verdict_kind='fdr_rejected' (the
# picked window is preserved in session_selected_window, so the pass is idempotent + reversible
# across re-runs — only rows whose outcome CHANGES are written). NOT cron-wired: BH needs a
# COMPLETE family, so it is a manual finalizer, never an incremental nightly chunk step.
# RE-RANK RESEARCH ONLY — no live path reads best_session / session_verdict_kind.
# --------------------------------------------------------------------------- #

FDR_REJECTED_KIND = "fdr_rejected"


def _load_fdr_block(db, grid_version: int) -> list:
    """The BH FAMILY = EVERY winner at this grid version for which a window hypothesis was actually
    tested: `sessions_tried >= 1` AND a real verdict (verdict_kind IN ('discovered','baseline',
    'fdr_rejected')); the #610 'sentinel' (grid NOT evaluated, K=0) is excluded.

    BH's FDR guarantee requires the family be defined A PRIORI — NOT the selection-conditioned set
    of small-p survivors. Loading only 'discovered'/'fdr_rejected' rows would run BH over a
    truncated set of winners that already passed the per-winner OOS edge gate, which does NOT
    deliver the stated q bound (Forge cross-vendor HIGH, #625). So the family ALSO includes the
    'baseline' rows where a window WAS selected (sessions_tried>=1) but did NOT beat the baseline
    (H0 not rejected): they carry NULL p-value / NULL selected_window, COUNT toward m, and are
    NEVER written — only winners that actually picked a window (selected_window NOT NULL) are
    keep/demote candidates. A NULL p (a baseline, or a degenerate-variance 'discovered' row whose
    oos_pvalue was uncomputable) is carried through and treated as non-significant (1.0) by the BH
    step, so an uncomputable-p discovered winner FAILS CLOSED (gets demoted) rather than silently
    keeping its window (Forge MED, #625). Including the already-'fdr_rejected' rows keeps the
    family STABLE across re-runs (idempotent). Returns list of dicts."""
    from sqlalchemy import text  # type: ignore
    rows = db.execute(text("""
        SELECT id, session_oos_pvalue, session_selected_window,
               best_session, session_verdict_kind
          FROM winners
         WHERE session_grid_version = :gv
           AND session_verdict_kind IN ('discovered', 'baseline', :rej)
           AND COALESCE(sessions_tried, 0) >= 1
         ORDER BY id
    """), {"gv": grid_version, "rej": FDR_REJECTED_KIND}).fetchall()
    cols = ["id", "pvalue", "selected_window", "best_session", "verdict_kind"]
    return [dict(zip(cols, r)) for r in rows]


def _persist_fdr_result(db, wid, best_session, verdict_kind, dry_run: bool):
    """Scoped single-row write of the FDR outcome (best_session + verdict_kind only — the
    p-value and selected_window are PRESERVED). Same rowcount==1 mass-write/vanished-winner
    guard as _persist_session. No-op under dry_run."""
    if dry_run or db is None:
        return
    from sqlalchemy import text  # type: ignore
    res = db.execute(text(
        "UPDATE winners SET best_session = :bs, session_verdict_kind = :vk WHERE id = :wid"
    ), {"bs": best_session, "vk": verdict_kind, "wid": wid})
    rc = getattr(res, "rowcount", None)
    if rc is None:
        print(f"⚠ session_grid_score bh-fdr: UPDATE on winner {wid} returned unknown rowcount")
    elif rc != 1:
        raise RuntimeError(
            f"session_grid_score bh-fdr: scoped UPDATE on winner {wid} touched {rc} rows "
            f"(expected 1)")


def compute_fdr_demotions(block: list, q: float) -> tuple:
    """PURE: apply BH at q to the a-priori FAMILY and return (updates, stats).

    The family (block) is EVERY scored K>=1 winner: discovered + fdr_rejected (each picked a
    window -> selected_window set, p stored) AND baseline (window tested, H0 not rejected ->
    selected_window None, p None). BH runs over the WHOLE family's p-values so the q bound holds
    over the set of hypotheses actually tested (Forge HIGH, #625); a NULL p is treated as
    non-significant (1.0) by bh_fdr_significant, so a degenerate-variance 'discovered' row whose
    p was uncomputable FAILS CLOSED and is demoted, never silently kept (Forge MED, #625). Only
    winners that actually picked a NON-GLOBEX window are keep/demote candidates; baseline rows
    (and a defensive selected_window==GLOBEX) only enlarge m and are never written.

    `updates` = ONLY rows whose (best_session, verdict_kind) CHANGES (idempotent re-run -> []).
    A BH-significant candidate KEEPS its window ('discovered', best_session=selected_window); a
    non-significant one is DEMOTED ('fdr_rejected', best_session=GLOBEX). `stats` carries the
    family size + before/after non-GLOBEX counts for the AC."""
    sig = bh_fdr_significant([r["pvalue"] for r in block], q)   # None/NaN -> 1.0 (non-significant)
    updates = []
    kept = demoted = candidates = 0
    for r, is_sig in zip(block, sig):
        sw = r["selected_window"]
        # Baseline family member (no window) OR a defensive GLOBEX-window (can't be a real
        # discovery — discovered always picks non-GLOBEX): counts toward m, never written.
        if sw is None or sw == BASELINE_SESSION:
            continue
        candidates += 1
        if is_sig:
            kept += 1
            tgt_bs, tgt_vk = sw, "discovered"
        else:
            demoted += 1
            tgt_bs, tgt_vk = BASELINE_SESSION, FDR_REJECTED_KIND
        if r["best_session"] != tgt_bs or r["verdict_kind"] != tgt_vk:
            updates.append({**r, "target_best_session": tgt_bs, "target_verdict_kind": tgt_vk})
    stats = {
        "family_size": len(block),          # m — the a-priori family BH controls FDR over
        "candidates": candidates,           # winners that picked a window (eligible to keep/demote)
        "kept_discovered": kept,
        "demoted_fdr_rejected": demoted,
        "rows_changed": len(updates),
        # non-GLOBEX = a candidate's window currently stands. after == kept (only BH survivors
        # keep a window). The drop before->after is the AC metric.
        "non_globex_before": sum(1 for r in block if r["selected_window"] not in (None, BASELINE_SESSION)
                                 and r["best_session"] != BASELINE_SESSION),
        "non_globex_after": kept,
    }
    return (updates, stats)


def run_bh_fdr_pass(get_db_fn, grid_version: int, q: float, *, dry_run: bool,
                    json_out: bool) -> int:
    """Driver for the --bh-fdr finalizer. Loads the block, computes BH demotions (pure), and
    persists ONLY changed rows (per-winner SAVEPOINT + loud-and-reraise commit, mirroring
    persist_chunk). Returns an exit code (1 if any persist anomaly, else 0)."""
    with get_db_fn() as db:
        block = _load_fdr_block(db, grid_version)
    if not block:
        if json_out:
            print(json.dumps({"summary": {"block_size": 0, "grid_version": grid_version}}))
        else:
            print(f"#625 BH-FDR: no candidate block at grid_version={grid_version} (no winner "
                  f"has verdict_kind discovered/fdr_rejected with a stored p-value). Run a full "
                  f"re-score under this grid version FIRST, then re-run --bh-fdr.")
        return 0

    updates, stats = compute_fdr_demotions(block, q)
    stats.update(grid_version=grid_version, q=q, dry_run=bool(dry_run))

    persisted = failures = 0
    if not dry_run and updates:
        with get_db_fn() as db:
            for u in updates:
                try:
                    with db.begin_nested():   # SAVEPOINT — isolate one winner's failure
                        _persist_fdr_result(db, u["id"], u["target_best_session"],
                                            u["target_verdict_kind"], dry_run=False)
                    persisted += 1
                except Exception as e:
                    failures += 1
                    print(f"  🚨 bh-fdr persist anomaly winner {str(u['id'])[:8]}: {e}", flush=True)
                    continue
            try:
                db.commit()
            except Exception as e:
                print(f"  🚨 CRITICAL: bh-fdr commit FAILED — {len(updates)} demotions in this "
                      f"pass NOT persisted: {e}", flush=True)
                raise
    stats["persisted"] = persisted
    stats["persist_failures"] = failures

    if json_out:
        print(json.dumps({"summary": stats}, default=str))
    else:
        print("=" * 80)
        print(f"#625 BH-FDR finalizer — grid_version={grid_version}, q={q}"
              f"{'  [DRY-RUN]' if dry_run else ''}")
        print("  (run only AFTER a full re-score under this grid version completes — BH needs "
              "the COMPLETE candidate family.)")
        print(f"  family: {stats['family_size']} scored winners (a-priori; incl. baselines) | "
              f"candidates (picked a window): {stats['candidates']}")
        print(f"  BH kept (discovered): {stats['kept_discovered']}  "
              f"demoted (fdr_rejected): {stats['demoted_fdr_rejected']}")
        print(f"  non-GLOBEX before: {stats['non_globex_before']}  ->  "
              f"after: {stats['non_globex_after']}")
        print(f"  rows changed: {stats['rows_changed']}  persisted: {persisted}  "
              f"persist_failures: {failures}")
        print("RE-RANK RESEARCH ONLY — best_session/verdict_kind are not read by any live path.")
        print("=" * 80)
    return 1 if failures else 0


def _load_winners(db, args, grid_version: int):
    from sqlalchemy import text  # type: ignore

    cols = ["id", "strategy_type_id", "instrument_id", "parameters", "discovery_data_end"]
    sel = ", ".join(cols)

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
        # Default: NEEDS scoring — never scored, OR scored under an older grid vintage.
        # --rescore forces every eligible winner (deterministic re-score; resumable via
        # the per-winner chunk commits below).
        where = ("WHERE discovery_data_end IS NOT NULL AND parameters IS NOT NULL "
                 "AND status != 'archived'"
                 # #788: an inactive instrument (instruments.active=false) can never be deployed
                 # — it has no ApexPhaseSimulator.INSTRUMENT_CONFIG entry and 0 live_strategies, so
                 # run_full_backtest returns {"error": "No instrument config for X"} → a permanent
                 # ERROR-defer (is_error_defer=True). ERROR-defers are NEVER backed off, so such
                 # winners jam the eligible head-of-line forever, burn a full backtest every pass,
                 # and fire the false "systemic backtest/config/data break" alarm (88 MBT orphans).
                 # Scoring best_session for an undeployable instrument is pointless — exclude them,
                 # the natural sibling of the status!='archived' filter above. Key on the PRIMARY
                 # KEY instruments.id (== winners.instrument_id, same '.v.0' shape), NOT the base
                 # symbol: instruments.symbol is non-unique (only id is PK), so a future active +
                 # inactive row sharing one base symbol would drop the ACTIVE winner too (Forge
                 # cross-vendor MED, #789). id is structurally unique → collision-proof. NOT IN
                 # (not a JOIN, id is NOT NULL → no NOT-IN-NULL trap); reactivating an instrument
                 # (active=true) re-includes its winners.
                 " AND instrument_id NOT IN (SELECT id FROM instruments WHERE active = false)")
        params: dict = {}
        if not args.rescore:
            where += (" AND (session_scored_at IS NULL "
                      "OR session_grid_version IS DISTINCT FROM :gv)")
            params["gv"] = grid_version
            # #612 part 1 — defer-backoff cooldown: skip a winner still inside its cooldown after a
            # benign baseline-OOS<min defer. Eligible iff never deferred (count 0 / no attempt) OR
            # the exponential cooldown days = min(cap, base * 2^(count-1)) have elapsed since the
            # last attempt. session_last_attempt_at is UTC-naive, so compare against the UTC-naive
            # now() (`now() AT TIME ZONE 'UTC'`). LEAST(30,...) clamps the exponent so the days
            # numeric can never overflow on cast; the cap LEAST clamps the result before make_interval
            # (days param is int). --rescore bypasses this (forces all). NB the third OR operand may
            # be evaluated for count=0 rows (no guaranteed SQL short-circuit) — harmless: exponent -1
            # -> power(2,-1)=0.5 -> 0 days, and those rows match the count=0 / NULL-attempt clauses.
            # NB: use CAST(:x AS numeric), NOT :x::numeric — SQLAlchemy's text() bind regex
            # collides with the `::` cast operator and mis-parses `:backoff_cap_days::numeric` as a
            # bind named `backoff_cap_day` (drops the trailing 's' before `::`), so the supplied
            # `backoff_cap_days` param matches no bind and execute() raises StatementError → the
            # whole non-rescore cohort load fails (Forge cross-vendor HIGH, #612). CAST(...) is
            # unambiguous. (`power(2::numeric, ...)` is a literal cast — no bind — so it's fine.)
            where += (
                " AND (COALESCE(session_defer_count, 0) = 0"
                " OR session_last_attempt_at IS NULL"
                " OR session_last_attempt_at < (now() AT TIME ZONE 'UTC')"
                "      - make_interval(days => LEAST("
                "          CAST(:backoff_cap_days AS numeric),"
                "          CAST(:backoff_base_days AS numeric)"
                "            * power(2::numeric, LEAST(30, COALESCE(session_defer_count, 0) - 1))"
                "        )::int))")
            params["backoff_base_days"] = args.defer_backoff_base_days
            params["backoff_cap_days"] = args.defer_backoff_cap_days
        # Edge-validated winners are the immediately deployable cohort, so give them
        # first pass through the budget-bounded nightly job. Within each status bucket
        # retain the oldest-first FIFO drain: only SCORED winners persist
        # session_scored_at, so newest-first would re-touch fresh rows and strand the
        # backlog tail forever.
        rows = db.execute(text(f"""
            SELECT {sel} FROM winners
            {where}
            ORDER BY
                CASE WHEN edge_status = 'edge_validated' THEN 0 ELSE 1 END ASC,
                COALESCE(edge_validated_at, validated_at) ASC NULLS LAST,
                id
        """), params).fetchall()

    winners = [dict(zip(cols, r)) for r in rows]
    if args.limit:
        winners = winners[: args.limit]
    return winners


def _compute_error_defer(w: dict, error) -> dict:
    """The error-defer result shape for a winner whose compute raised (is_error_defer=True so it
    feeds the systemic-break alarm and is NEVER persisted as a scored verdict). Identical to the
    inline except-block the serial path used before #613 parallelization (plus strategy_type, which
    no consumer keys on — purely additive)."""
    return {"winner_id": str(w["id"]), "instrument": w.get("instrument_id"),
            "strategy_type": w.get("strategy_type_id"),
            "scored": False, "best_session": None, "sessions_tried": None,
            "reason": f"defer: compute exception: {error}", "is_error_defer": True,
            "verdict_kind": None}


def _compute_chunk(winners: list, args, slippage_eta: float, executor, *, broke_out=None) -> list:
    """Compute one chunk's session verdicts in INPUT ORDER. executor=None -> serial (byte-identical
    to the pre-#613 single-process path). With an executor, submit across worker processes and place
    each result at its INPUT index (as_completed returns out of order). Mirrors
    edge_validate._compute_all_winner_verdicts_with_executor (#544/#618): a BrokenProcessPool NEVER
    drops a winner and is FAIL-CLOSED — completed pool results are kept and every unfilled slot is
    ERROR-DEFERRED (``is_error_defer=True``), NEVER recomputed inline. A deterministic per-item native
    crash/OOM that killed a worker would re-crash the parent (a native segfault is uncatchable by the
    surrounding ``try/except``) and zero the run; deferred gaps re-score next cron and feed the alarm.
    The CI bootstrap uses a FIXED seed, so completed worker results are byte-identical to serial.

    When a break is observed and ``broke_out`` is provided, ``True`` is appended to it so ``main()``
    can null the (dead) executor and route subsequent chunks down the clean serial path — one
    "degraded to serial" signal, no per-chunk re-warn (#614 fix 1)."""
    if executor is None:
        out = []
        for w in winners:
            try:
                out.append(compute_session_score(w, args, slippage_eta))
            except Exception as e:                 # never let one winner abort the batch
                out.append(_compute_error_defer(w, e))
        return out

    n = len(winners)
    results: list = [None] * n
    compute_one = partial(compute_session_score, args=args, slippage_eta=slippage_eta)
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
                results[i] = _compute_error_defer(w, f"worker-submit: {e}")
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
    # NEVER inline-recompute a gap winner — a deterministic worker-killing input would
    # re-crash the parent and zero the run. Gap slots only exist when pool_broke is True.
    if pool_broke:
        print("  🚨 WARNING: worker pool broke (BrokenProcessPool) — error-deferring affected "
              "winners (fail-closed, #618); later chunks degrade to single-process", flush=True)
        if broke_out is not None:
            broke_out.append(True)
        for i, w in enumerate(winners):
            if results[i] is None:
                results[i] = _compute_error_defer(
                    w, "pool_broke: gap item error-deferred (fail-closed, #618)")
    assert all(r is not None for r in results), "_compute_chunk: result gap"
    return results


def main() -> int:
    global _PERSIST_RECONNECTS
    _PERSIST_RECONNECTS = 0
    ap = argparse.ArgumentParser(description="#598 session-grid scorer (re-rank research only).")
    ap.add_argument("--winner-id", type=str, default=None, help="Single winner UUID")
    ap.add_argument("--strategy-id", type=int, default=None, help="Single live_strategies.id → its winner")
    ap.add_argument("--limit", type=int, default=None, help="Max winners to process")
    ap.add_argument("--rescore", action="store_true",
                    help="Re-score ALL eligible winners (default: only NULL / older-vintage)")
    ap.add_argument("--min-insample-trades", type=int, default=DEFAULT_MIN_INSAMPLE_TRADES)
    ap.add_argument("--validation-frac", type=float, default=DEFAULT_VALIDATION_FRAC,
                    help="Fraction of pre-discovery in-sample reserved as the SELECT-VALIDATION "
                         "holdout (the third never-touched-OOS holdout's middle slice). "
                         "0.0 disables it (pure 2-way split). Default %(default)s.")
    ap.add_argument("--min-selval-trades", type=int, default=DEFAULT_MIN_SELVAL_TRADES,
                    help="Min SELECT-VALIDATION trades for the confirm gate; fewer -> baseline.")
    ap.add_argument("--min-windowed-oos-trades", type=int, default=DEFAULT_MIN_WINDOWED_OOS_TRADES)
    ap.add_argument("--min-baseline-oos-trades", type=int, default=DEFAULT_MIN_BASELINE_OOS_TRADES)
    ap.add_argument("--defer-backoff-base-days", type=float,
                    default=DEFAULT_DEFER_BACKOFF_BASE_DAYS,
                    help="#612: cooldown days after the 1st benign baseline-OOS<min defer "
                         "(exponential base*2^(count-1), capped). Default %(default)s.")
    ap.add_argument("--defer-backoff-cap-days", type=float,
                    default=DEFAULT_DEFER_BACKOFF_CAP_DAYS,
                    help="#612: max defer-backoff cooldown days. Default %(default)s.")
    ap.add_argument("--ci-confidence", type=float, default=DEFAULT_CI_CONFIDENCE)
    ap.add_argument("--ci-bootstrap", type=int, default=DEFAULT_CI_BOOTSTRAP)
    ap.add_argument("--ci-seed", type=int, default=DEFAULT_CI_SEED)
    ap.add_argument("--expectancy-bound-frac", type=float, default=DEFAULT_EXPECTANCY_BOUND_FRAC)
    ap.add_argument("--chunk-size", type=int, default=50, help="Winners per persist chunk")
    ap.add_argument("--workers", type=int, default=1,
                    help="Backtest compute worker processes (fork pool; 1 = serial, byte-identical). "
                         "Caps at os.cpu_count() (fail-safe to 1 if undetectable). "
                         "Safe only when ralph-engine is paused (free cores).")
    ap.add_argument("--dry-run", action="store_true", help="Compute but do NOT write the DB")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--bh-fdr", action="store_true",
                    help="#625 finalizer: apply block-level Benjamini–Hochberg FDR at --fdr-q "
                         "across the WHOLE candidate block (run AFTER a full re-score completes), "
                         "demoting FDR-rejected discoveries to GLOBEX/fdr_rejected. Idempotent; "
                         "ignores --winner-id / --strategy-id / --rescore.")
    ap.add_argument("--fdr-q", type=float, default=0.05,
                    help="BH-FDR target false-discovery rate for --bh-fdr. Default %(default)s.")
    args = ap.parse_args()
    if args.chunk_size < 1:
        ap.error("--chunk-size must be >= 1")
    if args.workers < 1:
        ap.error("--workers must be >= 1")
    if not (0.0 <= args.validation_frac < 1.0):
        ap.error("--validation-frac must be in [0.0, 1.0)")
    if args.defer_backoff_base_days < 0 or args.defer_backoff_cap_days < 0:
        ap.error("--defer-backoff-*-days must be >= 0")
    if args.defer_backoff_cap_days < args.defer_backoff_base_days:
        ap.error("--defer-backoff-cap-days must be >= --defer-backoff-base-days")
    if args.bh_fdr and not (0.0 < args.fdr_q <= 1.0):
        ap.error("--fdr-q must be in (0.0, 1.0]")

    import edge_validate as ev  # type: ignore
    from src.live.session import SESSION_GRID_VERSION  # type: ignore

    # Deploy-drift guard (#753): fail LOUD before any bar-load / write if the deployed scorer's
    # required winners columns are missing (code shipped ahead of its migration). Guards BOTH the
    # normal scoring path AND --bh-fdr (both persist to these columns). Runs in every mode incl.
    # --dry-run: a schema-broken DB makes even a dry-run's persist path a fiction, and surfacing
    # the drift early is the whole point. Exit 3 (distinct from 124=timeout / 0=clean) routes the
    # wrapper to its FAILED-page branch so a code/migration split pages on run #1 instead of
    # stalling the fleet silently for weeks.
    from src.database.connection import get_db as _get_db_preflight  # type: ignore
    missing_cols = preflight_schema_contract(_get_db_preflight)
    if missing_cols:
        line = (f"🚨 session_grid_score: SCHEMA CONTRACT VIOLATION — winners is missing required "
                f"column(s): {', '.join(missing_cols)}. The deployed scorer needs a schema "
                f"migration that has NOT been applied to this database (deploy-drift, #753). "
                f"Aborting BEFORE bar-load so this pages immediately instead of silently stalling "
                f"the fleet re-drain.")
        print(line)
        print(line, file=sys.stderr)  # journal-independent channel (survives an unwritable log)
        return 3

    # #625 — the BH-FDR finalizer is a self-contained block pass (no backtests). Branch BEFORE
    # the scoring setup so it never loads bars / forks workers.
    if args.bh_fdr:
        from src.database.connection import get_db as _get_db_bh  # type: ignore
        return run_bh_fdr_pass(_get_db_bh, SESSION_GRID_VERSION, args.fdr_q,
                               dry_run=args.dry_run, json_out=args.json)

    slippage_eta = ev._conservative_slippage_eta()

    if not args.json:
        print("=" * 80)
        print(f"#598 SESSION-GRID SCORER — grid_version={SESSION_GRID_VERSION}, "
              f"eta={slippage_eta} ×time-of-day multiplier "
              f"(SESSION_SLIPPAGE_BANDS — overnight bars charged more), "
              f"min_insample={args.min_insample_trades}, "
              f"val_frac={args.validation_frac} "
              f"({'3-way TRAIN/SELVAL/FINAL-OOS holdout' if args.validation_frac > 0 else '2-way (holdout OFF)'}), "
              f"min_selval={args.min_selval_trades}, "
              f"min_win_oos={args.min_windowed_oos_trades}, ci={args.ci_confidence}, "
              f"bound_frac={args.expectancy_bound_frac}{'  [DRY-RUN]' if args.dry_run else ''}")
        print("RE-RANK RESEARCH ONLY — nothing deployed; no picker/executor reads these columns.")
        print("=" * 80)

    from src.database.connection import get_db  # type: ignore

    with get_db() as db:
        winners = _load_winners(db, args, SESSION_GRID_VERSION)
    # winners-query session is now CLOSED (no DB held across the multi-minute backtests).

    if not winners:
        print("No winners to score.")
        return 0

    results = []
    scored = error_defers = benign_defers = 0
    persisted = persist_failures = 0
    backoff_persisted = backoff_failures = 0   # #612 part 1 — benign-defer cooldown bumps
    best_dist: dict = {}

    # Optional fork pool (#613): the winners-query session is CLOSED, so dispose the DB engine and
    # preload each instrument's bars before forking (workers inherit the cache COW + hold no DB lock
    # — the #537/#544 contract). --workers 1 -> executor=None -> the serial path (byte-identical).
    executor = None
    if args.workers > 1:
        ev._prepare_for_fork(winners)   # sync_engine.dispose() + preload_bars (shared, proven)
        eff = max(1, min(args.workers, os.cpu_count() or 1))
        mp_ctx = multiprocessing.get_context(_MP_START_METHOD)
        gc.freeze()                     # keep the preloaded cache pages out of child GC churn (COW)
        executor = ProcessPoolExecutor(max_workers=eff, mp_context=mp_ctx)
        if not args.json:
            print(f"  parallel compute: {eff} worker process(es)", flush=True)

    # Compute + persist in input-order chunks so a long run banks durable progress.
    # Per-winner output streams (flush=True) so a slow/timed-out run still shows the
    # verdicts it DID complete — backtests are multi-minute on big instruments.
    from src.database.connection import get_db as _get_db  # type: ignore
    try:
        for start in range(0, len(winners), args.chunk_size):
            chunk = winners[start:start + args.chunk_size]
            if executor is None:
                computed = _compute_chunk(chunk, args, slippage_eta, None)   # serial path
            else:
                broke: list = []
                computed = _compute_chunk(chunk, args, slippage_eta, executor, broke_out=broke)
                if broke:
                    # Pool died mid-run: null the (dead) executor so EVERY later chunk takes
                    # the clean serial path. Without this the dead pool is reused and each
                    # chunk's submit re-raises BrokenProcessPool → re-warns → silently degrades
                    # with no single signal (#614 fix 1). One "degraded to serial" line, then quiet.
                    print("  ⚠️ worker pool degraded to serial — remaining chunks run single-process",
                          flush=True)
                    try:
                        executor.shutdown()  # release the dead pool's management thread/queues
                    except Exception:
                        pass
                    executor = None
            for r in computed:
                results.append(r)
                if r["scored"]:
                    scored += 1
                    best_dist[r["best_session"]] = best_dist.get(r["best_session"], 0) + 1
                elif r.get("is_error_defer"):
                    error_defers += 1
                else:
                    benign_defers += 1
                if not args.json:
                    tag = (f"best={r['best_session']} K={r['sessions_tried']}"
                           if r["scored"] else "DEFER")
                    print(f"  {str(r['winner_id'])[:8]} {str(r.get('instrument')):10} {tag:22} {r['reason']}",
                          flush=True)

            if not args.dry_run:
                p, f = persist_chunk(_get_db, computed, SESSION_GRID_VERSION)
                persisted += p
                persist_failures += f
                # #612 part 1 — record benign baseline-OOS<min defers so the cohort can cool them
                # down (separate session/commit from the scored verdicts; SCORED + ERROR excluded).
                bp, bf = persist_defer_backoff(_get_db, computed)
                backoff_persisted += bp
                backoff_failures += bf
    finally:
        if executor is not None:
            executor.shutdown()

    processed = len(results)
    summary = {
        "winners_processed": processed,
        "scored": scored,                 # verdicts computed (a SCORED result)
        "persisted": persisted,           # durably committed (0 under --dry-run)
        "persist_failures": persist_failures,
        "persist_reconnects": _PERSIST_RECONNECTS,
        "error_defers": error_defers,
        "benign_defers": benign_defers,
        "backoff_persisted": backoff_persisted,   # #612: benign defers cooled-down this run
        "backoff_failures": backoff_failures,
        "best_session_distribution": best_dist,
        "grid_version": SESSION_GRID_VERSION,
        "dry_run": bool(args.dry_run),
    }

    # Systemic-break alarm: a high ERROR-defer fraction (not benign no-data) -> loud line.
    if processed and (error_defers / processed) > ERROR_DEFER_ALARM_FRACTION:
        msg = (f"🚨 ALARM: session_grid_score error-defer fraction "
               f"{error_defers}/{processed} > {ERROR_DEFER_ALARM_FRACTION:.0%} — "
               f"likely a systemic backtest/config/data break, not 'no OOS data yet'")
        summary["alarm"] = msg
        print(msg)

    # Persist anomalies are isolated per-winner (the chunk still commits), but surface loudly:
    # a scored verdict that did NOT durably persist is simply re-scored on the next run.
    if persist_failures:
        pmsg = (f"🚨 session_grid_score: {persist_failures} persist anomaly/anomalies — "
                f"those winners were NOT written (will be re-scored next run)")
        summary["persist_alarm"] = pmsg
        print(pmsg)

    # #612 part 1 — a backoff-persist failure means a benign defer was NOT cooled down, so the
    # winner re-enters the oldest-first head next run (the starvation this fixes). Surface loudly.
    if backoff_failures:
        bmsg = (f"🚨 session_grid_score: {backoff_failures} defer-backoff anomaly/anomalies — "
                f"those winners were NOT cooled down (may re-burn the cohort head next run)")
        summary["backoff_alarm"] = bmsg
        print(bmsg)

    if args.json:
        print(json.dumps({"summary": summary, "results": results}, default=str))
    else:
        print("-" * 80)
        print(f"  SUMMARY: processed={processed} scored={scored} "
              f"persisted={persisted} persist_failures={persist_failures} "
              f"error_defers={error_defers} benign_defers={benign_defers} "
              f"backoff_persisted={backoff_persisted} backoff_failures={backoff_failures}")
        print(f"  best_session distribution: {best_dist}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
