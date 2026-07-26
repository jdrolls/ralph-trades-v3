#!/usr/bin/env python3
"""Label execution fidelity pairs and calibrate the fill-delta gate (#1246)."""
from __future__ import annotations

import argparse
import json
import math
import random
import re
import statistics
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Callable, Iterable


_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from execution_fidelity_evidence import canonical_json, content_hash  # noqa: E402


__all__ = [
    "_percentile", "analyze_pairs", "classify_pair", "gate_decision",
    "load_geometry_json", "parse_dump", "persist_calibration", "main",
    "GATE_FILL_MODELS",
]

SCHEMA_VERSION = "fidelity-gate-calibration/v1"
# #1265: the replicated gate values were hardcoded to the min-abs mixture, so the report was
# byte-identical whether the scorer ran with or without --no-evidence-based-fill-model — the
# calibration gate could not score ANY fill-model change.  The selection is now a parameter:
#   min-abs      the scorer's pre-#1247 mixture (default; preserves prior behavior exactly)
#   raw          the unadjusted per-leg deltas
#   lag-adjusted the lag/anchor-adjusted per-leg deltas
#   dump         the scorer's OWN gated values, read verbatim off the PAIR line
GATE_FILL_MODELS = ("min-abs", "raw", "lag-adjusted", "dump")
MECHANISMS = ("BRACKET_FLIP", "FRAME_OFFSET", "GENUINE_SLIPPAGE", "UNCLASSIFIED")
CLEARING_ORDER = ("BRACKET_FLIP", "FRAME_OFFSET", "BRACKET_FLIP+FRAME_OFFSET")
SUMMARY_RE = re.compile(r"^seat (?P<seat>\d+): (?P<status>[a-z_]+) matched=(?P<matched>\d+)")
NUMERIC_PAIR_FIELDS = frozenset({
    "basis", "bt_e", "lv_e", "bt_x", "lv_x", "d_e", "d_x", "d_e_adj",
    "d_x_adj", "bt_t", "lv_t", "dt_s",
    # #1265: the scorer does not emit these today.  Parsing them numerically when it does is
    # what makes gate_fill_model="dump" replicate the model that actually produced the dump,
    # instead of re-deriving a mixture the scorer may no longer use.
    "d_e_gate", "d_x_gate",
})
REQUIRED_CLASSIFIER_FIELDS = ("bt_e", "lv_e", "bt_x", "lv_x", "basis", "d_e", "d_x", "d_e_adj", "d_x_adj")

# #1246: two of 20 hand-verified pairs disagreed because both OTHER legs concealed
# enormous internal-move divergence.  Keep the specified label, but expose this risk.

# #1246: defer SQLAlchemy dependencies so ordinary labeling cannot require a DB driver,
# while seams keep persistence behavior hermetic and independently testable.
create_engine: Callable[..., Any] | None = None
text: Callable[..., Any] | None = None


def _number(value: str | None) -> float | None:
    if value in (None, "None"):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def _percentile(values: Iterable[float], pct: float) -> float:
    """Replicate execution_verify.py interpolation exactly (#1246)."""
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


def parse_dump(text: str) -> tuple[list[dict[str, Any]], dict[int, dict[str, Any]]]:
    """Parse PAIR and per-seat summary lines without trusting unrelated output."""
    pairs: list[dict[str, Any]] = []
    summaries: dict[int, dict[str, Any]] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if line.startswith("PAIR "):
            raw: dict[str, str] = {}
            for token in line.split()[1:]:
                if "=" in token:
                    key, value = token.split("=", 1)
                    raw[key] = value
            if "seat" not in raw:
                continue
            try:
                seat = int(raw["seat"])
            except ValueError:
                continue
            pair: dict[str, Any] = {
                "seat": seat, "session": raw.get("sess"), "tier": raw.get("tier"),
                "direction": raw.get("dir"),
            }
            for key, value in raw.items():
                if key in NUMERIC_PAIR_FIELDS:
                    pair[key] = _number(value)
                elif key not in {"seat", "sess", "tier", "dir"}:
                    pair[key] = value
            pairs.append(pair)
            continue
        match = SUMMARY_RE.match(line)
        if match:
            reason_marker = " reason="
            reason = line.split(reason_marker, 1)[1] if reason_marker in line else None
            summaries[int(match.group("seat"))] = {
                "status": match.group("status"), "matched": int(match.group("matched")),
                "reason": reason,
            }
    return pairs, summaries


