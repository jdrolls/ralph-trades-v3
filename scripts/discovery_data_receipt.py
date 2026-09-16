#!/usr/bin/env python3
"""Build an immutable identity/coverage receipt for the stitched bar cache.

The IBKR backfill writes ``*_stitched.parquet`` files in the live cache.  A
successful process exit alone does not prove that a coherent data generation
exists: a file can be missing, corrupt, or replaced while it is being read.
This helper reads the canonical cache as one stable snapshot, records byte
identity and time coverage for every instrument, and publishes the result by
atomic rename.

The content identity deliberately excludes producer timestamps.  Re-running a
successful backfill over unchanged bytes therefore yields the same generation
identity, while the producer run metadata still records the successful run
that created the receipt.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
import re
import stat
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Collection, Mapping


SCHEMA_VERSION = 1
RECEIPT_TYPE = "market_data_generation"
FILE_PATTERN = "*_stitched.parquet"
_SYMBOL_RE = re.compile(r"^(?P<symbol>[A-Za-z0-9]+)_stitched\.parquet$")
_REQUIRED_COLUMNS = ("Open", "High", "Low", "Close", "Volume")


class ReceiptError(RuntimeError):
    """The cache could not be proven to be a valid stable generation."""


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _timestamp(value: Any) -> str:
    """Return a canonical UTC timestamp suitable for receipt JSON."""
    # Imported lazily so CLI argument/path validation remains stdlib-only.
    try:
        converted = value.to_pydatetime() if hasattr(value, "to_pydatetime") else value
        if converted.tzinfo is None:
            converted = converted.replace(tzinfo=timezone.utc)
        converted = converted.astimezone(timezone.utc)
        return converted.isoformat().replace("+00:00", "Z")
    except (AttributeError, TypeError, ValueError) as exc:
        raise ReceiptError(f"invalid market-data timestamp: {value!r}") from exc


def _canonical_json(value: Mapping[str, Any]) -> bytes:
    return (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode()


def _canonical_text(value: Mapping[str, Any]) -> str:
    """Canonical JSON text for cross-process receipt-hash verification."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _fsync_directory(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _atomic_write_json(payload: Mapping[str, Any], destination: Path, *, replace: bool = True) -> None:
    """Write JSON durably without ever exposing a partial final file."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.parent.is_symlink() or destination.is_symlink():
        raise ReceiptError(f"receipt path is a symlink: {destination}")
    encoded = _canonical_json(payload)
    fd, raw_temp = tempfile.mkstemp(
        prefix=f".{destination.name}.", suffix=".tmp", dir=destination.parent
    )
    temporary = Path(raw_temp)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        if replace:
            os.replace(temporary, destination)
        else:
            # A check followed by os.replace would let concurrent successful
            # producers rewrite an already immutable generation.  A same-
            # directory hard-link is the atomic exclusive-create primitive we
            # need here; the temporary inode remains private until the link.
            try:
                os.link(temporary, destination)
            except FileExistsError:
                return
            temporary.unlink(missing_ok=True)
        _fsync_directory(destination.parent)
    finally:
        temporary.unlink(missing_ok=True)


def _open_regular(path: Path):
    if path.is_symlink() or path.parent.is_symlink():
        raise ReceiptError(f"cache artifact is a symlink: {path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise ReceiptError(f"cannot securely open cache artifact {path}: {exc}") from exc
    handle = os.fdopen(fd, "rb")
    before = os.fstat(handle.fileno())
    if not stat.S_ISREG(before.st_mode):
        handle.close()
        raise ReceiptError(f"cache artifact is not a regular file: {path}")
    return handle, before


def _read_frame_coverage(handle: Any, path: Path) -> tuple[int, str, str]:
    """Read and validate the complete required OHLCV boundary contract."""
    try:
        import pandas as pd
        import numpy as np

        handle.seek(0)
        frame = pd.read_parquet(handle, columns=list(_REQUIRED_COLUMNS))
        if frame.empty or len(frame.index) == 0:
            raise ReceiptError(f"empty market-data artifact: {path.name}")
        missing = [column for column in _REQUIRED_COLUMNS if column not in frame.columns]
        if missing:
            raise ReceiptError(
                f"market-data artifact {path.name} is missing required OHLCV columns: "
                f"{', '.join(missing)}"
            )
        index = pd.to_datetime(frame.index, utc=True, errors="raise")
        if index.hasnans or index.has_duplicates or not index.is_monotonic_increasing:
            raise ReceiptError(f"invalid market-data index: {path.name}")
        try:
            values = frame.loc[:, list(_REQUIRED_COLUMNS)].apply(
                pd.to_numeric, errors="coerce"
            ).to_numpy(dtype="float64")
        except (TypeError, ValueError) as exc:
            raise ReceiptError(f"non-numeric OHLCV values in {path.name}") from exc
        if not np.isfinite(values).all():
            raise ReceiptError(f"non-finite OHLCV values in {path.name}")
        opens, highs, lows, closes, volumes = values.T
        if (highs < np.maximum.reduce((opens, closes, lows))).any():
            raise ReceiptError(f"High is below an OHLC value in {path.name}")
        if (lows > np.minimum.reduce((opens, closes, highs))).any():
            raise ReceiptError(f"Low is above an OHLC value in {path.name}")
        if (volumes < 0).any():
            raise ReceiptError(f"negative Volume in {path.name}")
        return len(index), _timestamp(index[0]), _timestamp(index[-1])
    except ReceiptError:
        raise
    except Exception as exc:
        raise ReceiptError(f"unreadable stitched cache {path.name}: {exc}") from exc


def _inspect_artifact(path: Path) -> dict[str, Any]:
    """Hash and inspect one artifact while proving it did not change."""
    handle, before = _open_regular(path)
    try:
        digest = hashlib.sha256()
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
        rows, start, end = _read_frame_coverage(handle, path)
        after_fd = os.fstat(handle.fileno())
    finally:
        handle.close()
    try:
        after_path = path.stat()
    except OSError as exc:
        raise ReceiptError(f"cache artifact disappeared while being read: {path}") from exc

    before_identity = (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
    if before_identity != (
        after_fd.st_dev,
        after_fd.st_ino,
        after_fd.st_size,
        after_fd.st_mtime_ns,
    ) or before_identity != (
        after_path.st_dev,
        after_path.st_ino,
        after_path.st_size,
        after_path.st_mtime_ns,
    ):
        raise ReceiptError(f"cache artifact changed while being read: {path.name}")
    match = _SYMBOL_RE.fullmatch(path.name)
    if match is None:
        raise ReceiptError(f"unexpected stitched cache filename: {path.name}")
    return {
        "symbol": match.group("symbol").upper(),
        "file": path.name,
        "size_bytes": before.st_size,
        "sha256": digest.hexdigest(),
        "rows": rows,
        "timestamp_start_utc": start,
        "timestamp_end_utc": end,
    }


def _normalise_expected_symbols(expected_symbols: Collection[str] | None) -> set[str] | None:
    if expected_symbols is None:
        return None
    normalised = {str(symbol).strip().upper() for symbol in expected_symbols if str(symbol).strip()}
    if not normalised:
        raise ReceiptError("expected active symbol set is empty")
    invalid = sorted(symbol for symbol in normalised if not re.fullmatch(r"[A-Z0-9]+", symbol))
    if invalid:
        raise ReceiptError(f"expected active symbol set contains unsafe symbols: {invalid}")
    return normalised


def _validate_cache_dir(
    cache_dir: Path, expected_symbols: Collection[str] | None = None
) -> list[Path]:
    if not cache_dir.is_dir() or cache_dir.is_symlink():
        raise ReceiptError(f"canonical cache directory is unavailable: {cache_dir}")
    paths = sorted(cache_dir.glob(FILE_PATTERN), key=lambda item: item.name)
    if not paths:
        raise ReceiptError(f"no canonical stitched parquet files found in {cache_dir}")
    expected = _normalise_expected_symbols(expected_symbols)
    if expected is not None:
        available = {
            match.group("symbol").upper()
            for path in paths
            if (match := _SYMBOL_RE.fullmatch(path.name)) is not None
        }
        missing = sorted(expected - available)
        if missing:
            raise ReceiptError(
                "canonical cache is missing active instrument artifacts: "
                + ", ".join(missing)
            )
        # Disabled/inactive symbols may remain on disk. They are intentionally
        # excluded from this generation rather than silently widening the
        # active discovery universe.
        paths = [
            path
            for path in paths
            if (match := _SYMBOL_RE.fullmatch(path.name)) is not None
            and match.group("symbol").upper() in expected
        ]
        if not paths:
            raise ReceiptError("expected active symbol set selected no cache artifacts")
    return paths


@contextmanager
def _generation_lock(output_path: Path):
    """Serialize receipt publication and preserve one coherent latest pointer."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = output_path.parent / ".generation.lock"
    if output_path.parent.is_symlink() or lock_path.is_symlink():
        raise ReceiptError(f"receipt lock path is a symlink: {lock_path}")
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(lock_path, flags, 0o600)
    except OSError as exc:
        raise ReceiptError(f"cannot open receipt generation lock {lock_path}: {exc}") from exc
    with os.fdopen(fd, "a+b") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def validate_synced_receipt(cache_dir: Path, receipt_path: Path) -> dict[str, Any]:
    """Verify a synced receipt and every referenced byte before consumption."""
    try:
        receipt_handle, _ = _open_regular(receipt_path)
        try:
            value = json.load(receipt_handle)
        finally:
            receipt_handle.close()
    except (OSError, json.JSONDecodeError) as exc:
        raise ReceiptError(f"cannot read synced receipt {receipt_path}: {exc}") from exc
    if value.get("schema_version") != SCHEMA_VERSION or value.get("receipt_type") != RECEIPT_TYPE:
        raise ReceiptError("synced receipt has an unsupported contract")
    if value.get("status") not in {"ready", "unchanged"}:
        raise ReceiptError("synced receipt is not ready")
    if not isinstance(value.get("generation_id"), str) or not re.fullmatch(
        r"[a-f0-9]{64}", value["generation_id"]
    ):
        raise ReceiptError("synced receipt has no generation identity")
    partitions = value.get("partitions")
    if not isinstance(partitions, list) or not partitions:
        raise ReceiptError("synced receipt has no partitions")
    seen_symbols: set[str] = set()
    seen_files: set[str] = set()
    for partition in partitions:
        if not isinstance(partition, dict):
            raise ReceiptError("synced receipt partition is not an object")
        name, expected = partition.get("file"), partition.get("sha256")
        symbol = partition.get("symbol")
        if not isinstance(name, str) or Path(name).name != name:
            raise ReceiptError("synced receipt has an unsafe partition path")
        match = _SYMBOL_RE.fullmatch(name)
        if (not isinstance(symbol, str) or match is None
                or symbol != symbol.upper() or match.group("symbol").upper() != symbol):
            raise ReceiptError(f"synced receipt partition identity is invalid: {name}")
        if symbol in seen_symbols or name in seen_files:
            raise ReceiptError(f"synced receipt has a duplicate partition: {name}")
        seen_symbols.add(symbol)
        seen_files.add(name)
        if not isinstance(expected, str) or not re.fullmatch(r"[a-f0-9]{64}", expected):
            raise ReceiptError(f"synced receipt partition {name} has no SHA-256")
        if not isinstance(partition.get("size_bytes"), int) or partition["size_bytes"] <= 0:
            raise ReceiptError(f"synced receipt partition {name} has invalid byte size")
        if not isinstance(partition.get("rows"), int) or partition["rows"] <= 0:
            raise ReceiptError(f"synced receipt partition {name} has invalid row count")
        try:
            start_raw = partition["timestamp_start_utc"]
            end_raw = partition["timestamp_end_utc"]
            if not isinstance(start_raw, str) or not isinstance(end_raw, str):
                raise ValueError("coverage timestamps must be strings")
            start = datetime.fromisoformat(start_raw.replace("Z", "+00:00"))
            end = datetime.fromisoformat(end_raw.replace("Z", "+00:00"))
        except (KeyError, TypeError, ValueError) as exc:
            raise ReceiptError(f"synced receipt partition {name} has invalid coverage") from exc
        if (start.tzinfo is None or end.tzinfo is None or start > end
                or _timestamp(start) != start_raw or _timestamp(end) != end_raw):
            raise ReceiptError(f"synced receipt partition {name} has invalid coverage")
        target = cache_dir / name
        handle, file_stat = _open_regular(target)
        try:
            actual = hashlib.sha256()
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                actual.update(chunk)
        finally:
            handle.close()
        if file_stat.st_size != partition["size_bytes"]:
            raise ReceiptError(f"synced partition size mismatch: {name}")
        if actual.hexdigest() != expected:
            raise ReceiptError(f"synced partition hash mismatch: {name}")
    content_basis = {
        "schema_version": SCHEMA_VERSION,
        "receipt_type": RECEIPT_TYPE,
        "artifacts": partitions,
    }
    computed_generation = hashlib.sha256(_canonical_json(content_basis)).hexdigest()
    if (value["generation_id"] != computed_generation
            or value.get("content_identity") != computed_generation):
        raise ReceiptError("synced receipt generation identity mismatch")
    expected_symbols = sorted(seen_symbols)
    if value.get("active_symbols") != expected_symbols:
        raise ReceiptError("synced receipt active-symbol coverage mismatch")
    cutoff = min(str(item["timestamp_end_utc"]) for item in partitions)
    dataset = value.get("dataset")
    if (value.get("session_cutoff") != cutoff or not isinstance(dataset, dict)
            or dataset.get("artifacts") != partitions
            or dataset.get("artifact_count") != len(partitions)
            or dataset.get("total_rows") != sum(int(item["rows"]) for item in partitions)
            or dataset.get("session_cutoff_utc") != cutoff
            or dataset.get("active_symbols") != expected_symbols):
        raise ReceiptError("synced receipt dataset coverage does not reconcile")
    producer_run = value.get("producer_run")
    if not isinstance(producer_run, dict) or producer_run.get("status") != "success":
        raise ReceiptError("synced receipt has no successful producer run")
    unsigned = {key: item for key, item in value.items() if key != "receipt_sha256"}
    if value.get("receipt_sha256") != hashlib.sha256(_canonical_text(unsigned).encode()).hexdigest():
        raise ReceiptError("synced receipt content hash mismatch")
    return value


