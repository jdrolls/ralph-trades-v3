"""Regression coverage for deterministic, atomic historical stitching (#1684)."""

from concurrent.futures import ThreadPoolExecutor
import importlib.util
import json
import os
from pathlib import Path
import sys

import pandas as pd
import pytest


REPO_ROOT = Path(__file__).resolve().parents[2]
ENGINE_ROOT = REPO_ROOT / "engine"
if str(ENGINE_ROOT) not in sys.path:
    sys.path.insert(0, str(ENGINE_ROOT))

from src.data import loader as loader_mod  # noqa: E402


STABLE_MTIME_NS = 1_700_000_000_000_000_000


def _loader(nt_dir: Path):
    instance = loader_mod.DataLoader.__new__(loader_mod.DataLoader)
    instance.nt_exports_dir = nt_dir
    instance.cache_dir = nt_dir.parent / "legacy_cache"
    instance._pinned_source_signatures = {}
    instance._source_manifests = {}
    instance._selected_source_paths = {}
    instance._selected_source_kinds = {}
    instance._selected_source_signatures = {}
    instance._identity_source_paths = {}
    instance._identity_source_kinds = {}
    instance.epoch_id = "test-epoch"
    return instance


def _write_source(
    nt_dir: Path,
    name: str,
    rows: list[tuple[str, float]],
    *,
    stable: bool = True,
) -> Path:
    nt_dir.mkdir(parents=True, exist_ok=True)
    path = nt_dir / name
    path.write_text(
        "".join(
            f"{timestamp};{close};{close};{close};{close};10\n"
            for timestamp, close in rows
        )
    )
    if stable:
        os.utime(path, ns=(STABLE_MTIME_NS, STABLE_MTIME_NS))
    return path


def _write_cache(nt_dir: Path, symbol: str, close: float) -> Path:
    cache_path = nt_dir / "cache" / f"{symbol}_stitched.parquet"
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    _market_frame(close).to_parquet(cache_path)
    return cache_path


def _market_frame(close: float) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "Open": [close], "High": [close], "Low": [close],
            "Close": [close], "Volume": [10], "is_session_close": [False],
        },
        index=pd.DatetimeIndex(["2026-01-02 15:00:00+00:00"], name="DateTime"),
    )


def _completed_snapshot(symbol: str, paths: list[Path]):
    frame, manifest = loader_mod._build_stitched_snapshot(symbol, paths)
    frame["is_session_close"] = loader_mod.compute_session_close_flags(frame)
    return frame, loader_mod._complete_stitch_manifest(manifest, frame)


def test_shuffled_source_order_has_identical_output_and_manifest_hash(tmp_path):
    nt_dir = tmp_path / "nt_exports"
    march = _write_source(
        nt_dir,
        "ES_MAR26_1min.txt",
        [("20260311 235900", 100.0), ("20260312 000000", 101.0)],
    )
    june = _write_source(
        nt_dir,
        "ES_JUN26_1min.txt",
        [("20260311 235900", 200.0), ("20260312 000000", 201.0)],
    )

    forward_frame, forward_manifest = _completed_snapshot("ES", [march, june])
    reverse_frame, reverse_manifest = _completed_snapshot("ES", [june, march])

    pd.testing.assert_frame_equal(forward_frame, reverse_frame)
    assert forward_manifest == reverse_manifest
    assert forward_manifest["manifest_sha256"] == reverse_manifest["manifest_sha256"]
    assert (
        forward_manifest["output"]["dataset_sha256"]
        == reverse_manifest["output"]["dataset_sha256"]
    )


def test_index_overlap_switches_at_declared_historical_roll_boundary(tmp_path):
    nt_dir = tmp_path / "nt_exports"
    rows = [("20260311 235900", 100.0), ("20260312 000000", 101.0)]
    march = _write_source(nt_dir, "ES_MAR26_1min.txt", rows)
    june = _write_source(
        nt_dir,
        "ES_JUN26_1min.txt",
        [("20260311 235900", 200.0), ("20260312 000000", 201.0)],
    )

    frame, manifest = _completed_snapshot("ES", [june, march])

    # March 2026 third Friday is March 20; policy rolls eight days earlier at
    # midnight ET. March owns the preceding minute and June becomes active at
    # the March contract's exact roll-out boundary.
    before = pd.Timestamp("2026-03-12 03:59:00+00:00")
    boundary = pd.Timestamp("2026-03-12 04:00:00+00:00")
    assert frame.loc[before, "Close"] == 100.0
    assert frame.loc[boundary, "Close"] == 201.0
    assert manifest["policy"]["version"] == "nt-history-roll-v1"
    assert manifest["sources"][0]["declared_roll_out"] == boundary.isoformat()
    assert manifest["sources"][1]["selected_from"] == boundary.isoformat()