def load_geometry_json(path: str | Path) -> dict[int, dict[str, Any]]:
    with Path(path).open(encoding="utf-8") as handle:
        raw = json.load(handle)
    if not isinstance(raw, dict):
        raise ValueError("geometry JSON must be an object keyed by seat")
    geometry: dict[int, dict[str, Any]] = {}
    for key, value in raw.items():
        if not isinstance(value, dict):
            raise ValueError(f"geometry for seat {key!r} must be an object")
        try:
            seat = int(key)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"geometry seat key {key!r} is not an integer") from exc
        geometry[seat] = dict(value)
    return geometry


def _geometry_valid(geometry: dict[str, Any] | None) -> bool:
    return bool(geometry) and all(_finite(geometry.get(key)) and float(geometry[key]) > 0 for key in ("tick_size", "sl_ticks", "tp_ticks"))


def _leg(move_ticks: float, sl_ticks: float, tp_ticks: float, tolerance: float) -> str:
    if abs(move_ticks - tp_ticks) <= tolerance:
        return "TP"
    if abs(move_ticks + sl_ticks) <= tolerance:
        return "SL"
    return "OTHER"


def _gate_values(pair: dict[str, Any], gate_fill_model: str) -> tuple[float | None, float | None]:
    """Select the pair's replicated gate values under the requested fill model (#1265)."""
    if gate_fill_model == "dump":
        # The scorer's own gated values, taken verbatim — no re-derivation, so a scorer-side
        # model change is reflected rather than masked.
        return pair.get("d_e_gate"), pair.get("d_x_gate")
    d_e, d_x = float(pair["d_e"]), float(pair["d_x"])
    d_e_adj, d_x_adj = float(pair["d_e_adj"]), float(pair["d_x_adj"])
    if gate_fill_model == "raw":
        return d_e, d_x
    if gate_fill_model == "lag-adjusted":
        return d_e_adj, d_x_adj
    return min((d_e, d_e_adj), key=abs), min((d_x, d_x_adj), key=abs)


