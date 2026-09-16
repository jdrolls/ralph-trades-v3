#!/usr/bin/env python3
"""Resumable full-universe discovery evidence refresh (#1952).

The capture phase is read-only.  It freezes the mode-correct winner inventory
and one validated market-data generation before starting any replay.  Worker
failures remain failures (never exclusions), and an incomplete run cannot be
published.  Publication uses the narrowly scoped database routines installed
by the #1952 migration; this process never receives direct table-write grants.
"""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import resource
import shutil
import sqlite3
import sys
import time
import traceback
import uuid
from typing import Any, Iterable, Iterator, Mapping

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "engine"), str(ROOT / "scripts")]

from sqlalchemy import create_engine, text

from discovery_capture import (
    digest,
    discovery_inventory_query,
    preflight_market_session_coverage,
    replay_candidate,
)
from discovery_data_receipt import ReceiptError, validate_synced_receipt
from discovery_publisher import (
    CONTRACT as LEGACY_CONTRACT,
    DIAGNOSTIC_THRESHOLDS,
    POLICY,
    map_candidate,
)
from evaluation_publisher import CandidateExclusion, _jsonable, classify_inventory, source_revision
from src.core.discovery_products import DISCOVERY_EVALUATION_PRODUCTS
from src.database.connection import get_db


RUN_SCHEMA = "discovery-refresh-run/v1"
PUBLICATION_CONTRACT = "discovery-evidence/v2"
REPLAY_CONTEXT = "full-inventory-corrected-replay/v1"
DEFAULT_RUN_ROOT = ROOT / "engine" / "state" / "discovery_refresh"
DEFAULT_RECEIPT = ROOT / "engine" / "data" / "discovery_receipts" / "latest.json"
DEFAULT_CACHE_ROOT = ROOT / "engine" / "data" / "nt_exports" / "cache"
DEFAULT_WORKERS = 11
DEFAULT_BATCH_SIZE = 100
MAX_WORKERS = 11
MAX_STAGE_BATCH = 250
LOCAL_ARTIFACT_RETENTION = timedelta(days=7)


def canonical(value: Any) -> str:
    return json.dumps(_jsonable(value), sort_keys=True, separators=(",", ":"), allow_nan=False)


def sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sanitize_failure_text(value: Any, *, limit: int) -> str:
    text_value = str(value or "")
    text_value = re.sub(r"(?i)(://[^/\s:@]+:)[^@\s]+@", r"\1[REDACTED]@", text_value)
    text_value = re.sub(r"(?i)(password|token|secret|api[_-]?key)=([^\s&]+)", r"\1=[REDACTED]", text_value)
    text_value = "".join(char if char.isprintable() or char in "\n\t" else "?" for char in text_value)
    return text_value[:limit]


def _failure_metadata(values: Mapping[str, Any]) -> dict[str, Any]:
    """Build a small JSON object within the SQL recorder's hard byte bound."""
    output: dict[str, Any] = {}
    for key, value in values.items():
        safe_key = _sanitize_failure_text(key, limit=64)
        if isinstance(value, Mapping):
            output[safe_key] = {
                _sanitize_failure_text(child_key, limit=64): _sanitize_failure_text(child_value, limit=512)
                for child_key, child_value in list(value.items())[:64]
            }
        elif isinstance(value, (bool, int, float)) or value is None:
            output[safe_key] = value
        else:
            output[safe_key] = _sanitize_failure_text(value, limit=1024)
    encoded = canonical(output).encode()
    if len(encoded) <= 60_000:
        return output
    return {"truncated": True, "keys": sorted(output)[:64]}


def record_failure_event(writer_url: str | None, *, attempt_id: str | None,
                         run_id: str, stage: str, failure_code: str,
                         detail: Any = None, retryable: bool = True,
                         metadata: Mapping[str, Any] | None = None) -> str | None:
    """Best-effort append-only failure event; never masks the original error."""
    if not writer_url:
        return None
    safe_run_id = _sanitize_failure_text(run_id, limit=256)
    safe_detail = _sanitize_failure_text(detail, limit=8192) if detail is not None else None
    safe_code = _sanitize_failure_text(failure_code, limit=128) or f"{stage}_error"
    try:
        with publisher_connection(writer_url) as db:
            result = db.execute(text("""
                SELECT public.ralph_record_discovery_refresh_failure(
                    CAST(:attempt_id AS uuid), :run_id, :stage, :failure_code,
                    :failure_detail, :retryable, CAST(:metadata AS jsonb))
            """), {
                "attempt_id": attempt_id,
                "run_id": safe_run_id,
                "stage": stage,
                "failure_code": safe_code,
                "failure_detail": safe_detail,
                "retryable": bool(retryable),
                "metadata": canonical(_failure_metadata(metadata or {})),
            }).scalar_one()
        return str(result)
    except Exception:
        # Recording is deliberately non-blocking. The wrapper still receives
        # the original failure and retries the resumable run.
        return None


def _receipt_generation(receipt: Mapping[str, Any]) -> str:
    generation = receipt.get("generation_id")
    if not isinstance(generation, str) or not generation:
        raise ValueError("data receipt has no generation_id")
    partitions = receipt.get("partitions")
    if not isinstance(partitions, list) or not partitions:
        raise ValueError("data receipt has no partitions")
    if receipt.get("status") not in {"ready", "unchanged"}:
        raise ValueError("data receipt is not ready")
    return generation


def load_and_validate_receipt(path: Path, *, cache_root: Path | None = None) -> dict[str, Any]:
    """Validate the producer receipt and every locally synced partition.

    The receipt builder records the hash of each immutable parquet.  Checking
    those hashes here makes an additive/partial rsync fail closed instead of
    becoming a mixed data generation.
    """
    cache_root = (cache_root or ROOT / "engine" / "data" / "nt_exports" / "cache").resolve()
    try:
        raw = validate_synced_receipt(cache_root, path)
    except ReceiptError as exc:
        raise ValueError(str(exc)) from exc
    _receipt_generation(raw)
    return raw


