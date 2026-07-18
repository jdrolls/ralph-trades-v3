#!/usr/bin/env python3
"""Safely designate one non-live SimRalph seat for executor canary routing.

Every write is row-scoped, parent-row locked, open-position guarded, and paired
with an append-only ``executor_canary_events`` receipt in the same transaction.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import uuid
from pathlib import Path
from typing import Any, Optional


REPO_ROOT = Path(__file__).resolve().parents[1]
ENGINE_ROOT = REPO_ROOT / "engine"
if str(ENGINE_ROOT) not in sys.path:
    sys.path.insert(0, str(ENGINE_ROOT))

from sqlalchemy import text  # noqa: E402

from src.database.connection import get_db  # noqa: E402


class SafetyRefusal(RuntimeError):
    """A requested seat transition failed a deterministic safety boundary."""

    def __init__(self, plan: dict[str, Any]):
        super().__init__(str(plan.get("reason") or "canary seat transition refused"))
        self.plan = plan


def _seat_plan(db: Any, *, action: str, live_strategy_id: int) -> dict[str, Any]:
    target_revision = "canary" if action == "designate" else "stable"
    base = {
        "action": action,
        "live_strategy_id": live_strategy_id,
        "target_revision": target_revision,
        "allowed": False,
        "would_change": False,
    }
    if live_strategy_id <= 0:
        return {**base, "reason": "live_strategy_id must be a positive integer"}

    # FOR UPDATE serializes this decision with role/revision writes and blocks a
    # concurrent FK-backed live_positions insert until this transaction ends.
    row = db.execute(
        text("""
            SELECT ls.id, ls.role, ls.executor_revision,
                   EXISTS (
                     SELECT 1 FROM live_positions lp
                     WHERE lp.live_strategy_id = ls.id
                       AND lp.closed_at IS NULL
                   ) AS has_open_position
            FROM live_strategies ls
            WHERE ls.id = :live_strategy_id
            FOR UPDATE OF ls
        """),
        {"live_strategy_id": live_strategy_id},
    ).mappings().one_or_none()

    if row is None:
        return {**base, "reason": "live_strategies row not found"}

    current_revision = row["executor_revision"]
    plan = {
        **base,
        "role": row["role"],
        "current_revision": current_revision,
        "has_open_position": bool(row["has_open_position"]),
        "would_change": current_revision != target_revision,
    }
    if row["role"] == "live":
        return {
            **plan,
            "reason": "refusing role='live' seat: real-money seats are permanently outside the canary cohort",
        }
    if row["role"] not in ("bench", "test"):
        return {**plan, "reason": f"refusing unknown seat role {row['role']!r}"}
    if current_revision not in ("stable", "canary"):
        return {
            **plan,
            "reason": f"refusing unknown executor_revision {current_revision!r}",
        }
    if row["has_open_position"]:
        return {
            **plan,
            "reason": "refusing seat with an open live_positions row (gotcha #83)",
        }

    return {
        **plan,
        "allowed": True,
        "reason": "already in requested revision" if not plan["would_change"] else "safe row-scoped transition",
    }


def _event_payload(
    plan: dict[str, Any],
    *,
    updated_by: str,
) -> tuple[str, dict[str, Any]]:
    detail = {
        "schema_version": "executor-canary-seat-event/v1",
        "action": plan["action"],
        "live_strategy_id": plan["live_strategy_id"],
        "role": plan["role"],
        "previous_executor_revision": plan["current_revision"],
        "executor_revision": plan["target_revision"],
        "updated_by": updated_by,
        # The nonce makes a later legitimate canary->stable->canary cycle a new
        # immutable receipt while the hash still pins the exact detail body.
        "receipt_nonce": str(uuid.uuid4()),
    }
    encoded = json.dumps(detail, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return f"sha256:{hashlib.sha256(encoded).hexdigest()}", detail


def change_seat(
    *,
    action: str,
    live_strategy_id: int,
    dry_run: bool,
    updated_by: str,
) -> dict[str, Any]:
    """Plan and, unless dry-run/no-op, atomically apply one seat transition."""
    if action not in ("designate", "undesignate"):
        raise ValueError(f"unknown action: {action}")

    with get_db() as db:
        plan = _seat_plan(
            db,
            action=action,
            live_strategy_id=live_strategy_id,
        )
        plan["dry_run"] = dry_run
        if not plan["allowed"]:
            raise SafetyRefusal(plan)
        if dry_run or not plan["would_change"]:
            return plan

        updated = db.execute(
            text("""
                UPDATE live_strategies
                   SET executor_revision = :target_revision,
                       updated_at = now()
                 WHERE id = :live_strategy_id
                   AND role <> 'live'
                   AND role IN ('bench', 'test')
                   AND executor_revision = :current_revision
                   AND NOT EXISTS (
                     SELECT 1 FROM live_positions lp
                     WHERE lp.live_strategy_id = live_strategies.id
                       AND lp.closed_at IS NULL
                   )
                RETURNING id, role, executor_revision
            """),
            {
                "target_revision": plan["target_revision"],
                "live_strategy_id": live_strategy_id,
                "current_revision": plan["current_revision"],
            },
        ).mappings().one_or_none()
        if updated is None:
            raise RuntimeError(
                "guarded single-row UPDATE changed no row; transaction rolled back"
            )

        event_hash, detail = _event_payload(plan, updated_by=updated_by)
        db.execute(
            text("""
                INSERT INTO executor_canary_events (
                  event_hash, feature_name, phase, live_strategy_id,
                  executor_revision, detail
                ) VALUES (
                  :event_hash, 'executor_revision_assignment', :phase,
                  :live_strategy_id, :executor_revision, CAST(:detail AS jsonb)
                )
            """),
            {
                "event_hash": event_hash,
                "phase": plan["target_revision"],
                "live_strategy_id": live_strategy_id,
                "executor_revision": plan["target_revision"],
                "detail": json.dumps(detail, sort_keys=True),
            },
        )
        plan["event_hash"] = event_hash
        return plan


def list_canary_seats() -> list[dict[str, Any]]:
    with get_db() as db:
        rows = db.execute(
            text("""
                SELECT ls.id AS live_strategy_id, ls.role, ls.executor_revision,
                       COALESCE(sa.broker_account_name, sa.name) AS account_name,
                       EXISTS (
                         SELECT 1 FROM live_positions lp
                         WHERE lp.live_strategy_id = ls.id
                           AND lp.closed_at IS NULL
                       ) AS has_open_position
                FROM live_strategies ls
                JOIN sim_accounts sa ON sa.id = ls.sim_account_id
                WHERE ls.executor_revision = 'canary'
                ORDER BY ls.id
            """)
        ).mappings().all()
        return [dict(row) for row in rows]


def _print_plan(plan: dict[str, Any], *, json_output: bool) -> None:
    if json_output:
        print(json.dumps(plan, sort_keys=True, default=str))
        return
    status = "DRY-RUN" if plan.get("dry_run") else "APPLY"
    print(
        f"{status}: action={plan['action']} live_strategy_id={plan['live_strategy_id']} "
        f"role={plan.get('role', 'unknown')} {plan.get('current_revision', 'unknown')}"
        f"->{plan['target_revision']} allowed={plan['allowed']} "
        f"would_change={plan['would_change']} reason={plan['reason']}"
    )
    if plan.get("event_hash"):
        print(f"receipt={plan['event_hash']}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Designate or undesignate one non-live executor canary seat."
    )
    sub = parser.add_subparsers(dest="command", required=True)
    for command in ("designate", "undesignate"):
        change = sub.add_parser(command)
        change.add_argument("--live-strategy-id", type=int, required=True)
        change.add_argument("--dry-run", action="store_true")
        change.add_argument("--json", dest="json_output", action="store_true")
        change.add_argument(
            "--updated-by",
            default=os.environ.get("USER") or "unknown-operator",
        )
    listing = sub.add_parser("list")
    listing.add_argument("--json", dest="json_output", action="store_true")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "list":
        rows = list_canary_seats()
        if args.json_output:
            print(json.dumps(rows, sort_keys=True, default=str))
        elif not rows:
            print("No executor canary seats.")
        else:
            for row in rows:
                print(
                    f"live_strategy_id={row['live_strategy_id']} role={row['role']} "
                    f"account={row['account_name']} open_position={row['has_open_position']}"
                )
        return 0

    try:
        plan = change_seat(
            action=args.command,
            live_strategy_id=args.live_strategy_id,
            dry_run=args.dry_run,
            updated_by=args.updated_by,
        )
    except SafetyRefusal as exc:
        _print_plan(exc.plan, json_output=args.json_output)
        return 2
    except Exception as exc:  # noqa: BLE001 - concise operator-facing failure
        if args.json_output:
            print(json.dumps({"allowed": False, "error": str(exc)}, sort_keys=True))
        else:
            print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    _print_plan(plan, json_output=args.json_output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