def classify_pair(
    pair: dict[str, Any], geometry: dict[str, Any] | None, *,
    band_ticks: float = 8.0, leg_tolerance_ticks: float = 2.0,
    gate_fill_model: str = "min-abs",
) -> dict[str, Any]:
    """Return the complete, JSON-safe #1246 label record for one scored pair."""
    if gate_fill_model not in GATE_FILL_MODELS:
        raise ValueError(f"unknown gate_fill_model {gate_fill_model!r}; expected one of {', '.join(GATE_FILL_MODELS)}")
    record = {
        "seat": pair.get("seat"), "session": pair.get("session"), "tier": pair.get("tier"),
        "direction": pair.get("direction"),
        "tick_size": geometry.get("tick_size") if geometry else None,
        "sl_ticks": geometry.get("sl_ticks") if geometry else None,
        "tp_ticks": geometry.get("tp_ticks") if geometry else None,
        **{key: pair.get(key) for key in ("bt_e", "lv_e", "bt_x", "lv_x", "basis", "d_e", "d_x", "d_e_adj", "d_x_adj", "dt_s")},
        "bt_move_ticks": None, "live_move_ticks": None,
        "internal_move_divergence_ticks": None, "bt_leg": None, "live_leg": None,
        "gate_entry": None, "gate_exit": None, "label": "UNCLASSIFIED",
        "label_reason": "missing_geometry", "frame_offset_source": None,
        # #1265: every record carries the model that produced its gate values, so a labeled
        # set is never ambiguous about which fill model it replicates.
        "gate_fill_model": gate_fill_model,
    }
    if not _geometry_valid(geometry) or not all(_finite(pair.get(key)) for key in REQUIRED_CLASSIFIER_FIELDS):
        return record
    # Gate values are emitted alongside labels because the scorer gates a selected value,
    # rather than raw deltas alone (#1246); the selection itself is a parameter (#1265).
    record["gate_entry"], record["gate_exit"] = _gate_values(pair, gate_fill_model)
    tick_size = float(geometry["tick_size"])
    sl_ticks, tp_ticks = float(geometry["sl_ticks"]), float(geometry["tp_ticks"])
    direction = 1.0 if pair.get("direction") == "L" else -1.0
    bt_move = (float(pair["bt_x"]) - float(pair["bt_e"])) * direction / tick_size
    live_move = (float(pair["lv_x"]) - float(pair["lv_e"])) * direction / tick_size
    bt_leg = _leg(bt_move, sl_ticks, tp_ticks, leg_tolerance_ticks)
    live_leg = _leg(live_move, sl_ticks, tp_ticks, leg_tolerance_ticks)
    record.update({
        "bt_move_ticks": bt_move, "live_move_ticks": live_move,
        "internal_move_divergence_ticks": abs(bt_move - live_move),
        "bt_leg": bt_leg, "live_leg": live_leg,
    })
    resolved = {"TP", "SL"}
    if bt_leg != live_leg and bt_leg in resolved and live_leg in resolved:
        record.update(label="BRACKET_FLIP", label_reason="bracket_flip")
    elif (
        abs((float(pair["lv_e"]) - float(pair["bt_e"])) - (float(pair["lv_x"]) - float(pair["bt_x"]))) <= leg_tolerance_ticks * tick_size
        and abs(bt_move - live_move) <= leg_tolerance_ticks
        and abs(float(pair["lv_e"]) - float(pair["bt_e"]) - float(pair["basis"])) > band_ticks * tick_size
    ):
        source = "contract_frame" if abs(float(pair["lv_e"]) - float(pair["bt_e"])) > band_ticks * tick_size else "session_basis"
        record.update(label="FRAME_OFFSET", label_reason="frame_offset", frame_offset_source=source)
    elif bt_leg == live_leg:
        record.update(label="GENUINE_SLIPPAGE", label_reason="shared_exit_geometry")
    else:
        record.update(label="UNCLASSIFIED", label_reason="leg_mismatch_partial")
    return record


def gate_decision(records: Iterable[dict[str, Any]], *, band_ticks: float = 8.0, tail_mult: float = 4.0, tail_min_matched: int = 20) -> dict[str, Any]:
    """Apply the scorer's ordered median then p95 fill-delta gate."""
    items = list(records)
    entry = [float(item["gate_entry"]) for item in items]
    exit_ = [float(item["gate_exit"]) for item in items]
    if not all(math.isfinite(value) for value in entry + exit_):
        raise ValueError("gate cannot score a pair without finite gate deltas")
    threshold = tail_mult * band_ticks
    metrics = {
        "median_entry": float(statistics.median(entry)) if entry else 0.0,
        "median_exit": float(statistics.median(exit_)) if exit_ else 0.0,
        "p95_entry": _percentile([abs(value) for value in entry], 95),
        "p95_exit": _percentile([abs(value) for value in exit_], 95),
    }
    base = {"matched": len(items), "tail_active": len(items) >= tail_min_matched, "tail_threshold": threshold, **metrics}
    for leg, values in (("entry", entry), ("exit", exit_)):
        if abs(metrics[f"median_{leg}"]) > band_ticks:
            return {**base, "status": "FAIL", "kind": "median", "leg": leg}
    if base["tail_active"]:
        for leg in ("entry", "exit"):
            if metrics[f"p95_{leg}"] > threshold:
                return {**base, "status": "FAIL", "kind": "p95", "leg": leg}
    return {**base, "status": "PASS", "kind": None, "leg": None}