@pytest.mark.parametrize(
    ("symbol", "year", "month", "expected"),
    [
        ("6C", 2026, 6, "2026-06-15 04:00:00+00:00"),
        ("SR3", 2026, 6, "2026-06-15 04:00:00+00:00"),
        ("PA", 2026, 6, "2026-06-15 04:00:00+00:00"),
        ("CL", 2026, 7, "2026-06-18 04:00:00+00:00"),
        ("ZN", 2026, 6, "2026-05-25 04:00:00+00:00"),
        ("GC", 2026, 8, "2026-07-25 04:00:00+00:00"),
    ],
)
def test_declared_family_roll_boundaries(symbol, year, month, expected):
    assert loader_mod._historical_roll_start(symbol, year, month) == pd.Timestamp(expected)


def test_invalid_contract_month_is_rejected(tmp_path):
    source = _write_source(
        tmp_path,
        "ES_APR26_1min.txt",
        [("20260401 120000", 100.0)],
    )
    with pytest.raises(loader_mod.SourceSnapshotError, match="not valid for ES"):
        loader_mod._build_stitched_snapshot("ES", [source])


@pytest.mark.parametrize(
    "line, message",
    [
        (";100;101;99;100;1\n", "missing timestamp"),
        ("20260301 120000;inf;inf;99;100;1\n", "non-finite"),
        ("20260301 120000;100;98;99;100;1\n", "invalid OHLCV"),
    ],
)
def test_malformed_market_rows_are_rejected(tmp_path, line, message):
    source = tmp_path / "ES_MAR26_1min.txt"
    source.write_text(line)
    os.utime(source, ns=(STABLE_MTIME_NS, STABLE_MTIME_NS))
    with pytest.raises(loader_mod.SourceSnapshotError, match=message):
        loader_mod._build_stitched_snapshot("ES", [source])


def test_fall_back_timestamp_uses_declared_standard_time_occurrence(tmp_path):
    source = _write_source(
        tmp_path,
        "6E_DEC25_1min.txt",
        [("20251102 011300", 100.0)],
    )

    frame = loader_mod._parse_ninjatrader_export(source, source.name)

    assert frame.index.tolist() == [pd.Timestamp("2025-11-02 06:13:00+00:00")]


def test_spring_forward_timestamp_advances_one_hour_without_losing_minutes(tmp_path):
    source = _write_source(
        tmp_path,
        "6E_MAR25_1min.txt",
        [("20250309 021400", 100.0)],
    )

    frame = loader_mod._parse_ninjatrader_export(source, source.name)

    assert frame.index.tolist() == [pd.Timestamp("2025-03-09 07:14:00+00:00")]


def test_latest_contract_interval_is_open_ended(tmp_path):
    source = _write_source(
        tmp_path,
        "ES_JUN26_1min.txt",
        [("20260620 120000", 100.0)],
    )

    frame, manifest = _completed_snapshot("ES", [source])

    assert frame["Close"].tolist() == [100.0]
    assert manifest["sources"][0]["selected_until_exclusive"] is None


def test_matched_contract_with_zero_selected_rows_rejects_snapshot(tmp_path):
    march = _write_source(
        tmp_path, "ES_MAR26_1min.txt", [("20260701 120000", 100.0)]
    )
    june = _write_source(
        tmp_path, "ES_JUN26_1min.txt", [("20260701 120000", 200.0)]
    )
    with pytest.raises(loader_mod.SourceSnapshotError, match="selected zero rows"):
        loader_mod._build_stitched_snapshot("ES", [march, june])


