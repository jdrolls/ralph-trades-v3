import hashlib
import gzip
import json
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
import uuid

import pandas as pd
import pytest

import discovery_capture as capture
import discovery_refresh as refresh
import discovery_data_receipt as data_receipt
import discovery_timed_paths


def meta(**overrides):
    value = {
        "schema": refresh.RUN_SCHEMA,
        "run_id": "11111111-1111-4111-8111-111111111111",
        "inventory_hash": "a" * 64,
        "inventory_count": 2,
        "data_generation_id": "generation-1",
        "source_revision": "deadbeef",
        "replay_context": refresh.REPLAY_CONTEXT,
        "started_at": "2026-09-16T23:00:00+00:00",
        "workers": 2,
        "batch_size": 10,
        "product_catalog_hash": "b" * 64,
    }
    value.update(overrides)
    return value


def test_run_store_freezes_inventory_and_recovers_processing(tmp_path):
    path = tmp_path / "state.sqlite3"
    rows = [
        (0, {"winner_id": "w1", "instrument_id": "NQ", "parameters": {"x": 1}}, "pending", None),
        (1, {"winner_id": "w2", "instrument_id": "ES", "parameters": {"x": 2}}, "excluded",
         {"position": 1, "winner_id": "w2", "status": "excluded", "reasons": ["inactive"]}),
    ]
    store = refresh.RunStore(path)
    store.initialize(meta(), rows)
    batch = store.pending_batches(10)[0]
    store.mark_processing(batch)
    assert store.counts()["processing"] == 1
    store.close()

    resumed = refresh.RunStore(path)
    resumed.initialize(meta(), rows)
    assert resumed.counts()["pending"] == 1
    resumed.close()


def test_run_store_rejects_changed_frozen_identity(tmp_path):
    store = refresh.RunStore(tmp_path / "state.sqlite3")
    store.initialize(meta(), [])
    with pytest.raises(RuntimeError, match="inventory_hash"):
        store.initialize(meta(inventory_hash="c" * 64), [])
    store.close()


def test_processing_is_retried_with_original_metadata(tmp_path):
    path = tmp_path / "state.sqlite3"
    rows = [(0, {"winner_id": "w1", "instrument_id": "NQ"}, "pending", None)]
    first = refresh.RunStore(path)
    first.initialize(meta(inventory_count=1), rows)
    batch = first.pending_batches(10)[0]
    first.mark_processing(batch)
    first.close()
    resumed = refresh.RunStore(path)
    resumed.initialize(meta(inventory_count=1), rows)
    assert resumed.counts()["pending"] == 1
    resumed.close()


def test_resume_ignores_new_process_clock_but_freezes_worker_tuning(tmp_path):
    store = refresh.RunStore(tmp_path / "state.sqlite3")
    store.initialize(meta(), [])
    resumed = refresh.RunStore(tmp_path / "state.sqlite3")
    with pytest.raises(RuntimeError, match="batch_size|workers"):
        resumed.initialize(meta(started_at="2026-09-17T00:00:00+00:00", workers=8, batch_size=25), [])
    resumed.initialize(meta(started_at="2026-09-17T00:00:00+00:00"), [])
    assert resumed.get_meta()["started_at"] == "2026-09-16T23:00:00+00:00"
    resumed.close()


def test_publication_rows_are_ranked_and_iterated_from_disk(tmp_path):
    store = refresh.RunStore(tmp_path / "state.sqlite3")
    rows = [
        {"item_key": "b", "firm": "apex", "item": {
            "objective": {"value": 0.2},
            "research": {"forward": {"survival_probability": 0.8,
                                        "failure_probability": 0.2},
                         "recent": {"net_profit": 10, "max_drawdown": 4}},
        }},
        {"item_key": "a", "firm": "tradeify", "item": {
            "objective": {"value": 0.9},
            "research": {"forward": {"survival_probability": 0.7,
                                        "failure_probability": 0.3},
                         "recent": {"net_profit": 8, "max_drawdown": 3}},
        }},
    ]
    store.save_publication_rows(rows)
    store.rank_publication_rows()
    published = list(store.iter_publication_rows())
    assert [row["item_key"] for row in published] == ["a", "b"]
    assert [row["rank"] for row in published] == [1, 2]
    assert store.publication_product_counts() == {"apex": 1, "tradeify": 1}
    store.close()


