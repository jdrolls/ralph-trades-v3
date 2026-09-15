#!/usr/bin/env python3
"""Build a read-only manifest for a dated archived discovery cohort.

The database query only reads ``runs`` and is intentionally mode-filtered.
Archived result files are never modified.  The default output is a compact
manifest suitable for review; it does not contain trade payloads.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _run_rows(host: str, cutoff: str, remote_psql: str) -> list[dict]:
    sql = (
        "SELECT row_to_json(r)::text FROM runs r "
        # The Jan/Feb historical cohort predates the dual-mode schema and has
        # NULL optimization_mode. This is an explicit legacy-mode filter, not
        # an unscoped runs query.
        "WHERE r.optimization_mode IS NULL "
        "AND r.run_timestamp <= " + repr(cutoff) + "::timestamp "
        "ORDER BY r.run_timestamp,r.id"
    )
    remote = f"{remote_psql} psql -h 127.0.0.1 -U ralph -d ralph -X -q -At -c {json.dumps(sql)}"
    result = subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", host, remote],
        check=True, capture_output=True, text=True,
    )
    return [json.loads(line) for line in result.stdout.splitlines() if line.strip()]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--archive-root", type=Path, required=True)
    parser.add_argument("--known-at", required=True,
                        help="ISO timestamp at or before the archived source receipt")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--db-host", default="ralph-live")
    parser.add_argument("--remote-psql", default=os.environ.get("RALPH_REMOTE_PSQL", ""),
                        help="Optional remote command prefix for authentication, supplied by environment")
    parser.add_argument("--source-log", type=Path, action="append", default=[])
    args = parser.parse_args()
    cutoff = datetime.fromisoformat(args.known_at.replace("Z", "+00:00"))
    if cutoff.tzinfo is None:
        raise SystemExit("--known-at must include a timezone")
    root = args.archive_root.resolve()
    result_dir = root / "data" / "results"
    files = sorted(result_dir.rglob("*.parquet"))
    ids = {path.stem for path in files if len(path.stem) == 36}
    id_hash = hashlib.sha256("\n".join(sorted(ids)).encode()).hexdigest()
    # runs.run_timestamp is a naive database timestamp. Preserve the supplied
    # wall-clock cutoff; converting it to UTC would silently include later
    # legacy runs whose timestamps are stored without a zone.
    rows = _run_rows(args.db_host, cutoff.replace(tzinfo=None).isoformat(), args.remote_psql)
    by_id = {str(row["id"]): row for row in rows}
    matched = [by_id[key] for key in sorted(ids) if key in by_id]
    excluded = {
        "artifact_filename_not_uuid": sum(path.stem not in ids for path in files),
        "no_matching_run": len(ids - by_id.keys()),
        "missing_parameters": sum(not row.get("parameters") for row in matched),
        "missing_strategy_or_instrument": sum(not row.get("strategy_type_id") or not row.get("instrument_id") for row in matched),
        "invalid_mode": sum(row.get("optimization_mode") is not None for row in matched),
    }
    source = []
    for log in args.source_log:
        if not log.exists():
            continue
        lines = [line.strip() for line in log.read_text(errors="replace").splitlines()
                 if "parquet_cache_hit" in line or "Saved " in line]
        source.append({"path": str(log), "sha256": _sha256(log), "evidence_lines": lines[:200]})
    manifest = {
        "schema": "historical-discovery-cohort/v1",
        "known_at": cutoff.astimezone(timezone.utc).isoformat(),
        "archive_root": str(root),
        "archive_manifest": ({"path": str(root / "data/nt_exports/manifest.json"),
                              "sha256": _sha256(root / "data/nt_exports/manifest.json")}
                             if (root / "data/nt_exports/manifest.json").exists() else None),
        "artifact_file_count": len(files), "artifact_uuid_count": len(ids),
        "artifact_id_set_sha256": id_hash, "db_rows_before_cutoff": len(rows),
        "matched_artifact_runs": len(matched), "excluded": excluded,
        "source_receipt_evidence": source,
        "runs": [{"id": row["id"], "run_timestamp": row.get("run_timestamp"),
                  "optimization_mode": row.get("optimization_mode"),
                  "strategy_type_id": row.get("strategy_type_id"),
                  "instrument_id": row.get("instrument_id"),
                  "parameters": row.get("parameters"),
                  "backtest_start": row.get("backtest_start"),
                  "backtest_end": row.get("backtest_end"),
                  "rule_version": row.get("rule_version"),
                  "fill_model_version": row.get("fill_model_version"),
                  "calendar_version": row.get("calendar_version")}
                 for row in matched],
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    print(json.dumps({"output": str(args.output), "artifacts": len(files),
                      "matched_runs": len(matched), "excluded": excluded}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