def materialize_generation(receipt: Mapping[str, Any], run_dir: Path, *,
                           cache_root: Path | None = None) -> Path:
    """Hard-link one validated cache generation into the immutable run dir.

    Cache writers publish by atomic rename.  A hard link therefore pins the
    verified inode even when tomorrow's rsync replaces the canonical name.
    The ready marker is written only after every link has been re-hashed.
    """
    source_root = (cache_root or ROOT / "engine" / "data" / "nt_exports" / "cache").resolve()
    generation_root = run_dir / "data_generation" / "nt_exports"
    cache_root = generation_root / "cache"
    ready = generation_root / "READY.json"
    if ready.exists():
        prior = json.loads(ready.read_text())
        if prior.get("generation_id") != receipt.get("generation_id"):
            raise RuntimeError("run directory already contains a different data generation")
        return generation_root
    cache_root.mkdir(parents=True, exist_ok=True)
    for partition in receipt["partitions"]:
        name = str(partition["file"])
        source = source_root / name
        target = cache_root / name
        if target.exists():
            target.unlink()
        os.link(source, target)
        hasher = hashlib.sha256()
        with target.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                hasher.update(chunk)
        if hasher.hexdigest() != partition["sha256"]:
            target.unlink(missing_ok=True)
            raise RuntimeError(f"data generation changed while pinning {name}")
    marker = {"generation_id": receipt["generation_id"],
              "receipt_sha256": receipt["receipt_sha256"],
              "partition_count": len(receipt["partitions"]), "pinned_at": utc_now()}
    temporary = ready.with_suffix(".tmp")
    temporary.write_text(json.dumps(marker, sort_keys=True) + "\n")
    os.replace(temporary, ready)
    return generation_root


def validate_inventory_partition_coverage(
    receipt: Mapping[str, Any], inventory: Iterable[Mapping[str, Any]],
) -> None:
    """Require every technically replayable winner symbol in the receipt."""
    inventory = list(inventory)
    _, initially_excluded = classify_inventory(inventory)
    excluded_ids = {str(row.get('winner_id')) for row in initially_excluded}
    expected = {
        str(row.get('instrument_id') or '').split('.')[0].upper()
        for row in inventory
        if str(row.get('winner_id')) not in excluded_ids
        and str(row.get('instrument_id') or '').split('.')[0]
    }
    observed = {
        str(partition.get('symbol') or '').upper()
        for partition in receipt.get('partitions', [])
        if isinstance(partition, Mapping)
    }
    missing = sorted(expected - observed)
    if missing:
        raise ValueError(
            'data receipt does not cover eligible inventory instruments: '
            + ', '.join(missing)
        )


