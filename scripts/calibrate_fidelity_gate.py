#!/usr/bin/env python3
"""Score the execution_verify fill-delta gate against #1256's labeled corpus (#1257).

Computes real FP/FN rates for the gate and writes ONE append-only row to
`fidelity_evaluator_calibrations`, so any later threshold change can be judged by
FP/FN instead of by how many seats graduated.

Definitions, exactly as #1257 states them:

  FP  a seat the gate FAILS whose breach is entirely explained by BRACKET_FLIP,
      FRAME_OFFSET, or MIS_PAIRED pairs -- i.e. removing those pairs makes the seat pass.
  FN  a seat the gate PASSES that nonetheless carries material GENUINE_SLIPPAGE,
      de-contaminated of pairing artifacts per #1285 -- i.e. its GENUINE_SLIPPAGE pairs
      alone would breach the gate.

Read-only against the corpus; the ONLY write is the optional calibration INSERT.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Iterable

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from execution_fidelity_evidence import canonical_json, content_hash  # noqa: E402
from fidelity_pair_classifier import (  # noqa: E402
    BRACKET_FLIP,
    FRAME_OFFSET,
    MIS_PAIRED,
    GENUINE_SLIPPAGE,
    LABELS,
)

SCHEMA_VERSION = "fidelity-gate-calibration/v1"

# Mirrors of execution_verify.py's gate constants. Named here rather than imported because
# importing the scorer drags in SQLAlchemy and the engine package; `--assert-constants`
# verifies these against the scorer's source so the mirror can never silently drift.
DEFAULT_MAX_FILL_DELTA_TICKS = 8.0
DEFAULT_FILL_DELTA_TAIL_MULT = 4.0
DEFAULT_FILL_DELTA_TAIL_MIN_MATCHED = 20
DEFAULT_FILL_DELTA_MEDIAN_MIN_MATCHED = 20

# #1393: the harness's OWN default for the median evidence floor is 0 (floor disabled), which is
# deliberately NOT the scorer's 20. This harness exists to reproduce recorded calibration rows —
# #1257's and #1285's evidence, and the fixtures/docs pinned against them, were all measured
# against the pre-#1393 floor-free gate. Defaulting to 20 here would silently rewrite another
# issue's audit trail (seats 401 and 456 carry matched 18 and 13, so they move out of the FP set
# the moment the floor engages) — the recorded row would stop describing the run that produced it.
# Score the floor by passing `--median-min-matched 20` explicitly; the #1393 doc records that run
# as a NEW calibration alongside the old, never on top of it. `DEFAULT_FILL_DELTA_MEDIAN_MIN_MATCHED`
# above stays 20 because `assert_constants` uses it to pin the SCORER's constant, which is a
# different question from what this harness replicates by default.
CALIBRATION_MEDIAN_MIN_MATCHED_DEFAULT = 0

# The non-fill-quality mechanisms whose removal defines a false positive (#1285).
EXPLANATORY_LABELS = (BRACKET_FLIP, FRAME_OFFSET, MIS_PAIRED)

# SLO the calibration is judged against. Exceeding either keeps the row observe_only.
DEFAULT_MAX_FP = 0.05
DEFAULT_MAX_FN = 0.10
DEFAULT_MIN_COHORT_SEATS = 3


# --------------------------------------------------------------------------------------
# Gate replication -- byte-for-byte mirrors of execution_verify.py
# --------------------------------------------------------------------------------------

def _median(values: list[float]) -> float:
    """Mirror of execution_verify._median (returns 0.0 on empty; callers pass None instead)."""
    vals = sorted(float(v) for v in values)
    if not vals:
        return 0.0
    mid = len(vals) // 2
    if len(vals) % 2:
        return vals[mid]
    return (vals[mid - 1] + vals[mid]) / 2.0


def _percentile(values: list[float], pct: float) -> float:
    """Mirror of execution_verify._percentile -- linear interpolation, 0.0 on empty."""
    vals = sorted(float(v) for v in values)
    if not vals:
        return 0.0
    if len(vals) == 1:
        return vals[0]
    k = (len(vals) - 1) * (float(pct) / 100.0)
    lo = int(math.floor(k))
    hi = min(lo + 1, len(vals) - 1)
    if lo == hi:
        return vals[lo]
    return vals[lo] + (vals[hi] - vals[lo]) * (k - lo)


def _finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def evaluate_gate(
    entry_deltas: list[float],
    exit_deltas: list[float],
    matched: int,
    *,
    max_fill_delta_ticks: float = DEFAULT_MAX_FILL_DELTA_TICKS,
    tail_mult: float = DEFAULT_FILL_DELTA_TAIL_MULT,
    tail_min_matched: int = DEFAULT_FILL_DELTA_TAIL_MIN_MATCHED,
    median_min_matched: int = CALIBRATION_MEDIAN_MIN_MATCHED_DEFAULT,
) -> dict[str, Any]:
    """Replicate the fill-delta portion of decide_execution_verdict.

    Mirrors the scorer's ordering exactly: the median gate runs first on BOTH legs, then
    the tail guard. An absent per-leg series yields None and is SKIPPED, never scored as
    a pass on zero -- the scorer's fail-closed None discipline (execution_verify.py:1233,
    :1258).
    """
    med_entry = _median(entry_deltas) if entry_deltas else None
    med_exit = _median(exit_deltas) if exit_deltas else None
    p95_entry = _percentile([abs(x) for x in entry_deltas], 95) if entry_deltas else None
    p95_exit = _percentile([abs(x) for x in exit_deltas], 95) if exit_deltas else None

    tail_threshold = float(tail_mult) * float(max_fill_delta_ticks)
    tail_active = matched >= int(tail_min_matched)

    breaches: list[str] = []
    median_gate_active = matched >= int(median_min_matched)
    # Median gate first, both legs -- matching the scorer's loop order. #1393 does not
    # deactivate a below-floor breach: it defers, so calibration must preserve that third state.
    median_deferred = False
    for leg, med in (("entry", med_entry), ("exit", med_exit)):
        if med is not None and abs(float(med)) > float(max_fill_delta_ticks):
            if median_gate_active:
                breaches.append(f"median_{leg}")
            else:
                median_deferred = True
    # Tail guard second, and only once matched clears the #1178 floor.
    for leg, p95 in (("entry", p95_entry), ("exit", p95_exit)):
        if tail_active and p95 is not None and float(p95) > tail_threshold:
            breaches.append(f"tail_{leg}")

    return {
        "verdict": ("exec_failed" if breaches else
                    "verifying" if median_deferred else "execution_verified"),
        "breaches": breaches,
        "matched": matched,
        "median_entry": med_entry,
        "median_exit": med_exit,
        "p95_entry": p95_entry,
        "p95_exit": p95_exit,
        "tail_active": tail_active,
        "median_gate_active": median_gate_active,
        "tail_threshold": tail_threshold,
    }


# --------------------------------------------------------------------------------------
# Corpus loading
# --------------------------------------------------------------------------------------

def load_corpus(path: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    with open(path, encoding="utf-8") as fh:
        for line_no, line in enumerate(fh, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise RuntimeError(f"{path}:{line_no} is not valid JSON: {exc}") from exc
    if not rows:
        raise RuntimeError(f"{path} contains no rows")
    return rows


def _gate_legs(row: dict[str, Any]) -> tuple[float | None, float | None]:
    """The values the scorer ACTUALLY gated, taken verbatim (#1271).

    Refuses to fall back to a min-abs re-derivation. That fallback is what froze the
    #1246 harness at one fill model and made it blind to fill-model changes -- the exact
    defect this calibration exists to prevent recurring. A corpus without gate values is
    rejected at load, loudly.
    """
    gate = row.get("gate") or {}
    d_e = gate.get("d_e_gate")
    d_x = gate.get("d_x_gate")
    return (d_e if _finite(d_e) else None, d_x if _finite(d_x) else None)


def assert_corpus_is_gate_aware(rows: list[dict[str, Any]]) -> None:
    present = sum(1 for r in rows if (r.get("gate") or {}).get("present"))
    if present == 0:
        raise RuntimeError(
            "corpus carries no scorer-emitted gate values (gate_blind). It cannot score a "
            "fill-model change, which is the entire purpose of this calibration. Re-harvest "
            "with a post-#1271 scorer (see scripts/__fixtures__/fidelity_corpus/README.md)."
        )
    if present < len(rows):
        raise RuntimeError(
            f"corpus is partially gate-blind: {present}/{len(rows)} rows carry gate values. "
            "A mixed-vintage corpus would silently weight the gate-bearing subset; re-harvest."
        )
    # A scored pair contributes to BOTH leg series in the scorer, so a row carrying only one
    # finite leg cannot have come from a faithful dump. Left unchecked it would make `matched`
    # (which decides tail_active) disagree with the sample count the p95 is taken over --
    # gating a tail on a population size that series never had.
    partial = [r.get("source_line_no") for r in rows
               if (_finite((r.get("gate") or {}).get("d_e_gate"))
                   != _finite((r.get("gate") or {}).get("d_x_gate")))]
    if partial:
        raise RuntimeError(
            f"{len(partial)} corpus row(s) carry only one finite gate leg (first at source_line_no "
            f"{partial[0]}). matched would then disagree with the series the p95 is taken over; "
            "the dump is not faithful, re-harvest rather than scoring it."
        )


# --------------------------------------------------------------------------------------
# Per-seat scoring
# --------------------------------------------------------------------------------------

def score_seat(
    seat_rows: list[dict[str, Any]],
    *,
    max_fill_delta_ticks: float,
    tail_mult: float,
    tail_min_matched: int,
    median_min_matched: int = CALIBRATION_MEDIAN_MIN_MATCHED_DEFAULT,
    explanatory_labels: tuple[str, ...] = EXPLANATORY_LABELS,
) -> dict[str, Any]:
    """Replicate the gate for one seat, plus the FP and FN counterfactuals.

    `explanatory_labels` controls which mechanism labels the FP counterfactual removes.
    Defaults to the module's (BRACKET_FLIP, FRAME_OFFSET, MIS_PAIRED) -- #1257's FP
    definition. #1248 passes `(BRACKET_FLIP,)` alone to score the flip-ONLY counterfactual,
    because that is what `execution_verify.py --bracket-flip-exclusion` actually removes in
    production -- FRAME_OFFSET and MIS_PAIRED pairs are never excluded by that flag. The two
    counterfactuals can disagree (a seat's FRAME_OFFSET/MIS_PAIRED pairs still re-weight the
    remaining tail once only flips are dropped), so scoring only the combined set would not
    show what the flag itself does.
    """

    def series(rows: Iterable[dict[str, Any]]) -> tuple[list[float], list[float], int]:
        entry: list[float] = []
        exits: list[float] = []
        n = 0
        for row in rows:
            d_e, d_x = _gate_legs(row)
            if d_e is not None:
                entry.append(d_e)
            if d_x is not None:
                exits.append(d_x)
            n += 1
        return entry, exits, n

    def run(rows: list[dict[str, Any]]) -> dict[str, Any]:
        e, x, n = series(rows)
        return evaluate_gate(e, x, n, max_fill_delta_ticks=max_fill_delta_ticks,
                             tail_mult=tail_mult, tail_min_matched=tail_min_matched,
                             median_min_matched=median_min_matched)

    labels = Counter(r["label"] for r in seat_rows)
    full = run(seat_rows)

    # FP counterfactual: drop the pairs whose divergence is a known non-slippage mechanism.
    kept = [r for r in seat_rows if r["label"] not in explanatory_labels]
    without_mechanisms = run(kept)

    # FN counterfactual: score the GENUINE_SLIPPAGE pairs on their own. If that subset
    # breaches, the seat carries material genuine slippage that the full population diluted.
    genuine = [r for r in seat_rows if r["label"] == GENUINE_SLIPPAGE]
    genuine_only = run(genuine)

    # The #1254 trap, preserved deliberately. Removing pairs can push `matched` below the
    # #1178 floor, which switches the tail guard OFF rather than removing the tail. A seat
    # that "clears" that way has not been shown to be a false positive -- the evidence was
    # deactivated, not explained. Counting these inflated FP 0.14 -> 0.36 in #1254's run,
    # a 2.5x overstatement that would have argued for weakening a real-money gate.
    cleared = full["verdict"] == "exec_failed" and without_mechanisms["verdict"] == "execution_verified"
    tail_deactivated = (
        cleared
        and full["tail_active"]
        and not without_mechanisms["tail_active"]
        and any(b.startswith("tail_") for b in full["breaches"])
    )

    return {
        "label_counts": {label: labels.get(label, 0) for label in LABELS},
        "pairs": len(seat_rows),
        "gate_full": full,
        "gate_without_mechanisms": without_mechanisms,
        "gate_genuine_only": genuine_only,
        "cleared_by_removing_mechanisms": cleared,
        "clears_only_because_tail_deactivated": tail_deactivated,
        "genuine_slippage_pairs": len(genuine),
    }


def per_mechanism_p95_contribution(seat_rows: list[dict[str, Any]]) -> dict[str, Any]:
    """How much of the seat's p95 tail each mechanism accounts for, per leg."""
    out: dict[str, Any] = {}
    for leg, idx in (("entry", 0), ("exit", 1)):
        allv = [abs(_gate_legs(r)[idx]) for r in seat_rows if _gate_legs(r)[idx] is not None]
        base = _percentile(allv, 95) if allv else None
        per_label: dict[str, Any] = {}
        for label in LABELS:
            sub = [abs(_gate_legs(r)[idx]) for r in seat_rows
                   if r["label"] == label and _gate_legs(r)[idx] is not None]
            without = [abs(_gate_legs(r)[idx]) for r in seat_rows
                       if r["label"] != label and _gate_legs(r)[idx] is not None]
            per_label[label] = {
                "pairs": len(sub),
                "p95_of_subset": _percentile(sub, 95) if sub else None,
                "p95_without_this_label": _percentile(without, 95) if without else None,
            }
        out[leg] = {"p95_all": base, "by_label": per_label}
    return out


# --------------------------------------------------------------------------------------
# Calibration
# --------------------------------------------------------------------------------------

def calibrate(
    rows: list[dict[str, Any]],
    actual_verdicts: dict[int, str],
    *,
    max_fill_delta_ticks: float = DEFAULT_MAX_FILL_DELTA_TICKS,
    tail_mult: float = DEFAULT_FILL_DELTA_TAIL_MULT,
    tail_min_matched: int = DEFAULT_FILL_DELTA_TAIL_MIN_MATCHED,
    median_min_matched: int = CALIBRATION_MEDIAN_MIN_MATCHED_DEFAULT,
    max_fp: float = DEFAULT_MAX_FP,
    max_fn: float = DEFAULT_MAX_FN,
    min_cohort_seats: int = DEFAULT_MIN_COHORT_SEATS,
    agreement_rate: float | None = None,
    agreement_note: str | None = None,
    model_id: str | None = None,
    corpus_id: str | None = None,
    absent_seats: dict[str, Any] | None = None,
    explanatory_labels: tuple[str, ...] = EXPLANATORY_LABELS,
) -> dict[str, Any]:
    assert_corpus_is_gate_aware(rows)

    by_seat: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        seat = row.get("seat_id")
        if seat is None:
            continue  # malformed rows are retained in the corpus but carry no seat
        by_seat[int(seat)].append(row)

    seats: dict[str, Any] = {}
    replication_disagreements: list[dict[str, Any]] = []
    fp_seats: list[int] = []
    fn_seats: list[int] = []
    excluded_tail_deactivated: list[int] = []
    # Seats the fill-delta gate never decided. A seat that defers on an EARLIER gate
    # (min-matched, coverage, unmatched-live) exits before the fill-delta family is
    # consulted, so it is neither a pass nor a fail for this calibration's purposes.
    # Counting it either way would attribute a decision the gate never made.
    excluded_not_gate_decided: list[dict[str, Any]] = []

    for seat_id in sorted(by_seat):
        seat_rows = by_seat[seat_id]
        scored = score_seat(seat_rows, max_fill_delta_ticks=max_fill_delta_ticks,
                            tail_mult=tail_mult, tail_min_matched=tail_min_matched,
                            median_min_matched=median_min_matched,
                            explanatory_labels=explanatory_labels)
        replicated = scored["gate_full"]["verdict"]
        actual = actual_verdicts.get(seat_id)

        gate_decided = actual in ("exec_failed", "execution_verified")

        # Replication is the load-bearing claim: if the mirror does not reproduce the
        # scorer's verdict, every FP/FN below is measuring the mirror, not the gate.
        # Only assessed on seats the fill-delta gate actually decided -- a seat that
        # deferred upstream never reached these predicates, so a difference there is not
        # a replication failure.
        if gate_decided and actual != replicated:
            replication_disagreements.append(
                {"seat_id": seat_id, "actual": actual, "replicated": replicated,
                 "breaches": scored["gate_full"]["breaches"]})
        if not gate_decided:
            excluded_not_gate_decided.append({"seat_id": seat_id, "verdict": actual})

        is_fp = False
        is_fn = False
        if actual == "exec_failed":
            if scored["clears_only_because_tail_deactivated"]:
                excluded_tail_deactivated.append(seat_id)
            elif scored["cleared_by_removing_mechanisms"]:
                is_fp = True
                fp_seats.append(seat_id)
        elif actual == "execution_verified":
            if scored["gate_genuine_only"]["verdict"] == "exec_failed":
                is_fn = True
                fn_seats.append(seat_id)

        seats[str(seat_id)] = {
            **scored,
            "actual_verdict": actual,
            "replicated_verdict": replicated,
            "replication_agrees": actual is None or actual == replicated,
            "is_false_positive": is_fp,
            "is_false_negative": is_fn,
            "p95_contribution": per_mechanism_p95_contribution(seat_rows),
        }

    failed = [s for s, v in actual_verdicts.items() if v == "exec_failed" and s in by_seat]
    passed = [s for s, v in actual_verdicts.items() if v == "execution_verified" and s in by_seat]

    # Denominators exclude the tail-deactivated seats: they are neither confirmed FPs nor
    # confirmed true failures, so counting them either way would assert something unproven.
    fp_denominator = len(failed) - len(excluded_tail_deactivated)
    fp_rate = (len(fp_seats) / fp_denominator) if fp_denominator > 0 else None
    fn_rate = (len(fn_seats) / len(passed)) if passed else None

    slo = {
        "max_false_positive_rate": max_fp,
        "max_false_negative_rate": max_fn,
        "minimum_cohort_seats": min_cohort_seats,
    }
    breached: list[str] = []
    if fp_rate is None:
        breached.append(
            f"rate_not_computable: false_positive_rate has an empty denominator "
            f"({len(failed)} failed seat(s), {len(excluded_tail_deactivated)} excluded as "
            f"tail-deactivated)")
    elif fp_rate > max_fp:
        breached.append(f"false_positive_rate {fp_rate:.4f} > {max_fp}")
    if fn_rate is None:
        breached.append(
            "rate_not_computable: false_negative_rate has an empty denominator — no seat in "
            "this corpus is currently PASSED by the fill-delta gate, so the FN direction is "
            "unmeasured (not zero)")
    elif fn_rate > max_fn:
        breached.append(f"false_negative_rate {fn_rate:.4f} > {max_fn}")
    if len(failed) < min_cohort_seats or len(passed) < min_cohort_seats:
        breached.append(
            f"cohort below minimum_cohort_seats={min_cohort_seats} "
            f"(failed={len(failed)}, passed={len(passed)})")
    if replication_disagreements:
        breached.append(f"gate replication disagreed on {len(replication_disagreements)} seat(s)")

    state = "observe_only" if breached else "calibrated"
    reason = "; ".join(breached) if breached else (
        f"gate calibrated: fp={fp_rate:.4f} fn={fn_rate:.4f} within SLO over "
        f"{len(by_seat)} seats / {len(rows)} pairs")

    report = {
        "schema_version": SCHEMA_VERSION,
        "corpus_id": corpus_id,
        "model_id": model_id,
        "gate_parameters": {
            "max_fill_delta_ticks": max_fill_delta_ticks,
            "fill_delta_tail_mult": tail_mult,
            "fill_delta_tail_min_matched": tail_min_matched,
            "fill_delta_median_min_matched": median_min_matched,
            "tail_threshold_ticks": tail_mult * max_fill_delta_ticks,
        },
        "explanatory_labels": list(explanatory_labels),
        "definitions": {
            "false_positive": "seat the gate FAILS whose breach is entirely explained by "
                              f"{', '.join(explanatory_labels)} pairs",
            "false_negative": "seat the gate PASSES whose GENUINE_SLIPPAGE pairs alone "
                              "would breach the gate, de-contaminated of pairing artifacts per #1285",
            "fp_denominator": "failed seats in corpus, excluding those that clear only "
                              "because removing pairs deactivated the #1178 tail guard",
        },
        "cohort": {
            "seats": len(by_seat),
            "pairs": len(rows),
            "failed_seats": sorted(failed),
            "passed_seats": sorted(passed),
        },
        "false_positives": {
            "seats": sorted(fp_seats),
            "numerator": len(fp_seats),
            "denominator": fp_denominator,
            "rate": fp_rate,
            "excluded_tail_deactivated": sorted(excluded_tail_deactivated),
        },
        "false_negatives": {
            "seats": sorted(fn_seats),
            "numerator": len(fn_seats),
            "denominator": len(passed),
            "rate": fn_rate,
            # A zero denominator must surface as null, never as 0.0. "No passing seats to
            # check" and "checked the passing seats and found no misses" are opposite
            # statements; emitting 0.0 would report the gate as clean in the FN direction
            # on the strength of evidence that does not exist.
            "not_computable_reason": None if passed else (
                "no seat in this corpus is currently PASSED by the fill-delta gate, so the "
                "false-negative direction has an empty denominator and is unmeasured"),
        },
        "excluded_not_gate_decided": excluded_not_gate_decided,
        # Seats named by the issue but absent from the corpus, each with the evidence for
        # why. #1257 AC3 permits seat 461 to be outside the FN numerator only if the report
        # explains its absence with evidence rather than silently omitting it.
        "absent_seats": absent_seats or {},
        "label_histogram": {
            label: sum(1 for r in rows if r["label"] == label) for label in LABELS
        },
        "per_seat": seats,
        "replication_disagreements": replication_disagreements,
        "hand_verification": {
            "agreement_rate": agreement_rate,
            "note": agreement_note or (
                "not performed for this corpus vintage; the 20-pair hand verification is "
                "#1258 (2d) scope. Recorded as null rather than carrying a prior vintage's "
                "rate forward, which would attribute agreement to pairs nobody reviewed."),
        },
        "slo": slo,
        "slo_breached": breached,
    }

    return {
        "calibration_state": state,
        "labeled_count": len(rows),
        "false_positive_rate": fp_rate,
        "false_negative_rate": fn_rate,
        "slo": slo,
        "reason": reason,
        "report": report,
        "model_id": model_id,
        "calibration_hash": content_hash(report),
    }


# --------------------------------------------------------------------------------------
# Persistence
# --------------------------------------------------------------------------------------

def persist(result: dict[str, Any], database_url: str) -> int:
    """INSERT the calibration row. The table is append-only: `ralph` owns it and holds
    INSERT but not UPDATE/DELETE, and a BEFORE UPDATE OR DELETE trigger raises. Superseding
    an earlier calibration therefore means inserting a newer row, never editing one."""
    from sqlalchemy import create_engine, text

    engine = create_engine(database_url)
    try:
        with engine.begin() as conn:
            row = conn.execute(text("""
                INSERT INTO fidelity_evaluator_calibrations
                    (calibration_hash, calibration_state, labeled_count,
                     false_positive_rate, false_negative_rate, slo, reason, report, model_id)
                VALUES
                    (:calibration_hash, :calibration_state, :labeled_count,
                     :false_positive_rate, :false_negative_rate,
                     CAST(:slo AS jsonb), :reason, CAST(:report AS jsonb), :model_id)
                ON CONFLICT (calibration_hash) DO NOTHING
                RETURNING id
            """), {
                "calibration_hash": result["calibration_hash"],
                "calibration_state": result["calibration_state"],
                "labeled_count": result["labeled_count"],
                "false_positive_rate": result["false_positive_rate"],
                "false_negative_rate": result["false_negative_rate"],
                "slo": json.dumps(result["slo"], sort_keys=True),
                "reason": result["reason"],
                "report": canonical_json(result["report"]),
                "model_id": result["model_id"],
            }).fetchone()
        if row is None:
            return -1  # identical content already recorded; the hash is the identity
        return int(row[0])
    finally:
        engine.dispose()


def load_actual_verdicts(database_url: str, seat_ids: list[int]) -> dict[int, str]:
    from sqlalchemy import create_engine, text

    engine = create_engine(database_url)
    try:
        with engine.connect() as conn:
            rows = conn.execute(
                text("SELECT id, execution_status FROM live_strategies WHERE id = ANY(:ids)"),
                {"ids": seat_ids},
            ).fetchall()
        return {int(r[0]): r[1] for r in rows if r[1] is not None}
    finally:
        engine.dispose()


def assert_constants(scorer_path: str) -> list[str]:
    """Fail loudly if the mirrored gate constants have drifted from the scorer."""
    text_src = Path(scorer_path).read_text(encoding="utf-8")
    expected = {
        "DEFAULT_MAX_FILL_DELTA_TICKS": None,  # derived from band; checked via band below
        "DEFAULT_BAND_TICKS": DEFAULT_MAX_FILL_DELTA_TICKS,
        "DEFAULT_FILL_DELTA_TAIL_MULT": DEFAULT_FILL_DELTA_TAIL_MULT,
        "DEFAULT_FILL_DELTA_TAIL_MIN_MATCHED": DEFAULT_FILL_DELTA_TAIL_MIN_MATCHED,
        "DEFAULT_FILL_DELTA_MEDIAN_MIN_MATCHED": DEFAULT_FILL_DELTA_MEDIAN_MIN_MATCHED,
    }
    problems: list[str] = []
    for name, want in expected.items():
        if want is None:
            continue
        found = None
        for line in text_src.splitlines():
            if line.startswith(f"{name} ="):
                raw = line.split("=", 1)[1].split("#")[0].strip()
                try:
                    found = float(raw)
                except ValueError:
                    found = None
                break
        if found is None:
            problems.append(f"{name}: not found in {scorer_path}")
        elif float(found) != float(want):
            problems.append(f"{name}: scorer has {found}, this tool mirrors {want}")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("corpus", help="labeled corpus JSONL from #1256")
    parser.add_argument("--report-json", help="write the full report here")
    parser.add_argument("--database-url", default=os.getenv("DATABASE_URL"),
                        help="read actual verdicts, and persist when --persist is given")
    parser.add_argument("--verdicts-json",
                        help="offline map {\"<seat_id>\": \"exec_failed\"|\"execution_verified\"}")
    parser.add_argument("--persist", action="store_true", help="INSERT the calibration row")
    parser.add_argument("--model-id", help="scorer version, e.g. execution_verify@62f7f52")
    parser.add_argument("--corpus-id", help="identifier for the corpus vintage")
    parser.add_argument("--max-fp", type=float, default=DEFAULT_MAX_FP)
    parser.add_argument("--max-fn", type=float, default=DEFAULT_MAX_FN)
    parser.add_argument("--min-cohort-seats", type=int, default=DEFAULT_MIN_COHORT_SEATS)
    parser.add_argument("--max-fill-delta-ticks", type=float, default=DEFAULT_MAX_FILL_DELTA_TICKS)
    parser.add_argument("--tail-mult", type=float, default=DEFAULT_FILL_DELTA_TAIL_MULT)
    parser.add_argument("--tail-min-matched", type=int, default=DEFAULT_FILL_DELTA_TAIL_MIN_MATCHED)
    parser.add_argument("--median-min-matched", type=int,
                        default=CALIBRATION_MEDIAN_MIN_MATCHED_DEFAULT,
                        help="#1393: matched-pair evidence floor for median breaches; below it "
                             "a median breach defers rather than exec_failing.")
    parser.add_argument("--absent-seat-json",
                        help="evidence for seats named by the issue but absent from the corpus")
    parser.add_argument("--explanatory-labels",
                        help="comma-separated mechanism labels the FP counterfactual removes "
                             f"(default: {','.join(EXPLANATORY_LABELS)}). #1248 passes "
                             "BRACKET_FLIP alone to score what --bracket-flip-exclusion "
                             "actually removes in production, as opposed to the combined "
                             "#1257 FP definition.")
    parser.add_argument("--agreement-rate", type=float,
                        help="20-pair hand-verification agreement rate, if one was performed")
    parser.add_argument("--assert-constants", metavar="SCORER_PY",
                        help="verify the mirrored gate constants against the scorer source")
    args = parser.parse_args(argv)

    try:
        if args.assert_constants:
            problems = assert_constants(args.assert_constants)
            if problems:
                for p in problems:
                    print(f"CONSTANT_DRIFT {p}", file=sys.stderr)
                return 3
            print("CONSTANTS_OK mirrored gate constants match the scorer")

        rows = load_corpus(args.corpus)
        seat_ids = sorted({int(r["seat_id"]) for r in rows if r.get("seat_id") is not None})

        if args.verdicts_json:
            with open(args.verdicts_json, encoding="utf-8") as fh:
                raw = json.load(fh)
            verdicts = {int(k): str(v) for k, v in raw.items()}
        elif args.database_url:
            verdicts = load_actual_verdicts(args.database_url, seat_ids)
        else:
            raise RuntimeError("need --verdicts-json or --database-url to read actual verdicts")

        absent: dict[str, Any] = {}
        if args.absent_seat_json:
            with open(args.absent_seat_json, encoding="utf-8") as fh:
                absent = json.load(fh)

        if args.explanatory_labels:
            explanatory_labels = tuple(
                label.strip() for label in args.explanatory_labels.split(",") if label.strip())
            unknown = [label for label in explanatory_labels if label not in LABELS]
            if unknown:
                raise RuntimeError(
                    f"unknown label(s) in --explanatory-labels: {unknown}; valid labels are "
                    f"{list(LABELS)}")
        else:
            explanatory_labels = EXPLANATORY_LABELS

        missing = [s for s in seat_ids if s not in verdicts]
        if missing:
            raise RuntimeError(
                f"no actual verdict for seat(s) {missing}; FP/FN are defined against the gate's "
                "real decision, so a missing verdict must not be silently treated as a pass")

        result = calibrate(
            rows, verdicts,
            max_fill_delta_ticks=args.max_fill_delta_ticks,
            tail_mult=args.tail_mult,
            tail_min_matched=args.tail_min_matched,
            median_min_matched=args.median_min_matched,
            max_fp=args.max_fp, max_fn=args.max_fn,
            min_cohort_seats=args.min_cohort_seats,
            agreement_rate=args.agreement_rate,
            model_id=args.model_id,
            corpus_id=args.corpus_id or os.path.basename(args.corpus),
            absent_seats=absent,
            explanatory_labels=explanatory_labels,
        )

        rep = result["report"]
        print("FIDELITY_GATE_CALIBRATION")
        print(f"calibration_state={result['calibration_state']}")
        print(f"labeled_count={result['labeled_count']}")
        print(f"seats={rep['cohort']['seats']} failed={len(rep['cohort']['failed_seats'])} "
              f"passed={len(rep['cohort']['passed_seats'])}")
        fp, fn = rep["false_positives"], rep["false_negatives"]
        print(f"false_positive_rate={fp['rate']} ({fp['numerator']}/{fp['denominator']}) "
              f"seats={fp['seats']}")
        print(f"  excluded_tail_deactivated={fp['excluded_tail_deactivated']}")
        print(f"false_negative_rate={fn['rate']} ({fn['numerator']}/{fn['denominator']}) "
              f"seats={fn['seats']}")
        print(f"replication_disagreements={len(rep['replication_disagreements'])}")
        print(f"calibration_hash={result['calibration_hash']}")
        print(f"reason={result['reason']}")

        if args.report_json:
            with open(args.report_json, "w", encoding="utf-8") as fh:
                fh.write(canonical_json(rep))
                fh.write("\n")
            print(f"report_written={args.report_json}")

        if args.persist:
            if not args.database_url:
                raise RuntimeError("--persist requires --database-url")
            new_id = persist(result, args.database_url)
            if new_id < 0:
                print("persisted=already_recorded (identical calibration_hash)")
            else:
                print(f"persisted=id:{new_id}")

        return 0
    except (OSError, RuntimeError, ValueError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
