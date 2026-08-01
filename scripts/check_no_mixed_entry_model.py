#!/usr/bin/env python3
"""Fail-closed structural guard for #1390 entry-model provenance."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Mapping, Sequence

ENGINE_ROOT = Path(__file__).resolve().parents[1] / "engine"
if str(ENGINE_ROOT) not in sys.path:
    sys.path.insert(0, str(ENGINE_ROOT))
from src.backtest.session_entry_model import (  # noqa: E402
    ENTRY_MODEL_CALENDAR_DAY,
    ENTRY_MODEL_TRADING_DAY,
)


def _row_get(row: Any, key: str, default: Any = None) -> Any:
    mapping = getattr(row, "_mapping", row)
    try:
        return mapping.get(key, default)
    except AttributeError:
        return getattr(row, key, default)


def _expected_model(verdict: Any) -> str:
    return ENTRY_MODEL_TRADING_DAY if verdict == "admitted" else ENTRY_MODEL_CALENDAR_DAY


def collect_violations(
    seats: Sequence[Any],
    winners: Sequence[Any],
    pending: List[Dict[str, str]] | None = None,
) -> List[Dict[str, str]]:
    """Return every stale-baseline or admission/model disagreement.

    Hard violations are returned. Rows that are merely AWAITING migration (an admitted
    pair still stamped calendar_day, whose stamp still truthfully describes its stored
    values) are appended to `pending` instead — they are reported and counted, but they
    are not a mixed baseline and must not fail the check.

    This deliberately accepts mapping-shaped rows so tests and operational callers share
    the identical invariant implementation.
    """
    violations: List[Dict[str, str]] = []
    if pending is None:
        pending = []
    for seat in seats:
        sid = str(_row_get(seat, "id", "<missing>"))
        session_model = _row_get(seat, "session_entry_model")
        evidence_model = _row_get(seat, "evidence_entry_model")
        verdict = _row_get(seat, "verdict")
        expected = _expected_model(verdict)
        if evidence_model is not None and evidence_model != session_model:
            violations.append({
                "class": "seat_evidence_baseline",
                "id": sid,
                "stored_model": str(evidence_model),
                "expected_model": str(session_model),
            })
        if session_model != expected:
            # OVER-CLAIM vs PENDING. A row stamped trading_day whose pair is NOT admitted
            # claims a model the pair does not run — a genuine mixed baseline, and the
            # shape a rollback (pair un-admitted) leaves behind. The mirror case — an
            # admitted pair still stamped calendar_day — is NOT a mixed baseline: the
            # stamp truthfully describes calendar-day values, so the row is merely
            # awaiting migrate_trading_day_entry_admissions.py. Counting that as a hard
            # violation would fire thousands of alerts for a correct intermediate state
            # and train the operator to ignore the checker.
            bucket = violations if session_model == ENTRY_MODEL_TRADING_DAY else pending
            bucket.append({
                "class": "seat_admission_model",
                "id": sid,
                "stored_model": str(session_model),
                "expected_model": expected,
            })
    for winner in winners:
        wid = str(_row_get(winner, "id", "<missing>"))
        stored = _row_get(winner, "metrics_entry_model")
        expected = _expected_model(_row_get(winner, "verdict"))
        if stored != expected:
            bucket = violations if stored == ENTRY_MODEL_TRADING_DAY else pending
            bucket.append({
                "class": "winner_metrics_baseline",
                "id": wid,
                "stored_model": str(stored),
                "expected_model": expected,
            })
    return violations


_SEAT_QUERY = """
SELECT ls.id, ls.session_entry_model, ls.evidence_entry_model, eligibility.verdict
  FROM live_strategies ls
  JOIN winners w ON w.id = ls.winner_id
  JOIN sim_accounts sa ON sa.id = ls.sim_account_id
  LEFT JOIN trading_day_entry_eligibility eligibility
    ON eligibility.instrument = upper(split_part(w.instrument_id, '.', 1))
   AND eligibility.strategy = w.strategy_type_id
-- The canonical enabled+active predicate, NOT role='live'. execution_verify scores every
-- enabled seat on an active sim account — bench-role seats included — so restricting this
-- guard to role='live' would leave the majority of scored seats unguarded (19 of 106).
 WHERE ls.is_enabled = TRUE AND sa.is_active = TRUE
 ORDER BY ls.id
