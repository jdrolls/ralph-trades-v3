#!/usr/bin/env python3.11
"""Observe-first #1097 canary phase controller with exact-version rollback."""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any


REPO_ROOT = Path(__file__).resolve().parents[1]
ENGINE_ROOT = REPO_ROOT / "engine"
SCRIPT_DIR = Path(__file__).resolve().parent
for search_path in (str(ENGINE_ROOT), str(SCRIPT_DIR)):
    if search_path not in sys.path:
        sys.path.insert(0, search_path)

from sqlalchemy import text  # noqa: E402

from canary_rollout_common import (  # noqa: E402
    executor_event_receipt,
    insert_executor_event,
    insert_rollout_event,
    json_value,
    rollout_event_receipt,
    validate_affected_path,
    validate_commit,
    validate_feature_name,
)
from canary_slo_verify import verify_feature  # noqa: E402


BUNDLE_HASH_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


def rollback_manifest(
    *,
    target_commit: str,
    rollback_to_commit: str,
    affected_path: str,
) -> dict[str, Any]:
    target_commit = validate_commit(target_commit, field="target_commit")
    rollback_to_commit = validate_commit(
        rollback_to_commit, field="rollback_to_commit"
    )
    affected_path = validate_affected_path(affected_path)
    checkout = (
        f"git -C ~/live/ralph-trades-v3 checkout --detach {rollback_to_commit}"
    )
    restart = "sudo -n /usr/bin/systemctl restart ralph-live"
    return {
        "schema_version": "canary-rollback-manifest/v1",
        "captured_before_action": True,
        "target_commit": target_commit,
        "rollback_to_commit": rollback_to_commit,
        "affected_path": affected_path,
        "operator_mediated": True,
        "commands": [
            {
                "argv": [
                    "git",
                    "-C",
                    "~/live/ralph-trades-v3",
                    "checkout",
                    "--detach",
                    rollback_to_commit,
                ],
                "display": checkout,
            },
            {
                "argv": [
                    "sudo",
                    "-n",
                    "/usr/bin/systemctl",
                    "restart",
                    "ralph-live",
                ],
                "display": restart,
            },
        ],
    }


def _load_locked_state(db: Any, feature_name: str) -> tuple[dict[str, Any], dict[str, Any]]:
    config_row = db.execute(
        text("""
            SELECT 1 AS id, config_mode AS mode,
                   action_cap AS max_actions_per_run,
                   thresholds AS slo_thresholds
            FROM lock_canary_rollout_config()
        """)
    ).mappings().one_or_none()
    feature_row = db.execute(
        text("""
            SELECT feature_name, phase, target_commit, updated_at, updated_by
            FROM executor_feature_flags
            WHERE feature_name = :feature_name
        """),
        {"feature_name": feature_name},
    ).mappings().one_or_none()
    config = dict(config_row) if config_row else {
        "id": None,
        "mode": "observe",
        "max_actions_per_run": 0,
        "slo_thresholds": {},
    }
    return config, dict(feature_row) if feature_row else {}


def _latest_policy_decision(db: Any, bundle_hash: str) -> dict[str, Any]:
    row = db.execute(
        text("""
            SELECT decision_hash, bundle_hash, decision, reasons,
                   calibration_state, evidence, decided_at
            FROM fidelity_policy_decisions
            WHERE bundle_hash = :bundle_hash
            ORDER BY decided_at DESC, id DESC
            LIMIT 1
        """),
        {"bundle_hash": bundle_hash},
    ).mappings().one_or_none()
    return dict(row) if row else {}


def _canary_seats_from_verdict(verdict: dict[str, Any]) -> list[dict[str, Any]]:
    seats = verdict.get("canary_seats")
    if not isinstance(seats, list):
        return []
    normalized = []
    for seat in seats:
        if not isinstance(seat, dict):
            continue
        normalized.append(
            {
                "live_strategy_id": seat.get("live_strategy_id"),
                "role": seat.get("role"),
                "executor_revision": seat.get("executor_revision"),
            }
        )
    return normalized