def _mechanism_result(records: list[dict[str, Any]], mechanism: str, verdict: dict[str, Any], *, band_ticks: float, tail_mult: float, tail_min_matched: int) -> dict[str, Any]:
    labels = {"BRACKET_FLIP", "FRAME_OFFSET"} if mechanism == "BRACKET_FLIP+FRAME_OFFSET" else {mechanism}
    removed = [record for record in records if record["label"] in labels]
    remaining = [record for record in records if record["label"] not in labels]
    excluded = gate_decision(remaining, band_ticks=band_ticks, tail_mult=tail_mult, tail_min_matched=tail_min_matched)
    threshold = tail_mult * band_ticks
    entry_tail = [record for record in records if abs(float(record["gate_entry"])) >= threshold]
    exit_tail = [record for record in records if abs(float(record["gate_exit"])) >= threshold]
    clears = verdict["status"] == "FAIL" and excluded["status"] == "PASS"
    tail_deactivated = clears and verdict["kind"] == "p95" and len(remaining) < tail_min_matched
    return {
        "n": len(removed),
        "share_of_tail_entry": (sum(record["label"] in labels for record in entry_tail) / len(entry_tail)) if entry_tail else 0.0,
        "share_of_tail_exit": (sum(record["label"] in labels for record in exit_tail) / len(exit_tail)) if exit_tail else 0.0,
        "tail_set_size_entry": len(entry_tail), "tail_set_size_exit": len(exit_tail),
        "median_entry_excl": excluded["median_entry"], "median_exit_excl": excluded["median_exit"],
        "p95_entry_excl": excluded["p95_entry"], "p95_exit_excl": excluded["p95_exit"],
        "n_remaining": len(remaining), "verdict_excl": excluded,
        "clears_if_removed": clears, "clears_only_because_tail_deactivated": tail_deactivated,
    }


def _genuine_slippage_divergence(records: Iterable[dict[str, Any]], tail_threshold: float) -> dict[str, Any]:
    """Summarize the both-OTHER subset without changing its #1246 label."""
    genuine = [record for record in records if record["label"] == "GENUINE_SLIPPAGE"]
    both_other = [record for record in genuine if record["bt_leg"] == record["live_leg"] == "OTHER"]
    divergences = [float(record["internal_move_divergence_ticks"]) for record in both_other if _finite(record["internal_move_divergence_ticks"])]
    return {
        "n_total": len(genuine), "n_both_other": len(both_other),
        "n_high_divergence": sum(value > tail_threshold for value in divergences),
        "p95_divergence": _percentile(divergences, 95) if divergences else None,
        "max_divergence": max(divergences) if divergences else None,
    }


def _prediction(
    verdict: dict[str, Any], clearing: str | None, mechanisms: dict[str, dict[str, Any]],
    genuine: dict[str, Any], tail_min_matched: int,
) -> str:
    """Describe the actionable #1246 gate outcome without changing calibration data."""
    if verdict["status"] == "FAIL":
        kind, leg = verdict["kind"], verdict["leg"]
        if clearing:
            return f"fails on {kind}/{leg}; removing {clearing} pairs clears it — fix {clearing}"
        if any(
            result["clears_if_removed"] and result["clears_only_because_tail_deactivated"]
            for result in mechanisms.values()
        ):
            # #1246: a p95 pass after shrinking below the tail floor is not a real fix.
            return (
                f"fails on {kind}/{leg}; no mechanism removal clears it without dropping "
                f"matched below the tail floor ({tail_min_matched}) — breach is not "
                "attributable to BRACKET_FLIP or FRAME_OFFSET"
            )
        return f"fails on {kind}/{leg}; no mechanism removal clears it — breach is genuine"
    if genuine["status"] == "FAIL":
        return (
            "passes the gate but its GENUINE_SLIPPAGE-only subpopulation fails on "
            f"{genuine['kind']}/{genuine['leg']} — masked divergence (false negative)"
        )
    return "passes the gate; GENUINE_SLIPPAGE subpopulation is within band — no action"