"""
_WINNER_QUERY = """
SELECT w.id, w.metrics_entry_model, eligibility.verdict
  FROM winners w
  LEFT JOIN trading_day_entry_eligibility eligibility
    ON eligibility.instrument = upper(split_part(w.instrument_id, '.', 1))
   AND eligibility.strategy = w.strategy_type_id
 ORDER BY w.id
"""


def check_database(db: Any) -> Dict[str, Any]:
    """Run the read-only queries and return a machine-readable invariant verdict."""
    from sqlalchemy import text

    db.execute(text("SET TRANSACTION READ ONLY"))
    seats = db.execute(text(_SEAT_QUERY)).fetchall()
    winners = db.execute(text(_WINNER_QUERY)).fetchall()
    if not seats or not winners:
        empty = []
        if not seats:
            empty.append("seats")
        if not winners:
            empty.append("winners")
        return {
            "verdict": "error",
            "violations": [],
            "seat_count": len(seats),
            "winner_count": len(winners),
            "error": "input set empty — check the query, this is not a clean bill of health (%s)" % ", ".join(empty),
        }
    pending: List[Dict[str, str]] = []
    violations = collect_violations(seats, winners, pending)
    return {
        "verdict": "pass" if not violations else "fail",
        "violations": violations,
        # Rows awaiting migrate_trading_day_entry_admissions.py. Surfaced as a COUNT so a
        # pending migration is never invisible, without failing a state that is correct.
        "pending_migration": len(pending),
        "pending_sample": pending[:10],
        "seat_count": len(seats),
        "winner_count": len(winners),
    }


def send_alert(result: Mapping[str, Any]) -> None:
    """Alert through notify.sh, preserving its alert_fires audit chokepoint."""
    if result.get("verdict") == "pass":
        return
    message = "#1390 no-mixed-entry-model guard %s: %s" % (
        result.get("verdict"), result.get("error", "%d violation(s)" % len(result.get("violations", []))),
    )
    try:
        subprocess.run([
            "notify.sh", "--type", "entry_model_invariant", "--subject", "#1390 entry-model invariant",
            "--severity", "WARNING", "--source", "scripts/check_no_mixed_entry_model.py",
            "--message", message,
        ], check=False)
    except OSError as exc:
        print("WARN: entry-model invariant alert could not invoke notify.sh: %s" % exc, file=sys.stderr)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Check #1390 entry-model baseline invariants")
    parser.add_argument("--json", action="store_true", help="emit a machine-readable verdict")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    engine_root = Path(__file__).resolve().parents[1] / "engine"
    if str(engine_root) not in sys.path:
        sys.path.insert(0, str(engine_root))
    from src.database.connection import SyncSessionLocal

    db = SyncSessionLocal()
    try:
        result = check_database(db)
    except Exception as exc:
        result = {"verdict": "error", "violations": [], "error": "checker query failed: %s" % exc}
    finally:
        db.close()

    if result.get("pending_migration"):
        # A pending count is not a failure, but it must never be silent: it is the
        # operator's signal that migrate_trading_day_entry_admissions.py still owes work.
        print("ENTRY_MODEL_PENDING_MIGRATION rows=%d — admitted pairs not yet migrated; "
              "run scripts/migrate_trading_day_entry_admissions.py --apply" % result["pending_migration"])
        for item in result.get("pending_sample", []):
            print("PENDING class=%s id=%s stored_model=%s expected_model=%s" % (
                item["class"], item["id"], item["stored_model"], item["expected_model"]
            ))

    if result["verdict"] == "pass":
        print("ENTRY_MODEL_INVARIANT pass seats=%d winners=%d violations=0 pending=%d" % (
            result["seat_count"], result["winner_count"], result.get("pending_migration", 0)
        ))
    elif result["verdict"] == "error":
        print("ERROR: %s" % result["error"], file=sys.stderr)
    else:
        for item in result["violations"]:
            print("VIOLATION class=%s id=%s stored_model=%s expected_model=%s" % (
                item["class"], item["id"], item["stored_model"], item["expected_model"]
            ))
        print("ENTRY_MODEL_INVARIANT fail seats=%d winners=%d violations=%d" % (
            result["seat_count"], result["winner_count"], len(result["violations"])
        ))
    if args.json:
        print(json.dumps(result, sort_keys=True))
    if result["verdict"] != "pass":
        send_alert(result)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
