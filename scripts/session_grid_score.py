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

SELECTION-AWARE OOS GATE (the statistical crux, sub-task 2). The best window is selected
on the IN-SAMPLE slice only (OOS never touches selection), then certified OOS with:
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
sessions_tried (K) / session_grid_version.

SCOPE — this is a FOCUSED FIRST INCREMENT of the multi-day P1 (Jonathan, 2026-06-14):
RE-RANK / RESEARCH ONLY. Standalone script; NOT cron-wired; NO picker / leaderboard /
auto_bump / promotion / executor path reads these columns; nothing deployed; additive only.
Zero live-trading behavior change.

DEFERRED (filed as follow-ups, NOT in this increment):
  * Time-of-day slippage multiplier (sub-task 3, Jonathan's separate slice). This scorer
    uses the SAME conservative slippage eta across ALL windows, which UNDER-charges thin
    overnight bars — so RANKINGS FOR OVERNIGHT WINDOWS (ASIA / parts of LONDON) ARE
    PROVISIONAL until sub-task 3 lands. `_get_instrument_config`'s eta is the seam.
  * BH-FDR (q=0.05) across the full candidate block (a batch-level correction; needs the
    full re-score run to exist). Per-winner Šidák-by-K is applied now.
  * A THIRD never-touched holdout (train / select-validation / final-OOS). This increment is
    a 2-way split: selection is IN-SAMPLE-ONLY so the OOS certification is already
    out-of-sample; the third holdout is additional rigor (it removes the in-sample↔OOS
    correlation that lets the in-sample winner look slightly lucky OOS). Šidák + the
    beat-baseline delta gate are the current mitigations.
  * ASIA cross-midnight BT↔live PAIRING keying (`session_date`, sub-task 4b). NOT needed
    here: this scorer filters a single continuous backtest frame by ET time-of-day
    (et_in_window handles the wrap correctly); the keying issue is execution_verify's
    per-day BT-vs-live pairing, which this script does not do.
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
import json
import math
import os
import sys
from datetime import datetime, timezone
from typing import Callable, Optional

# scripts/ on path so `import edge_validate` (sibling) reuses its exact OOS primitives;
# engine/ on path so `from src.live.session import ...` resolves.
sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "engine"))


# Defaults (tunable on the CLI).
DEFAULT_MIN_INSAMPLE_TRADES = 20      # a window needs >= this many in-sample trades to be a
                                      # selection candidate (a meaningful in-sample mean).
DEFAULT_MIN_WINDOWED_OOS_TRADES = 50  # window OOS certification floor (issue sub-task 3: >=50).
DEFAULT_MIN_BASELINE_OOS_TRADES = 50  # the 24/5 baseline needs this many OOS trades to anchor.
DEFAULT_CI_CONFIDENCE = 0.95
DEFAULT_CI_BOOTSTRAP = 2000
DEFAULT_CI_SEED = 486
DEFAULT_EXPECTANCY_BOUND_FRAC = 0.5

BASELINE_SESSION = "GLOBEX"           # the 24/5 no-filter baseline (and the safe fallback).

# >this fraction of processed winners ERROR-deferring (not benign "no OOS data yet") signals
# a systemic break (config/loader/data). Standalone script -> loud stdout alarm (not Telegram).
ERROR_DEFER_ALARM_FRACTION = 0.25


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


def _mean(xs: list) -> Optional[float]:
    return (sum(xs) / len(xs)) if xs else None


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


