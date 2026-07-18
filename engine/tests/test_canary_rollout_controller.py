"""Transactional/gating tests for the #1097 canary rollout controller."""
from __future__ import annotations

import importlib.util
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "canary_rollout_controller.py"
SPEC = importlib.util.spec_from_file_location("canary_rollout_controller_for_test", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
controller = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(controller)

TARGET = "a" * 40
PRIOR = "b" * 40
BUNDLE = "sha256:" + "c" * 64


class Result:
    def __init__(self, *, one=None, rowcount=0):
        self.one = one
        self.rowcount = rowcount

    def mappings(self):
        return self

    def one_or_none(self):
        return self.one


class DB:
    def __init__(self, *, mode="observe", phase="canary", policy="approve", cap=1):
        self.mode = mode
        self.phase = phase
        self.policy = policy
        self.cap = cap
        self.sql = []
        self.rollout_events = []
        self.executor_events = []
        self.updates = []

    def execute(self, statement, params=None):
        sql = " ".join(str(statement).split())
        params = dict(params or {})
        self.sql.append(sql)
        if "FROM lock_canary_rollout_config()" in sql:
            return Result(one={
                "id": 1,
                "mode": self.mode,
                "max_actions_per_run": self.cap,
                "slo_thresholds": {},
            })
        if "FROM executor_feature_flags" in sql:
            return Result(one={
                "feature_name": "fixed_path",
                "phase": self.phase,
                "target_commit": TARGET,
                "updated_at": "2026-07-15T12:00:00Z",
                "updated_by": "fixture",
            })
        if "FROM fidelity_policy_decisions" in sql:
            if self.policy is None:
                return Result(one=None)
            return Result(one={
                "decision_hash": "sha256:" + "d" * 64,
                "bundle_hash": BUNDLE,
                "decision": self.policy,
                "reasons": [],
                "calibration_state": "calibrated",
                "evidence": {},
                "decided_at": "2026-07-15T11:00:00Z",
            })
        if sql.startswith("INSERT INTO canary_rollout_events"):
            self.rollout_events.append(params)
            return Result(rowcount=1)
        if sql.startswith("INSERT INTO executor_canary_events"):
            self.executor_events.append(params)
            return Result(rowcount=1)
        if sql.startswith("SELECT * FROM apply_canary_feature_transition"):
            assert params["feature_name"] == "fixed_path"
            assert params["bundle_hash"] == BUNDLE
            assert params["slo_event_hash"].startswith("sha256:")
            new_phase = "stable" if "'canary', 'stable'" in sql else "disabled"
            self.updates.append((self.phase, new_phase))
            self.phase = new_phase
            return Result(one={"feature_name": "fixed_path", "phase": new_phase, "target_commit": TARGET})
        raise AssertionError(f"unexpected SQL: {sql}")


def verdict(result="pass", *, role="bench"):
    return {
        "result": result,
        "target_commit": TARGET,
        "window": {"session_dates": ["2026-07-16", "2026-07-17"]},
        "metrics": {"green_sessions": []},
        "canary_seats": [
            {"live_strategy_id": 11, "role": role, "executor_revision": "canary"}
        ],
        "reasons": [],
    }


def run(db, slo_verdict):
    return controller.control_rollout(
        db,
        feature_name="fixed_path",
        slo_verdict=slo_verdict,
        originating_bundle_hash=BUNDLE,
        rollback_to_commit=PRIOR,
        issue_number=1097,
        affected_path="engine/src/live/executor.py",
        updated_by="pytest",
    )


def test_observe_mode_records_plan_but_never_mutates_feature_phase():
    db = DB(mode="observe")
    result = run(db, verdict("pass"))

    assert result["acted"] is False
    assert result["mutation_count"] == 0
    assert db.phase == "canary"
    assert db.updates == []
    assert db.rollout_events, "observe mode retains an immutable SLO receipt"
    assert db.executor_events == []


def test_bounded_mode_promotes_only_with_recorded_slice2_approval():
    approved = DB(mode="bounded", policy="approve")
    result = run(approved, verdict("pass"))
    assert result["acted"] is True
    assert result["to_phase"] == "stable"
    assert result["mutation_count"] == 1
    assert approved.updates == [("canary", "stable")]
    assert [event["phase"] for event in approved.executor_events] == ["canary", "stable"]

    blocked = DB(mode="bounded", policy="block")
    blocked_result = run(blocked, verdict("pass"))
    assert blocked_result["acted"] is False
    assert "slice2_policy_not_approved" in blocked_result["reasons"]
    assert blocked.updates == []


def test_fail_disables_feature_records_exact_prior_and_never_closes_issue():
    db = DB(mode="bounded", policy="approve")
    result = run(db, verdict("fail"))

    assert result["acted"] is True
    assert result["to_phase"] == "disabled"
    assert result["rollback_to_commit"] == PRIOR
    assert result["rollback_manifest"]["captured_before_action"] is True
    assert PRIOR in result["rollback_manifest"]["commands"][0]["display"]
    assert result["issue_attachment"]["issue_number"] == 1097
    assert "close" not in result["issue_attachment"]["kind"]
    assert db.updates == [("canary", "disabled")]
    rollback_events = [event for event in db.rollout_events if event["action"] == "rollback"]
    assert len(rollback_events) == 1
    assert rollback_events[0]["rollback_to_commit"] == PRIOR


def test_never_acts_on_role_live_canary_evidence():
    db = DB(mode="bounded", policy="approve")
    result = run(db, verdict("pass", role="live"))
    assert result["acted"] is False
    assert "unsafe_canary_seat_in_verdict" in result["reasons"]
    assert db.updates == []
    assert all("UPDATE live_strategies" not in sql for sql in db.sql)


def test_mutation_cap_zero_blocks_and_one_action_never_exceeds_cap():
    capped = DB(mode="bounded", policy="approve", cap=0)
    result = run(capped, verdict("pass"))
    assert result["acted"] is False
    assert result["mutation_count"] == 0
    assert capped.updates == []

    one = DB(mode="bounded", policy="approve", cap=1)
    result = run(one, verdict("pass"))
    assert result["mutation_count"] == 1
    assert len(one.updates) == 1


def test_repeated_terminal_transition_is_idempotent_and_write_free():
    stable = DB(mode="bounded", phase="stable", policy="approve")
    result = run(stable, verdict("pass"))
    assert result["acted"] is False
    assert result["reasons"] == ["already_promoted_stable"]
    assert stable.updates == []

    disabled = DB(mode="bounded", phase="disabled", policy="approve")
    result = run(disabled, verdict("fail"))
    assert result["acted"] is False
    assert result["reasons"] == ["already_rolled_back_disabled"]
    assert disabled.updates == []