def test_publish_normalized_streams_bounded_stage_batches(monkeypatch):
    class Result:
        def __init__(self, value):
            self.value = value

        def scalar_one(self):
            return self.value

    class FakeConnection:
        def __init__(self):
            self.calls = []

        def execute(self, statement, params=None):
            sql = str(statement)
            self.calls.append((sql, params or {}))
            if "ralph_create_discovery_refresh_attempt" in sql:
                return Result("22222222-2222-4222-8222-222222222222")
            if "ralph_stage_discovery_refresh_batch" in sql:
                return Result("66666666-6666-4666-8666-666666666666")
            if "ralph_discovery_refresh_manifest" in sql:
                return Result("f" * 64)
            if "ralph_commit_discovery_publication" in sql:
                return Result("33333333-3333-4333-8333-333333333333")
            raise AssertionError(f"unexpected SQL: {sql}")

    fake = FakeConnection()

    @contextmanager
    def connection(_url):
        yield fake

    monkeypatch.setattr(refresh, "publisher_connection", connection)
    monkeypatch.setattr(refresh, "MAX_STAGE_BATCH", 2)
    payload = {
        "publication_id": "44444444-4444-4444-8444-444444444444",
        "contract_version": refresh.PUBLICATION_CONTRACT,
        "source": {"snapshot_id": "snapshot", "snapshot_hash": "h",
                    "inventory_hash": "i", "revision": "r"},
        "refresh": {}, "as_of": "2026-09-16T00:00:00+00:00", "policy": {},
        "population": {},
    }
    rows = ({"item_key": str(index), "item": {"rank": index}}
            for index in range(5))
    publication_id, archived = refresh.publish_normalized(
        payload, rows, item_count=5, writer_url="postgres://test",
        meta={"run_id": "55555555-5555-4555-8555-555555555555",
              "source_revision": "r", "inventory_hash": "i"},
        artifact_sha256="a" * 64)

    assert publication_id == "33333333-3333-4333-8333-333333333333"
    assert archived == 0
    create = next(params for sql, params in fake.calls
                  if "ralph_create_discovery_refresh_attempt" in sql)
    assert create["batch_count"] == 3
    stages = [params for sql, params in fake.calls
              if "ralph_stage_discovery_refresh_batch" in sql]
    assert [params["batch_no"] for params in stages] == [1, 2, 3]
    assert [len(json.loads(params["items"])) for params in stages] == [2, 2, 1]


def _published_run(root, name, completed_at, *, corrupt=False, archived_at=None):
    run_dir = root / name
    run_dir.mkdir()
    artifact = run_dir / "evidence.jsonl.gz"
    with gzip.open(artifact, "wb") as handle:
        handle.write(b'{"kind":"header"}\n')
    artifact_hash = hashlib.sha256(artifact.read_bytes()).hexdigest()
    if corrupt:
        artifact.write_bytes(b"not-gzip")
    receipt = {
        "schema": "discovery-refresh-receipt/v1",
        "run_id": name,
        "status": "published",
        "completed_at": completed_at.isoformat(),
        "artifact": str(artifact),
        "artifact_sha256": artifact_hash,
        "publication_id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"test:{name}")),
    }
    if archived_at is not None:
        receipt["archived_at"] = archived_at.isoformat()
        receipt["archive_status"] = "archived"
    (run_dir / "completion.json").write_text(json.dumps(receipt))
    return run_dir


def test_archive_completed_runs_verifies_all_then_uses_retention_credential(tmp_path, monkeypatch):
    now = datetime(2026, 9, 16, tzinfo=timezone.utc)
    for index in range(4):
        _published_run(tmp_path, f"run{index}", now - timedelta(days=index))

    class Result:
        def scalar_one(self):
            return True

    class FakeConnection:
        def __init__(self):
            self.calls = []

        def execute(self, statement, params=None):
            self.calls.append((str(statement), params or {}))
            return Result()

    fake = FakeConnection()

    @contextmanager
    def retention(url):
        assert url == "postgres://retention-only"
        yield fake

    monkeypatch.setattr(refresh, "retention_connection", retention)
    archived = refresh.archive_completed_runs(
        tmp_path, retention_url="postgres://retention-only", now=now
    )

    assert archived == 2
    assert len(fake.calls) == 2
    assert all("ralph_prune_discovery_publication_hot_tier" in sql for sql, _ in fake.calls)
    assert all(params["artifact_sha256"] for _, params in fake.calls)
    assert json.loads((tmp_path / "run2" / "completion.json").read_text())["archive_status"] == "archived"
    assert json.loads((tmp_path / "run3" / "completion.json").read_text())["archive_status"] == "archived"


