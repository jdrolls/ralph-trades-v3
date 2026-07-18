#!/usr/bin/env python3.11
"""Verify the exact running executor artifact and canary-first rollout order."""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable


REPO_ROOT = Path(__file__).resolve().parents[1]
ENGINE_ROOT = REPO_ROOT / "engine"
SCRIPT_DIR = Path(__file__).resolve().parent
for search_path in (str(ENGINE_ROOT), str(SCRIPT_DIR)):
    if search_path not in sys.path:
        sys.path.insert(0, search_path)

from sqlalchemy import text  # noqa: E402

from canary_rollout_common import (  # noqa: E402
    json_value,
    validate_affected_path,
    validate_commit,
    validate_feature_name,
)


HOST_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
REPO_DIR_RE = re.compile(r"^~?/[A-Za-z0-9_./-]+$")
SSH_OPTIONS = (
    "-o", "BatchMode=yes",
    "-o", "ConnectTimeout=10",
    "-o", "ServerAliveInterval=5",
    "-o", "ServerAliveCountMax=2",
)


def _parse_marker(value: str) -> dict[str, str]:
    marker: dict[str, str] = {}
    for line in value.splitlines():
        if "=" not in line:
            continue
        key, item = line.split("=", 1)
        if key in {"artifact_sha", "checkout_sha", "main_pid", "activation"}:
            marker[key] = item.strip()
    return marker


