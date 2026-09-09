#!/usr/bin/env python3
"""Bounded, resumable backfill of #1704 run_trade_artifacts.

Default is dry-run. Writes require --execute. Production additionally requires
--allow-prod. Does not VACUUM and never deletes runs rows.

Usage:
  python scripts/backfill_run_trade_artifacts.py --measure 20
  python scripts/backfill_run_trade_artifacts.py --limit 50 --batch-size 10
  python scripts/backfill_run_trade_artifacts.py --limit 50 --execute --allow-prod
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
ENGINE_ROOT = REPO_ROOT / "engine"
sys.path.insert(0, str(ENGINE_ROOT))

from sqlalchemy import create_engine, text  # noqa: E402


def _database_url() -> str:
    return os.environ.get(
        "DATABASE_URL",
        os.environ.get("POSTGRES_URL", "postgresql://ralph:ralph@127.0.0.1:5432/ralph"),
    )


def _db_identity(conn) -> tuple[str, int]:
    row = conn.execute(text("SELECT current_database(), inet_server_port()")).fetchone()
    return str(row[0]), int(row[1])


def _refuse_prod(name: str, execute: bool, allow_prod: bool) -> None:
    is_test = name.endswith("_test") or os.environ.get("RALPH_TEST_DB") == "1"
    if execute and not is_test and not allow_prod:
        raise SystemExit(
            f"refusing to write database {name!r}; pass --allow-prod with --execute "
            "after confirming current_database() is the intended target"
        )


def _measure(conn, n: int, parquet_root: Path | None) -> None:
    from src.database.trade_artifacts import encode_trades

    rows = conn.execute(
        text(
            """
            SELECT r.id::text AS id, r.raw_results->'trades' AS trades
            FROM winners w
            JOIN runs r ON r.id = w.run_id
            WHERE jsonb_typeof(r.raw_results->'trades') = 'array'
              AND jsonb_array_length(r.raw_results->'trades') > 0
            LIMIT :n
            """
        ),
        {"n": n},
    ).fetchall()
    print("id\tjson_bytes\tgzip_bytes\tparquet_snappy_bytes\tn_trades\tgzip_ratio")
    for row in rows:
        trades = row.trades
        if isinstance(trades, str):
            trades = json.loads(trades)
        raw = json.dumps(trades, separators=(",", ":"), default=str).encode("utf-8")
        encoded = encode_trades(list(trades))
        parquet_bytes = ""
        try:
            import io
            import pandas as pd

            buf = io.BytesIO()
            pd.DataFrame(trades).to_parquet(buf, index=False, compression="snappy")
            parquet_bytes = str(len(buf.getvalue()))
        except Exception:
            parquet_bytes = "n/a"
        ratio = round(encoded.byte_size / max(len(raw), 1), 3)
        print(
            f"{row.id}\t{len(raw)}\t{encoded.byte_size}\t{parquet_bytes}\t"
            f"{encoded.trade_count}\t{ratio}"
        )
        if parquet_root:
            # Presence only — measure does not read the 42G tree unless asked.
            pass


def _backfill(conn, *, limit: int, batch_size: int, execute: bool, parquet_root: Path | None) -> None:
    from src.database.trade_artifacts import encode_trades, strip_trades_from_raw_results

    remaining = limit
    processed = 0
    while remaining > 0:
        take = min(batch_size, remaining)
        rows = conn.execute(
            text(
                """
                SELECT r.id, r.raw_results
                FROM runs r
                WHERE r.raw_results ? 'trades'
                  AND jsonb_typeof(r.raw_results->'trades') = 'array'
                  AND jsonb_array_length(r.raw_results->'trades') > 0
                  AND NOT EXISTS (
                    SELECT 1 FROM run_trade_artifacts a WHERE a.run_id = r.id
                  )
                ORDER BY EXISTS (
                    SELECT 1 FROM winners w WHERE w.run_id = r.id
                ) DESC, r.run_timestamp DESC NULLS LAST
                LIMIT :take
                """
            ),
            {"take": take},
        ).fetchall()
        if not rows:
            break
        for row in rows:
            raw = row.raw_results or {}
            if isinstance(raw, str):
                raw = json.loads(raw)
            trades = raw.get("trades")
            source = "backfill-json"
            if parquet_root is not None:
                # Optional parquet source is keyed by run id glob; skip if absent.
                matches = list(parquet_root.glob(f"**/{row.id}.parquet"))
                if matches:
                    import pandas as pd

                    trades = pd.read_parquet(matches[0]).to_dict(orient="records")
                    source = "backfill-parquet"
            encoded = encode_trades(list(trades))
            cleaned = strip_trades_from_raw_results(raw, encoded)
            print(
                f"{'WRITE' if execute else 'DRY'} {row.id} trades={encoded.trade_count} "
                f"gzip={encoded.byte_size} source={source}"
            )
            if execute:
                conn.execute(
                    text(
                        """
                        INSERT INTO run_trade_artifacts (
                            run_id, schema_version, codec, checksum_sha256,
                            byte_size, trade_count, payload, source
                        ) VALUES (
                            :run_id, :schema_version, :codec, :checksum,
                            :byte_size, :trade_count, :payload, :source
                        )
                        """
                    ),
                    {
                        "run_id": row.id,
                        "schema_version": encoded.schema_version,
                        "codec": encoded.codec,
                        "checksum": encoded.checksum_sha256,
                        "byte_size": encoded.byte_size,
                        "trade_count": encoded.trade_count,
                        "payload": encoded.payload,
                        "source": source,
                    },
                )
                conn.execute(
                    text("UPDATE runs SET raw_results = CAST(:raw AS jsonb) WHERE id = :run_id"),
                    {"raw": json.dumps(cleaned), "run_id": row.id},
                )
            processed += 1
            remaining -= 1
        if execute:
            conn.commit()
        if len(rows) < take:
            break
    print(f"processed={processed} execute={execute}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Backfill run_trade_artifacts (#1704)")
    parser.add_argument("--batch-size", type=int, default=50)
    parser.add_argument("--limit", type=int, default=0, help="Max rows to consider; 0 means none")
    parser.add_argument("--execute", action="store_true", help="Commit writes (default dry-run)")
    parser.add_argument("--allow-prod", action="store_true", help="Permit a non-*_test database")
    parser.add_argument("--measure", type=int, default=0, help="Read-only compression sample of N winner runs")
    parser.add_argument("--source-parquet-root", type=Path, default=None)
    args = parser.parse_args()

    engine = create_engine(_database_url())
    with engine.connect() as conn:
        name, port = _db_identity(conn)
        print(f"current_database={name} inet_server_port={port}")
        if args.measure:
            _measure(conn, args.measure, args.source_parquet_root)
            return 0
        if args.limit <= 0:
            print("limit=0; nothing to do (pass --limit N)")
            return 0
        _refuse_prod(name, args.execute, args.allow_prod)
        _backfill(
            conn,
            limit=args.limit,
            batch_size=max(1, args.batch_size),
            execute=args.execute,
            parquet_root=args.source_parquet_root,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