def decide_session_verdict(
    sessions: dict,
    *,
    baseline_name: str = BASELINE_SESSION,
    min_insample_trades: int = DEFAULT_MIN_INSAMPLE_TRADES,
    min_windowed_oos_trades: int = DEFAULT_MIN_WINDOWED_OOS_TRADES,
    min_baseline_oos_trades: int = DEFAULT_MIN_BASELINE_OOS_TRADES,
    base_ci_confidence: float = DEFAULT_CI_CONFIDENCE,
    expectancy_bound_frac: float = DEFAULT_EXPECTANCY_BOUND_FRAC,
    ci_fn: Callable = None,
    edge_verdict_fn: Callable = None,
) -> dict:
    """The selection-aware session verdict. PURE — all engine/stat deps injected.

    sessions = {name: {"insample": list[float], "oos": list[float]}} for every grid name
    (incl. baseline_name = GLOBEX = the 24/5 unfiltered set).

    ci_fn(profits, confidence) -> (exp, ci_low, n)   [inject edge_validate.compute_expectancy_ci]
    edge_verdict_fn(oos_exp, oos_ci_low, oos_n, insample_exp, min_oos, bound_frac)
        -> (status, reason)                          [inject edge_validate.decide_edge_verdict]

    Returns a dict:
      scored: bool          — True -> caller writes the 4 columns; False -> DEFER (leave NULL).
      best_session: str|None
      sessions_tried: int|None
      reason: str
      is_error_defer: bool  — (always False here; ERROR defers are raised by the caller).
      + diagnostics (baseline_oos_exp/_n, best_window, best_window_oos_exp/_n, sidak_conf).
    """
    def _defer(reason: str) -> dict:
        return {"scored": False, "best_session": None, "sessions_tried": None,
                "reason": reason, "is_error_defer": False}

    base = sessions.get(baseline_name) or {"insample": [], "oos": []}
    base_in = base.get("insample") or []
    base_oos = base.get("oos") or []
    base_in_exp = _mean(base_in)
    base_oos_exp, base_oos_ci, base_oos_n = ci_fn(base_oos, base_ci_confidence)

    # Baseline must be computable to anchor + delta-compare. Too few OOS trades overall =
    # the winner is simply too fresh -> benign DEFER (re-scores when more OOS data accrues).
    if base_oos_exp is None or base_oos_n is None or base_oos_n < min_baseline_oos_trades:
        n_str = base_oos_n if base_oos_n is not None else 0
        return _defer(f"defer: 24/5 baseline OOS uncomputable / {n_str} < min "
                      f"{min_baseline_oos_trades} — too few OOS trades to anchor")

    best_name, k = select_best_window(
        {n: s.get("insample") or [] for n, s in sessions.items()},
        baseline_name, min_insample_trades,
    )

    diag = {"scored": True, "sessions_tried": k, "is_error_defer": False,
            "baseline_oos_exp": base_oos_exp, "baseline_oos_n": base_oos_n,
            "best_window": best_name, "best_window_oos_exp": None,
            "best_window_oos_n": None, "sidak_conf": None}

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

    win = sessions.get(best_name) or {"insample": [], "oos": []}
    win_in = win.get("insample") or []
    win_oos = win.get("oos") or []
    win_in_exp = _mean(win_in)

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

    diag.update(best_session=best_name,
                reason=f"scored: {best_name} edge_validated (Šidák conf={sidak_conf:.4f}, K={k}), "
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

def _split_trades_by_session(trades_df, boundary):
    """For each SESSION_GRID name, filter the trade set to the window by PURE ET window
    and split OOS/in-sample at the boundary (reusing edge_validate.split_oos_insample).

    Returns (sessions, bad_mark) where
      sessions = {name: {"insample": list[float], "oos": list[float], "insample_et": list}}
      bad_mark = True if ANY trade has a non-finite Profit or NaT EntryTime (fail-safe DEFER).
    """
    import pandas as pd  # type: ignore
    import edge_validate as ev  # type: ignore
    from src.live.session import SESSION_GRID, SESSION_GRID_NAMES, et_in_window  # type: ignore

    # One full-frame split first to surface a poisoned mark (NaT/non-finite) ONCE.
    _, _, bad_mark = ev.split_oos_insample(trades_df, boundary)
    if bad_mark:
        return ({}, True)

    # ET entry-time series (tz-aware, America/New_York) for the window filter.
    et = pd.to_datetime(trades_df["EntryTime"], errors="coerce", utc=True)
    et_ny = et.dt.tz_convert("America/New_York")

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
        # in-sample ET entry times (for the OOS-leak assertion) — boundary-day rule mirrors
        # split_oos_insample: naive-UTC compare, with the whole boundary calendar day in-sample.
        ins_et = _insample_et(sub_et, boundary)
        sessions[name] = {"insample": insample, "oos": oos, "insample_et": ins_et}
    return (sessions, False)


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
                "reason": reason, "is_error_defer": True}

    boundary = winner.get("discovery_data_end")
    if boundary is None:
        return _err_defer("defer: NULL discovery_data_end — cannot define OOS boundary")

    bt = ev.run_full_backtest(
        winner["strategy_type_id"], winner["instrument_id"], winner.get("parameters") or {},
        slippage_eta, conservative_tp_fill=True,
    )
    if "error" in bt:
        return _err_defer(f"defer: {bt['error']}")

    trades_df = bt.get("trades_df")
    if trades_df is None or len(trades_df) == 0 or "EntryTime" not in getattr(trades_df, "columns", []):
        return _err_defer("defer: no trades / unexpected backtest shape")

    try:
        sessions, bad_mark = _split_trades_by_session(trades_df, boundary)
    except Exception as e:
        return _err_defer(f"defer: session split error: {e}")
    if bad_mark:
        return _err_defer("defer: non-finite Profit / NaT EntryTime — fail-safe, never score")

    # Defense-in-depth: selection slice must be OOS-clean (split_oos_insample guarantees it).
    try:
        for name, s in sessions.items():
            assert_no_oos_leak(s.get("insample_et") or [], boundary)
    except AssertionError as e:
        return _err_defer(f"defer: {e}")

    verdict = decide_session_verdict(
        {n: {"insample": s["insample"], "oos": s["oos"]} for n, s in sessions.items()},
        baseline_name=BASELINE_SESSION,
        min_insample_trades=args.min_insample_trades,
        min_windowed_oos_trades=args.min_windowed_oos_trades,
        min_baseline_oos_trades=args.min_baseline_oos_trades,
        base_ci_confidence=args.ci_confidence,
        expectancy_bound_frac=args.expectancy_bound_frac,
        ci_fn=lambda profits, confidence: ev.compute_expectancy_ci(
            profits, confidence=confidence, n_boot=args.ci_bootstrap, seed=args.ci_seed),
        edge_verdict_fn=ev.decide_edge_verdict,
    )
    return {**base, **verdict}