def analyze_pairs(
    pairs: list[dict[str, Any]], geometry: dict[int, dict[str, Any]] | None = None,
    summaries: dict[int, dict[str, Any]] | None = None, *, geometry_source: str = "none",
    band_ticks: float = 8.0, tail_mult: float = 4.0, tail_min_matched: int = 20,
    leg_tolerance_ticks: float = 2.0, max_fp: float = 0.05, max_fn: float = 0.10,
    min_cohort_seats: int = 3, model_id: str | None = None,
    gate_fill_model: str = "min-abs",
) -> dict[str, Any]:
    """Build the offline report; this function deliberately has no I/O or DB access."""
    if gate_fill_model not in GATE_FILL_MODELS:
        raise ValueError(f"unknown gate_fill_model {gate_fill_model!r}; expected one of {', '.join(GATE_FILL_MODELS)}")
    geometry, summaries = geometry or {}, summaries or {}
    # #1265: fail LOUD rather than silently re-deriving a mixture the scorer may not have used.
    # A quiet fallback here is precisely the masking defect this parameter exists to remove.
    if gate_fill_model == "dump" and not any(_finite(pair.get("d_e_gate")) and _finite(pair.get("d_x_gate")) for pair in pairs):
        raise ValueError(
            "gate_fill_model='dump' requires scorer-emitted d_e_gate/d_x_gate on the PAIR lines, "
            "and this dump carries none; re-run execution_verify.py with a version that emits them, "
            f"or pass an explicit --gate-fill-model ({', '.join(m for m in GATE_FILL_MODELS if m != 'dump')})"
        )
    labeled = [classify_pair(pair, geometry.get(int(pair["seat"])), band_ticks=band_ticks, leg_tolerance_ticks=leg_tolerance_ticks, gate_fill_model=gate_fill_model) for pair in pairs]
    invalid_gate = [record for record in labeled if not _finite(record["gate_entry"]) or not _finite(record["gate_exit"])]
    if invalid_gate:
        raise ValueError(f"{len(invalid_gate)} pair(s) lack finite fill-delta fields required for the gate")
    by_seat: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for record in labeled:
        by_seat[int(record["seat"])].append(record)
    tail_threshold = tail_mult * band_ticks
    seat_reports: dict[str, dict[str, Any]] = {}
    for seat in sorted(by_seat):
        records = by_seat[seat]
        verdict = gate_decision(records, band_ticks=band_ticks, tail_mult=tail_mult, tail_min_matched=tail_min_matched)
        mechanisms = {mechanism: _mechanism_result(records, mechanism, verdict, band_ticks=band_ticks, tail_mult=tail_mult, tail_min_matched=tail_min_matched) for mechanism in (*MECHANISMS, "BRACKET_FLIP+FRAME_OFFSET")}
        clearing = next((mechanism for mechanism in CLEARING_ORDER if mechanisms[mechanism]["clears_if_removed"] and not mechanisms[mechanism]["clears_only_because_tail_deactivated"]), None)
        genuine = gate_decision([record for record in records if record["label"] == "GENUINE_SLIPPAGE"], band_ticks=band_ticks, tail_mult=tail_mult, tail_min_matched=tail_min_matched)
        prediction = _prediction(verdict, clearing, mechanisms, genuine, tail_min_matched)
        seat_reports[str(seat)] = {
            "seat": seat, "parsed_summary": summaries.get(seat), "pair_count": len(records),
            "gate_verdict": verdict, "mechanisms": mechanisms, "clearing_mechanism": clearing,
            "prediction": prediction, "genuine_slippage_verdict": genuine,
            "genuine_slippage_divergence": _genuine_slippage_divergence(records, tail_threshold),
        }
    disagreements: list[dict[str, Any]] = []
    gate_fail_seats: list[int] = []
    gate_pass_seats: list[int] = []
    deferred_seats: list[int] = []
    for seat, summary in sorted(summaries.items()):
        report = seat_reports.get(str(seat))
        if not report:
            continue
        status, passes = summary["status"], report["gate_verdict"]["status"] == "PASS"
        if status == "verifying":
            deferred_seats.append(seat)
        elif status == "exec_failed":
            if passes:
                disagreements.append({"seat": seat, "status": status, "replicated_status": "PASS"})
            else:
                gate_fail_seats.append(seat)
        elif status == "execution_verified":
            if not passes:
                disagreements.append({"seat": seat, "status": status, "replicated_status": "FAIL"})
            else:
                gate_pass_seats.append(seat)
    fp_numerator = sum(seat_reports[str(seat)]["clearing_mechanism"] is not None for seat in gate_fail_seats)
    fn_numerator = sum(seat_reports[str(seat)]["genuine_slippage_verdict"]["status"] == "FAIL" for seat in gate_pass_seats)
    fp_rate = fp_numerator / len(gate_fail_seats) if gate_fail_seats else None
    fn_rate = fn_numerator / len(gate_pass_seats) if gate_pass_seats else None
    if (fp_rate is not None and fp_rate > max_fp) or (fn_rate is not None and fn_rate > max_fn):
        state, reason = "observe_only", "slo_exceeded"
    elif fp_rate is not None and fn_rate is not None and len(gate_fail_seats) >= min_cohort_seats and len(gate_pass_seats) >= min_cohort_seats:
        state, reason = "calibrated", "within_slo"
    else:
        state, reason = "observe_only", "insufficient_cohort"
    return {
        "schema_version": SCHEMA_VERSION, "geometry_source": geometry_source,
        # #1265: top-level so content_hash(report) — which becomes calibration_hash — differs
        # between fill models.  Without this, two models collide onto one calibration row.
        "gate_fill_model": gate_fill_model,
        "labeled_count": len(labeled), "label_histogram": dict(sorted(Counter(record["label"] for record in labeled).items())),
        "seats_without_geometry": sorted(seat for seat in by_seat if not _geometry_valid(geometry.get(seat))),
        "seats": seat_reports, "pairs": labeled,
        "genuine_slippage_divergence_total": _genuine_slippage_divergence(labeled, tail_threshold),
        "cohorts": {"gate_fail_seats": gate_fail_seats, "gate_pass_seats": gate_pass_seats, "deferred_seats": deferred_seats},
        "replication_disagreements": disagreements,
        "false_positive_rate": fp_rate, "false_negative_rate": fn_rate,
        "false_positive_count": fp_numerator, "false_negative_count": fn_numerator,
        "calibration_state": state, "reason": reason,
        "slo": {"max_false_positive_rate": max_fp, "max_false_negative_rate": max_fn, "minimum_cohort_seats": min_cohort_seats},
        "model_id": model_id,
    }