def control_rollout(
    db: Any,
    *,
    feature_name: str,
    slo_verdict: dict[str, Any],
    originating_bundle_hash: str,
    rollback_to_commit: str,
    issue_number: int,
    affected_path: str,
    updated_by: str,
) -> dict[str, Any]:
    """Plan or apply at most one guarded phase mutation in the caller transaction."""
    feature_name = validate_feature_name(feature_name)
    rollback_to_commit = validate_commit(
        rollback_to_commit, field="rollback_to_commit"
    )
    affected_path = validate_affected_path(affected_path)
    if BUNDLE_HASH_RE.fullmatch(originating_bundle_hash) is None:
        raise ValueError("originating_bundle_hash must be a sha256 content address")
    if isinstance(issue_number, bool) or not isinstance(issue_number, int) or issue_number <= 0:
        raise ValueError("issue_number must be a positive integer")
    if not isinstance(updated_by, str) or not updated_by.strip():
        raise ValueError("updated_by must be non-empty")
    if not isinstance(slo_verdict, dict):
        raise ValueError("slo_verdict must be an object")

    config, feature = _load_locked_state(db, feature_name)
    mode = config.get("mode") if config.get("mode") in {"observe", "bounded"} else "observe"
    max_actions = config.get("max_actions_per_run")
    if isinstance(max_actions, bool) or not isinstance(max_actions, int) or max_actions < 0:
        max_actions = 0
    target_commit = feature.get("target_commit")
    target_commit = validate_commit(target_commit, field="target_commit")
    from_phase = feature.get("phase")
    manifest = rollback_manifest(
        target_commit=target_commit,
        rollback_to_commit=rollback_to_commit,
        affected_path=affected_path,
    )
    policy = _latest_policy_decision(db, originating_bundle_hash)
    policy_approved = bool(
        policy.get("decision") == "approve"
        and policy.get("calibration_state") == "calibrated"
        and policy.get("reasons") == []
    )
    verdict_result = slo_verdict.get("result")
    seats = _canary_seats_from_verdict(slo_verdict)
    unsafe_seats = [
        seat for seat in seats
        if seat.get("role") not in {"bench", "test"}
        or seat.get("executor_revision") != "canary"
    ]
    reasons: list[str] = []
    if mode != "bounded":
        reasons.append("rollout_mode_observe")
    if not policy_approved:
        reasons.append("slice2_policy_not_approved")
    if max_actions < 1:
        reasons.append("bounded_mutation_cap_exhausted")
    if slo_verdict.get("target_commit") != target_commit:
        reasons.append("slo_target_commit_mismatch")
    if unsafe_seats:
        reasons.append("unsafe_canary_seat_in_verdict")
    if not seats:
        reasons.append("no_canary_seats_in_verdict")
    if verdict_result not in {"pass", "fail", "inconclusive"}:
        reasons.append("unknown_slo_result")

    base_evidence = {
        "schema_version": "canary-rollout-controller/v1",
        "issue_number": issue_number,
        "originating_bundle_hash": originating_bundle_hash,
        "policy_decision": policy.get("decision", "missing"),
        "policy_decision_hash": policy.get("decision_hash"),
        "mode": mode,
        "max_actions_per_run": max_actions,
        "affected_path": affected_path,
        "updated_by": updated_by,
        "rollback_manifest": manifest,
        "slo_verdict": json_value(slo_verdict),
    }
    event_hashes: list[str] = []
    slo_event_hash: str | None = None
    if verdict_result in {"pass", "fail"}:
        slo_action = "slo_pass" if verdict_result == "pass" else "slo_fail"
        slo_receipt = rollout_event_receipt(
            feature_name=feature_name,
            action=slo_action,
            from_phase=from_phase if from_phase in {"disabled", "canary", "stable"} else None,
            to_phase=from_phase if from_phase in {"disabled", "canary", "stable"} else None,
            target_commit=target_commit,
            rollback_to_commit=rollback_to_commit,
            evidence={**base_evidence, "planned_reasons": reasons},
        )
        slo_event_hash = insert_rollout_event(db, slo_receipt)[0]
        event_hashes.append(slo_event_hash)

    result = {
        "feature_name": feature_name,
        "mode": mode,
        "slo_result": verdict_result,
        "from_phase": from_phase,
        "to_phase": from_phase,
        "target_commit": target_commit,
        "rollback_to_commit": rollback_to_commit,
        "rollback_manifest": manifest,
        "issue_number": issue_number,
        "acted": False,
        "mutation_count": 0,
        "event_hashes": event_hashes,
        "reasons": list(dict.fromkeys(reasons)),
    }

    # Idempotent repeats remain write-free even in bounded mode.
    if verdict_result == "pass" and from_phase == "stable":
        result.update({"to_phase": "stable", "reasons": ["already_promoted_stable"]})
        return result
    if verdict_result == "fail" and from_phase == "disabled":
        result.update({"to_phase": "disabled", "reasons": ["already_rolled_back_disabled"]})
        return result

    if verdict_result == "inconclusive":
        result["reasons"] = list(dict.fromkeys(result["reasons"] + ["slo_not_affirmative"]))
        return result
    if mode != "bounded" or not policy_approved or max_actions < 1 or unsafe_seats or not seats:
        return result
    if slo_verdict.get("target_commit") != target_commit:
        return result
    if from_phase != "canary":
        result["reasons"] = list(dict.fromkeys(result["reasons"] + ["feature_not_in_canary_phase"]))
        return result

    # This canary receipt is inserted before the row-scoped phase UPDATE. The
    # ordered immutable event ids are the canary-first proof used by deploy verify.
    executor_slo = executor_event_receipt(
        feature_name=feature_name,
        phase="canary",
        live_strategy_id=None,
        executor_revision="canary",
        detail={
            "schema_version": "executor-canary-rollout-event/v1",
            "action": "slo_pass" if verdict_result == "pass" else "slo_fail",
            "target_commit": target_commit,
            "originating_bundle_hash": originating_bundle_hash,
            "canary_seats": seats,
            "slo_verdict": json_value(slo_verdict),
        },
    )
    event_hashes.append(insert_executor_event(db, executor_slo)[0])

    if verdict_result == "pass":
        updated = db.execute(
            text("""
                SELECT * FROM apply_canary_feature_transition(
                  :feature_name, :target_commit, 'canary', 'stable',
                  :bundle_hash, :slo_event_hash, :updated_by
                )
            """),
            {
                "feature_name": feature_name,
                "target_commit": target_commit,
                "bundle_hash": originating_bundle_hash,
                "slo_event_hash": slo_event_hash,
                "updated_by": updated_by,
            },
        ).mappings().one_or_none()
        if updated is None:
            raise RuntimeError("guarded canary-to-stable UPDATE changed no row")
        promotion = rollout_event_receipt(
            feature_name=feature_name,
            action="promote_stable",
            from_phase="canary",
            to_phase="stable",
            target_commit=target_commit,
            rollback_to_commit=rollback_to_commit,
            evidence=base_evidence,
        )
        event_hashes.append(insert_rollout_event(db, promotion)[0])
        executor_promotion = executor_event_receipt(
            feature_name=feature_name,
            phase="stable",
            live_strategy_id=None,
            executor_revision="stable",
            detail={
                "schema_version": "executor-canary-rollout-event/v1",
                "action": "promote_stable",
                "target_commit": target_commit,
                "canary_first_event_hash": executor_slo["event_hash"],
                "canary_seats": seats,
            },
        )
        event_hashes.append(insert_executor_event(db, executor_promotion)[0])
        result.update(
            {
                "acted": True,
                "mutation_count": 1,
                "to_phase": "stable",
                "event_hashes": event_hashes,
                "reasons": [],
            }
        )
        return result

    # Record the exact rollback manifest before disabling the feature. The
    # checkout/restart commands remain operator-mediated; phase=disabled is the
    # immediate 60-second router kill switch.
    rollback = rollout_event_receipt(
        feature_name=feature_name,
        action="rollback",
        from_phase="canary",
        to_phase="disabled",
        target_commit=target_commit,
        rollback_to_commit=rollback_to_commit,
        evidence=base_evidence,
    )
    event_hashes.append(insert_rollout_event(db, rollback)[0])
    updated = db.execute(
        text("""
            SELECT * FROM apply_canary_feature_transition(
              :feature_name, :target_commit, 'canary', 'disabled',
              :bundle_hash, :slo_event_hash, :updated_by
            )
        """),
        {
            "feature_name": feature_name,
            "target_commit": target_commit,
            "bundle_hash": originating_bundle_hash,
            "slo_event_hash": slo_event_hash,
            "updated_by": updated_by,
        },
    ).mappings().one_or_none()
    if updated is None:
        raise RuntimeError("guarded canary-to-disabled UPDATE changed no row")
    executor_rollback = executor_event_receipt(
        feature_name=feature_name,
        phase="disabled",
        live_strategy_id=None,
        executor_revision="stable",
        detail={
            "schema_version": "executor-canary-rollout-event/v1",
            "action": "rollback",
            "target_commit": target_commit,
            "rollback_to_commit": rollback_to_commit,
            "canary_first_event_hash": executor_slo["event_hash"],
            "issue_number": issue_number,
        },
    )
    event_hashes.append(insert_executor_event(db, executor_rollback)[0])
    result.update(
        {
            "acted": True,
            "mutation_count": 1,
            "to_phase": "disabled",
            "event_hashes": event_hashes,
            "reasons": [],
            "issue_attachment": {
                "issue_number": issue_number,
                "kind": "rollback_evidence",
                "evidence": base_evidence,
            },
        }
    )
    return result