def test_archive_completed_runs_targets_oldest_with_three_published_runs(tmp_path, monkeypatch):
    now = datetime(2026, 9, 16, tzinfo=timezone.utc)
    for index in range(3):
        _published_run(tmp_path, f"run{index}", now - timedelta(days=index))
    calls = []

    class Result:
        def scalar_one(self):
            return True

    class FakeConnection:
        def execute(self, _statement, params=None):
            calls.append(params or {})
            return Result()

    @contextmanager
    def retention(_url):
        yield FakeConnection()

    monkeypatch.setattr(refresh, "retention_connection", retention)
    assert refresh.archive_completed_runs(
        tmp_path, retention_url="retention", current=tmp_path / "run2", now=now
    ) == 1
    assert calls[0]["publication_id"] == json.loads(
        (tmp_path / "run2" / "completion.json").read_text()
    )["publication_id"]


def test_archive_completed_runs_fails_before_any_prune_for_corrupt_artifact(tmp_path, monkeypatch):
    now = datetime(2026, 9, 16, tzinfo=timezone.utc)
    for index in range(4):
        _published_run(tmp_path, f"run{index}", now - timedelta(days=index), corrupt=index == 3)
    corrupt_receipt_path = tmp_path / "run3" / "completion.json"
    corrupt_receipt = json.loads(corrupt_receipt_path.read_text())
    corrupt_receipt["artifact_sha256"] = hashlib.sha256(
        (tmp_path / "run3" / "evidence.jsonl.gz").read_bytes()
    ).hexdigest()
    corrupt_receipt_path.write_text(json.dumps(corrupt_receipt))
    calls = []

    @contextmanager
    def retention(_url):
        class FakeConnection:
            def execute(self, *_args, **_kwargs):
                calls.append(True)
                return type("Result", (), {"scalar_one": lambda self: True})()
        yield FakeConnection()

    monkeypatch.setattr(refresh, "retention_connection", retention)
    with pytest.raises(RuntimeError, match="gzip is corrupt"):
        refresh.archive_completed_runs(tmp_path, retention_url="retention", now=now)
    assert calls == []


def test_record_failure_event_is_bounded_and_redacts_credentials(monkeypatch):
    class Result:
        def scalar_one(self):
            return "failure-event-id"

    class FakeConnection:
        def __init__(self):
            self.params = None

        def execute(self, _statement, params=None):
            self.params = params
            return Result()

    fake = FakeConnection()

    @contextmanager
    def writer(_url):
        yield fake

    monkeypatch.setattr(refresh, "publisher_connection", writer)
    event_id = refresh.record_failure_event(
        "postgres://user:super-secret@host/db", attempt_id=None,
        run_id="run-1", stage="publish", failure_code="publish_error",
        detail="password=super-secret " + ("x" * 20_000),
        metadata={"detail": "y" * 100_000},
    )

    assert event_id == "failure-event-id"
    assert fake.params["retryable"] is True
    assert "super-secret" not in fake.params["failure_detail"]
    assert len(fake.params["metadata"].encode()) <= 60_000


def test_publish_failure_records_event_without_masking_original_error(monkeypatch):
    captured = []

    def broken(*_args, **_kwargs):
        raise RuntimeError("staging unavailable")

    def record(*_args, **kwargs):
        captured.append(kwargs)
        return "event"

    monkeypatch.setattr(refresh, "_publish_normalized", broken)
    monkeypatch.setattr(refresh, "record_failure_event", record)
    with pytest.raises(RuntimeError, match="staging unavailable"):
        refresh.publish_normalized(
            {"publication_id": "p"}, iter(()), item_count=0,
            writer_url="writer", meta={"run_id": "run-1"}, artifact_sha256="a" * 64,
        )
    assert captured[0]["stage"] == "publish"
    assert captured[0]["retryable"] is True