def test_symlinked_source_is_rejected(tmp_path):
    outside = _write_source(
        tmp_path / "outside", "ES_MAR26_1min.txt", [("20260301 120000", 100.0)]
    )
    source_root = tmp_path / "nt_exports"
    source_root.mkdir()
    linked = source_root / "ES_MAR26_1min.txt"
    linked.symlink_to(outside)
    with pytest.raises(loader_mod.SourceSnapshotError, match="symlink"):
        loader_mod._build_stitched_snapshot("ES", [linked], source_root)


def test_oversized_source_is_rejected(tmp_path, monkeypatch):
    source = _write_source(
        tmp_path, "ES_MAR26_1min.txt", [("20260301 120000", 100.0)]
    )
    monkeypatch.setattr(loader_mod, "MAX_NT_SOURCE_BYTES", 8)
    with pytest.raises(loader_mod.SourceSnapshotError, match="admission limit"):
        loader_mod._build_stitched_snapshot("ES", [source])


def test_unstable_source_rejects_snapshot_without_publication(tmp_path):
    nt_dir = tmp_path / "nt_exports"
    _write_source(
        nt_dir,
        "ES_MAR26_1min.txt",
        [("20260301 120000", 100.0)],
        stable=False,
    )

    with pytest.raises(loader_mod.SourceSnapshotError, match="not quiescent"):
        _loader(nt_dir)._load_from_nt_exports("ES")

    assert not (nt_dir / "cache" / "ES_stitched.parquet").exists()
    assert not (nt_dir / "cache" / "ES_stitched.manifest.json").exists()


def test_rejected_canonical_snapshot_does_not_fall_through_or_abort_batch(
    tmp_path, monkeypatch
):
    nt_dir = tmp_path / "nt_exports"
    _write_source(
        nt_dir,
        "ES_MAR26_1min.txt",
        [("20260301 120000", 100.0)],
        stable=False,
    )
    instance = _loader(nt_dir)
    instance._data_cache = {}

    def forbidden_fallback(symbol):
        raise AssertionError(f"legacy fallback reached for {symbol}")

    monkeypatch.setattr(instance, "_load_from_parquet_cache", forbidden_fallback)
    assert instance.get_data("ES.v.0").empty


def test_unsafe_instrument_id_is_rejected_before_filesystem_access(tmp_path, monkeypatch):
    instance = _loader(tmp_path / "nt_exports")
    instance._data_cache = {}
    monkeypatch.setattr(
        instance,
        "_load_from_parquet_cache",
        lambda symbol: pytest.fail("unsafe symbol reached fallback"),
    )

    assert instance.get_data("/tmp/evil.v.0").empty


def test_preload_isolates_rejected_symbol_and_loads_remaining_instruments(
    tmp_path, monkeypatch
):
    instance = _loader(tmp_path / "nt_exports")
    good = _market_frame(123.0)
    monkeypatch.setattr(loader_mod.DataLoader, "_global_cache", {})
    monkeypatch.setattr(loader_mod.DataLoader, "_cache_initialized", False)
    monkeypatch.setattr(instance, "get_available_instruments", lambda: ["ES", "NQ"])

    def load_symbol(symbol):
        if symbol == "ES":
            raise loader_mod.SourceSnapshotError("rejected ES revision")
        return good

    monkeypatch.setattr(instance, "_load_from_nt_exports", load_symbol)
    instance.preload_all_instruments()

    assert list(loader_mod.DataLoader._global_cache) == ["NQ"]
    pd.testing.assert_frame_equal(loader_mod.DataLoader._global_cache["NQ"], good)


def test_any_invalid_source_rejects_whole_revision_and_keeps_previous_cache(tmp_path):
    nt_dir = tmp_path / "nt_exports"
    _write_source(nt_dir, "ES_MAR26_1min.txt", [("20260301 120000", 100.0)])
    invalid = nt_dir / "ES_JUN26_1min.txt"
    invalid.write_text("incomplete-row")
    os.utime(invalid, ns=(STABLE_MTIME_NS, STABLE_MTIME_NS))
    cache_path = _write_cache(nt_dir, "ES", 77.0)
    # Make the prior complete cache stale so the loader attempts the new revision.
    os.utime(cache_path, ns=(STABLE_MTIME_NS - 1, STABLE_MTIME_NS - 1))
    original = cache_path.read_bytes()

    with pytest.raises(loader_mod.SourceSnapshotError, match="refusing incomplete"):
        _loader(nt_dir)._load_from_nt_exports("ES")

    assert cache_path.read_bytes() == original
    assert not loader_mod.stitch_manifest_path(cache_path).exists()