def _persist_session(db, wid, best_session, sessions_tried, grid_version, dry_run: bool):
    """Scoped single-row write of the 4 session columns. No-op under dry_run.

    Mirrors edge_validate._persist's rowcount==1 guard: a PK-scoped UPDATE must touch
    exactly one row; rc!=1 raises (mass-write / vanished-winner guard), unknown rc warns.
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
            best_session         = :bs,
            session_scored_at    = :sa,
            sessions_tried       = :k,
            session_grid_version = :gv
        WHERE id = :wid
    """), {"bs": best_session, "sa": scored_at, "k": sessions_tried,
           "gv": grid_version, "wid": wid})
    rc = getattr(res, "rowcount", None)
    if rc is None:
        print(f"⚠ session_grid_score: UPDATE on winner {wid} returned unknown rowcount — "
              f"cannot verify single-row write")
    elif rc != 1:
        raise RuntimeError(
            f"session_grid_score: scoped UPDATE on winner {wid} touched {rc} rows (expected 1)")


def persist_chunk(get_db_fn, computed: list, grid_version: int) -> tuple:
    """Persist the SCORED winners of one chunk, mirroring edge_validate's proven chunk
    persist: a SAVEPOINT (db.begin_nested) per winner so a single winner's DB error
    (e.g. the rowcount!=1 RuntimeError on a vanished/archived winner) rolls back ONLY that
    winner and the rest still commit — one anomaly never discards a whole chunk or aborts
    the batch (code-reviewer HIGH / silent-failure-hunter MED). A commit failure is loud +
    re-raises (the chunk is lost, never silently dropped). Returns (persisted, failures).

    Extracted as a seam so it is unit-testable with a fake db (the rowcount==1 guard
    otherwise has zero coverage — dry-run skips persist entirely).
    """
    scored_items = [r for r in computed if r.get("scored")]
    if not scored_items:
        return (0, 0)
    persisted = failures = 0
    with get_db_fn() as db:
        for r in scored_items:
            try:
                with db.begin_nested():  # SAVEPOINT — isolate one winner's failure
                    _persist_session(db, r["winner_id"], r["best_session"],
                                     r["sessions_tried"], grid_version, dry_run=False)
                persisted += 1
            except Exception as e:
                failures += 1
                print(f"  🚨 session_grid_score: persist anomaly winner "
                      f"{str(r['winner_id'])[:8]}: {e}", flush=True)
                continue
        try:
            db.commit()
        except Exception as e:
            print(f"  🚨 CRITICAL: session_grid_score commit FAILED — {len(scored_items)} "
                  f"verdicts in current chunk NOT persisted: {e}", flush=True)
            raise
    return (persisted, failures)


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
                 "AND status != 'archived'")
        if not args.rescore:
            where += (" AND (session_scored_at IS NULL "
                      "OR session_grid_version IS DISTINCT FROM :gv)")
        rows = db.execute(text(f"""
            SELECT {sel} FROM winners
            {where}
            ORDER BY edge_validated_at DESC NULLS LAST, validated_at DESC NULLS LAST, id
        """), ({"gv": grid_version} if not args.rescore else {})).fetchall()

    winners = [dict(zip(cols, r)) for r in rows]
    if args.limit:
        winners = winners[: args.limit]
    return winners