def test_retention_failure_records_event_without_masking_original_error(tmp_path, monkeypatch):
    captured = []

    def broken(*_args, **_kwargs):
        raise RuntimeError("artifact missing")

    def record(*_args, **kwargs):
        captured.append(kwargs)
        return "event"

    monkeypatch.setattr(refresh, "_archive_completed_runs", broken)
    monkeypatch.setattr(refresh, "record_failure_event", record)
    with pytest.raises(RuntimeError, match="artifact missing"):
        refresh.archive_completed_runs(
            tmp_path, retention_url="retention", failure_writer_url="writer"
        )
    assert captured[0]["stage"] == "retention"
    assert captured[0]["retryable"] is True


def test_local_cleanup_preserves_seven_day_artifact_window(tmp_path):
    now = datetime(2026, 9, 16, tzinfo=timezone.utc)
    for index in range(4):
        _published_run(tmp_path, f"run{index}", now - timedelta(days=index),
                       archived_at=now - timedelta(days=8 + index))
    recent = _published_run(tmp_path, "recent", now - timedelta(days=1),
                            archived_at=now - timedelta(days=6))

    removed = refresh.prune_completed_runs(tmp_path, keep=2, current=tmp_path / "none", now=now)

    assert len(removed) == 3
    assert recent.exists()
    assert (tmp_path / "run0").exists()
    assert not (tmp_path / "run1").exists()


def test_strict_pinned_loader_does_not_use_legacy_fallback(monkeypatch, tmp_path):
    import pandas as pd
    from src.data.loader import DataLoader

    DataLoader.clear_cache()
    loader = DataLoader(nt_exports_dir=str(tmp_path / "pinned"), strict_nt_exports=True)
    monkeypatch.setattr(loader, "_load_from_nt_exports", lambda _symbol: pd.DataFrame())
    fallback_called = False

    def legacy_fallback(_symbol):
        nonlocal fallback_called
        fallback_called = True
        return pd.DataFrame({"Close": [1.0]})

    monkeypatch.setattr(loader, "_load_from_parquet_cache", legacy_fallback)
    assert loader.get_data("NQ").empty
    assert not fallback_called


def test_inventory_partition_coverage_ignores_preflight_exclusions():
    receipt = {"partitions": [{"symbol": "NQ"}]}
    inventory = [
        {"winner_id": "w1", "winner_mode": "eval", "optimization_mode": "eval",
         "parameters": {"contract_size": 1}, "strategy_type_id": "orb",
         "instrument_id": "NQ", "instrument_active": True},
        {"winner_id": "w2", "winner_mode": "eval", "optimization_mode": "eval",
         "parameters": {"contract_size": 1}, "strategy_type_id": "orb",
         "instrument_id": "ES", "instrument_active": False},
    ]
    refresh.validate_inventory_partition_coverage(receipt, inventory)


def test_inventory_partition_coverage_fails_for_eligible_missing_symbol():
    receipt = {"partitions": [{"symbol": "NQ"}]}
    inventory = [{"winner_id": "w1", "winner_mode": "eval", "optimization_mode": "eval",
                  "parameters": {"contract_size": 1}, "strategy_type_id": "orb",
                  "instrument_id": "ES", "instrument_active": True}]
    with pytest.raises(ValueError, match="ES"):
        refresh.validate_inventory_partition_coverage(receipt, inventory)


def test_failed_outcome_never_becomes_exclusion(monkeypatch):
    def broken(_winner, **_kwargs):
        raise RuntimeError("feed disappeared")

    monkeypatch.setattr(refresh, "replay_candidate", broken)
    result = refresh.replay_batch([{"__position": 3, "winner_id": "w3",
                                    "instrument_id": "NQ"}])[0]
    assert result["status"] == "failed"
    assert result["error_type"] == "RuntimeError"
    assert "feed disappeared" in result["detail"]


