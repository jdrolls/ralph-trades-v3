"""Fail-closed canary SLO verdict tests for #1097 slice 4."""
from __future__ import annotations

import importlib.util
from datetime import datetime, timezone
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "canary_slo_verify.py"
SPEC = importlib.util.spec_from_file_location("canary_slo_verify_for_test", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
slo = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(slo)

COMMIT = "a" * 40


def observation(event_id: int, seat_id: int, session_date: str, **detail_overrides):
    detail = {
        "schema_version": "executor-canary-session/v1",
        "action": "canary_session_observation",
        "target_commit": COMMIT,
        "canary_started_at": "2026-07-15T12:00:00+00:00",
        "session_date": session_date,
        "detector_layer": "DB/fidelity",
        "feature_exercised": True,
        "expected_fills": 1,
        "matched_real_fills": 1,
        "synthetic_fill_count": 0,
        "new_fidelity_categories": [],
        "classification": "matched_order",
        "evidence_kind": "real_canary",
        **detail_overrides,
    }
    return {
        "id": event_id,
        "event_hash": f"sha256:{event_id:064x}",
        "feature_name": "fixed_path",
        "phase": "canary",
        "live_strategy_id": seat_id,
        "executor_revision": "canary",
        "created_at": f"{session_date}T14:00:00+00:00",
        "detail": detail,
    }


def snapshot(events, defects=None):
    return {
        "feature": {
            "feature_name": "fixed_path",
            "phase": "canary",
            "target_commit": COMMIT,
            "canary_started_at": "2026-07-15T12:00:00+00:00",
        },
        "canary_seats": [
            {"live_strategy_id": 11, "role": "bench", "executor_revision": "canary"},
            {"live_strategy_id": 12, "role": "test", "executor_revision": "canary"},
        ],
        "events": events,
        "defects": defects or [],
    }


def two_clean_sessions():
    return [
        observation(1, 11, "2026-07-16"),
        observation(2, 12, "2026-07-16"),
        observation(3, 11, "2026-07-17"),
        observation(4, 12, "2026-07-17"),
    ]


def test_pass_requires_clean_sufficient_two_session_window():
    verdict = slo.evaluate_slo(
        snapshot(two_clean_sessions()),
        now=datetime(2026, 7, 17, 15, 0, tzinfo=timezone.utc),
    )

    assert verdict["result"] == "pass"
    assert verdict["window"]["session_dates"] == ["2026-07-16", "2026-07-17"]
    assert verdict["metrics"]["green_session_count"] == 2
    assert verdict["metrics"]["real_fills_by_seat"] == {"11": 2, "12": 2}


def test_new_exact_version_canary_seat_fidelity_defect_fails():
    defect = {
        "bundle_hash": "sha256:" + "b" * 64,
        "category": "F_BUG_EXTRA_TRADES",
        "live_strategy_id": 11,
        "audit_date": "2026-07-17",
        "source_versions": {"executor_git_sha": COMMIT},
    }
    verdict = slo.evaluate_slo(
        snapshot(two_clean_sessions(), [defect]),
        now=datetime(2026, 7, 17, 15, 0, tzinfo=timezone.utc),
    )

    assert verdict["result"] == "fail"
    assert verdict["reasons"] == ["new_attributable_fidelity_defect"]
    assert verdict["metrics"]["new_fidelity_defect_count"] == 1


def test_insufficient_window_is_inconclusive_and_never_a_pass():
    events = [observation(1, 11, "2026-07-16"), observation(2, 12, "2026-07-16")]
    verdict = slo.evaluate_slo(
        snapshot(events),
        now=datetime(2026, 7, 16, 13, 0, tzinfo=timezone.utc),
    )

    assert verdict["result"] == "inconclusive"
    assert "insufficient_distinct_green_sessions" in verdict["reasons"]


def test_copy_path_canary_mirror_is_synthetic():
    assert "copy_path_canary_mirror" in slo.SYNTHETIC_CLASSIFICATIONS


def test_synthetic_and_pre_session_plumbing_fills_do_not_count():
    events = [observation(1, 11, "2026-07-16"), observation(2, 12, "2026-07-16")]
    events.extend(
        [
            observation(
                3,
                11,
                "2026-07-17",
                synthetic=True,
                classification="pre_session_test",
                matched_real_fills=50,
                synthetic_fill_count=50,
            ),
            observation(
                4,
                12,
                "2026-07-17",
                synthetic=True,
                classification="pre_market_plumbing",
                matched_real_fills=50,
                synthetic_fill_count=50,
            ),
        ]
    )
    verdict = slo.evaluate_slo(
        snapshot(events),
        now=datetime(2026, 7, 17, 15, 0, tzinfo=timezone.utc),
    )

    assert verdict["result"] == "inconclusive"
    assert verdict["metrics"]["green_session_count"] == 1
    assert verdict["metrics"]["ignored_synthetic_fills"] == 100
    assert verdict["metrics"]["real_fills_by_seat"] == {"11": 1, "12": 1}


def test_threshold_overrides_cannot_weaken_two_green_minimum():
    verdict = slo.evaluate_slo(
        snapshot(two_clean_sessions()),
        thresholds={"min_distinct_sessions": 1},
        now=datetime(2026, 7, 17, 15, 0, tzinfo=timezone.utc),
    )
    assert verdict["result"] == "inconclusive"
    assert verdict["reasons"][0].startswith("invalid_slo_thresholds:")


def test_weekend_out_of_window_and_unknown_category_rows_are_inconclusive():
    events = two_clean_sessions()
    events[0] = observation(1, 11, "2026-07-11")  # before canary and Saturday
    events[1] = observation(2, 12, "2026-07-11")
    events[2] = observation(3, 11, "2026-07-17", new_fidelity_categories=["UNKNOWN"])
    verdict = slo.evaluate_slo(
        snapshot(events),
        now=datetime(2026, 7, 17, 15, 0, tzinfo=timezone.utc),
    )
    assert verdict["result"] == "inconclusive"
    assert "malformed_canary_observation" in verdict["reasons"]


def test_thresholds_cannot_allow_even_one_new_fidelity_defect():
    verdict = slo.evaluate_slo(
        snapshot(two_clean_sessions()),
        thresholds={"max_new_fidelity_defects": 1},
        now=datetime(2026, 7, 17, 15, 0, tzinfo=timezone.utc),
    )
    assert verdict["result"] == "inconclusive"
    assert verdict["reasons"][0].startswith("invalid_slo_thresholds:")


def test_same_commit_different_rollout_epoch_cannot_reuse_observation():
    events=two_clean_sessions()
    events[0]['detail']['canary_started_at']='2026-07-14T12:00:00+00:00'
    result=slo.evaluate_slo(snapshot(events), now=datetime(2026,7,18,18,tzinfo=timezone.utc))
    assert result['result']=='inconclusive'
    assert 'malformed_canary_observation' in result['reasons']