def _engine(url: str) -> Any:
    if create_engine is not None:
        return create_engine(url, pool_pre_ping=True)
    from sqlalchemy import create_engine as sqlalchemy_create_engine
    return sqlalchemy_create_engine(url, pool_pre_ping=True)


def _executable(statement: str) -> Any:
    """Wrap raw SQL in an executable clause, deferring the SQLAlchemy import (#1246, #1265).

    #1246 wrapped only the persistence statement, so `load_geometry_database` passed a bare
    string to `db.execute` and every --database-url geometry run died with
    ObjectNotExecutableError under SQLAlchemy 2.x (#1265) — which is why both persisted
    calibration rows carry geometry_source=json.  Both call sites now share this one seam.
    """
    if text is None:
        from sqlalchemy import text as sqlalchemy_text
        return sqlalchemy_text(statement)
    return text(statement)


def load_geometry_database(database_url: str, seat_ids: list[int]) -> dict[int, dict[str, Any]]:
    """Issue exactly the approved read-only geometry SELECT when explicitly requested."""
    if not seat_ids:
        return {}
    engine = _engine(database_url)
    query = """SELECT ls.id, i.symbol, i.tick_size,
             (w.parameters->>'sl_ticks')::float, (w.parameters->>'tp_ticks')::float,
             ls.execution_status, ls.role
        FROM live_strategies ls
        JOIN winners w ON w.id = ls.winner_id
        LEFT JOIN instruments i ON i.id = w.instrument_id
       WHERE ls.id = ANY(:seat_ids)"""
    with engine.connect() as db:
        rows = db.execute(_executable(query), {"seat_ids": seat_ids}).fetchall()
    return {int(row[0]): {"symbol": row[1], "tick_size": row[2], "sl_ticks": row[3], "tp_ticks": row[4], "db_execution_status": row[5], "role": row[6]} for row in rows}