class RunStore:
    """Small transactional control plane; large evidence stays compressed."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.db = sqlite3.connect(path, timeout=60)
        os.chmod(path, 0o600)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS inventory (
                position INTEGER PRIMARY KEY,
                winner_id TEXT NOT NULL UNIQUE,
                instrument TEXT,
                row_json TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN
                    ('pending','processing','replayed','excluded','failed')),
                outcome_json TEXT,
                attempts INTEGER NOT NULL DEFAULT 0,
                started_at TEXT,
                finished_at TEXT
            );
            CREATE INDEX IF NOT EXISTS inventory_status_position_idx
                ON inventory(status, position);
            CREATE TABLE IF NOT EXISTS publication_rows (
                item_key TEXT PRIMARY KEY,
                objective_value REAL,
                survival_probability REAL,
                failure_probability REAL,
                net_result REAL,
                max_drawdown REAL,
                row_json TEXT NOT NULL,
                rank INTEGER NOT NULL DEFAULT 0,
                rank_kind TEXT NOT NULL DEFAULT 'research_only'
            );
            """
        )
        self.db.commit()

    def close(self) -> None:
        self.db.close()

    def get_meta(self) -> dict[str, Any]:
        return {row["key"]: json.loads(row["value"])
                for row in self.db.execute("SELECT key, value FROM meta")}

    def set_meta_once(self, key: str, value: Any) -> Any:
        encoded = canonical(value)
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO meta(key,value) VALUES (?,?)", (key, encoded))
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return json.loads(row["value"])

    def initialize(self, meta: Mapping[str, Any], rows: Iterable[tuple[int, Mapping[str, Any], str, Any]]) -> None:
        current = self.get_meta()
        if current:
            # ``started_at`` is process-clock metadata, not frozen identity. A
            # resumed process necessarily has a new clock value. Worker and
            # batch tuning remain part of the persisted run contract so the
            # publication's reported worker_count is truthful.
            immutable = set(meta) - {'started_at'}
            mismatches = [key for key in immutable if current.get(key) != meta[key]]
            if mismatches:
                raise RuntimeError("run identity mismatch: " + ", ".join(sorted(mismatches)))
            # A killed worker never owns a durable lease.  Retry it on resume.
            self.db.execute("UPDATE inventory SET status='pending', started_at=NULL WHERE status='processing'")
            self.db.commit()
            return
        with self.db:
            self.db.executemany("INSERT INTO meta(key,value) VALUES (?,?)",
                [(key, canonical(value)) for key, value in meta.items()])
            self.db.executemany(
                """INSERT INTO inventory(position,winner_id,instrument,row_json,status,outcome_json,finished_at)
                   VALUES (?,?,?,?,?,?,?)""",
                [(position, str(row.get("winner_id")), str(row.get("instrument_id") or "").split(".")[0],
                  canonical(row), status, canonical(outcome) if outcome is not None else None,
                  meta["started_at"] if outcome is not None else None)
                 for position, row, status, outcome in rows],
            )

    def pending_batches(self, batch_size: int) -> list[list[dict[str, Any]]]:
        return list(self.iter_pending_batches(batch_size))

    def iter_pending_batches(self, batch_size: int) -> Iterator[list[dict[str, Any]]]:
        """Yield bounded instrument-local batches without loading the queue."""
        if batch_size < 1:
            raise ValueError('batch_size must be positive')
        current_instrument: str | None = None
        batch: list[dict[str, Any]] = []
        # Keep the queue scan on a separate read-only connection.  The parent
        # connection marks each yielded batch as processing while this
        # generator remains alive; using one connection for both operations can
        # make SQLite's active SELECT cursor observe its own writes and change
        # the queue traversal under load.
        reader = sqlite3.connect(self.path, timeout=60)
        reader.row_factory = sqlite3.Row
        reader.execute("PRAGMA query_only=ON")
        try:
            cursor = reader.execute(
                "SELECT position,row_json,instrument FROM inventory "
                "WHERE status IN ('pending','failed') ORDER BY instrument,position"
            )
            for row in cursor:
                instrument = row['instrument'] or 'unknown'
                if current_instrument is not None and instrument != current_instrument and batch:
                    yield batch
                    batch = []
                current_instrument = instrument
                item = json.loads(row['row_json'])
                item['__position'] = row['position']
                batch.append(item)
                if len(batch) >= batch_size:
                    yield batch
                    batch = []
            if batch:
                yield batch
        finally:
            reader.close()

    def clear_publication_rows(self) -> None:
        with self.db:
            self.db.execute('DELETE FROM publication_rows')

    def save_publication_row(self, row: Mapping[str, Any]) -> None:
        self.save_publication_rows([row])

    @staticmethod
    def _publication_row_values(row: Mapping[str, Any]) -> tuple[Any, ...]:
        objective = row.get('item', {}).get('objective') or {}
        research = row.get('item', {}).get('research') or {}
        forward = research.get('forward') or {}
        recent = research.get('recent') or {}
        return (
            str(row['item_key']),
            objective.get('value'),
            forward.get('survival_probability'),
            forward.get('failure_probability'),
            recent.get('net_profit'),
            recent.get('max_drawdown'),
            canonical(row),
        )

    def save_publication_rows(self, rows: Iterable[Mapping[str, Any]]) -> None:
        values = [self._publication_row_values(row) for row in rows]
        if not values:
            return
        with self.db:
            self.db.executemany(
                "INSERT INTO publication_rows(item_key,objective_value,survival_probability,"
                "failure_probability,net_result,max_drawdown,row_json) VALUES (?,?,?,?,?,?,?)",
                values,
            )

    def rank_publication_rows(self) -> None:
        """Assign deterministic ranks in SQLite, keeping items disk-backed."""
        with self.db:
            self.db.execute("""
                WITH ranked AS (
                    SELECT item_key, row_number() OVER (
                        ORDER BY objective_value DESC,
                            CASE WHEN survival_probability IS NULL THEN 1 ELSE 0 END,
                            survival_probability DESC,
                            CASE WHEN failure_probability IS NULL THEN 1 ELSE 0 END,
                            failure_probability ASC,
                            CASE WHEN net_result IS NULL THEN 1 ELSE 0 END,
                            net_result DESC,
                            CASE WHEN max_drawdown IS NULL THEN 1 ELSE 0 END,
                            max_drawdown ASC,
                            item_key
                    ) AS assigned_rank
                    FROM publication_rows
                    WHERE objective_value IS NOT NULL
                )
                UPDATE publication_rows
                   SET rank = (SELECT assigned_rank FROM ranked
                                WHERE ranked.item_key = publication_rows.item_key),
                       rank_kind = 'ranked'
                 WHERE item_key IN (SELECT item_key FROM ranked)
            """)

    def publication_row_count(self) -> int:
        return int(self.db.execute('SELECT count(*) FROM publication_rows').fetchone()[0])

    def iter_publication_rows(self) -> Iterator[dict[str, Any]]:
        for row in self.db.execute(
            "SELECT row_json,rank,rank_kind FROM publication_rows ORDER BY rank_kind,rank,item_key"
        ):
            value = json.loads(row['row_json'])
            value['rank'] = int(row['rank'])
            value['rank_kind'] = row['rank_kind']
            value['item']['rank'] = int(row['rank'])
            if row['rank_kind'] == 'research_only':
                value['item']['research_only'] = True
            yield value

    def publication_product_counts(self) -> Counter[str]:
        counts: Counter[str] = Counter()
        for row in self.db.execute('SELECT row_json FROM publication_rows'):
            value = json.loads(row['row_json'])
            counts[str(value['firm'])] += 1
        return counts

    def mark_processing(self, batch: Iterable[Mapping[str, Any]]) -> None:
        now = utc_now()
        with self.db:
            self.db.executemany(
                "UPDATE inventory SET status='processing',attempts=attempts+1,started_at=? WHERE position=?",
                [(now, row["__position"]) for row in batch],
            )

    def save_outcomes(self, outcomes: Iterable[Mapping[str, Any]]) -> None:
        now = utc_now()
        values = []
        for outcome in outcomes:
            status = str(outcome["status"])
            values.append((status, canonical(outcome), now, int(outcome["position"])))
        with self.db:
            self.db.executemany(
                "UPDATE inventory SET status=?,outcome_json=?,finished_at=? WHERE position=?",
                values,
            )

    def counts(self) -> dict[str, int]:
        result = {key: 0 for key in ("pending", "processing", "replayed", "excluded", "failed")}
        result.update({row["status"]: row["n"] for row in self.db.execute(
            "SELECT status,count(*) n FROM inventory GROUP BY status")})
        return result

    def outcomes(self) -> Iterator[tuple[int, dict[str, Any]]]:
        for row in self.db.execute(
            "SELECT position,outcome_json FROM inventory WHERE outcome_json IS NOT NULL ORDER BY position"
        ):
            yield int(row["position"]), json.loads(row["outcome_json"])


def _reset_worker_cache() -> None:
    try:
        from src.data.loader import DataLoader
        DataLoader.clear_cache()
    except Exception:
        # The replay still creates a fresh loader.  Cache cleanup is a memory
        # bound, not permission to hide a replay failure.
        pass


def preflight_refresh_candidate(winner: Mapping[str, Any], data_loader: Any) -> dict[str, Any]:
    """Run the capture preflight against this run's pinned snapshot.

    Keeping this call in the refresh worker makes the ordering explicit: an
    incomplete instrument is accounted for before ``replay_candidate`` can
    enter strategy signal generation or the corrected backtester.
    """
    symbol = str(winner['instrument_id']).split('.')[0]
    return preflight_market_session_coverage(winner, data_loader.get_data(symbol))


