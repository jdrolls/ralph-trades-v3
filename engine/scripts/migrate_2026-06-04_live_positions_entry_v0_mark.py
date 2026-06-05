#!/usr/bin/env python3
"""Issue #461: add live_positions.entry_v0_mark for basis-correct live P&L.

The live executor may book gold entries at the real traded-contract fill while
marking open positions against the IBKR ``.v.0`` continuous. This nullable
column snapshots the ``.v.0`` mark at entry so unrealized P&L can compare both
legs in the same reference frame. NULL preserves the legacy fallback.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

# This script lives in engine/scripts/, so parent.parent is the engine root.
# Do not append another "engine" here; src/ is directly under that path.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import text

from src.database.connection import get_db  # noqa: E402


def apply_migration(db) -> None:
    """Add the nullable entry_v0_mark column idempotently."""
    db.execute(
        text(
            """
            ALTER TABLE live_positions
            ADD COLUMN IF NOT EXISTS entry_v0_mark DOUBLE PRECISION
            """
        )
    )
    db.commit()
    print("[OK] applied live_positions.entry_v0_mark migration")


def verify_postmigration(db) -> bool:
    """Return True when live_positions.entry_v0_mark exists as double precision."""
    row = db.execute(
        text(
            """
            SELECT data_type
            FROM information_schema.columns
            WHERE table_name = 'live_positions'
              AND column_name = 'entry_v0_mark'
            LIMIT 1
            """
        )
    ).fetchone()

    if row and row.data_type == "double precision":
        print("[OK] live_positions.entry_v0_mark exists as double precision")
        return True

    found = row.data_type if row else "missing"
    print(f"[FAIL] live_positions.entry_v0_mark verification failed: {found}")
    return False


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Add nullable live_positions.entry_v0_mark for issue #461."
    )
    parser.add_argument("--apply", action="store_true", help="Apply the migration")
    parser.add_argument("--dry-run", action="store_true", help="Report planned changes only")
    args = parser.parse_args()

    if args.apply and args.dry_run:
        parser.error("--apply and --dry-run are mutually exclusive")
    if not args.apply and not args.dry_run:
        parser.error("choose --apply or --dry-run")

    if args.dry_run:
        print("[OK] dry-run: would add nullable live_positions.entry_v0_mark DOUBLE PRECISION")
        return 0

    with get_db() as db:
        apply_migration(db)
        ok = verify_postmigration(db)

    if not ok:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