def persist_calibration(db: Any, report: dict[str, Any]) -> tuple[str, bool]:
    """Insert exactly one content-addressed calibration row, or no row on conflict."""
    required = {"schema_version", "calibration_state", "labeled_count", "false_positive_rate", "false_negative_rate", "slo", "reason", "model_id"}
    if not isinstance(report, dict) or not required.issubset(report):
        raise ValueError("calibration report is malformed")
    if report["schema_version"] != SCHEMA_VERSION or report["calibration_state"] not in {"calibrated", "observe_only"}:
        raise ValueError("calibration report has an invalid schema or state")
    if report["labeled_count"] < 0 or not isinstance(report["slo"], dict):
        raise ValueError("calibration report has invalid count or SLO")
    for key in ("false_positive_rate", "false_negative_rate"):
        rate = report[key]
        if rate is not None and (not _finite(rate) or not 0 <= float(rate) <= 1):
            raise ValueError(f"{key} must be null or in [0, 1]")
    calibration_hash = content_hash(report)
    params = {"calibration_hash": calibration_hash, "calibration_state": report["calibration_state"], "labeled_count": report["labeled_count"], "false_positive_rate": report["false_positive_rate"], "false_negative_rate": report["false_negative_rate"], "slo": canonical_json(report["slo"]), "reason": report["reason"], "report": canonical_json(report), "model_id": report["model_id"]}
    statement = """INSERT INTO fidelity_evaluator_calibrations (
        calibration_hash, calibration_state, labeled_count, false_positive_rate,
        false_negative_rate, slo, reason, report, model_id
    ) VALUES (
        :calibration_hash, :calibration_state, :labeled_count, :false_positive_rate,
        :false_negative_rate, CAST(:slo AS jsonb), :reason, CAST(:report AS jsonb), :model_id
    ) ON CONFLICT (calibration_hash) DO NOTHING"""
    # #1246: SQLAlchemy 2.x rejects bare SQL strings, so persistence must construct an
    # executable clause without making non-persistence labeling import SQLAlchemy.
    statement = _executable(statement)
    if db.in_transaction():
        result = db.execute(statement, params)
    else:
        with db.begin():
            result = db.execute(statement, params)
    return calibration_hash, bool(result.rowcount)


