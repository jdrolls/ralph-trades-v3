#!/usr/bin/env python3.11
"""Fail-closed canary SLO verifier for #1097 slice 4.

Only explicit ``executor-canary-session/v1`` observations for designated
non-live seats count. Plumbing/pre-session/synthetic observations are retained
in metrics but can never contribute a fill, a green session, or a pass.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections import defaultdict
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Mapping


REPO_ROOT = Path(__file__).resolve().parents[1]
ENGINE_ROOT = REPO_ROOT / "engine"
SCRIPT_DIR = Path(__file__).resolve().parent
for search_path in (str(ENGINE_ROOT), str(SCRIPT_DIR)):
    if search_path not in sys.path:
        sys.path.insert(0, search_path)

from sqlalchemy import text  # noqa: E402

from canary_rollout_common import json_value, validate_commit, validate_feature_name  # noqa: E402


DEFAULT_THRESHOLDS: dict[str, Any] = {
    "min_distinct_sessions": 2,
    "min_observation_hours": 24.0,
    "min_real_fills_per_seat": 1,
    "min_fill_coverage": 1.0,
    "max_fill_coverage": 1.0,
    "max_new_fidelity_defects": 0,
    "required_detector_layer": "DB/fidelity",
}
ENV_THRESHOLD_NAMES = {
    "min_distinct_sessions": "CANARY_SLO_MIN_DISTINCT_SESSIONS",
    "min_observation_hours": "CANARY_SLO_MIN_OBSERVATION_HOURS",
    "min_real_fills_per_seat": "CANARY_SLO_MIN_REAL_FILLS_PER_SEAT",
    "min_fill_coverage": "CANARY_SLO_MIN_FILL_COVERAGE",
    "max_fill_coverage": "CANARY_SLO_MAX_FILL_COVERAGE",
    "max_new_fidelity_defects": "CANARY_SLO_MAX_NEW_FIDELITY_DEFECTS",
    "required_detector_layer": "CANARY_SLO_REQUIRED_DETECTOR_LAYER",
}
SYNTHETIC_CLASSIFICATIONS = frozenset(
    {"pre_session_test", "pre_market_plumbing", "plumbing", "synthetic", "test_fill", "copy_path_canary_mirror"}
)
KNOWN_FIDELITY_CATEGORIES = frozenset(
    {
        "F_COPY_TRADE_PNL_DIVERGENCE",
        "F_BUG_PHANTOM_TRADES",
        "F_BUG_DIRECTION_MISMATCH",
        "F_BUG_EXTRA_TRADES",
        "F_BUG_PHANTOM_DB_FILL",
        "F_BUG_RACE_FILL_MISS",
        "F_BUG_ACCOUNT_COLLISION",
        "I_SUPPRESSION_DIVERGENCE",
    }
)


def _as_utc(value: object) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _nonnegative_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value >= 0:
        return value
    return None


def resolve_thresholds(
    configured: object,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    values = dict(DEFAULT_THRESHOLDS)
    if configured is not None:
        if not isinstance(configured, dict):
            raise ValueError("slo_thresholds must be an object")
        values.update(configured)
    env = os.environ if environ is None else environ
    for key, env_name in ENV_THRESHOLD_NAMES.items():
        if env_name not in env:
            continue
        raw = env[env_name]
        if key == "required_detector_layer":
            values[key] = raw
        elif key in {"min_observation_hours", "min_fill_coverage", "max_fill_coverage"}:
            values[key] = float(raw)
        else:
            values[key] = int(raw)

    for key in (
        "min_distinct_sessions",
        "min_real_fills_per_seat",
        "max_new_fidelity_defects",
    ):
        value = values.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(f"{key} must be a non-negative integer")
    if values["min_distinct_sessions"] < 2:
        raise ValueError("min_distinct_sessions cannot weaken the two-green minimum")
    if values["min_real_fills_per_seat"] < 1:
        raise ValueError("min_real_fills_per_seat cannot count a zero-fill seat")
    if values["max_new_fidelity_defects"] != 0:
        raise ValueError("max_new_fidelity_defects cannot weaken the zero-defect gate")
    for key in ("min_observation_hours", "min_fill_coverage", "max_fill_coverage"):
        value = values.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
            raise ValueError(f"{key} must be a non-negative number")
        values[key] = float(value)
    if values["min_observation_hours"] < 24:
        raise ValueError("min_observation_hours cannot weaken the two-session window")
    if values["min_fill_coverage"] > values["max_fill_coverage"]:
        raise ValueError("fill coverage lower bound exceeds upper bound")
    layer = values.get("required_detector_layer")
    if not isinstance(layer, str) or not layer.strip():
        raise ValueError("required_detector_layer must be non-empty")
    values["required_detector_layer"] = layer.strip()
    return values


def _event_detail(event: Mapping[str, Any]) -> dict[str, Any] | None:
    detail = event.get("detail")
    if isinstance(detail, str):
        try:
            detail = json.loads(detail)
        except json.JSONDecodeError:
            return None
    return detail if isinstance(detail, dict) else None


def _observation_from_event(
    event: Mapping[str, Any],
    *,
    feature_name: str,
    target_commit: str,
    required_layer: str,
    seat_ids: set[int],
    window_start: datetime,
    window_end: datetime,
) -> tuple[str, dict[str, Any] | None]:
    detail = _event_detail(event)
    if detail is None or detail.get("action") != "canary_session_observation":
        return "unrelated", None
    if event.get("feature_name") != feature_name or event.get("phase") != "canary":
        return "invalid", None
    if detail.get("schema_version") != "executor-canary-session/v1":
        return "invalid", None
    if detail.get("target_commit") != target_commit:
        return "wrong_version", None
    # Bind observations to this rollout epoch, including same-commit restarts.
    # The producer reads feature flags with SELECT-only privileges; a concurrent
    # phase/target change must never make an old snapshot count in a new rollout.
    if _as_utc(detail.get("canary_started_at")) != window_start:
        return "invalid", None

    classification = str(detail.get("classification") or "").strip().lower()
    evidence_kind = str(detail.get("evidence_kind") or "").strip().lower()
    synthetic_count = _nonnegative_int(detail.get("synthetic_fill_count"))
    synthetic_count = synthetic_count if synthetic_count is not None else 0
    if (
        detail.get("synthetic") is True
        or classification in SYNTHETIC_CLASSIFICATIONS
        or evidence_kind in SYNTHETIC_CLASSIFICATIONS
    ):
        return "synthetic", {"synthetic_fill_count": synthetic_count}

    seat_id = event.get("live_strategy_id")
    if isinstance(seat_id, bool) or not isinstance(seat_id, int) or seat_id not in seat_ids:
        return "invalid", None
    if detail.get("feature_exercised") is not True:
        return "invalid", None
    if detail.get("detector_layer") != required_layer:
        return "wrong_layer", None
    session_date = detail.get("session_date")
    if not isinstance(session_date, str):
        return "invalid", None
    try:
        parsed_session_date = date.fromisoformat(session_date)
    except ValueError:
        return "invalid", None
    if (
        parsed_session_date.weekday() >= 5
        or parsed_session_date < window_start.date()
        or parsed_session_date > window_end.date()
    ):
        return "invalid", None
    observed_at = _as_utc(event.get("created_at"))
    if observed_at is not None and not (window_start <= observed_at <= window_end):
        return "invalid", None
    expected = _nonnegative_int(detail.get("expected_fills"))
    matched_real = _nonnegative_int(detail.get("matched_real_fills"))
    if expected is None or matched_real is None or expected == 0:
        return "invalid", None
    categories = detail.get("new_fidelity_categories", [])
    if not isinstance(categories, list) or any(not isinstance(item, str) for item in categories):
        return "invalid", None
    if any(item not in KNOWN_FIDELITY_CATEGORIES for item in categories):
        return "invalid", None
    return "real", {
        "session_date": session_date,
        "seat_id": seat_id,
        "expected_fills": expected,
        "matched_real_fills": matched_real,
        "synthetic_fill_count": synthetic_count,
        "new_fidelity_categories": sorted(set(categories)),
        "event_hash": event.get("event_hash"),
    }


def evaluate_slo(
    snapshot: Mapping[str, Any],
    *,
    thresholds: Mapping[str, Any] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Evaluate an already-loaded bounded snapshot without any side effects."""
    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    try:
        limits = resolve_thresholds(dict(thresholds or {}), environ={})
    except (TypeError, ValueError) as error:
        return {
            "result": "inconclusive",
            "window": {},
            "metrics": {},
            "canary_seats": [],
            "target_commit": None,
            "reasons": [f"invalid_slo_thresholds:{error}"],
        }

    feature = snapshot.get("feature")
    feature = feature if isinstance(feature, dict) else {}
    feature_name = feature.get("feature_name")
    target_commit = feature.get("target_commit")
    started_at = _as_utc(feature.get("canary_started_at") or feature.get("updated_at"))
    reasons: list[str] = []
    try:
        validate_feature_name(feature_name)
    except ValueError:
        reasons.append("invalid_or_missing_feature")
    try:
        validate_commit(target_commit, field="target_commit")
    except ValueError:
        reasons.append("invalid_or_missing_target_commit")
    if feature.get("phase") != "canary":
        reasons.append("feature_not_in_canary_phase")
    if started_at is None:
        reasons.append("missing_canary_start_time")
    elif started_at > now_utc:
        reasons.append("canary_start_time_is_in_the_future")

    raw_seats = snapshot.get("canary_seats")
    raw_seats = raw_seats if isinstance(raw_seats, list) else []
    seats: list[dict[str, Any]] = []
    seen_ids: set[int] = set()
    for row in raw_seats:
        if not isinstance(row, dict):
            reasons.append("malformed_canary_seat")
            continue
        seat_id = row.get("live_strategy_id", row.get("id"))
        if isinstance(seat_id, bool) or not isinstance(seat_id, int) or seat_id <= 0:
            reasons.append("malformed_canary_seat")
            continue
        if seat_id in seen_ids:
            reasons.append("duplicate_canary_seat")
            continue
        seen_ids.add(seat_id)
        role = row.get("role")
        revision = row.get("executor_revision")
        if role not in {"bench", "test"} or revision != "canary":
            reasons.append(f"unsafe_canary_seat:{seat_id}")
        seats.append(
            {
                "live_strategy_id": seat_id,
                "role": role,
                "executor_revision": revision,
            }
        )
    seats.sort(key=lambda item: item["live_strategy_id"])
    if not seats:
        reasons.append("no_canary_seats")

    window = {
        "start": started_at.isoformat() if started_at else None,
        "end": now_utc.isoformat(),
        "elapsed_hours": (
            round((now_utc - started_at).total_seconds() / 3600, 6)
            if started_at and started_at <= now_utc
            else None
        ),
        "required_min_hours": limits["min_observation_hours"],
        "required_distinct_sessions": limits["min_distinct_sessions"],
        "session_dates": [],
    }
    structural_reasons = list(dict.fromkeys(reasons))
    if structural_reasons:
        return {
            "result": "inconclusive",
            "window": window,
            "metrics": {"thresholds": limits},
            "canary_seats": seats,
            "target_commit": target_commit if isinstance(target_commit, str) else None,
            "reasons": structural_reasons,
        }

    seat_ids = {seat["live_strategy_id"] for seat in seats}
    event_status_counts: dict[str, int] = defaultdict(int)
    observations: list[dict[str, Any]] = []
    ignored_synthetic_fills = 0
    for event in snapshot.get("events", []) if isinstance(snapshot.get("events"), list) else []:
        if not isinstance(event, dict):
            event_status_counts["invalid"] += 1
            continue
        status, observation = _observation_from_event(
            event,
            feature_name=feature_name,
            target_commit=target_commit,
            required_layer=limits["required_detector_layer"],
            seat_ids=seat_ids,
            window_start=started_at,
            window_end=now_utc,
        )
        event_status_counts[status] += 1
        if status == "real" and observation is not None:
            observations.append(observation)
        elif status == "synthetic" and observation is not None:
            ignored_synthetic_fills += observation["synthetic_fill_count"]

    defects = []
    for defect in snapshot.get("defects", []) if isinstance(snapshot.get("defects"), list) else []:
        if not isinstance(defect, dict):
            continue
        category = defect.get("category")
        seat_id = defect.get("live_strategy_id")
        source = defect.get("source_versions")
        source = source if isinstance(source, dict) else {}
        if (
            isinstance(category, str)
            and category.startswith("F_")
            and seat_id in seat_ids
            and source.get("executor_git_sha") == target_commit
        ):
            defects.append(
                {
                    "bundle_hash": defect.get("bundle_hash"),
                    "category": category,
                    "live_strategy_id": seat_id,
                    "audit_date": str(defect.get("audit_date")),
                }
            )

    grouped: dict[str, dict[int, list[dict[str, Any]]]] = defaultdict(
        lambda: defaultdict(list)
    )
    for observation in observations:
        grouped[observation["session_date"]][observation["seat_id"]].append(observation)

    green_sessions: list[dict[str, Any]] = []
    unhealthy_sessions: list[dict[str, Any]] = []
    all_new_categories: set[str] = set()
    real_fills_by_seat = {seat_id: 0 for seat_id in sorted(seat_ids)}
    complete_session_dates: list[str] = []
    for session_date in sorted(grouped):
        by_seat = grouped[session_date]
        if set(by_seat) != seat_ids:
            continue
        complete_session_dates.append(session_date)
        expected = 0
        matched_real = 0
        session_real_by_seat = {seat_id: 0 for seat_id in sorted(seat_ids)}
        event_hashes: list[str] = []
        for seat_id in sorted(by_seat):
            for observation in by_seat[seat_id]:
                expected += observation["expected_fills"]
                matched_real += observation["matched_real_fills"]
                session_real_by_seat[seat_id] += observation["matched_real_fills"]
                real_fills_by_seat[seat_id] += observation["matched_real_fills"]
                all_new_categories.update(observation["new_fidelity_categories"])
                if isinstance(observation["event_hash"], str):
                    event_hashes.append(observation["event_hash"])
        coverage = matched_real / expected if expected else 0.0
        session = {
            "session_date": session_date,
            "detector_layer": limits["required_detector_layer"],
            "expected_fills": expected,
            "matched_real_fills": matched_real,
            "fill_coverage": round(coverage, 9),
            "seat_ids": sorted(seat_ids),
            "source_event_hashes": sorted(set(event_hashes)),
            "evidence_kind": "real_canary",
        }
        if (
            limits["min_fill_coverage"] <= coverage <= limits["max_fill_coverage"]
            and all(session_real_by_seat[seat_id] >= 1 for seat_id in seat_ids)
            and not any(category.startswith("F_") for category in all_new_categories)
        ):
            green_sessions.append(session)
        else:
            unhealthy_sessions.append(session)

    window["session_dates"] = complete_session_dates
    metrics = {
        "thresholds": limits,
        "valid_real_observations": len(observations),
        "event_status_counts": dict(sorted(event_status_counts.items())),
        "ignored_synthetic_fills": ignored_synthetic_fills,
        "complete_session_count": len(complete_session_dates),
        "green_session_count": len(green_sessions),
        "green_sessions": green_sessions,
        "unhealthy_sessions": unhealthy_sessions,
        "real_fills_by_seat": {str(key): value for key, value in real_fills_by_seat.items()},
        "new_fidelity_defect_count": len(defects),
        "new_fidelity_defects": defects,
        "event_reported_fidelity_categories": sorted(all_new_categories),
    }

    fail_reasons: list[str] = []
    if len(defects) > limits["max_new_fidelity_defects"]:
        fail_reasons.append("new_attributable_fidelity_defect")
    if any(category.startswith("F_") for category in all_new_categories):
        fail_reasons.append("canary_event_reported_fidelity_defect")
    if unhealthy_sessions:
        fail_reasons.append("canary_health_signal_out_of_bounds")
    if fail_reasons:
        return {
            "result": "fail",
            "window": window,
            "metrics": metrics,
            "canary_seats": seats,
            "target_commit": target_commit,
            "reasons": fail_reasons,
        }

    inconclusive_reasons: list[str] = []
    if event_status_counts.get("invalid", 0):
        inconclusive_reasons.append("malformed_canary_observation")
    if window["elapsed_hours"] is None or window["elapsed_hours"] < limits["min_observation_hours"]:
        inconclusive_reasons.append("minimum_observation_window_not_met")
    if len(green_sessions) < limits["min_distinct_sessions"]:
        inconclusive_reasons.append("insufficient_distinct_green_sessions")
    for seat_id, real_fills in real_fills_by_seat.items():
        if real_fills < limits["min_real_fills_per_seat"]:
            inconclusive_reasons.append(f"insufficient_real_fills_for_seat:{seat_id}")
    if inconclusive_reasons:
        return {
            "result": "inconclusive",
            "window": window,
            "metrics": metrics,
            "canary_seats": seats,
            "target_commit": target_commit,
            "reasons": inconclusive_reasons,
        }

    return {
        "result": "pass",
        "window": window,
        "metrics": metrics,
        "canary_seats": seats,
        "target_commit": target_commit,
        "reasons": [],
    }