def build_receipt(
    cache_dir: Path,
    output_path: Path,
    *,
    producer: str,
    producer_run_id: str,
    completed_at: datetime | None = None,
    expected_symbols: Collection[str] | None = None,
    inspector: Callable[[Path], dict[str, Any]] = _inspect_artifact,
) -> dict[str, Any]:
    """Build and atomically publish a cache generation receipt.

    ``inspector`` is injectable for focused tests; production callers use the
    secure parquet inspector above.  Any invalid or changing artifact raises
    ``ReceiptError`` and leaves the prior ``latest.json`` untouched.
    """
    with _generation_lock(output_path):
        paths = _validate_cache_dir(cache_dir, expected_symbols)
        artifacts = [inspector(path) for path in paths]
        symbols = [item["symbol"] for item in artifacts]
        if len(symbols) != len(set(symbols)):
            raise ReceiptError(f"duplicate instrument artifacts: {symbols}")
        expected = _normalise_expected_symbols(expected_symbols)
        if expected is not None and set(symbols) != expected:
            raise ReceiptError(
                "receipt artifact symbol set does not match expected active set: "
                f"expected={sorted(expected)} actual={sorted(symbols)}"
            )

        content_basis = {
            "schema_version": SCHEMA_VERSION,
            "receipt_type": RECEIPT_TYPE,
            "artifacts": artifacts,
        }
        content_identity = hashlib.sha256(_canonical_json(content_basis)).hexdigest()
        coverage_start = min(item["timestamp_start_utc"] for item in artifacts)
        coverage_end = max(item["timestamp_end_utc"] for item in artifacts)
        # A publication-wide cutoff may never claim the freshest partition on
        # behalf of a lagging instrument.  Per-instrument coverage remains below;
        # the conservative minimum is the coherent all-partition boundary.
        session_cutoff = min(item["timestamp_end_utc"] for item in artifacts)
        total_rows = sum(int(item["rows"]) for item in artifacts)
        finished = completed_at or _utc_now()
        if finished.tzinfo is None:
            finished = finished.replace(tzinfo=timezone.utc)

        status = "ready"
        if output_path.is_file() and not output_path.is_symlink():
            try:
                previous = json.loads(output_path.read_text(encoding="utf-8"))
                if previous.get("generation_id") == content_identity:
                    status = "unchanged"
            except (OSError, json.JSONDecodeError, AttributeError):
                # A malformed/stale prior receipt must not block a newly validated
                # generation from becoming latest.
                pass

        receipt = {
            "schema_version": SCHEMA_VERSION,
            "receipt_type": RECEIPT_TYPE,
            "status": status,
            "generation_id": content_identity,
            "content_identity": content_identity,
            "completed_at": _timestamp(finished),
            "session_cutoff": session_cutoff,
            "active_symbols": sorted(symbols),
            # ``partitions`` is the small, stable contract consumed by the
            # discovery refresher after the cache is synced to its host.
            "partitions": artifacts,
            "receipt_sha256": "",
            "producer_run": {
                "producer": producer,
                "run_id": producer_run_id,
                "status": "success",
                "completed_at_utc": _timestamp(finished),
            },
            "dataset": {
                "cache_pattern": FILE_PATTERN,
                "artifact_count": len(artifacts),
                "total_rows": total_rows,
                "coverage_start_utc": coverage_start,
                "coverage_end_utc": coverage_end,
                "session_cutoff_utc": session_cutoff,
                "active_symbols": sorted(symbols),
                "artifacts": artifacts,
            },
        }
        unsigned = {key: value for key, value in receipt.items() if key != "receipt_sha256"}
        receipt["receipt_sha256"] = hashlib.sha256(_canonical_text(unsigned).encode()).hexdigest()

        # Keep an immutable copy keyed by content identity.  If this generation was
        # already seen, do not rewrite it; latest.json remains the atomic pointer to
        # the latest successful producer run over that generation.
        generations = output_path.parent / "generations"
        generation_path = generations / f"{content_identity}.json"
        _atomic_write_json(receipt, generation_path, replace=False)
        _atomic_write_json(receipt, output_path)
        return receipt