def _ssh_command(
    host: str,
    remote_args: list[str],
    *,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> str:
    if HOST_RE.fullmatch(host) is None:
        raise ValueError("host contains unsupported characters")
    completed = runner(
        ["ssh", *SSH_OPTIONS, host, *remote_args],
        text=True,
        capture_output=True,
        check=False,
    )
    if completed.returncode != 0:
        raise RuntimeError(
            f"remote probe failed ({' '.join(remote_args[:3])}): {completed.stderr.strip()}"
        )
    return completed.stdout.strip()


def collect_runtime_state(
    *,
    expected_commit: str,
    affected_path: str,
    host: str = "ralph-live",
    repo_dir: str = "~/live/ralph-trades-v3",
    service: str = "ralph-live",
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> dict[str, Any]:
    expected_commit = validate_commit(expected_commit, field="expected_commit")
    affected_path = validate_affected_path(affected_path)
    if REPO_DIR_RE.fullmatch(repo_dir) is None:
        raise ValueError("repo_dir contains unsupported characters")
    if service != "ralph-live":
        raise ValueError("only the ralph-live process-bound artifact is supported")

    marker_text = _ssh_command(
        host, ["cat", f"/tmp/{service}-artifact-state"], runner=runner
    )
    marker = _parse_marker(marker_text)
    active_state = _ssh_command(
        host,
        ["sudo", "-n", "/usr/bin/systemctl", "show", service, "-p", "ActiveState", "--value"],
        runner=runner,
    )
    current_pid = _ssh_command(
        host,
        ["sudo", "-n", "/usr/bin/systemctl", "show", service, "-p", "MainPID", "--value"],
        runner=runner,
    )
    checkout_sha = _ssh_command(
        host, ["git", "-C", repo_dir, "rev-parse", "HEAD"], runner=runner
    )
    expected_blob = _ssh_command(
        host,
        ["git", "-C", repo_dir, "rev-parse", f"{expected_commit}:{affected_path}"],
        runner=runner,
    )
    current_blob = _ssh_command(
        host,
        ["git", "-C", repo_dir, "hash-object", f"{repo_dir}/{affected_path}"],
        runner=runner,
    )
    return {
        "service": service,
        "service_active": active_state == "active",
        "artifact_sha": marker.get("artifact_sha"),
        "marker_checkout_sha": marker.get("checkout_sha"),
        "checkout_sha": checkout_sha,
        "marker_main_pid": marker.get("main_pid"),
        "current_main_pid": current_pid,
        "activation": marker.get("activation"),
        "path_present": bool(current_blob),
        "expected_path_blob": expected_blob,
        "running_path_blob": current_blob,
        "path_blob_matches": bool(expected_blob) and expected_blob == current_blob,
    }


def probe_running_commit(
    *,
    host: str = "ralph-live",
    service: str = "ralph-live",
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> str:
    """Return only a process-bound artifact SHA; checkout/ActiveState alone fail."""
    marker_text = _ssh_command(
        host, ["cat", f"/tmp/{service}-artifact-state"], runner=runner
    )
    marker = _parse_marker(marker_text)
    active_state = _ssh_command(
        host,
        ["sudo", "-n", "/usr/bin/systemctl", "show", service, "-p", "ActiveState", "--value"],
        runner=runner,
    )
    current_pid = _ssh_command(
        host,
        ["sudo", "-n", "/usr/bin/systemctl", "show", service, "-p", "MainPID", "--value"],
        runner=runner,
    )
    artifact = marker.get("artifact_sha")
    if (
        active_state != "active"
        or marker.get("activation") != "restart"
        or not marker.get("main_pid")
        or marker.get("main_pid") != current_pid
        or marker.get("checkout_sha") != artifact
    ):
        raise RuntimeError("running executor lacks a current process-bound restart receipt")
    return validate_commit(artifact, field="running artifact_sha")


def resolve_prior_commit(
    target_commit: str,
    *,
    host: str = "ralph-live",
    repo_dir: str = "~/live/ralph-trades-v3",
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> str:
    """Return the exact known-good commit to roll back TO — the parent of the fix.

    The rollback target is the executor state deployed BEFORE the canary fix, not
    the running/fix commit (which is exactly what just failed canary). This repo
    squash-merges, so ``target_commit^`` is the pre-fix ``main``. Resolved against
    the deploy target's repo so the emitted ``git checkout`` manifest references a
    commit that actually exists there. Fails closed if the parent cannot be
    resolved or would equal the fix commit.
    """
    target_commit = validate_commit(target_commit, field="target_commit")
    if REPO_DIR_RE.fullmatch(repo_dir) is None:
        raise ValueError("repo_dir contains unsupported characters")
    prior = _ssh_command(
        host,
        ["git", "-C", repo_dir, "rev-parse", "--verify", "--quiet", f"{target_commit}^"],
        runner=runner,
    ).strip()
    prior = validate_commit(prior, field="rollback_to_commit")
    if prior == target_commit:
        raise RuntimeError("rollback target must differ from the fix commit")
    return prior


def _detail(event: dict[str, Any]) -> dict[str, Any]:
    value = event.get("detail")
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return {}
    return value if isinstance(value, dict) else {}


def evaluate_deploy(
    *,
    feature_name: str,
    expected_commit: str,
    affected_path: str,
    runtime_state: dict[str, Any],
    canary_events: list[dict[str, Any]],
) -> dict[str, Any]:
    feature_name = validate_feature_name(feature_name)
    expected_commit = validate_commit(expected_commit, field="expected_commit")
    affected_path = validate_affected_path(affected_path)
    checks: list[dict[str, Any]] = []

    def check(check_id: str, ok: bool, evidence: dict[str, Any]) -> None:
        checks.append({"id": check_id, "ok": bool(ok), "blocking": True, "evidence": evidence})

    artifact_ok = runtime_state.get("artifact_sha") == expected_commit
    check(
        "running_service_exact_commit",
        artifact_ok,
        {
            "expected_commit": expected_commit,
            "artifact_sha": runtime_state.get("artifact_sha"),
            "activation": runtime_state.get("activation"),
        },
    )
    pid_ok = (
        runtime_state.get("service_active") is True
        and runtime_state.get("activation") == "restart"
        and bool(runtime_state.get("marker_main_pid"))
        and runtime_state.get("marker_main_pid") == runtime_state.get("current_main_pid")
    )
    check(
        "running_service_process_bound",
        pid_ok,
        {
            "service_active": runtime_state.get("service_active"),
            "marker_main_pid": runtime_state.get("marker_main_pid"),
            "current_main_pid": runtime_state.get("current_main_pid"),
        },
    )
    checkout_ok = runtime_state.get("checkout_sha") == expected_commit
    check(
        "deployed_checkout_exact_commit",
        checkout_ok,
        {
            "expected_commit": expected_commit,
            "checkout_sha": runtime_state.get("checkout_sha"),
        },
    )
    marker_checkout_ok = runtime_state.get("marker_checkout_sha") == expected_commit
    check(
        "process_bound_marker_checkout_exact_commit",
        marker_checkout_ok,
        {
            "expected_commit": expected_commit,
            "marker_checkout_sha": runtime_state.get("marker_checkout_sha"),
        },
    )
    path_ok = (
        runtime_state.get("path_present") is True
        and runtime_state.get("path_blob_matches") is True
        and bool(runtime_state.get("expected_path_blob"))
    )
    check(
        "repaired_path_present_at_expected_commit",
        path_ok,
        {
            "affected_path": affected_path,
            "expected_blob": runtime_state.get("expected_path_blob"),
            "running_blob": runtime_state.get("running_path_blob"),
        },
    )

    canary_receipt = None
    promotion_receipt = None
    for event in sorted(canary_events, key=lambda item: (item.get("id", 0), str(item.get("created_at", "")))):
        if event.get("feature_name") != feature_name:
            continue
        detail = _detail(event)
        if detail.get("target_commit") != expected_commit:
            continue
        if (
            event.get("phase") == "canary"
            and detail.get("action") == "slo_pass"
            and isinstance(detail.get("slo_verdict"), dict)
            and detail["slo_verdict"].get("result") == "pass"
        ):
            seats = detail.get("canary_seats")
            seats = seats if isinstance(seats, list) else []
            if seats and all(
                isinstance(seat, dict)
                and seat.get("role") in {"bench", "test"}
                and seat.get("executor_revision") == "canary"
                for seat in seats
            ):
                canary_receipt = event
        elif event.get("phase") == "stable" and detail.get("action") == "promote_stable":
            promotion_receipt = event

    order_ok = False
    if canary_receipt and promotion_receipt:
        canary_id = canary_receipt.get("id")
        promotion_id = promotion_receipt.get("id")
        promotion_detail = _detail(promotion_receipt)
        order_ok = (
            isinstance(canary_id, int)
            and isinstance(promotion_id, int)
            and canary_id < promotion_id
            and promotion_detail.get("canary_first_event_hash")
            == canary_receipt.get("event_hash")
        )
    check(
        "canary_seats_ran_feature_first",
        order_ok,
        {
            "canary_event_hash": canary_receipt.get("event_hash") if canary_receipt else None,
            "canary_event_id": canary_receipt.get("id") if canary_receipt else None,
            "promotion_event_hash": promotion_receipt.get("event_hash") if promotion_receipt else None,
            "promotion_event_id": promotion_receipt.get("id") if promotion_receipt else None,
        },
    )
    reasons = [check_row["id"] for check_row in checks if not check_row["ok"]]
    return {
        "result": "pass" if not reasons else "fail",
        "feature_name": feature_name,
        "expected_commit": expected_commit,
        "affected_path": affected_path,
        "checks": checks,
        "reasons": reasons,
    }


def load_canary_events(db: Any, feature_name: str) -> list[dict[str, Any]]:
    rows = db.execute(
        text("""
            SELECT id, event_hash, feature_name, phase, live_strategy_id,
                   executor_revision, detail, created_at
            FROM executor_canary_events
            WHERE feature_name = :feature_name
            ORDER BY id
        """),
        {"feature_name": feature_name},
    ).mappings().all()
    return [dict(row) for row in rows]


def verify_deploy(
    db: Any,
    *,
    feature_name: str,
    expected_commit: str,
    affected_path: str,
    host: str = "ralph-live",
    repo_dir: str = "~/live/ralph-trades-v3",
) -> dict[str, Any]:
    try:
        state = collect_runtime_state(
            expected_commit=expected_commit,
            affected_path=affected_path,
            host=host,
            repo_dir=repo_dir,
        )
        events = load_canary_events(db, feature_name)
        return evaluate_deploy(
            feature_name=feature_name,
            expected_commit=expected_commit,
            affected_path=affected_path,
            runtime_state=state,
            canary_events=events,
        )
    except Exception as error:
        return {
            "result": "fail",
            "feature_name": feature_name,
            "expected_commit": expected_commit,
            "affected_path": affected_path,
            "checks": [],
            "reasons": [f"deploy_evidence_load_failed:{error}"],
        }


def verify_latest_deploy(
    *,
    host: str = "ralph-live",
    repo_dir: str = "~/live/ralph-trades-v3",
) -> dict[str, Any]:
    try:
        from src.database.connection import get_db

        with get_db() as db:
            row = db.execute(
                text("""
                    SELECT event_hash, feature_name, target_commit,
                           rollback_to_commit, evidence, created_at
                    FROM canary_rollout_events
                    WHERE action = 'promote_stable'
                    ORDER BY created_at DESC, id DESC
                    LIMIT 1
                """)
            ).mappings().one_or_none()
            if row is None:
                return {
                    "result": "not_applicable",
                    "feature_name": None,
                    "expected_commit": None,
                    "affected_path": None,
                    "checks": [],
                    "reasons": ["no_promoted_canary_rollout"],
                }
            evidence = row["evidence"] if isinstance(row["evidence"], dict) else {}
            affected_path = evidence.get("affected_path")
            return verify_deploy(
                db,
                feature_name=row["feature_name"],
                expected_commit=row["target_commit"],
                affected_path=affected_path,
                host=host,
                repo_dir=repo_dir,
            )
    except Exception as error:
        return {
            "result": "fail",
            "feature_name": None,
            "expected_commit": None,
            "affected_path": None,
            "checks": [],
            "reasons": [f"latest_deploy_evidence_load_failed:{error}"],
        }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Verify exact commit plus canary-first deployment.")
    parser.add_argument("--latest", action="store_true")
    parser.add_argument("--feature")
    parser.add_argument("--expected-commit")
    parser.add_argument("--affected-path")
    parser.add_argument("--host", default=os.environ.get("RALPH_LIVE_HOST", "ralph-live"))
    parser.add_argument("--repo-dir", default="~/live/ralph-trades-v3")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.latest:
        verdict = verify_latest_deploy(host=args.host, repo_dir=args.repo_dir)
    else:
        if not args.feature or not args.expected_commit or not args.affected_path:
            raise SystemExit("--feature, --expected-commit, and --affected-path are required")
        from src.database.connection import get_db

        with get_db() as db:
            verdict = verify_deploy(
                db,
                feature_name=args.feature,
                expected_commit=args.expected_commit,
                affected_path=args.affected_path,
                host=args.host,
                repo_dir=args.repo_dir,
            )
    print(json.dumps(json_value(verdict), sort_keys=True))
    return 0 if verdict["result"] in {"pass", "not_applicable"} else 2


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "collect_runtime_state",
    "evaluate_deploy",
    "load_canary_events",
    "probe_running_commit",
    "verify_deploy",
    "verify_latest_deploy",
]
