#!/usr/bin/env python3
"""#1901 part C: backfill frozen execution contracts for currently enabled seats.

    backfill_execution_contracts.py --dry-run    # print what would be recorded
    backfill_execution_contracts.py --apply      # insert-if-absent, source='backfill'

IMPORTANT: a backfill row is NOT proof of selection-time state. It records the
contract the CURRENT database state produces at backfill time (winners.parameters
may already have been mutated since the seat was activated). Rows written by the
executor at load (source='executor_load') are the closer-to-selection evidence;
a backfill only gives seats that predate the executor writer a starting reference.

Append-only and idempotent: an existing (live_strategy_id, contract_hash) row is
left untouched, and a seat that already has ANY contract is skipped unless
--include-recorded-seats is given (otherwise a mutated current state would be
appended next to the original reference).
"""
from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "engine"))

RECORDED_BY = "scripts/backfill_execution_contracts.py"


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="read-only; print the plan")
    mode.add_argument("--apply", action="store_true", help="insert source='backfill' rows")
    parser.add_argument("--broker", default="crosstrade")
    parser.add_argument("--include-recorded-seats", action="store_true",
                        help="also record seats that already have a contract (new hashes only)")
    parser.add_argument("--json", action="store_true")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    from sqlalchemy import text

    from src.database.connection import get_db
    from src.live import execution_contract as ec

    settings = ec.order_settings_from_config()
    with get_db() as db:
        if not args.apply:
            db.execute(text("SET TRANSACTION READ ONLY"))
        plans = ec.plan_backfill(db, broker=args.broker, order_settings=settings)
        todo = [p for p in plans if not p["already_recorded"]
                and (args.include_recorded_seats or not p["seat_has_contract"])]
        inserted = 0
        if args.apply and todo:
            inserted = ec.insert_contracts(
                db, [p["input"] for p in todo], source=ec.SOURCE_BACKFILL,
                recorded_by=RECORDED_BY, broker=args.broker, order_settings=settings)
    summary = {
        "mode": "apply" if args.apply else "dry-run",
        "enabled_seats": len(plans),
        "to_record": [{"live_strategy_id": p["live_strategy_id"], **p["hashes"]} for p in todo],
        "skipped_already_recorded": [p["live_strategy_id"] for p in plans if p["already_recorded"]],
        "skipped_seat_has_contract": [p["live_strategy_id"] for p in plans
                                      if not p["already_recorded"] and p["seat_has_contract"]
                                      and not args.include_recorded_seats],
        "inserted": inserted,
        "note": "backfill rows record current DB state, not selection-time state",
    }
    if args.json:
        print(json.dumps(summary, indent=2, sort_keys=True))
    else:
        print(f"{summary['mode']}: enabled_seats={summary['enabled_seats']} "
              f"to_record={len(todo)} inserted={inserted}")
        for item in summary["to_record"]:
            print(f"  seat {item['live_strategy_id']}: {item['contract_hash']} "
                  f"exec={item['executable_hash'][:19]} cost={item['cost_hash'][:19]}")
        print(f"note: {summary['note']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
