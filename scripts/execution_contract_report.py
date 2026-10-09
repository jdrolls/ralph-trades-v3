#!/usr/bin/env python3
"""#1901 part C: read-only frozen-execution-contract drift report.

For each enabled seat (or --strategy-id), compares the FIRST recorded contract
(the historical reference) with the contract the current DB state produces and
reports executable drift separately from cost-only and link-only drift.

    execution_contract_report.py [--strategy-id N ...] [--all] [--json]

Exit codes:
  0 = every seat evaluated: match, cost_only_drift, provenance_only_drift
      (only the trigger-permitted research/provenance columns best_session,
      session_selected_window, refined_run_id changed) or link_only_drift
  1 = executable drift, or a seat without any recorded contract
  2 = could not evaluate: query/runtime error, or any seat whose status is
      indeterminate (current_unavailable, or any status this report does not
      recognize). Takes precedence over 1, because an unevaluated seat
      could be hiding drift.
Read-only (SET TRANSACTION READ ONLY).
"""
from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "engine"))


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--strategy-id", type=int, action="append", dest="strategy_ids")
    parser.add_argument("--all", action="store_true", help="include disabled seats with contracts")
    parser.add_argument("--broker", default="crosstrade")
    parser.add_argument("--json", action="store_true")
    return parser.parse_args(argv)


def _short(value) -> str:
    return (value or "-")[:19] if isinstance(value, str) or value is None else str(value)


def format_table(rows) -> str:
    lines = [f"{'seat':>6}  {'status':<20} {'first_hash':<19} {'src':<13} {'current_hash':<19} drift"]
    for row in rows:
        first = row.get("first") or {}
        current = row.get("current") or {}
        drift = row.get("drift") or {}
        parts = []
        for section in ("executable", "cost_model", "links"):
            paths = [d["path"] for d in drift.get(section) or []]
            if paths:
                parts.append(f"{section}: " + ", ".join(paths))
        lines.append(
            f"{row['live_strategy_id']:>6}  {row['status']:<20} {_short(first.get('contract_hash')):<19} "
            f"{(first.get('source') or '-'):<13} {_short(current.get('contract_hash')):<19} "
            + ("; ".join(parts) or "-")
        )
    return "\n".join(lines)


def main(argv=None) -> int:
    args = parse_args(argv)
    try:
        from sqlalchemy import text

        from src.database.connection import get_db
        from src.live import execution_contract as ec

        settings = ec.order_settings_from_config()
        with get_db() as db:
            db.execute(text("SET TRANSACTION READ ONLY"))
            if args.strategy_ids:
                ids = sorted(set(args.strategy_ids))
            else:
                where = "TRUE" if args.all else "is_enabled = TRUE"
                ids = [r[0] for r in db.execute(text(
                    f"SELECT id FROM live_strategies WHERE {where} ORDER BY id")).fetchall()]
                if args.all:
                    ids = sorted(set(ids) & {r[0] for r in db.execute(text(
                        "SELECT DISTINCT live_strategy_id FROM live_strategy_execution_contracts"
                    )).fetchall()})
            rows = [ec.compare_to_first_contract(db, sid, broker=args.broker,
                                                 order_settings=settings) for sid in ids]
    except Exception as exc:  # noqa: BLE001
        print(f"execution_contract_report failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(rows, indent=2, sort_keys=True, default=str))
    else:
        print(format_table(rows))
    return exit_code(rows)


EVALUATED_OK = frozenset({"match", "cost_only_drift", "provenance_only_drift", "link_only_drift"})
DRIFT = frozenset({"executable_drift", "no_contract"})


def exit_code(rows) -> int:
    """2 = could not evaluate (indeterminate status), 1 = drift, 0 = clean."""
    statuses = {r.get("status") for r in rows}
    if statuses - EVALUATED_OK - DRIFT:
        return 2
    return 1 if statuses & DRIFT else 0


if __name__ == "__main__":
    sys.exit(main())
