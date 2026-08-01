#!/usr/bin/env python3
"""Apply the #1390 trading-day entry model only to admitted pairs."""

from __future__ import annotations

import argparse
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Sequence

ENGINE_ROOT = Path(__file__).resolve().parents[1] / "engine"
if str(ENGINE_ROOT) not in sys.path:
    sys.path.insert(0, str(ENGINE_ROOT))

from src.backtest.session_entry_model import ENTRY_MODEL_TRADING_DAY  # noqa: E402


ADMITTED_PAIRS_QUERY = """
SELECT instrument, strategy
  FROM trading_day_entry_eligibility
 WHERE verdict = 'admitted'
 ORDER BY instrument, strategy
"""
ADMITTED_SEATS_QUERY = """
SELECT ls.id, ls.session_start, ls.session_end, ls.trading_days
  FROM live_strategies ls
  JOIN winners w ON w.id = ls.winner_id
  JOIN sim_accounts sa ON sa.id = ls.sim_account_id
  JOIN trading_day_entry_eligibility eligibility
    ON eligibility.instrument = upper(split_part(w.instrument_id, '.', 1))
   AND eligibility.strategy = w.strategy_type_id
 WHERE eligibility.verdict = 'admitted'
   AND ls.role = 'live' AND ls.is_enabled = TRUE AND sa.is_active = TRUE
 ORDER BY ls.id
"""
ADMITTED_WINNERS_QUERY = """
SELECT w.id
  FROM winners w
  JOIN trading_day_entry_eligibility eligibility
    ON eligibility.instrument = upper(split_part(w.instrument_id, '.', 1))
   AND eligibility.strategy = w.strategy_type_id
 WHERE eligibility.verdict = 'admitted'
 ORDER BY w.id
"""


def _row_get(row: Any, key: str, default: Any = None) -> Any:
    mapping = getattr(row, "_mapping", row)
    try:
        return mapping.get(key, default)
    except AttributeError:
        return getattr(row, key, default)