def _write_json(path: str | Path, value: Any) -> None:
    Path(path).write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _add_review(report_path: str, review_path: str) -> dict[str, Any]:
    report = json.loads(Path(report_path).read_text(encoding="utf-8"))
    review = json.loads(Path(review_path).read_text(encoding="utf-8"))
    hand = report.get("hand_verification")
    if not isinstance(hand, dict) or not isinstance(hand.get("pairs"), list) or not isinstance(review, dict):
        raise ValueError("report/review lacks a hand-verification sample")
    reviewed = review.get("reviewed")
    if not isinstance(reviewed, list):
        raise ValueError("reviewed must be a list")
    indices: set[int] = set()
    for item in reviewed:
        if not isinstance(item, dict) or type(item.get("index")) is not int or not 0 <= item["index"] < len(hand["pairs"]):
            raise ValueError("reviewed contains an invalid sample index")
        indices.add(item["index"])
    if indices != set(range(len(hand["pairs"]))):
        raise ValueError("reviewed indices do not cover the sample")
    hand["agreement_rate"] = review.get("agreement_rate")
    hand["reviewed"] = reviewed
    hand["disagreements"] = review.get("disagreements", [item for item in reviewed if item.get("agree") is False])
    _write_json(report_path, report)
    return report


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dump", action="append", default=[])
    parser.add_argument("--geometry-json")
    parser.add_argument("--database-url")
    parser.add_argument("--band-ticks", type=float, default=8.0)
    parser.add_argument("--fill-delta-tail-mult", type=float, default=4.0)
    parser.add_argument("--fill-delta-tail-min-matched", type=int, default=20)
    parser.add_argument("--leg-tolerance-ticks", type=float, default=2.0)
    # #1265: A/B runs must replicate the fill model that actually produced the dump.
    parser.add_argument("--gate-fill-model", choices=GATE_FILL_MODELS, default="min-abs")
    parser.add_argument("--pairs-jsonl")
    parser.add_argument("--no-embed-pairs", action="store_true")
    parser.add_argument("--report-json")
    parser.add_argument("--sample-for-review", type=int)
    parser.add_argument("--sample-seed", type=int, default=0)
    parser.add_argument("--apply-review")
    parser.add_argument("--persist-calibration", action="store_true")
    parser.add_argument("--model-id")
    parser.add_argument("--scorer-commit")
    parser.add_argument("--max-fp", type=float, default=0.05)
    parser.add_argument("--max-fn", type=float, default=0.10)
    parser.add_argument("--min-cohort-seats", type=int, default=3)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        if args.apply_review:
            if not args.report_json:
                raise ValueError("--apply-review requires --report-json")
            report = _add_review(args.report_json, args.apply_review)
            # #1246: persist the reviewed report so the receipt retains the required
            # hand-verification agreement rate rather than the pre-review null value.
            if args.persist_calibration:
                database_url = args.database_url or __import__("os").environ.get("DATABASE_URL", "")
                if not database_url:
                    raise ValueError("--persist-calibration requires --database-url or DATABASE_URL")
                engine = _engine(database_url)
                with engine.connect() as db:
                    persist_calibration(db, report)
            return 0
        if not args.dump:
            raise ValueError("no dump files supplied")
        pairs: list[dict[str, Any]] = []
        summaries: dict[int, dict[str, Any]] = {}
        for dump_path in args.dump:
            parsed_pairs, parsed_summaries = parse_dump(Path(dump_path).read_text(encoding="utf-8"))
            pairs.extend(parsed_pairs)
            summaries.update(parsed_summaries)
        if not pairs:
            raise ValueError("no PAIR records found; refusing to create an empty calibration")
        database_url = args.database_url or __import__("os").environ.get("DATABASE_URL", "")
        if args.geometry_json:
            geometry, geometry_source = load_geometry_json(args.geometry_json), "json"
        elif database_url:
            geometry, geometry_source = load_geometry_database(database_url, sorted({int(pair["seat"]) for pair in pairs})), "database"
        else:
            geometry, geometry_source = {}, "none"
            print("WARNING: no geometry source; all pairs will be UNCLASSIFIED/missing_geometry", file=sys.stderr)
        if not 0 <= args.max_fp <= 1 or not 0 <= args.max_fn <= 1 or args.min_cohort_seats <= 0:
            raise ValueError("SLO rates must be in [0, 1] and min cohort must be positive")
        model_id = args.model_id or "execution_verify@" + (args.scorer_commit or "unknown")
        report = analyze_pairs(pairs, geometry, summaries, geometry_source=geometry_source, band_ticks=args.band_ticks, tail_mult=args.fill_delta_tail_mult, tail_min_matched=args.fill_delta_tail_min_matched, leg_tolerance_ticks=args.leg_tolerance_ticks, max_fp=args.max_fp, max_fn=args.max_fn, min_cohort_seats=args.min_cohort_seats, model_id=model_id, gate_fill_model=args.gate_fill_model)
        labeled_pairs = report["pairs"]
        if args.sample_for_review is not None:
            if not 0 <= args.sample_for_review <= len(labeled_pairs):
                raise ValueError("sample size must be between 0 and labeled pair count")
            sampled = random.Random(args.sample_seed).sample(labeled_pairs, args.sample_for_review)
            report["hand_verification"] = {"sample_size": args.sample_for_review, "seed": args.sample_seed, "agreement_rate": None, "reviewed": [], "disagreements": [], "pairs": sampled}
        if args.pairs_jsonl:
            with Path(args.pairs_jsonl).open("w", encoding="utf-8") as handle:
                for record in labeled_pairs:
                    handle.write(json.dumps(record, sort_keys=True) + "\n")
        embed_pairs = not args.no_embed_pairs and not bool(args.pairs_jsonl)
        report["pairs_embedded"] = embed_pairs
        report["pairs_jsonl_path"] = args.pairs_jsonl
        if not embed_pairs:
            del report["pairs"]
        if args.persist_calibration:
            if not database_url:
                raise ValueError("--persist-calibration requires --database-url or DATABASE_URL")
            engine = _engine(database_url)
            with engine.connect() as db:
                persist_calibration(db, report)
        if args.report_json:
            _write_json(args.report_json, report)
        else:
            print(json.dumps(report, indent=2, sort_keys=True))
        return 0
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