def load_slo_snapshot(db: Any, feature_name: str) -> tuple[dict[str, Any], dict[str, Any]]:
    feature_name = validate_feature_name(feature_name)
    feature = db.execute(
        text("""
            SELECT feature_name, phase, target_commit, updated_at
            FROM executor_feature_flags
            WHERE feature_name = :feature_name
        """),
        {"feature_name": feature_name},
    ).mappings().one_or_none()
    config = db.execute(
        text("""
            SELECT slo_thresholds
            FROM canary_rollout_config
            WHERE id = 1
        """)
    ).mappings().one_or_none()
    if feature is None:
        return {"feature": {}, "canary_seats": [], "events": [], "defects": []}, (
            dict(config["slo_thresholds"]) if config else {}
        )

    seats = db.execute(
        text("""
            SELECT id AS live_strategy_id, role, executor_revision
            FROM live_strategies
            WHERE executor_revision = 'canary'
               OR id IN (
                 SELECT DISTINCT live_strategy_id
                 FROM executor_canary_events
                 WHERE feature_name = 'executor_revision_assignment'
                   AND created_at >= :canary_started_at
                   AND executor_revision = 'canary'
               )
            ORDER BY id
        """),
        {"canary_started_at": feature["updated_at"]},
    ).mappings().all()
    events = db.execute(
        text("""
            SELECT id, event_hash, feature_name, phase, live_strategy_id,
                   executor_revision, detail, created_at
            FROM executor_canary_events
            WHERE feature_name = :feature_name
              AND created_at >= :canary_started_at
            ORDER BY created_at, id
        """),
        {
            "feature_name": feature_name,
            "canary_started_at": feature["updated_at"],
        },
    ).mappings().all()
    seat_ids = [int(row["live_strategy_id"]) for row in seats]
    defects: list[Mapping[str, Any]] = []
    if seat_ids:
        defects = db.execute(
            text("""
                SELECT bundle_hash, category, live_strategy_id, audit_date, source_versions
                FROM execution_fidelity_evidence_bundles
                WHERE live_strategy_id = ANY(:seat_ids)
                  AND audit_date >= CAST(:canary_started_at AS date)
                  AND source_versions->>'executor_git_sha' = :target_commit
                ORDER BY audit_date, id
            """),
            {
                "seat_ids": seat_ids,
                "canary_started_at": feature["updated_at"],
                "target_commit": feature["target_commit"],
            },
        ).mappings().all()
    snapshot = {
        "feature": {
            "feature_name": feature["feature_name"],
            "phase": feature["phase"],
            "target_commit": feature["target_commit"],
            "canary_started_at": feature["updated_at"],
        },
        "canary_seats": [dict(row) for row in seats],
        "events": [dict(row) for row in events],
        "defects": [dict(row) for row in defects],
    }
    configured = dict(config["slo_thresholds"]) if config else {}
    return snapshot, configured


def verify_feature(
    db: Any,
    feature_name: str,
    *,
    now: datetime | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    try:
        snapshot, configured = load_slo_snapshot(db, feature_name)
        thresholds = resolve_thresholds(configured, environ=environ)
    except Exception as error:  # a missing table/query/config can never pass
        return {
            "result": "inconclusive",
            "window": {},
            "metrics": {},
            "canary_seats": [],
            "target_commit": None,
            "reasons": [f"evidence_load_failed:{error}"],
        }
    return evaluate_slo(snapshot, thresholds=thresholds, now=now)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Verify real canary-seat SLO evidence.")
    parser.add_argument("--feature", required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    from src.database.connection import get_db

    with get_db() as db:
        verdict = verify_feature(db, args.feature)
    print(json.dumps(json_value(verdict), sort_keys=True))
    return {"pass": 0, "fail": 2, "inconclusive": 3}[verdict["result"]]


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "DEFAULT_THRESHOLDS",
    "evaluate_slo",
    "load_slo_snapshot",
    "resolve_thresholds",
    "verify_feature",
]