def test_source_hash_change_with_preserved_stat_rebuilds_cache(tmp_path):
    nt_dir = tmp_path / "nt_exports"
    source = _write_source(
        nt_dir, "ES_MAR26_1min.txt", [("20260301 120000", 100.0)]
    )
    first = _loader(nt_dir)._load_from_nt_exports("ES")
    first_hash = first.attrs["ralph_stitch_manifest"]["output"]["dataset_sha256"]

    source.write_text("20260301 120000;900.0;900.0;900.0;900.0;10\n")
    os.utime(source, ns=(STABLE_MTIME_NS, STABLE_MTIME_NS))
    second = _loader(nt_dir)._load_from_nt_exports("ES")

    assert second["Close"].tolist() == [900.0]
    assert second.attrs["ralph_stitch_manifest"]["output"]["dataset_sha256"] != first_hash


def test_provenance_cannot_describe_source_revision_loaded_frame_did_not_use(
    tmp_path, monkeypatch
):
    nt_dir = tmp_path / "nt_exports"
    source = _write_source(
        nt_dir, "ES_MAR26_1min.txt", [("20260301 120000", 100.0)]
    )
    instance = _loader(nt_dir)
    instance._data_cache = {}
    original_manifest = loader_mod.source_manifest

    def mutate_then_manifest(**kwargs):
        source.write_text("20260301 120000;900;900;900;900;10\n")
        os.utime(source, ns=(STABLE_MTIME_NS, STABLE_MTIME_NS))
        return original_manifest(**kwargs)

    monkeypatch.setattr(loader_mod, "source_manifest", mutate_then_manifest)

    with pytest.raises(loader_mod.DatasetRevisionChanged, match="provenance"):
        instance.get_data("ES")
    assert "ES" not in instance._data_cache


def test_cache_dataset_hash_mismatch_rebuilds_from_sources(tmp_path):
    nt_dir = tmp_path / "nt_exports"
    _write_source(nt_dir, "ES_MAR26_1min.txt", [("20260301 120000", 100.0)])
    _loader(nt_dir)._load_from_nt_exports("ES")
    cache_path = nt_dir / "cache" / "ES_stitched.parquet"
    tampered = pd.read_parquet(cache_path)
    tampered[["Open", "High", "Low", "Close"]] = 333.0
    tampered.to_parquet(cache_path)

    rebuilt = _loader(nt_dir)._load_from_nt_exports("ES")

    assert rebuilt["Close"].tolist() == [100.0]


def test_new_source_during_fast_path_validation_is_included(tmp_path, monkeypatch):
    nt_dir = tmp_path / "nt_exports"
    _write_source(nt_dir, "ES_MAR26_1min.txt", [("20260311 235900", 100.0)])
    _loader(nt_dir)._load_from_nt_exports("ES")
    original_fingerprint = loader_mod._source_fingerprint
    delivered = False

    def deliver_then_fingerprint(path):
        nonlocal delivered
        if not delivered:
            delivered = True
            _write_source(
                nt_dir,
                "ES_JUN26_1min.txt",
                [("20260312 000000", 201.0)],
            )
        return original_fingerprint(path)

    monkeypatch.setattr(loader_mod, "_source_fingerprint", deliver_then_fingerprint)
    rebuilt = _loader(nt_dir)._load_from_nt_exports("ES")

    assert rebuilt["Close"].tolist() == [100.0, 201.0]
    assert len(rebuilt.attrs["ralph_stitch_manifest"]["sources"]) == 2


def test_source_arriving_during_no_source_cache_read_forces_rebuild(
    tmp_path, monkeypatch
):
    nt_dir = tmp_path / "nt_exports"
    _write_cache(nt_dir, "ES", 999.0)
    original_read = loader_mod._read_complete_cache
    delivered = False

    def read_then_deliver(cache_path, symbol):
        nonlocal delivered
        cached = original_read(cache_path, symbol)
        if not delivered:
            delivered = True
            _write_source(
                nt_dir,
                "ES_MAR26_1min.txt",
                [("20260301 120000", 100.0)],
            )
        return cached

    monkeypatch.setattr(loader_mod, "_read_complete_cache", read_then_deliver)
    rebuilt = _loader(nt_dir)._load_from_nt_exports("ES")

    assert rebuilt["Close"].tolist() == [100.0]


