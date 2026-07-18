#!/usr/bin/env python3.11
"""Two-green, exact-version, exactly-one-fix-label closure gate.

The canonical PostMarketCheck ``closure_watch.jsonl`` remains the only closure
ledger. Pinned canary SLO greens are materialized into that ledger; legacy rows
without real-evidence, fingerprint, version, and detector-layer pins never count.
Post-close recurrence remains owned by ``post_market_audit_pipeline.sh``.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import subprocess
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Iterable


REPO_ROOT = Path(__file__).resolve().parents[1]
ENGINE_ROOT = REPO_ROOT / "engine"
SCRIPT_DIR = Path(__file__).resolve().parent
for search_path in (str(ENGINE_ROOT), str(SCRIPT_DIR)):
    if search_path not in sys.path:
        sys.path.insert(0, search_path)

from sqlalchemy import text  # noqa: E402

from canary_rollout_common import (  # noqa: E402
    canonical_json,
    insert_rollout_event,
    json_value,
    rollout_event_receipt,
    validate_commit,
    validate_feature_name,
)


BUNDLE_HASH_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
FINGERPRINT_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


def read_ledger(path: Path) -> tuple[list[dict[str, Any]], int]:
    if not path.exists():
        return [], 0
    rows: list[dict[str, Any]] = []
    malformed = 0
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            malformed += 1
            continue
        if isinstance(row, dict):
            rows.append(row)
        else:
            malformed += 1
    return rows, malformed


def _label_names(labels: object) -> list[str]:
    if not isinstance(labels, list):
        return []
    names = []
    for label in labels:
        if isinstance(label, str):
            names.append(label)
        elif isinstance(label, dict) and isinstance(label.get("name"), str):
            names.append(label["name"])
    return names


def evaluate_closure_gate(
    *,
    rows: Iterable[dict[str, Any]],
    issue_number: int,
    fingerprint: str,
    version: str,
    detector_layer: str,
    labels: object,
    upstream_approved: bool,
    malformed_rows: int = 0,
) -> dict[str, Any]:
    if isinstance(issue_number, bool) or issue_number <= 0:
        raise ValueError("issue_number must be positive")
    if FINGERPRINT_RE.fullmatch(fingerprint) is None:
        raise ValueError("fingerprint must be a sha256 content address")
    version = validate_commit(version, field="version")
    if not isinstance(detector_layer, str) or not detector_layer:
        raise ValueError("detector_layer must be non-empty")

    label_names = _label_names(labels)
    fix_labels = sorted(label for label in label_names if label.startswith("fix:"))
    matching_dates: set[str] = set()
    wrong_version_dates: set[str] = set()
    ignored_unpinned = 0
    for row in rows:
        if row.get("issue") != issue_number or row.get("action") != "closure_green":
            continue
        if row.get("fingerprint") != fingerprint or row.get("detector_layer") != detector_layer:
            if not row.get("fingerprint") or not row.get("version") or not row.get("detector_layer"):
                ignored_unpinned += 1
            continue
        session_date = row.get("date")
        if not isinstance(session_date, str):
            continue
        try:
            parsed_session_date = date.fromisoformat(session_date)
        except ValueError:
            continue
        if parsed_session_date.weekday() >= 5:
            continue
        if row.get("version") != version:
            wrong_version_dates.add(session_date)
            continue
        real_fill_count = row.get("real_fill_count")
        if (
            row.get("evidence_kind") != "real_canary"
            or row.get("synthetic") is not False
            or isinstance(real_fill_count, bool)
            or not isinstance(real_fill_count, int)
            or real_fill_count < 1
        ):
            continue
        matching_dates.add(session_date)

    reasons: list[str] = []
    if not upstream_approved:
        reasons.append("upstream_policy_slo_promotion_not_proven")
    if len(matching_dates) < 2:
        reasons.append("fewer_than_two_version_pinned_green_sessions")
    if wrong_version_dates:
        reasons.append("wrong_version_green_ignored")
    if len(fix_labels) == 0:
        reasons.append("missing_fix_label")
    elif len(fix_labels) > 1:
        reasons.append("multiple_fix_labels")
    return {
        "closeable": not reasons,
        "reasons": reasons,
        "fingerprint": fingerprint,
        "version": version,
        "green_sessions": sorted(matching_dates),
        "detector_layer": detector_layer,
        "fix_labels": fix_labels,
        "metrics": {
            "distinct_matching_green_sessions": len(matching_dates),
            "wrong_version_green_sessions": sorted(wrong_version_dates),
            "ignored_unpinned_legacy_rows": ignored_unpinned,
            "malformed_rows": malformed_rows,
        },
    }


def _append_pinned_rows(path: Path, new_rows: list[dict[str, Any]]) -> int:
    if not new_rows:
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    appended = 0
    with path.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        handle.seek(0)
        existing_keys = set()
        for line in handle:
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(row, dict):
                existing_keys.add(
                    (
                        row.get("issue"),
                        row.get("action"),
                        row.get("date"),
                        row.get("fingerprint"),
                        row.get("version"),
                        row.get("detector_layer"),
                    )
                )
        handle.seek(0, os.SEEK_END)
        for row in new_rows:
            key = (
                row.get("issue"),
                row.get("action"),
                row.get("date"),
                row.get("fingerprint"),
                row.get("version"),
                row.get("detector_layer"),
            )
            if key in existing_keys:
                continue
            handle.write(canonical_json(row) + "\n")
            existing_keys.add(key)
            appended += 1
        handle.flush()
        os.fsync(handle.fileno())
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    return appended


def sync_rollout_green_sessions(
    *,
    ledger_path: Path,
    issue_number: int,
    fingerprint: str,
    version: str,
    detector_layer: str,
    promotion: dict[str, Any],
) -> int:
    evidence = promotion.get("evidence")
    evidence = evidence if isinstance(evidence, dict) else {}
    verdict = evidence.get("slo_verdict")
    verdict = verdict if isinstance(verdict, dict) else {}
    metrics = verdict.get("metrics")
    metrics = metrics if isinstance(metrics, dict) else {}
    sessions = metrics.get("green_sessions")
    sessions = sessions if isinstance(sessions, list) else []
    created_at = promotion.get("created_at")
    if isinstance(created_at, datetime):
        cycle_at = created_at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    elif isinstance(created_at, str) and "T" in created_at:
        cycle_at = created_at
    else:
        cycle_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    rows = []
    for session in sessions:
        if not isinstance(session, dict):
            continue
        if session.get("detector_layer") != detector_layer:
            continue
        session_date = session.get("session_date")
        real_fill_count = session.get("matched_real_fills")
        if (
            not isinstance(session_date, str)
            or isinstance(real_fill_count, bool)
            or not isinstance(real_fill_count, int)
            or real_fill_count < 1
            or session.get("evidence_kind") != "real_canary"
        ):
            continue
        rows.append(
            {
                "date": session_date,
                "issue": issue_number,
                # Legacy PMC readers key closedAt to a closure cycle. A promotion
                # timestamp is valid ISO but cannot contaminate a later close cycle.
                "closedAt": cycle_at,
                "signature": f"CANARY|{promotion['feature_name']}|{fingerprint}",
                "action": "closure_green",
                "fingerprint": fingerprint,
                "version": version,
                "detector_layer": detector_layer,
                "evidence_kind": "real_canary",
                "synthetic": False,
                "real_fill_count": real_fill_count,
                "seat_ids": session.get("seat_ids", []),
                "source_event_hash": promotion.get("event_hash"),
            }
        )
    return _append_pinned_rows(ledger_path, rows)


def read_issue_labels(
    issue_number: int,
    *,
    repo: str,
    gh_bin: str = "gh",
) -> list[dict[str, Any]]:
    completed = subprocess.run(
        [gh_bin, "issue", "view", str(issue_number), "--repo", repo, "--json", "labels"],
        text=True,
        capture_output=True,
        check=False,
    )
    if completed.returncode != 0:
        raise RuntimeError(f"gh issue label read failed: {completed.stderr.strip()}")
    try:
        payload = json.loads(completed.stdout)
    except json.JSONDecodeError as error:
        raise RuntimeError("gh issue label read returned invalid JSON") from error
    labels = payload.get("labels") if isinstance(payload, dict) else None
    if not isinstance(labels, list):
        raise RuntimeError("gh issue label response omitted labels array")
    return labels


def close_issue(
    issue_number: int,
    *,
    repo: str,
    gh_bin: str = "gh",
) -> None:
    completed = subprocess.run(
        [
            gh_bin,
            "issue",
            "close",
            str(issue_number),
            "--repo",
            repo,
            "--comment",
            "Canary closure gate passed: two exact-version real green sessions and exactly one fix:* label.",
        ],
        text=True,
        capture_output=True,
        check=False,
    )
    if completed.returncode != 0:
        raise RuntimeError(f"gh issue close failed: {completed.stderr.strip()}")


def load_closure_context(
    db: Any,
    *,
    feature_name: str,
    bundle_hash: str,
    version: str,
    issue_number: int | None = None,
) -> dict[str, Any]:
    feature_name = validate_feature_name(feature_name)
    if BUNDLE_HASH_RE.fullmatch(bundle_hash) is None:
        raise ValueError("bundle_hash must be a sha256 content address")
    version = validate_commit(version, field="version")
    if issue_number is not None and (
        isinstance(issue_number, bool)
        or not isinstance(issue_number, int)
        or issue_number <= 0
    ):
        raise ValueError("issue_number must be positive when provided")
    config = db.execute(
        text("SELECT config_mode AS mode FROM lock_canary_rollout_config()")
    ).mappings().one_or_none()
    bundle = db.execute(
        text("""
            SELECT bundle_hash, execution_fingerprint
            FROM execution_fidelity_evidence_bundles
            WHERE bundle_hash = :bundle_hash
        """),
        {"bundle_hash": bundle_hash},
    ).mappings().one_or_none()
    promotion = db.execute(
        text("""
            SELECT event_hash, feature_name, target_commit, rollback_to_commit,
                   evidence, created_at
            FROM canary_rollout_events
            WHERE feature_name = :feature_name
              AND action = 'promote_stable'
              AND target_commit = :version
            ORDER BY created_at DESC, id DESC
            LIMIT 1
        """),
        {"feature_name": feature_name, "version": version},
    ).mappings().one_or_none()
    promotion_dict = dict(promotion) if promotion else {}
    latest_policy = db.execute(
        text("""
            SELECT decision_hash, decision, reasons, calibration_state
            FROM fidelity_policy_decisions
            WHERE bundle_hash = :bundle_hash
            ORDER BY decided_at DESC, id DESC
            LIMIT 1
        """),
        {"bundle_hash": bundle_hash},
    ).mappings().one_or_none()
    evidence = promotion_dict.get("evidence")
    evidence = evidence if isinstance(evidence, dict) else {}
    promotion_policy_hash = evidence.get("policy_decision_hash")
    promotion_policy = None
    if isinstance(promotion_policy_hash, str):
        promotion_policy = db.execute(
            text("""
                SELECT decision_hash, decision, reasons, calibration_state
                FROM fidelity_policy_decisions
                WHERE decision_hash = :decision_hash
                  AND bundle_hash = :bundle_hash
            """),
            {
                "decision_hash": promotion_policy_hash,
                "bundle_hash": bundle_hash,
            },
        ).mappings().one_or_none()
    verdict = evidence.get("slo_verdict")
    verdict = verdict if isinstance(verdict, dict) else {}
    issue_pinned = issue_number is None or evidence.get("issue_number") == issue_number
    upstream_approved = bool(
        bundle
        and promotion
        and latest_policy
        and latest_policy["decision"] == "approve"
        and latest_policy["calibration_state"] == "calibrated"
        and latest_policy["reasons"] == []
        and promotion_policy
        and promotion_policy["decision"] == "approve"
        and promotion_policy["calibration_state"] == "calibrated"
        and promotion_policy["reasons"] == []
        and evidence.get("originating_bundle_hash") == bundle_hash
        and evidence.get("policy_decision") == "approve"
        and verdict.get("result") == "pass"
        and promotion_dict.get("target_commit") == version
        and issue_pinned
    )
    return {
        "mode": config["mode"] if config and config["mode"] in {"observe", "bounded"} else "observe",
        "fingerprint": bundle["execution_fingerprint"] if bundle else None,
        "promotion": promotion_dict,
        "latest_policy_decision_hash": (
            latest_policy["decision_hash"] if latest_policy else None
        ),
        "upstream_approved": upstream_approved,
    }


def record_closure_gate_event(
    db: Any,
    *,
    feature_name: str,
    gate: dict[str, Any],
    context: dict[str, Any],
    issue_number: int,
) -> str:
    promotion = context["promotion"]
    if not promotion or not promotion.get("rollback_to_commit"):
        raise ValueError("cannot receipt closure decision without a pinned promotion")
    action = "closure_ready" if gate["closeable"] else "closure_blocked"
    receipt = rollout_event_receipt(
        feature_name=feature_name,
        action=action,
        from_phase="stable",
        to_phase="stable",
        target_commit=gate["version"],
        rollback_to_commit=promotion["rollback_to_commit"],
        evidence={
            "schema_version": "canary-closure-gate/v1",
            "issue_number": issue_number,
            "mode": context["mode"],
            "gate": gate,
            "promotion_event_hash": promotion.get("event_hash"),
        },
    )
    return insert_rollout_event(db, receipt)[0]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Gate remediation closure on pinned real evidence.")
    parser.add_argument("--feature", required=True)
    parser.add_argument("--originating-bundle-hash", required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--issue", required=True, type=int)
    parser.add_argument("--detector-layer", default="DB/fidelity")
    parser.add_argument("--repo", default="jdrolls/ralph-trades-v3")
    parser.add_argument(
        "--ledger",
        type=Path,
        default=Path(
            os.environ.get(
                "PMAUDIT_CLOSURE_WATCH_LEDGER",
                REPO_ROOT / "logs/post-market-audit/closure_watch.jsonl",
            )
        ),
    )
    parser.add_argument("--plan-only", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    from src.database.connection import get_db

    try:
        labels = read_issue_labels(args.issue, repo=args.repo)
    except Exception as error:
        result = {
            "closeable": False,
            "reasons": [f"issue_label_read_failed:{error}"],
            "fingerprint": None,
            "version": args.version,
            "green_sessions": [],
        }
        print(json.dumps(result, sort_keys=True))
        return 2

    with get_db() as db:
        context = load_closure_context(
            db,
            feature_name=args.feature,
            bundle_hash=args.originating_bundle_hash,
            version=args.version,
            issue_number=args.issue,
        )
        fingerprint = context.get("fingerprint")
        if not isinstance(fingerprint, str) or FINGERPRINT_RE.fullmatch(fingerprint) is None:
            result = {
                "closeable": False,
                "reasons": ["originating_fingerprint_not_found"],
                "fingerprint": fingerprint,
                "version": args.version,
                "green_sessions": [],
            }
            print(json.dumps(result, sort_keys=True))
            return 2
        if context["upstream_approved"]:
            sync_rollout_green_sessions(
                ledger_path=args.ledger,
                issue_number=args.issue,
                fingerprint=fingerprint,
                version=args.version,
                detector_layer=args.detector_layer,
                promotion=context["promotion"],
            )
        rows, malformed = read_ledger(args.ledger)
        gate = evaluate_closure_gate(
            rows=rows,
            issue_number=args.issue,
            fingerprint=fingerprint,
            version=args.version,
            detector_layer=args.detector_layer,
            labels=labels,
            upstream_approved=context["upstream_approved"],
            malformed_rows=malformed,
        )
        gate["mode"] = context["mode"]
        if context["promotion"].get("rollback_to_commit"):
            gate["event_hash"] = record_closure_gate_event(
                db,
                feature_name=args.feature,
                gate=gate,
                context=context,
                issue_number=args.issue,
            )
        else:
            gate["event_hash"] = None
        # Keep the config singleton locked through the external close request so
        # bounded mode cannot be disarmed between the final DB check and actuation.
        # Re-read labels at that boundary; a failed/malformed second read aborts.
        closed = False
        if gate["closeable"] and gate["mode"] == "bounded" and not args.plan_only:
            final_labels = read_issue_labels(args.issue, repo=args.repo)
            final_gate = evaluate_closure_gate(
                rows=rows,
                issue_number=args.issue,
                fingerprint=fingerprint,
                version=args.version,
                detector_layer=args.detector_layer,
                labels=final_labels,
                upstream_approved=context["upstream_approved"],
                malformed_rows=malformed,
            )
            if not final_gate["closeable"]:
                gate = final_gate
                gate["mode"] = context["mode"]
                gate["event_hash"] = record_closure_gate_event(
                    db,
                    feature_name=args.feature,
                    gate=gate,
                    context=context,
                    issue_number=args.issue,
                )
            else:
                close_issue(args.issue, repo=args.repo)
                closed = True
    gate["closed"] = closed
    if gate["mode"] != "bounded":
        gate["action_reason"] = "observe_mode_records_only"
    elif args.plan_only:
        gate["action_reason"] = "plan_only_requested"
    print(json.dumps(json_value(gate), sort_keys=True))
    return 0 if gate["closeable"] else 2


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "evaluate_closure_gate",
    "load_closure_context",
    "read_issue_labels",
    "read_ledger",
    "sync_rollout_green_sessions",
]
