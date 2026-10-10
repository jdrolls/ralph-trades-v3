#!/usr/bin/env python3
"""One-off backfill for issue #2174: stamp nt_executions.matched_position_id on
entry fills of CLOSED positions, using the reconciler's exact-identity proof
(`link_entry_fill_positions` in services/nt-webhook/reconciler.py).

DRY-RUN BY DEFAULT: the links are written inside a transaction that is then
ROLLED BACK, so the real guarded UPDATE path is exercised and the printed
counts are what --apply would commit. Writes only with --apply.

    RALPH_DB_DSN=... scripts/backfill_entry_position_links.py \
        --start 2026-09-25 --end 2026-10-10 [--apply]

--start/--end are UTC dates bounding the entry fills' nt_time ([start, end)).
Exit code 0 on success, 1 on any error (nothing is committed on error).
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Positions in range whose own entry-side fill is not linked by matched_position_id
# (the post-market audit / fill-drift "unresolved entry chain" precondition).
UNLINKED_ENTRY_SQL = """
SELECT count(*) AS n
  FROM live_positions lp
 WHERE lp.opened_at >= %(start)s AND lp.opened_at < %(end)s
   AND lp.closed_at IS NOT NULL
   AND NOT EXISTS (
        SELECT 1 FROM nt_executions ne
         WHERE ne.matched_position_id = lp.id
           AND ne.side = CASE WHEN lp.quantity > 0 THEN 'Long' ELSE 'Short' END)
"""


def _load_reconciler():
    path = ROOT / "services" / "nt-webhook" / "reconciler.py"
    spec = importlib.util.spec_from_file_location("_nt_reconciler_2174", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _utc_date(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=timezone.utc)


def _parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--start", required=True, type=_utc_date, help="UTC date, inclusive")
    p.add_argument("--end", required=True, type=_utc_date, help="UTC date, exclusive")
    p.add_argument("--apply", action="store_true", help="commit the links (default: rollback)")
    p.add_argument("--settle-minutes", type=int, default=None,
                   help="override the closed-position settle margin (default: reconciler's)")
    return p.parse_args(argv)


def _unlinked(cur, args) -> int:
    cur.execute(UNLINKED_ENTRY_SQL, {
        "start": args.start.replace(tzinfo=None), "end": args.end.replace(tzinfo=None),
    })
    return int(cur.fetchone()["n"])


def run(conn, reconciler, args, *, now=None) -> dict:
    import psycopg2.extras

    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        before = _unlinked(cur, args)
        links, stats = reconciler.link_entry_fill_positions(
            cur, now=now, start=args.start, end=args.end, settle_minutes=args.settle_minutes,
            apply=True,
        )
        after = _unlinked(cur, args)
    result = {
        "mode": "apply" if args.apply else "dry-run (rolled back)",
        "start": args.start.date().isoformat(), "end": args.end.date().isoformat(),
        "positions_without_linked_entry_before": before,
        "positions_without_linked_entry_after": after,
        "links": len(links),
        **{k: v for k, v in stats.items()},
    }
    if args.apply:
        conn.commit()
    else:
        conn.rollback()
    return result


def main(argv=None) -> int:
    args = _parse_args(argv)
    if args.end <= args.start:
        print("ERROR: --end must be after --start", file=sys.stderr)
        return 1
    reconciler = _load_reconciler()
    import psycopg2

    conn = psycopg2.connect(reconciler.DB_DSN)
    conn.autocommit = False
    try:
        result = run(conn, reconciler, args)
    except Exception as exc:  # noqa: BLE001 — fail closed, nothing committed
        conn.rollback()
        print(f"ERROR: backfill failed, nothing committed: {type(exc).__name__}: {exc}",
              file=sys.stderr)
        return 1
    finally:
        conn.close()
    print(json.dumps(result, indent=2, sort_keys=True, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
