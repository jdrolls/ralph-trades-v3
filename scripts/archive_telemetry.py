#!/usr/bin/env python3
"""Copy-verify-delete aged NT telemetry into telemetry_archive (#1705).

Default is --dry-run: select candidates, copy+verify inside a transaction, then
ROLLBACK so hot rows stay. --apply commits the DELETE only after every candidate
id exists in archive with matching business columns.

Never deletes from archive. Never touches winner_score_history (hard-denied).
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import psycopg2
import psycopg2.extensions

DENIED_TABLES = frozenset({"winner_score_history"})

TABLES = {
    "snapshots": {
        "hot": "nt_account_snapshots",
        "archive": "telemetry_archive.nt_account_snapshots",
        "cutoff_col": "observed_at",
        "match_cols": ("account_name", "observed_at", "cash_value"),
        "default_hot_days": 45,
    },
    "heartbeats": {
        "hot": "nt_tick_heartbeats",
        "archive": "telemetry_archive.nt_tick_heartbeats",
        "cutoff_col": "received_at",
        "match_cols": ("instrument", "last_tick_utc", "received_at"),
        "default_hot_days": 14,
    },
}

NY = ZoneInfo("America/New_York")


def _connect(url: str) -> psycopg2.extensions.connection:
    parsed = urlparse(url)
    conn = psycopg2.connect(
        host=parsed.hostname or "localhost",
        port=parsed.port or 5432,
        user=parsed.username or "ralph",
        password=parsed.password or "ralph",
        dbname=(parsed.path or "/ralph").lstrip("/") or "ralph",
    )
    conn.autocommit = False
    return conn


def _in_rth(now: datetime) -> bool:
    local = now.astimezone(NY)
    if local.weekday() >= 5:
        return False
    minutes = local.hour * 60 + local.minute
    return 9 * 60 + 30 <= minutes < 17 * 60


def _record_run(
    cur: Any,
    *,
    table_name: str,
    mode: str,
    hot_days: int,
    batch_size: int,
    candidate_count: int,
    copied_count: int,
    deleted_count: int,
    status: str,
    error: str | None,
    started_at: datetime,
) -> None:
    cur.execute(
        """
        INSERT INTO telemetry_archive_runs (
            started_at, finished_at, table_name, mode, hot_days, batch_size,
            candidate_count, copied_count, deleted_count, status, error
        ) VALUES (
            %s, NOW(), %s, %s, %s, %s, %s, %s, %s, %s, %s
        )
        """,
        (
            started_at,
            table_name,
            mode,
            hot_days,
            batch_size,
            candidate_count,
            copied_count,
            deleted_count,
            status,
            error,
        ),
    )


def archive_table(
    conn: psycopg2.extensions.connection,
    key: str,
    *,
    apply: bool,
    batch_size: int,
    hot_days: int,
) -> dict[str, Any]:
    spec = TABLES[key]
    hot = spec["hot"]
    archive = spec["archive"]
    cutoff_col = spec["cutoff_col"]
    match_cols = spec["match_cols"]
    if hot in DENIED_TABLES or archive.split(".")[-1] in DENIED_TABLES:
        raise RuntimeError(f"refusing to archive denied table {hot}")
    if hot == "winner_score_history":
        raise RuntimeError("refusing to archive winner_score_history (KEEP ALL)")

    mode = "apply" if apply else "dry-run"
    started = datetime.now(timezone.utc)
    cur = conn.cursor()
    try:
        cur.execute("SET LOCAL lock_timeout = '2s'")
        cur.execute("SET LOCAL statement_timeout = '120s'")
        cur.execute("SET LOCAL idle_in_transaction_session_timeout = '30s'")
        cur.execute(
            f"""
            CREATE TEMP TABLE telemetry_archive_batch (id bigint PRIMARY KEY)
            ON COMMIT DROP
            """
        )
        cur.execute(
            f"""
            INSERT INTO telemetry_archive_batch (id)
            SELECT id FROM {hot}
             WHERE {cutoff_col} < NOW() - make_interval(days => %s)
             ORDER BY id
             LIMIT %s
            """,
            (hot_days, batch_size),
        )
        cur.execute("SELECT COUNT(*) FROM telemetry_archive_batch")
        candidate_count = int(cur.fetchone()[0])
        if candidate_count == 0:
            _record_run(
                cur,
                table_name=hot,
                mode=mode,
                hot_days=hot_days,
                batch_size=batch_size,
                candidate_count=0,
                copied_count=0,
                deleted_count=0,
                status="dry-run" if not apply else "ok",
                error=None,
                started_at=started,
            )
            conn.commit()
            return {
                "table": hot,
                "mode": mode,
                "candidates": 0,
                "copied": 0,
                "deleted": 0,
                "status": "ok" if apply else "dry-run",
            }

        cur.execute(
            f"""
            INSERT INTO {archive}
            SELECT h.* FROM {hot} h
            JOIN telemetry_archive_batch b ON b.id = h.id
            ON CONFLICT (id) DO NOTHING
            """
        )
        copied_count = cur.rowcount if cur.rowcount is not None else 0

        match_pred = " AND ".join(f"h.{c} IS NOT DISTINCT FROM a.{c}" for c in match_cols)
        cur.execute(
            f"""
            SELECT COUNT(*) FROM telemetry_archive_batch b
            LEFT JOIN {archive} a ON a.id = b.id
            LEFT JOIN {hot} h ON h.id = b.id
            WHERE a.id IS NULL OR h.id IS NULL OR NOT ({match_pred})
            """
        )
        mismatches = int(cur.fetchone()[0])
        if mismatches:
            conn.rollback()
            err_cur = conn.cursor()
            _record_run(
                err_cur,
                table_name=hot,
                mode=mode,
                hot_days=hot_days,
                batch_size=batch_size,
                candidate_count=candidate_count,
                copied_count=copied_count,
                deleted_count=0,
                status="aborted_verify",
                error=f"verify failed: {mismatches} candidate(s) missing or mismatched in archive",
                started_at=started,
            )
            conn.commit()
            return {
                "table": hot,
                "mode": mode,
                "candidates": candidate_count,
                "copied": copied_count,
                "deleted": 0,
                "status": "aborted_verify",
                "error": f"{mismatches} mismatched",
            }

        deleted_count = 0
        if not apply:
            # True dry-run: discard the copy so hot stays the only copy, then
            # persist only the audit row.
            conn.rollback()
            err_cur = conn.cursor()
            _record_run(
                err_cur,
                table_name=hot,
                mode=mode,
                hot_days=hot_days,
                batch_size=batch_size,
                candidate_count=candidate_count,
                copied_count=copied_count,
                deleted_count=0,
                status="dry-run",
                error=None,
                started_at=started,
            )
            conn.commit()
            return {
                "table": hot,
                "mode": mode,
                "candidates": candidate_count,
                "copied": copied_count,
                "deleted": 0,
                "status": "dry-run",
            }

        cur.execute(
            f"""
            DELETE FROM {hot} h
            USING telemetry_archive_batch b, {archive} a
            WHERE h.id = b.id AND a.id = b.id
            """
        )
        deleted_count = cur.rowcount if cur.rowcount is not None else 0
        if deleted_count != candidate_count:
            conn.rollback()
            err_cur = conn.cursor()
            _record_run(
                err_cur,
                table_name=hot,
                mode=mode,
                hot_days=hot_days,
                batch_size=batch_size,
                candidate_count=candidate_count,
                copied_count=copied_count,
                deleted_count=0,
                status="aborted_verify",
                error=f"delete count {deleted_count} != candidates {candidate_count}",
                started_at=started,
            )
            conn.commit()
            return {
                "table": hot,
                "mode": mode,
                "candidates": candidate_count,
                "copied": copied_count,
                "deleted": 0,
                "status": "aborted_verify",
                "error": "delete count mismatch",
            }

        _record_run(
            cur,
            table_name=hot,
            mode=mode,
            hot_days=hot_days,
            batch_size=batch_size,
            candidate_count=candidate_count,
            copied_count=copied_count,
            deleted_count=deleted_count,
            status="ok",
            error=None,
            started_at=started,
        )
        conn.commit()
        return {
            "table": hot,
            "mode": mode,
            "candidates": candidate_count,
            "copied": copied_count,
            "deleted": deleted_count,
            "status": "ok",
        }
    except psycopg2.errors.LockNotAvailable as exc:
        conn.rollback()
        err_cur = conn.cursor()
        _record_run(
            err_cur,
            table_name=hot,
            mode=mode,
            hot_days=hot_days,
            batch_size=batch_size,
            candidate_count=0,
            copied_count=0,
            deleted_count=0,
            status="skipped_lock",
            error=str(exc),
            started_at=started,
        )
        conn.commit()
        return {
            "table": hot,
            "mode": mode,
            "candidates": 0,
            "copied": 0,
            "deleted": 0,
            "status": "skipped_lock",
            "error": str(exc),
        }
    except psycopg2.errors.QueryCanceled as exc:
        conn.rollback()
        err_cur = conn.cursor()
        _record_run(
            err_cur,
            table_name=hot,
            mode=mode,
            hot_days=hot_days,
            batch_size=batch_size,
            candidate_count=0,
            copied_count=0,
            deleted_count=0,
            status="skipped_lock",
            error=str(exc),
            started_at=started,
        )
        conn.commit()
        return {
            "table": hot,
            "mode": mode,
            "candidates": 0,
            "copied": 0,
            "deleted": 0,
            "status": "skipped_lock",
            "error": str(exc),
        }
    except Exception as exc:  # noqa: BLE001 — audit then re-raise
        conn.rollback()
        try:
            err_cur = conn.cursor()
            _record_run(
                err_cur,
                table_name=hot,
                mode=mode,
                hot_days=hot_days,
                batch_size=batch_size,
                candidate_count=0,
                copied_count=0,
                deleted_count=0,
                status="error",
                error=str(exc),
                started_at=started,
            )
            conn.commit()
        except Exception:
            conn.rollback()
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", default=None)
    parser.add_argument("--apply", action="store_true", default=False)
    parser.add_argument(
        "--table",
        choices=("snapshots", "heartbeats", "both"),
        default="both",
    )
    parser.add_argument("--batch-size", type=int, default=5000)
    parser.add_argument("--hot-days-snapshots", type=int, default=45)
    parser.add_argument("--hot-days-heartbeats", type=int, default=14)
    parser.add_argument("--allow-rth", action="store_true", default=False)
    args = parser.parse_args(argv)

    if args.apply and args.dry_run:
        print("ERROR: --apply and --dry-run are mutually exclusive", file=sys.stderr)
        return 2
    apply = bool(args.apply)
    if args.batch_size < 1:
        print("ERROR: --batch-size must be >= 1", file=sys.stderr)
        return 2

    now = datetime.now(timezone.utc)
    if not args.allow_rth and _in_rth(now):
        print("SUMMARY: table=- mode=- candidates=0 copied=0 deleted=0 status=skipped_rth")
        return 0

    url = os.environ.get("DATABASE_URL", "postgresql://ralph:ralph@localhost:5432/ralph")
    keys = ("snapshots", "heartbeats") if args.table == "both" else (args.table,)
    hot_days = {
        "snapshots": args.hot_days_snapshots,
        "heartbeats": args.hot_days_heartbeats,
    }

    conn = _connect(url)
    try:
        cur = conn.cursor()
        cur.execute("SELECT current_database(), inet_server_port()")
        db, port = cur.fetchone()
        print(f"db={db} port={port}")
        conn.commit()

        worst = 0
        for key in keys:
            result = archive_table(
                conn,
                key,
                apply=apply,
                batch_size=args.batch_size,
                hot_days=hot_days[key],
            )
            print(
                "SUMMARY: table={table} mode={mode} candidates={candidates} "
                "copied={copied} deleted={deleted} status={status}".format(**result)
            )
            if result["status"] == "aborted_verify":
                worst = 2
            elif result["status"] == "error":
                worst = max(worst, 1)
        return worst
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