def replay_batch(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Worker entry point. Unknown exceptions are explicit failed outcomes."""
    _reset_worker_cache()
    data_dir = str(rows[0].pop("__data_dir", "")) if rows else ""
    from src.data.loader import DataLoader
    loader = DataLoader(nt_exports_dir=data_dir or None, strict_nt_exports=True)
    results: list[dict[str, Any]] = []
    for encoded in rows:
        encoded.pop("__data_dir", None)
        position = int(encoded.pop("__position"))
        winner_id = str(encoded.get("winner_id"))
        started = time.monotonic()
        try:
            coverage_preflight = preflight_refresh_candidate(encoded, loader)
            value = replay_candidate(
                encoded, data_loader=loader, coverage_preflight=coverage_preflight
            )
            outcome = {"position": position, "winner_id": winner_id,
                       "status": "replayed", "value": value}
        except CandidateExclusion as exc:
            outcome = {"position": position, "winner_id": winner_id,
                       "status": "excluded", "reasons": [exc.reason],
                       "detail": exc.detail or str(exc)}
        except Exception as exc:  # returned to the parent; never reclassified
            outcome = {"position": position, "winner_id": winner_id,
                       "status": "failed", "error_type": type(exc).__name__,
                       "detail": str(exc), "traceback": traceback.format_exc(limit=20)}
        outcome["runtime_seconds"] = round(time.monotonic() - started, 6)
        results.append(outcome)
    _reset_worker_cache()
    return results


def run_workers(store: RunStore, *, workers: int, batch_size: int,
                data_dir: Path) -> None:
    batches = store.iter_pending_batches(batch_size)
    exhausted = False
    submitted = 0
    completed = 0
    started = time.monotonic()
    with ProcessPoolExecutor(max_workers=workers) as pool:
        active: dict[Any, list[dict[str, Any]]] = {}
        while not exhausted or active:
            while not exhausted and len(active) < workers * 2:
                try:
                    batch = next(batches)
                except StopIteration:
                    exhausted = True
                    break
                for row in batch:
                    row["__data_dir"] = str(data_dir)
                store.mark_processing(batch)
                active[pool.submit(replay_batch, batch)] = batch
                submitted += 1
            done, _ = wait(active, return_when=FIRST_COMPLETED)
            for future in done:
                batch = active.pop(future)
                try:
                    outcomes = future.result()
                except Exception as exc:
                    outcomes = [{"position": row["__position"],
                        "winner_id": str(row.get("winner_id")), "status": "failed",
                        "error_type": type(exc).__name__, "detail": str(exc),
                        "traceback": traceback.format_exc(limit=20)} for row in batch]
                store.save_outcomes(outcomes)
                completed += len(outcomes)
                counts = store.counts()
                elapsed = max(time.monotonic() - started, 0.001)
                print(canonical({"event": "capture_progress", "completed_this_run": completed,
                    "total_batches": None, "submitted_batches": submitted,
                    "rate_per_minute": round(completed * 60 / elapsed, 2), **counts}), flush=True)


def write_evidence_artifact(store: RunStore, run_dir: Path, meta: Mapping[str, Any]) -> tuple[Path, str]:
    artifact = run_dir / "evidence.jsonl.gz"
    temporary = artifact.with_suffix(artifact.suffix + ".tmp")
    with temporary.open("wb") as raw:
        with gzip.GzipFile(filename="evidence.jsonl", mode="wb", fileobj=raw, mtime=0) as zipped:
            zipped.write((canonical({"kind": "header", "schema": RUN_SCHEMA, "run": meta}) + "\n").encode())
            for position, outcome in store.outcomes():
                zipped.write((canonical({"kind": "outcome", "position": position, **outcome}) + "\n").encode())
            zipped.write((canonical({"kind": "footer", "counts": store.counts()}) + "\n").encode())
        raw.flush()
        os.fsync(raw.fileno())
    os.replace(temporary, artifact)
    os.chmod(artifact, 0o600)
    hasher = hashlib.sha256()
    with artifact.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            hasher.update(chunk)
    return artifact, hasher.hexdigest()


def _parse_utc_timestamp(value: Any, *, field: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be an ISO-8601 timestamp") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"{field} must include a timezone")
    return parsed.astimezone(timezone.utc)


def _artifact_for_completed_run(run_dir: Path, receipt: Mapping[str, Any]) -> tuple[Path, str]:
    """Verify the exact local evidence artifact before any archive/delete call."""
    artifact_value = receipt.get("artifact")
    if not isinstance(artifact_value, str) or not artifact_value:
        raise RuntimeError(f"published run {run_dir.name} has no artifact path")
    run_root = run_dir.resolve()
    raw_artifact = Path(artifact_value)
    raw_artifact = run_dir / raw_artifact if not raw_artifact.is_absolute() else raw_artifact
    if raw_artifact.is_symlink():
        raise RuntimeError(f"published run {run_dir.name} evidence artifact is a symlink")
    artifact = raw_artifact.resolve()
    expected = (run_dir / "evidence.jsonl.gz").resolve()
    if artifact != expected or not artifact.is_relative_to(run_root):
        raise RuntimeError(f"published run {run_dir.name} artifact is not its exact local evidence file")
    if not artifact.is_file() or artifact.is_symlink():
        raise RuntimeError(f"published run {run_dir.name} evidence artifact is missing or unsafe")
    expected_hash = receipt.get("artifact_sha256")
    if (not isinstance(expected_hash, str) or len(expected_hash) != 64
            or any(character not in "0123456789abcdef" for character in expected_hash)):
        raise RuntimeError(f"published run {run_dir.name} has no valid artifact SHA256")
    hasher = hashlib.sha256()
    try:
        with artifact.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                hasher.update(chunk)
        if hasher.hexdigest() != expected_hash:
            raise RuntimeError(f"published run {run_dir.name} artifact SHA256 mismatch")
        with gzip.open(artifact, "rb") as handle:
            while handle.read(1024 * 1024):
                pass
    except (OSError, EOFError, gzip.BadGzipFile) as exc:
        raise RuntimeError(f"published run {run_dir.name} evidence gzip is corrupt") from exc
    return artifact, expected_hash


def _write_json_atomic(path: Path, value: Mapping[str, Any]) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")
    os.replace(temporary, path)
    os.chmod(path, 0o600)


def prune_completed_runs(run_root: Path, *, keep: int, current: Path,
                         now: datetime | None = None) -> list[str]:
    """Remove only archived local runs older than the seven-day evidence window."""
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    published_total = 0
    completed: list[tuple[datetime, Path]] = []
    for child in run_root.iterdir():
        receipt = child / "completion.json"
        if child == current or not child.is_dir() or child.is_symlink() or not receipt.is_file():
            continue
        try:
            value = json.loads(receipt.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(value, dict) or value.get("status") != "published":
            continue
        published_total += 1
        if not value.get("archived_at"):
            continue
        try:
            archived_at = _parse_utc_timestamp(value["archived_at"], field="archived_at")
        except ValueError:
            continue
        if now - archived_at < LOCAL_ARTIFACT_RETENTION:
            continue
        # Verify before local deletion too; an operator must never lose a
        # damaged artifact that has not been proven recoverable. Do not catch
        # this error: all verification must finish before any rmtree call.
        _artifact_for_completed_run(child, value)
        completed.append((archived_at, child))
    # The current run may not have a completion receipt when this helper is
    # called during failure cleanup; count it when it does, but never delete it.
    current_receipt = current / "completion.json"
    if current_receipt.is_file():
        try:
            if json.loads(current_receipt.read_text()).get("status") == "published":
                published_total += 1
        except (OSError, json.JSONDecodeError, AttributeError):
            pass
    # Oldest first: delete only enough verified archived runs to reach the
    # configured total, while recent/unarchived runs can safely keep the local
    # count above the target.
    completed.sort()
    removed: list[str] = []
    for _, path in completed:
        if published_total - len(removed) <= keep:
            break
        shutil.rmtree(path)
        removed.append(path.name)
    return removed


def compact_item(item: Mapping[str, Any], *, artifact_sha256: str) -> dict[str, Any]:
    """Keep query/display evidence in Postgres; full evidence stays in artifact."""
    value = json.loads(canonical(item))
    strategy = dict(value.get("strategy") or {})
    strategy.pop("parameters", None)
    research = dict(value.get("research") or {})
    provenance = dict(research.get("provenance") or {})
    dataset = dict(provenance.get("dataset") or {})
    provenance = {
        "dataset": {key: dataset.get(key) for key in
            ("dataset_hash", "start", "end", "data_end_timestamp", "policy_version")
            if dataset.get(key) is not None},
        "candidate_availability": provenance.get("candidate_availability"),
        "instrument_availability": provenance.get("instrument_availability"),
        "artifact_sha256": artifact_sha256,
    }
    research["provenance"] = provenance
    return {**value, "strategy": strategy, "research": research,
            "evidence_storage": "checksummed_gzip_jsonl"}


def publication_summary(store: RunStore, meta: Mapping[str, Any], receipt: Mapping[str, Any],
                        artifact_sha256: str, runtime_seconds: float) -> tuple[dict[str, Any], int]:
    exclusion_reasons: Counter[str] = Counter()
    scenario_reasons: Counter[str] = Counter()
    published_winners: set[str] = set()
    scenario_excluded = 0
    excluded_winners = 0
    expected_products = {
        (product.firm, product.account_size, product.plan)
        for product in DISCOVERY_EVALUATION_PRODUCTS
    }
    store.clear_publication_rows()
    publication_batch: list[dict[str, Any]] = []
    for _, outcome in store.outcomes():
        if outcome["status"] == "excluded":
            excluded_winners += 1
            exclusion_reasons.update(str(reason) for reason in outcome.get("reasons", []))
        elif outcome["status"] == "replayed":
            value = outcome["value"]
            winner_id = str(value["winner_id"])
            published_winners.add(winner_id)
            represented_products: Counter[tuple[Any, Any, Any]] = Counter()
            for scenario in value.get("scenarios", []):
                product = scenario.get("product") or {}
                represented_products[(product.get("firm"), product.get("account_size"), product.get("plan"))] += 1
                mapped = map_candidate({**value, **scenario}, str(meta["started_at"]),
                                       thresholds=DIAGNOSTIC_THRESHOLDS)
                compact = compact_item(mapped, artifact_sha256=artifact_sha256)
                product = compact["product"]
                strategy = compact["strategy"]
                forward = compact["research"]["forward"]
                recent = compact["research"]["recent"]
                objective = compact.get("objective") or {}
                publication_batch.append({
                    "item_key": compact["candidate_id"], "winner_id": compact["winner_id"],
                    "firm": product["firm"], "product": product["product"],
                    "plan": product["plan"], "account_type": product["account_type"],
                    "goal": product["goal"], "account_size": product["account_size"],
                    "platform": product["platform"], "drawdown_type": product["drawdown_type"],
                    "instrument": strategy["instrument"], "session": strategy["session"],
                    "objective_name": objective.get("name"), "objective_value": objective.get("value"),
                    "objective_positive": bool(objective.get("positive")),
                    "survival_probability": forward.get("survival_probability"),
                    "failure_probability": forward.get("failure_probability"),
                    "net_result": recent.get("net_profit"), "max_drawdown": recent.get("max_drawdown"),
                    "selector": {
                        "firm": product["firm"], "goal": product["goal"],
                        "product": product["product"], "plan": product["plan"],
                        "account_type": product["account_type"],
                        "drawdown_type": product["drawdown_type"],
                        "platform": product["platform"],
                        "instrument": strategy["instrument"],
                        "session": strategy["session"],
                        "account_size": product["account_size"],
                    },
                    "item": compact,
                })
                if len(publication_batch) >= MAX_STAGE_BATCH:
                    store.save_publication_rows(publication_batch)
                    publication_batch = []
            for exclusion in value.get("scenario_exclusions", []):
                product = exclusion.get("product") or {}
                represented_products[(product.get("firm"), product.get("account_size"), product.get("plan"))] += 1
                scenario_excluded += 1
                scenario_reasons[str(exclusion.get("reason") or "unknown")] += 1
            if set(represented_products) != expected_products or any(
                    count != 1 for count in represented_products.values()):
                raise RuntimeError(
                    f"winner {winner_id} does not reconcile every discovery product: "
                    f"expected={sorted(expected_products)} actual={dict(represented_products)}"
                )
    store.save_publication_rows(publication_batch)
    store.rank_publication_rows()
    row_count = store.publication_row_count()
    product_counts = store.publication_product_counts()
    publication_id = str(uuid.UUID(str(meta["run_id"])))
    source_cutoff = None
    for _, outcome in store.outcomes():
        if outcome.get("status") == "replayed" and outcome.get("value", {}).get("data_end"):
            cutoff = str(outcome["value"]["data_end"])
            source_cutoff = cutoff if source_cutoff is None else min(source_cutoff, cutoff)
    source_cutoff = source_cutoff or receipt.get("session_cutoff") or receipt.get("completed_at")
    payload = {
        "contract_version": PUBLICATION_CONTRACT,
        "publication_id": publication_id,
        "as_of": source_cutoff,
        "source": {
            "snapshot_id": "market-data-generation:" + str(meta["data_generation_id"]),
            "snapshot_hash": str(meta["data_generation_id"]),
            "inventory_hash": meta["inventory_hash"],
            "revision": meta["source_revision"],
            "data_generation_id": meta["data_generation_id"],
            "session_cutoff": source_cutoff,
            "artifact_sha256": artifact_sha256,
            "available_at": meta["started_at"],
        },
        "policy": {"version": POLICY, "objective": "eval_pass_probability",
            "validation_status": "not_required", "thresholds": DIAGNOSTIC_THRESHOLDS,
            "storage": "normalized_rows/v1"},
        "population": {
            "candidate_count": row_count,
            "winner_inventory_count": int(meta["inventory_count"]),
            "published_winner_count": len(published_winners),
            "winner_excluded_count": excluded_winners,
            "winner_exclusion_reasons": dict(sorted(exclusion_reasons.items())),
            "scenario_excluded_count": scenario_excluded,
            "scenario_exclusion_reasons": dict(sorted(scenario_reasons.items())),
            "product_catalog_count": len(DISCOVERY_EVALUATION_PRODUCTS),
            "product_candidate_counts": dict(sorted(product_counts.items())),
            "accounted_winner_count": store.counts()["replayed"] + store.counts()["excluded"],
            "unprocessed_count": store.counts()["pending"] + store.counts()["processing"],
            "failed_count": store.counts()["failed"],
        },
        "refresh": {"run_id": meta["run_id"], "runtime_seconds": runtime_seconds,
            "worker_count": meta["workers"], "artifact_sha256": artifact_sha256,
            "completed_at": meta["completed_at"]},
    }
    return payload, row_count


@contextmanager
def publisher_connection(url: str):
    engine = create_engine(url, pool_pre_ping=True, connect_args={"connect_timeout": 10})
    try:
        with engine.begin() as connection:
            connection.execute(text("SET LOCAL statement_timeout = '120s'"))
            connection.execute(text("SET LOCAL lock_timeout = '10s'"))
            yield connection
    finally:
        engine.dispose()


@contextmanager
def retention_connection(url: str):
    """Open the separate least-privilege retention database credential."""
    engine = create_engine(url, pool_pre_ping=True, connect_args={"connect_timeout": 10})
    try:
        with engine.begin() as connection:
            connection.execute(text("SET LOCAL statement_timeout = '300s'"))
            connection.execute(text("SET LOCAL lock_timeout = '10s'"))
            yield connection
    finally:
        engine.dispose()


def _archive_completed_runs(run_root: Path, *, retention_url: str,
                            current: Path | None = None,
                            now: datetime | None = None) -> int:
    """Archive DB hot rows only after proving every local source artifact.

    The newest two completed publications remain in the normalized hot tier.
    All older published receipts are verified up front, so one missing or
    corrupt artifact prevents *any* retention delete call in this pass.
    """
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    published: list[tuple[datetime, Path, dict[str, Any]]] = []
    for child in run_root.iterdir():
        receipt_path = child / "completion.json"
        if not child.is_dir() or child.is_symlink() or not receipt_path.is_file():
            continue
        try:
            receipt = json.loads(receipt_path.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"cannot read completed run receipt {receipt_path}") from exc
        if not isinstance(receipt, dict):
            raise RuntimeError(f"completed run receipt {receipt_path} is not an object")
        if receipt.get("status") != "published":
            continue
        # The DB routine is idempotent, but re-calling it would reset the
        # local seven-day retention clock on every daily run.
        if receipt.get("archive_status") == "archived":
            continue
        completed_at = _parse_utc_timestamp(receipt.get("completed_at"), field="completed_at")
        published.append((completed_at, child, receipt))
    published.sort(key=lambda item: (item[0], item[1].name), reverse=True)
    candidates = published[2:]
    if not candidates:
        return 0

    verified: list[tuple[Path, Path, str, str]] = []
    # This complete pass is deliberately before opening the retention writer:
    # missing/corrupt local evidence must cause zero DB deletes.
    for _, run_dir, receipt in candidates:
        _, artifact_hash = _artifact_for_completed_run(run_dir, receipt)
        publication_id = receipt.get("publication_id")
        try:
            publication_id = str(uuid.UUID(str(publication_id)))
        except (ValueError, AttributeError, TypeError) as exc:
            raise RuntimeError(f"published run {run_dir.name} has invalid publication_id") from exc
        verified.append((run_dir, run_dir / "completion.json", publication_id, artifact_hash))

    archived = 0
    for run_dir, receipt_path, publication_id, artifact_hash in verified:
        with retention_connection(retention_url) as db:
            result = db.execute(text("""
                SELECT public.ralph_prune_discovery_publication_hot_tier(
                    CAST(:publication_id AS uuid), :artifact_sha256)
            """), {"publication_id": publication_id,
                   "artifact_sha256": artifact_hash}).scalar_one()
        if result is not True:
            raise RuntimeError(f"retention prune did not confirm publication {publication_id}")
        receipt = json.loads(receipt_path.read_text())
        receipt["archived_at"] = now.isoformat()
        receipt["archive_status"] = "archived"
        _write_json_atomic(receipt_path, receipt)
        archived += 1
    return archived


def archive_completed_runs(run_root: Path, *, retention_url: str,
                           current: Path | None = None,
                           now: datetime | None = None,
                           failure_writer_url: str | None = None) -> int:
    """Run retention and record retryable errors through the writer role."""
    try:
        return _archive_completed_runs(
            run_root, retention_url=retention_url, current=current, now=now
        )
    except Exception as exc:
        run_id = run_root.name
        if current is not None:
            try:
                receipt = json.loads((current / "completion.json").read_text())
                run_id = str(receipt.get("run_id") or run_id)
            except (OSError, ValueError, TypeError):
                pass
        record_failure_event(
            failure_writer_url, attempt_id=None, run_id=run_id,
            stage="retention", failure_code="retention_error", detail=exc,
            retryable=True,
            metadata={"run_root": str(run_root), "retention_url_configured": bool(retention_url)},
        )
        raise


def _publish_normalized(payload: Mapping[str, Any], rows: Iterable[dict[str, Any]], *,
                        item_count: int, writer_url: str, meta: Mapping[str, Any],
                        artifact_sha256: str) -> tuple[str, int]:
    """Stage through bounded definer calls, then atomically commit/fence latest."""
    run_id = str(meta["run_id"])
    expected_batches = (item_count + MAX_STAGE_BATCH - 1) // MAX_STAGE_BATCH
    attempt_metadata = {"source": payload["source"], "refresh": payload["refresh"],
                        "publication_id": payload["publication_id"]}
    with publisher_connection(writer_url) as db:
        returned = db.execute(text("""
            SELECT public.ralph_create_discovery_refresh_attempt(
                :idempotency_key, :source_revision, :snapshot_id, :snapshot_hash,
                CAST(:as_of AS timestamptz), :inventory_hash, :item_count,
                :batch_count, CAST(:metadata AS jsonb))
        """), {"idempotency_key": run_id, "source_revision": meta["source_revision"],
            "snapshot_id": payload["source"]["snapshot_id"],
            "snapshot_hash": payload["source"]["snapshot_hash"],
            "as_of": payload["as_of"], "inventory_hash": meta["inventory_hash"],
            "item_count": item_count, "batch_count": expected_batches,
            "metadata": canonical(attempt_metadata)}).scalar_one()
        attempt_id = str(returned)
    batch_no = 0
    batch: list[dict[str, Any]] = []
    for row in rows:
        batch.append(row)
        if len(batch) < MAX_STAGE_BATCH:
            continue
        batch_no += 1
        with publisher_connection(writer_url) as db:
            db.execute(text("SELECT public.ralph_stage_discovery_refresh_batch(CAST(:attempt_id AS uuid), :batch_no, CAST(:items AS jsonb))"),
                       {"attempt_id": attempt_id, "batch_no": batch_no,
                        "items": canonical(batch)})
        batch = []
    if batch:
        batch_no += 1
        with publisher_connection(writer_url) as db:
            db.execute(text("SELECT public.ralph_stage_discovery_refresh_batch(CAST(:attempt_id AS uuid), :batch_no, CAST(:items AS jsonb))"),
                       {"attempt_id": attempt_id, "batch_no": batch_no,
                        "items": canonical(batch)})
    with publisher_connection(writer_url) as db:
        manifest_hash = str(db.execute(text(
            "SELECT public.ralph_discovery_refresh_manifest(CAST(:attempt_id AS uuid))"
        ), {"attempt_id": attempt_id}).scalar_one())
        publication_id = db.execute(text("""
            SELECT public.ralph_commit_discovery_publication(
                CAST(:attempt_id AS uuid), CAST(:publication_id AS uuid),
                :contract_version, :policy_version, CAST(:policy AS jsonb),
                CAST(:population AS jsonb), :manifest_hash)
        """), {"attempt_id": attempt_id, "publication_id": payload["publication_id"],
            "contract_version": payload["contract_version"], "policy_version": POLICY,
            "policy": canonical(payload["policy"]), "population": canonical(payload["population"]),
            "manifest_hash": manifest_hash}).scalar_one()
    # Retention is an operator-controlled follow-up, not part of the
    # publication transaction.  In particular, older database revisions did
    # not expose a no-argument prune routine to this writer role.
    return str(publication_id), 0


def publish_normalized(payload: Mapping[str, Any], rows: Iterable[dict[str, Any]], *,
                       item_count: int, writer_url: str, meta: Mapping[str, Any],
                       artifact_sha256: str) -> tuple[str, int]:
    """Publish and append a retryable event if the writer stage fails."""
    try:
        return _publish_normalized(
            payload, rows, item_count=item_count, writer_url=writer_url,
            meta=meta, artifact_sha256=artifact_sha256,
        )
    except Exception as exc:
        record_failure_event(
            writer_url, attempt_id=None, run_id=str(meta.get("run_id") or "unfrozen"),
            stage="publish", failure_code="publish_error", detail=exc,
            retryable=True,
            metadata={"publication_id": payload.get("publication_id"),
                      "item_count": item_count},
        )
        raise


def freeze_inventory(receipt: Mapping[str, Any], revision: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    with get_db() as db:
        db.execute(text("SET TRANSACTION READ ONLY"))
        inventory = [dict(row._mapping) for row in db.execute(text(discovery_inventory_query()))]
    validate_inventory_partition_coverage(receipt, inventory)
    encoded = _jsonable(inventory)
    inventory_hash = digest(encoded)
    generation = _receipt_generation(receipt)
    run_name = canonical({"schema": RUN_SCHEMA, "source_revision": revision,
        "inventory_hash": inventory_hash, "data_generation_id": generation,
        "replay_context": REPLAY_CONTEXT,
        "products": [product.as_dict() for product in DISCOVERY_EVALUATION_PRODUCTS]})
    run_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "ralph:discovery-refresh:" + sha256_bytes(run_name.encode())))
    return inventory, {"run_id": run_id, "inventory_hash": inventory_hash,
        "inventory_count": len(inventory), "data_generation_id": generation}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--receipt", type=Path, default=DEFAULT_RECEIPT)
    parser.add_argument("--cache-root", type=Path,
                        default=Path(os.environ.get("DISCOVERY_REFRESH_CACHE_ROOT", DEFAULT_CACHE_ROOT)))
    parser.add_argument("--run-root", type=Path, default=DEFAULT_RUN_ROOT)
    parser.add_argument("--workers", type=int, default=DEFAULT_WORKERS)
    parser.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE)
    parser.add_argument("--publish", action="store_true")
    parser.add_argument("--max-failures", type=int, default=0)
    parser.add_argument("--retain-successful-runs", type=int, default=7)
    args = parser.parse_args()
    if not 1 <= args.workers <= MAX_WORKERS:
        parser.error(f"workers must be in [1,{MAX_WORKERS}]")
    if not 1 <= args.batch_size <= 500:
        parser.error("batch-size must be in [1,500]")
    if args.max_failures != 0:
        parser.error("max-failures is fixed at zero; transient failures may not be published")
    if args.retain_successful_runs < 2:
        parser.error("retain-successful-runs must be at least 2")

    retention_url = os.environ.get("DISCOVERY_RETENTION_DATABASE_URL", "").strip()
    writer_url = os.environ.get("DISCOVERY_PUBLISH_DATABASE_URL", "").strip()
    if args.publish and not writer_url:
        raise RuntimeError(
            "DISCOVERY_PUBLISH_DATABASE_URL is required for --publish; "
            "capture will not start without the narrow publication credential"
        )
    if args.publish and not retention_url:
        raise RuntimeError(
            "DISCOVERY_RETENTION_DATABASE_URL is required for --publish; "
            "retention must use its separate credential"
        )
    started_monotonic = time.monotonic()
    unfrozen_run_id = "unfrozen-" + str(uuid.uuid4())
    try:
        receipt = load_and_validate_receipt(args.receipt, cache_root=args.cache_root)
        revision = source_revision()
        inventory, identity = freeze_inventory(receipt, revision)
    except Exception as exc:
        record_failure_event(
            writer_url if args.publish else None, attempt_id=None,
            run_id=unfrozen_run_id, stage="capture", failure_code="capture_preflight_error",
            detail=exc, metadata={"receipt": str(args.receipt), "run_root": str(args.run_root)},
        )
        raise
    run_dir = args.run_root / identity["run_id"]
    run_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(run_dir, 0o700)
    data_dir = materialize_generation(receipt, run_dir, cache_root=args.cache_root)
    meta = {"schema": RUN_SCHEMA, **identity, "source_revision": revision,
        "replay_context": REPLAY_CONTEXT, "started_at": utc_now(),
        "workers": args.workers, "batch_size": args.batch_size,
        "product_catalog_hash": digest([p.as_dict() for p in DISCOVERY_EVALUATION_PRODUCTS])}
    store = RunStore(run_dir / "progress.sqlite3")
    try:
        eligible, initially_excluded = classify_inventory(inventory)
        eligible_ids = {str(row["winner_id"]) for row in eligible}
        excluded_by_id = {str(row["winner_id"]): row for row in initially_excluded}
        def inventory_rows():
            for position, row in enumerate(inventory):
                winner_id = str(row.get("winner_id"))
                if winner_id in eligible_ids:
                    yield position, row, "pending", None
                else:
                    exclusion = excluded_by_id[winner_id]
                    yield position, row, "excluded", {"position": position,
                        "winner_id": winner_id, "status": "excluded",
                        "reasons": exclusion.get("reasons", []), "detail": "inventory_preflight"}
        store.initialize(meta, inventory_rows())
        # The persisted started_at is authoritative on resume.
        meta = store.get_meta()
        prior_completion = run_dir / "completion.json"
        if prior_completion.is_file():
            prior = json.loads(prior_completion.read_text())
            if prior.get("run_id") == meta["run_id"] and prior.get("status") == "published":
                archived_count = 0
                if args.publish:
                    archived_count = archive_completed_runs(
                        args.run_root, retention_url=retention_url, current=run_dir,
                        failure_writer_url=writer_url,
                    )
                    prune_completed_runs(
                        args.run_root, keep=args.retain_successful_runs,
                        current=run_dir,
                    )
                print(canonical({"event": "refresh_noop", "reason": "identical_run_already_published",
                    "run_id": meta["run_id"], "publication_id": prior.get("publication_id"),
                    "archived_publication_count": archived_count}), flush=True)
                return 0
        print(canonical({"event": "capture_start", **identity,
            "eligible": len(eligible), "initially_excluded": len(initially_excluded),
            "workers": args.workers, "batch_size": args.batch_size}), flush=True)
        run_workers(store, workers=args.workers, batch_size=args.batch_size,
                    data_dir=data_dir)
        counts = store.counts()
        if counts["pending"] or counts["processing"] or counts["failed"]:
            record_failure_event(
                writer_url if args.publish else None, attempt_id=None,
                run_id=str(meta["run_id"]), stage="capture", failure_code="capture_incomplete",
                detail="capture did not reach a publishable terminal population",
                metadata={"counts": counts},
            )
            print(canonical({"event": "capture_incomplete", **counts}), flush=True)
            return 2
        completed_at = store.set_meta_once("completed_at", utc_now())
        runtime = store.set_meta_once(
            "runtime_seconds", round(time.monotonic() - started_monotonic, 6))
        meta = store.get_meta()
        artifact, artifact_hash = write_evidence_artifact(store, run_dir, meta)
        payload, publication_row_count = publication_summary(
            store, meta, receipt, artifact_hash, runtime
        )
        if identity["inventory_count"] and not payload["population"]["published_winner_count"]:
            raise RuntimeError("catastrophic publication input: no winner has a supported scenario")
        metadata_path = run_dir / "publication-metadata.json"
        metadata_path.write_text(json.dumps(payload, indent=2, sort_keys=True, allow_nan=False) + "\n")
        os.chmod(metadata_path, 0o600)
        outcome = {"schema": "discovery-refresh-receipt/v1", "run_id": meta["run_id"],
            "status": "captured", "completed_at": completed_at, "counts": counts,
            "artifact": str(artifact), "artifact_sha256": artifact_hash,
            "publication_id": payload["publication_id"], "candidate_count": publication_row_count,
            "runtime_seconds": runtime,
            "max_rss_mb": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024}
        if args.publish:
            published_id, _ = publish_normalized(
                payload, store.iter_publication_rows(), item_count=publication_row_count,
                writer_url=writer_url, meta=meta, artifact_sha256=artifact_hash)
            outcome.update(status="published", publication_id=published_id)
        receipt_path = run_dir / "completion.json"
        _write_json_atomic(receipt_path, outcome)
        if args.publish:
            archived_count = archive_completed_runs(
                args.run_root, retention_url=retention_url, current=run_dir,
                failure_writer_url=writer_url,
            )
            outcome["archived_publication_count"] = archived_count
            _write_json_atomic(receipt_path, outcome)
        removed = prune_completed_runs(args.run_root, keep=args.retain_successful_runs,
                                       current=run_dir)
        if removed:
            print(canonical({"event": "retention_pruned", "removed_run_ids": removed}), flush=True)
        print(canonical({"event": "refresh_complete", **outcome}), flush=True)
        return 0
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