def _default_paths() -> tuple[Path, Path]:
    root = Path(__file__).resolve().parents[1]
    return (
        root / "engine" / "data" / "nt_exports" / "cache",
        root / "engine" / "data" / "discovery_receipts" / "latest.json",
    )


def main(argv: list[str] | None = None) -> int:
    default_cache, default_output = _default_paths()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache-dir", type=Path, default=default_cache)
    parser.add_argument("--output", type=Path, default=default_output)
    parser.add_argument("--producer")
    parser.add_argument("--producer-run-id")
    parser.add_argument(
        "--expected-symbol", action="append", default=None,
        help="active instrument symbol expected in this generation (repeatable)",
    )
    parser.add_argument(
        "--expected-symbols-file", type=Path,
        help="newline-delimited active instrument symbols expected in this generation",
    )
    parser.add_argument("--validate-receipt", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.validate_receipt is not None:
            value = validate_synced_receipt(args.cache_dir, args.validate_receipt)
            print("discovery-data-receipt: validated "
                  f"generation={value['generation_id']} partitions={len(value['partitions'])}")
            return 0
        if not args.producer or not args.producer_run_id:
            parser.error("--producer and --producer-run-id are required when building a receipt")
        expected_symbols = list(args.expected_symbol or [])
        if args.expected_symbols_file is not None:
            try:
                expected_symbols.extend(
                    line.strip()
                    for line in args.expected_symbols_file.read_text(encoding="utf-8").splitlines()
                    if line.strip()
                )
            except OSError as exc:
                raise ReceiptError(f"cannot read expected symbol set: {exc}") from exc
        receipt = build_receipt(
            args.cache_dir,
            args.output,
            producer=args.producer,
            producer_run_id=args.producer_run_id,
            expected_symbols=expected_symbols or None,
        )
    except ReceiptError as exc:
        print(f"discovery-data-receipt: ERROR: {exc}", file=sys.stderr)
        return 1
    print(
        "discovery-data-receipt: published "
        f"generation={receipt['generation_id']} artifacts={receipt['dataset']['artifact_count']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