def _globex_reachable(session_start: Any, session_end: Any, trading_days: Any) -> bool:
    """Ask the executor's SessionConfig whether 18:00-23:59 ET is enterable."""
    from datetime import datetime, timedelta
    from src.live.session import get_session_config

    session = get_session_config(session_start, session_end, trading_days)
    monday = datetime(2024, 1, 1)
    for day_offset in range(7):
        day = monday + timedelta(days=day_offset)
        for minute in range(18 * 60, 24 * 60):
            if session.can_enter(day.replace(hour=minute // 60, minute=minute % 60)):
                return True
    return False


def build_plan(db: Any, *, include_unreachable: bool = False) -> Dict[str, Any]:
    """Read the exact admitted-only population; this function never mutates."""
    from sqlalchemy import text

    pairs = db.execute(text(ADMITTED_PAIRS_QUERY)).fetchall()
    if not pairs:
        return {"pairs": [], "seats": [], "seats_skipped": [], "winners": [],
                "globex_reachable": 0}
    all_seats = db.execute(text(ADMITTED_SEATS_QUERY)).fetchall()
    winners = db.execute(text(ADMITTED_WINNERS_QUERY)).fetchall()

    # REACHABILITY GUARD. Flipping session_entry_model resets the seat's execution
    # evidence, dropping it out of execution_verified until the next verify run — which
    # exposes a money seat to L3 auto-demote. That cost is only worth paying when the
    # flip can actually change the seat's counterfactual. It cannot for a seat whose
    # executor session window never reaches 18:00-23:59 ET: the session filter is
    # strictly tighter than the mask difference, so old and new models produce an
    # IDENTICAL backtest. Such a seat is skipped by default, named in the plan, and
    # migrated only under an explicit override.
    seats, seats_skipped = [], []
    for seat in all_seats:
        if _globex_reachable(
            _row_get(seat, "session_start"), _row_get(seat, "session_end"),
            _row_get(seat, "trading_days"),
        ):
            seats.append(seat)
        else:
            seats_skipped.append(seat)
    if include_unreachable:
        seats, seats_skipped = list(all_seats), []
    return {"pairs": pairs, "seats": seats, "seats_skipped": seats_skipped,
            "winners": winners, "globex_reachable": len(all_seats) - len(seats_skipped)}


def print_plan(plan: Dict[str, Any], *, apply: bool) -> None:
    print("ENTRY_MODEL_ADMISSION_PLAN mode=%s pairs_admitted=%d" % (
        "apply" if apply else "dry-run", len(plan["pairs"])
    ))
    for pair in plan["pairs"]:
        print("ADMITTED_PAIR instrument=%s strategy=%s" % (
            _row_get(pair, "instrument"), _row_get(pair, "strategy")
        ))
    print("seats_admitted=%d mechanism=enabled+active live seats on exactly admitted pairs, Globex-reachable only" % len(plan["seats"]))
    print("seats_evidence_reset=%d mechanism=execution_evidence_reset_at=NOW plus evidence_entry_model=NULL" % len(plan["seats"]))
    print("seats_globex_reachable=%d mechanism=executor SessionConfig.can_enter over 18:00-23:59 ET" % plan["globex_reachable"])
    print("seats_skipped_unreachable=%d mechanism=session window never reaches 18:00-23:59 ET, so both models "
          "produce an identical counterfactual; flipping would reset evidence for no behavioural change"
          % len(plan.get("seats_skipped", [])))
    for seat in plan.get("seats_skipped", []):
        print("SKIPPED_SEAT id=%s reason=not_globex_reachable" % _row_get(seat, "id"))
    print("winners_marked=%d mechanism=metrics_entry_model=trading_day and fresh/forward/recent timestamps cleared for existing recency sweep" % len(plan["winners"]))


def apply_plan(db: Any, plan: Dict[str, Any]) -> Dict[str, int]:
    """Perform the narrowly scoped writes after the caller confirmed its DB target."""
    from sqlalchemy import text

    now = datetime.now().replace(tzinfo=None)
    seat_ids = [_row_get(row, "id") for row in plan["seats"]]
    winner_ids = [_row_get(row, "id") for row in plan["winners"]]
    seats_updated = 0
    winners_updated = 0
    if seat_ids:
        result = db.execute(text("""
            UPDATE live_strategies
               SET session_entry_model = :model,
                   evidence_entry_model = NULL,
                   execution_evidence_reset_at = :now
             WHERE id = ANY(:ids)
        """), {"model": ENTRY_MODEL_TRADING_DAY, "now": now, "ids": seat_ids})
        seats_updated = int(result.rowcount or 0)
        if seats_updated != len(seat_ids):
            raise RuntimeError("seat update touched %d rows; expected %d" % (seats_updated, len(seat_ids)))
    if winner_ids:
        result = db.execute(text("""
            UPDATE winners
               SET metrics_entry_model = :model,
                   fresh_score_at = NULL,
                   forward_score_at = NULL,
                   recent_score_at = NULL
             WHERE id = ANY(:ids)
        """), {"model": ENTRY_MODEL_TRADING_DAY, "ids": winner_ids})
        winners_updated = int(result.rowcount or 0)
        if winners_updated != len(winner_ids):
            raise RuntimeError("winner update touched %d rows; expected %d" % (winners_updated, len(winner_ids)))
    return {"seats_updated": seats_updated, "winners_marked": winners_updated}


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Migrate #1390 admitted pairs to trading_day")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--dry-run", action="store_true", help="print only (default)")
    group.add_argument("--apply", action="store_true", help="perform admitted-only writes")
    parser.add_argument(
        "--confirm-database",
        default=None,
        help="required with --apply: must equal current_database() on the write target",
    )
    parser.add_argument(
        "--include-unreachable-seats",
        action="store_true",
        help=(
            "also migrate admitted-pair seats whose session window never reaches "
            "18:00-23:59 ET. Off by default: for those seats both entry models produce "
            "an identical counterfactual, so the flip resets execution evidence (and can "
            "expose a money seat to auto-demote) for no behavioural change."
        ),
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    apply = bool(args.apply)
    from sqlalchemy import text
    from src.database.connection import SyncSessionLocal

    db = SyncSessionLocal()
    try:
        if not apply:
            db.execute(text("SET TRANSACTION READ ONLY"))
        plan = build_plan(db, include_unreachable=bool(args.include_unreachable_seats))
        print_plan(plan, apply=apply)
        if not apply:
            # Printed BEFORE the empty-plan return: a dry-run that admitted nothing is still
            # a dry-run, and the operator must see the no-writes guarantee either way.
            print("DRY_RUN: no database writes performed")
        if not plan["pairs"]:
            print("0 pairs admitted, nothing migrated")
            return 0
        if not apply:
            return 0

        # Mandatory target evidence before any write.  Operators must inspect this line.
        target = db.execute(text("SELECT current_database(), inet_server_port()")).one()
        print("DB_TARGET database=%s port=%s" % (target[0], target[1]))
        # This driver's PURPOSE is a scoped, admitted-only write against the production
        # ralph DB, which listens on the default port — a port-based refusal would make
        # --apply unsatisfiable (a gate that can never pass). The interlock is instead an
        # explicit name confirmation the operator must type, which fails loudly when the
        # driver is pointed at a database the operator did not intend.
        if args.confirm_database is None:
            raise RuntimeError(
                "refusing --apply: pass --confirm-database %s to confirm the write target "
                "(this driver writes to live_strategies and winners)" % target[0]
            )
        if args.confirm_database != target[0]:
            raise RuntimeError(
                "refusing --apply: --confirm-database=%r does not match the connected "
                "database %r" % (args.confirm_database, target[0])
            )
        counts = apply_plan(db, plan)
        db.commit()
        print("APPLIED seats_admitted=%d seats_evidence_reset=%d winners_marked=%d" % (
            counts["seats_updated"], counts["seats_updated"], counts["winners_marked"]
        ))
        print("winners_metrics_changed_after_recompute=not measured; existing bulk_refresh_winners.py recency sweep recomputes winners marked stale")
    except Exception as exc:
        db.rollback()
        print("ERROR: migrate_trading_day_entry_admissions failed: %s" % exc, file=sys.stderr)
        return 1
    finally:
        db.close()

    # Post-condition runs only after committed writes; a dry-run has no new state to prove.
    import check_no_mixed_entry_model
    return check_no_mixed_entry_model.main([])


if __name__ == "__main__":
    raise SystemExit(main())