def attach_rollback_evidence(
    attachment: dict[str, Any],
    *,
    repo: str,
    gh_bin: str = "gh",
) -> None:
    issue_number = attachment["issue_number"]
    body = (
        "## Canary rollback evidence\n\n"
        "The canary SLO failed. The feature was disabled; the exact code rollback "
        "manifest remains operator-mediated. This issue remains open.\n\n"
        "```json\n"
        + json.dumps(json_value(attachment["evidence"]), sort_keys=True, indent=2)
        + "\n```\n"
    )
    path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", prefix="canary-rollback-", suffix=".md", delete=False
        ) as handle:
            handle.write(body)
            path = handle.name
        completed = subprocess.run(
            [gh_bin, "issue", "comment", str(issue_number), "--repo", repo, "--body-file", path],
            text=True,
            capture_output=True,
            check=False,
        )
        if completed.returncode != 0:
            raise RuntimeError(f"GitHub rollback evidence attachment failed: {completed.stderr.strip()}")
    finally:
        if path:
            try:
                os.unlink(path)
            except OSError:
                pass


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Act on a fail-closed canary SLO verdict.")
    parser.add_argument("--feature", required=True)
    parser.add_argument("--originating-bundle-hash", required=True)
    parser.add_argument("--issue", required=True, type=int)
    parser.add_argument("--affected-path", required=True)
    parser.add_argument("--repo", default="jdrolls/ralph-trades-v3")
    parser.add_argument("--updated-by", default=os.environ.get("USER") or "unknown-operator")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    from canary_deploy_verify import resolve_prior_commit  # local import avoids a cycle
    from src.database.connection import get_db

    with get_db() as db:
        slo_verdict = verify_feature(db, args.feature)
        # The exact prior artifact to roll back TO is the commit deployed BEFORE
        # this fix (target_commit^), never the running/fix commit that just failed
        # canary. Resolved from the feature's own pinned target_commit.
        rollback_to_commit = resolve_prior_commit(slo_verdict.get("target_commit", ""))
        result = control_rollout(
            db,
            feature_name=args.feature,
            slo_verdict=slo_verdict,
            originating_bundle_hash=args.originating_bundle_hash,
            rollback_to_commit=rollback_to_commit,
            issue_number=args.issue,
            affected_path=args.affected_path,
            updated_by=args.updated_by,
        )
    if result.get("issue_attachment"):
        attach_rollback_evidence(result["issue_attachment"], repo=args.repo)
    print(json.dumps(json_value(result), sort_keys=True))
    if result["mode"] == "observe" or result.get("acted"):
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "attach_rollback_evidence",
    "control_rollout",
    "rollback_manifest",
]