def test_replay_batch_scopes_prepared_clock_cache_to_one_worker_batch(monkeypatch):
    caches = []

    def fake_replay(_winner, **kwargs):
        caches.append(kwargs["timed_clock_cache"])
        return {"winner_id": "ok"}

    monkeypatch.setattr(refresh, "replay_candidate", fake_replay)
    rows = [
        {"__position": 1, "winner_id": "w1", "instrument_id": "NQ"},
        {"__position": 2, "winner_id": "w2", "instrument_id": "NQ"},
    ]
    outcomes = refresh.replay_batch(rows)
    assert [outcome["status"] for outcome in outcomes] == ["replayed", "replayed"]
    assert len(caches) == 2
    assert caches[0] is caches[1]


def test_replay_batch_maps_each_instrument_calendar_once_for_preflight(monkeypatch):
    calls = []
    original = discovery_timed_paths.trading_session_ordinals

    def counted(index, calendar_id):
        if len(index) > 1:
            calls.append((len(index), calendar_id))
        return original(index, calendar_id)

    monkeypatch.setattr(discovery_timed_paths, "trading_session_ordinals", counted)
    frame = pd.DataFrame(
        {"Open": 1.0, "High": 1.0, "Low": 1.0, "Close": 1.0, "Volume": 1.0},
        index=pd.date_range("2026-09-14", periods=2, freq="D", tz="UTC"),
    )

    def fake_replay(winner, **kwargs):
        capture.preflight_market_session_coverage(
            {"instrument_id": winner["instrument_id"],
             "parameters": {"contract_size": 1}},
            frame,
            timed_clock_cache=kwargs["timed_clock_cache"],
        )
        return {"winner_id": winner["winner_id"]}

    monkeypatch.setattr(refresh, "replay_candidate", fake_replay)
    rows = [
        {"__position": 1, "winner_id": "w1", "instrument_id": "NQ"},
        {"__position": 2, "winner_id": "w2", "instrument_id": "NQ"},
    ]
    outcomes = refresh.replay_batch(rows)
    assert [outcome["status"] for outcome in outcomes] == ["replayed", "replayed"]
    assert calls == [(len(frame), "cme-globex")]


def test_compact_item_keeps_auditable_reference_not_heavy_quality():
    item = {
        "candidate_id": "w:apex", "winner_id": "w",
        "strategy": {"type": "orb", "instrument": "NQ", "session": "GLOBEX",
                     "parameters": {"large": list(range(100))}, "parameter_hash": "h"},
        "product": {"firm": "apex"}, "objective": {"name": "eval_pass_probability", "value": 0.5},
        "research": {"recent": {}, "forward": {}, "provenance": {
            "dataset": {"dataset_hash": "d", "start": "a", "end": "b", "huge": list(range(100))},
            "historical_quality": {"starts": list(range(100))},
            "post_discovery": {"quality": {"starts": list(range(100))}},
        }},
    }
    compact = refresh.compact_item(item, artifact_sha256="e" * 64)
    assert "parameters" not in compact["strategy"]
    assert "historical_quality" not in compact["research"]["provenance"]
    assert compact["research"]["provenance"]["artifact_sha256"] == "e" * 64


def test_receipt_validation_rejects_partial_sync(tmp_path, monkeypatch):
    cache = tmp_path / "engine" / "data" / "nt_exports" / "cache"
    receipts = tmp_path / "engine" / "data" / "discovery_receipts"
    cache.mkdir(parents=True)
    receipts.mkdir(parents=True)
    (cache / "NQ_stitched.parquet").write_bytes(b"complete")
    receipt = receipts / "latest.json"
    def wrong_inspector(path):
        return {"symbol": "NQ", "file": path.name, "size_bytes": path.stat().st_size,
                "sha256": hashlib.sha256(b"wrong").hexdigest(), "rows": 1,
                "timestamp_start_utc": "2026-09-15T00:00:00Z",
                "timestamp_end_utc": "2026-09-16T00:00:00Z"}
    data_receipt.build_receipt(
        cache, receipt, producer="test", producer_run_id="partial-sync",
        expected_symbols=["NQ"], inspector=wrong_inspector,
    )
    monkeypatch.setattr(refresh, "ROOT", tmp_path)
    with pytest.raises(ValueError, match="partition hash mismatch"):
        refresh.load_and_validate_receipt(receipt)


def test_worker_and_batch_limits_are_bounded():
    assert refresh.DEFAULT_WORKERS <= refresh.MAX_WORKERS <= 11
    assert refresh.MAX_STAGE_BATCH <= 250