def test_source_arriving_during_no_cache_check_prevents_legacy_fallback(
    tmp_path, monkeypatch
):
    nt_dir = tmp_path / "nt_exports"
    nt_dir.mkdir()
    cache_path = nt_dir / "cache" / "ES_stitched.parquet"
    original_exists = Path.exists
    delivered = False

    def exists_then_deliver(path):
        nonlocal delivered
        if path == cache_path and not delivered:
            delivered = True
            _write_source(
                nt_dir,
                "ES_MAR26_1min.txt",
                [("20260301 120000", 100.0)],
            )
            return False
        return original_exists(path)

    instance = _loader(nt_dir)
    instance._data_cache = {}
    monkeypatch.setattr(Path, "exists", exists_then_deliver)
    monkeypatch.setattr(
        instance,
        "_load_from_parquet_cache",
        lambda symbol: pytest.fail("canonical source fell through to legacy cache"),
    )

    loaded = instance.get_data("ES.v.0")

    assert loaded["Close"].tolist() == [100.0]


def test_no_source_manifested_cache_hash_mismatch_fails_closed(tmp_path):
    nt_dir = tmp_path / "nt_exports"
    source = _write_source(
        nt_dir, "ES_MAR26_1min.txt", [("20260301 120000", 100.0)]
    )
    _loader(nt_dir)._load_from_nt_exports("ES")
    cache_path = nt_dir / "cache" / "ES_stitched.parquet"
    tampered = pd.read_parquet(cache_path)
    tampered[["Open", "High", "Low", "Close"]] = 333.0
    tampered.to_parquet(cache_path)
    source.unlink()

    with pytest.raises(loader_mod.SourceSnapshotError, match="manifest/hash invalid"):
        _loader(nt_dir)._load_from_nt_exports("ES")


def test_no_source_symlinked_cache_is_rejected(tmp_path):
    nt_dir = tmp_path / "nt_exports"
    cache_dir = nt_dir / "cache"
    cache_dir.mkdir(parents=True)
    outside = tmp_path / "outside.parquet"
    _market_frame(100.0).to_parquet(outside)
    (cache_dir / "ES_stitched.parquet").symlink_to(outside)

    with pytest.raises(loader_mod.SourceSnapshotError, match="symlink"):
        _loader(nt_dir)._load_from_nt_exports("ES")


def test_final_source_revalidation_blocks_same_stat_content_swap(tmp_path, monkeypatch):
    nt_dir = tmp_path / "nt_exports"
    source = _write_source(
        nt_dir, "ES_MAR26_1min.txt", [("20260301 120000", 100.0)]
    )
    original_revalidate = loader_mod._revalidate_snapshot_sources

    def mutate_then_revalidate(paths, manifest, **kwargs):
        source.write_text("20260301 120000;900.0;900.0;900.0;900.0;10\n")
        os.utime(source, ns=(STABLE_MTIME_NS, STABLE_MTIME_NS))
        return original_revalidate(paths, manifest, **kwargs)

    monkeypatch.setattr(loader_mod, "_revalidate_snapshot_sources", mutate_then_revalidate)
    with pytest.raises(loader_mod.SourceSnapshotError, match="source changed before publication"):
        _loader(nt_dir)._load_from_nt_exports("ES")
    assert not (nt_dir / "cache" / "ES_stitched.parquet").exists()


def test_interrupted_atomic_write_preserves_previous_final_artifact(tmp_path, monkeypatch):
    destination = tmp_path / "ES_stitched.parquet"
    old = pd.DataFrame({"Close": [1.0]})
    new = pd.DataFrame({"Close": [2.0]})
    old.to_parquet(destination)
    original = destination.read_bytes()
    real_replace = loader_mod.os.replace

    def interrupt(source, target):
        if Path(target) == destination:
            raise OSError("simulated interruption")
        return real_replace(source, target)

    monkeypatch.setattr(loader_mod.os, "replace", interrupt)
    with pytest.raises(OSError, match="simulated interruption"):
        loader_mod.atomic_write_parquet(new, destination)

    assert destination.read_bytes() == original
    assert not list(tmp_path.glob(f".{destination.name}.*.tmp"))


