"""Focused tests for the immutable IBKR cache generation receipt."""

from __future__ import annotations

import importlib.util
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest


MODULE_PATH = Path(__file__).resolve().parents[1] / "discovery_data_receipt.py"
SPEC = importlib.util.spec_from_file_location("discovery_data_receipt_under_test", MODULE_PATH)
assert SPEC and SPEC.loader
receipt = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(receipt)


def _artifact(path: Path, *, rows: int = 10, start: str = "2026-09-15T13:30:00Z", end: str = "2026-09-16T20:00:00Z"):
    return {
        "symbol": path.name.split("_", 1)[0],
        "file": path.name,
        "size_bytes": path.stat().st_size,
        "sha256": path.read_bytes().hex(),
        "rows": rows,
        "timestamp_start_utc": start,
        "timestamp_end_utc": end,
    }


def test_same_cache_bytes_have_stable_identity_and_immutable_generation(tmp_path: Path):
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / "ES_stitched.parquet").write_bytes(b"es-generation-1")
    (cache / "NQ_stitched.parquet").write_bytes(b"nq-generation-1")
    output = tmp_path / "receipts" / "latest.json"

    first = receipt.build_receipt(
        cache,
        output,
        producer="daily-ibkr-backfill",
        producer_run_id="run-1",
        completed_at=datetime(2026, 9, 16, 22, 30, tzinfo=timezone.utc),
        inspector=_artifact,
    )
    generation_path = output.parent / "generations" / f"{first['generation_id']}.json"
    immutable_bytes = generation_path.read_bytes()

    second = receipt.build_receipt(
        cache,
        output,
        producer="daily-ibkr-backfill",
        producer_run_id="run-2",
        completed_at=datetime(2026, 9, 16, 23, 30, tzinfo=timezone.utc),
        inspector=_artifact,
    )

    assert second["content_identity"] == first["content_identity"]
    assert generation_path.read_bytes() == immutable_bytes
    assert output.read_text().find('"run_id":"run-2"') >= 0


def test_session_cutoff_is_conservative_across_partitions(tmp_path: Path):
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / "ES_stitched.parquet").write_bytes(b"es")
    (cache / "NQ_stitched.parquet").write_bytes(b"nq")

    def inspect(path: Path):
        end = "2026-09-16T21:00:00Z" if path.name.startswith("ES") else "2026-09-16T20:00:00Z"
        return _artifact(path, end=end)

    value = receipt.build_receipt(cache, tmp_path / "receipts" / "latest.json",
        producer="test", producer_run_id="run", inspector=inspect)
    assert value["session_cutoff"] == "2026-09-16T20:00:00Z"
    assert value["dataset"]["coverage_end_utc"] == "2026-09-16T21:00:00Z"


def test_receipt_failure_does_not_replace_previous_latest(tmp_path: Path):
    cache = tmp_path / "cache"
    cache.mkdir()
    path = cache / "ES_stitched.parquet"
    path.write_bytes(b"generation")
    output = tmp_path / "receipts" / "latest.json"
    prior = b'{"prior":true}\n'
    output.parent.mkdir()
    output.write_bytes(prior)

    def fail(_path: Path):
        raise receipt.ReceiptError("changed while reading")

    with pytest.raises(receipt.ReceiptError, match="changed while reading"):
        receipt.build_receipt(
            cache,
            output,
            producer="weekly-ibkr-backfill",
            producer_run_id="run-1",
            inspector=fail,
        )

    assert output.read_bytes() == prior


def test_symlinked_cache_artifact_is_rejected(tmp_path: Path):
    cache = tmp_path / "cache"
    cache.mkdir()
    target = tmp_path / "outside.parquet"
    target.write_bytes(b"outside")
    (cache / "ES_stitched.parquet").symlink_to(target)

    with pytest.raises(receipt.ReceiptError, match="symlink"):
        receipt.build_receipt(
            cache,
            tmp_path / "receipts" / "latest.json",
            producer="daily-ibkr-backfill",
            producer_run_id="run-1",
        )


def test_expected_active_symbol_set_excludes_stale_inactive_cache(tmp_path: Path):
    cache = tmp_path / "cache"
    output = tmp_path / "receipts" / "latest.json"
    cache.mkdir()
    for symbol in ("ES", "NQ", "OLD"):
        (cache / f"{symbol}_stitched.parquet").write_bytes(symbol.encode())

    value = receipt.build_receipt(
        cache,
        output,
        producer="test",
        producer_run_id="active-set",
        expected_symbols={"ES", "NQ"},
        inspector=_artifact,
    )
    assert value["active_symbols"] == ["ES", "NQ"]
    assert [part["symbol"] for part in value["partitions"]] == ["ES", "NQ"]


def test_synced_receipt_recomputes_generation_and_coverage_contract(tmp_path: Path):
    cache = tmp_path / "cache"
    output = tmp_path / "receipts" / "latest.json"
    cache.mkdir()
    artifact = cache / "NQ_stitched.parquet"
    artifact.write_bytes(b"stable-market-data")
    inspected = {
        "symbol": "NQ",
        "file": artifact.name,
        "size_bytes": artifact.stat().st_size,
        "sha256": hashlib.sha256(artifact.read_bytes()).hexdigest(),
        "rows": 10,
        "timestamp_start_utc": "2026-09-15T00:00:00Z",
        "timestamp_end_utc": "2026-09-16T00:00:00Z",
    }
    value = receipt.build_receipt(
        cache,
        output,
        producer="test",
        producer_run_id="run-1",
        expected_symbols=["NQ"],
        inspector=lambda _path: inspected,
    )
    assert receipt.validate_synced_receipt(cache, output)["generation_id"] == value["generation_id"]

    tampered = dict(value)
    tampered["generation_id"] = "f" * 64
    unsigned = {key: item for key, item in tampered.items() if key != "receipt_sha256"}
    tampered["receipt_sha256"] = hashlib.sha256(
        receipt._canonical_text(unsigned).encode()
    ).hexdigest()
    output.write_text(json.dumps(tampered))
    with pytest.raises(receipt.ReceiptError, match="generation identity mismatch"):
        receipt.validate_synced_receipt(cache, output)