def main() -> int:
    ap = argparse.ArgumentParser(description="#598 session-grid scorer (re-rank research only).")
    ap.add_argument("--winner-id", type=str, default=None, help="Single winner UUID")
    ap.add_argument("--strategy-id", type=int, default=None, help="Single live_strategies.id → its winner")
    ap.add_argument("--limit", type=int, default=None, help="Max winners to process")
    ap.add_argument("--rescore", action="store_true",
                    help="Re-score ALL eligible winners (default: only NULL / older-vintage)")
    ap.add_argument("--min-insample-trades", type=int, default=DEFAULT_MIN_INSAMPLE_TRADES)
    ap.add_argument("--min-windowed-oos-trades", type=int, default=DEFAULT_MIN_WINDOWED_OOS_TRADES)
    ap.add_argument("--min-baseline-oos-trades", type=int, default=DEFAULT_MIN_BASELINE_OOS_TRADES)
    ap.add_argument("--ci-confidence", type=float, default=DEFAULT_CI_CONFIDENCE)
    ap.add_argument("--ci-bootstrap", type=int, default=DEFAULT_CI_BOOTSTRAP)
    ap.add_argument("--ci-seed", type=int, default=DEFAULT_CI_SEED)
    ap.add_argument("--expectancy-bound-frac", type=float, default=DEFAULT_EXPECTANCY_BOUND_FRAC)
    ap.add_argument("--chunk-size", type=int, default=50, help="Winners per persist chunk")
    ap.add_argument("--dry-run", action="store_true", help="Compute but do NOT write the DB")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    if args.chunk_size < 1:
        ap.error("--chunk-size must be >= 1")

    import edge_validate as ev  # type: ignore
    from src.live.session import SESSION_GRID_VERSION  # type: ignore

    slippage_eta = ev._conservative_slippage_eta()

    if not args.json:
        print("=" * 80)
        print(f"#598 SESSION-GRID SCORER — grid_version={SESSION_GRID_VERSION}, "
              f"eta={slippage_eta} (SAME across windows — overnight rankings PROVISIONAL "
              f"until sub-task 3), min_insample={args.min_insample_trades}, "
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
    best_dist: dict = {}

    # Compute + persist in input-order chunks so a long run banks durable progress.
    # Per-winner output streams (flush=True) so a slow/timed-out run still shows the
    # verdicts it DID complete — backtests are multi-minute on big instruments.
    from src.database.connection import get_db as _get_db  # type: ignore
    for start in range(0, len(winners), args.chunk_size):
        chunk = winners[start:start + args.chunk_size]
        computed = []
        for w in chunk:
            try:
                r = compute_session_score(w, args, slippage_eta)
            except Exception as e:  # never let one winner abort the batch
                r = {"winner_id": str(w["id"]), "instrument": w.get("instrument_id"),
                     "scored": False, "best_session": None, "sessions_tried": None,
                     "reason": f"defer: compute exception: {e}", "is_error_defer": True}
            computed.append(r)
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

    processed = len(results)
    summary = {
        "winners_processed": processed,
        "scored": scored,                 # verdicts computed (a SCORED result)
        "persisted": persisted,           # durably committed (0 under --dry-run)
        "persist_failures": persist_failures,
        "error_defers": error_defers,
        "benign_defers": benign_defers,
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

    if args.json:
        print(json.dumps({"summary": summary, "results": results}, default=str))
    else:
        print("-" * 80)
        print(f"  SUMMARY: processed={processed} scored={scored} "
              f"persisted={persisted} persist_failures={persist_failures} "
              f"error_defers={error_defers} benign_defers={benign_defers}")
        print(f"  best_session distribution: {best_dist}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