def test_simultaneous_builders_publish_one_valid_snapshot(tmp_path):
    nt_dir = tmp_path / "nt_exports"
    _write_source(nt_dir, "ES_MAR26_1min.txt", [("20260311 235900", 100.0)])
    _write_source(nt_dir, "ES_JUN26_1min.txt", [("20260312 000000", 201.0)])

    with ThreadPoolExecutor(max_workers=2) as pool:
        outputs = list(pool.map(lambda _: _loader(nt_dir)._load_from_nt_exports("ES"), range(2)))

    pd.testing.assert_frame_equal(outputs[0], outputs[1])
    cache_path = nt_dir / "cache" / "ES_stitched.parquet"
    manifest = json.loads(loader_mod.stitch_manifest_path(cache_path).read_text())
    cached = pd.read_parquet(cache_path)
    pd.testing.assert_frame_equal(outputs[0], cached)
    assert manifest["manifest_sha256"] == loader_mod._manifest_hash(manifest)
    assert manifest["output"]["dataset_sha256"] == loader_mod.stable_dataframe_hash(cached)


def _load_backfill_module():
    path = REPO_ROOT / "scripts" / "ibkr_backfill.py"
    if str(path.parent) not in sys.path:
        sys.path.insert(0, str(path.parent))
    spec = importlib.util.spec_from_file_location("ibkr_backfill_under_test_1684", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_ibkr_writer_merges_atomically_and_removes_superseded_nt_manifest(
    tmp_path, monkeypatch
):
    _write_source(
        tmp_path,
        "ES_MAR26_1min.txt",
        [("20260102 100000", 1.0)],
    )
    _loader(tmp_path)._load_from_nt_exports("ES")
    backfill = _load_backfill_module()
    cache_path = tmp_path / "cache" / "ES_stitched.parquet"
    monkeypatch.setattr(backfill, "CACHE_DIR", cache_path.parent)
    new = _market_frame(2.0)

    backfill.save_to_cache("ES", new)

    assert pd.read_parquet(cache_path)["Close"].tolist() == [2.0]
    assert not loader_mod.stitch_manifest_path(cache_path).exists()


def test_ibkr_writer_refuses_to_overwrite_unreadable_history(tmp_path, monkeypatch):
    backfill = _load_backfill_module()
    monkeypatch.setattr(backfill, "CACHE_DIR", tmp_path)
    cache_path = tmp_path / "ES_stitched.parquet"
    cache_path.write_bytes(b"not parquet")
    original = cache_path.read_bytes()

    with pytest.raises(RuntimeError, match="refusing to overwrite unreadable"):
        backfill.save_to_cache("ES", _market_frame(2.0))

    assert cache_path.read_bytes() == original


def test_ibkr_writer_refuses_manifest_invalid_existing_history(tmp_path, monkeypatch):
    nt_dir = tmp_path
    _write_source(nt_dir, "ES_MAR26_1min.txt", [("20260301 120000", 100.0)])
    _loader(nt_dir)._load_from_nt_exports("ES")
    cache_path = nt_dir / "cache" / "ES_stitched.parquet"
    tampered = pd.read_parquet(cache_path)
    tampered[["Open", "High", "Low", "Close"]] = 999.0
    tampered.to_parquet(cache_path)
    original = cache_path.read_bytes()
    backfill = _load_backfill_module()
    monkeypatch.setattr(backfill, "CACHE_DIR", cache_path.parent)

    with pytest.raises(RuntimeError, match="provenance is invalid"):
        backfill.save_to_cache("ES", _market_frame(2.0))

    assert cache_path.read_bytes() == original


def test_ibkr_writer_recomputes_session_close_for_new_rows(tmp_path, monkeypatch):
    backfill = _load_backfill_module()
    monkeypatch.setattr(backfill, "CACHE_DIR", tmp_path)
    new = _market_frame(2.0).drop(columns=["is_session_close"])
    new.index = pd.DatetimeIndex(["2026-01-02 22:00:00+00:00"], name="DateTime")

    cache_path = backfill.save_to_cache("ES", new)
    stored = pd.read_parquet(cache_path)

    assert stored["is_session_close"].tolist() == [True]
