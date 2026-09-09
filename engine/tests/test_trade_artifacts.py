"""#1704 gzip-json trade artifacts: encode/decode, persist contract, fail-closed publish."""

from __future__ import annotations

import gzip
import hashlib
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pandas as pd
import pytest

from src.database.trade_artifacts import (
    CODEC,
    SCHEMA_VERSION,
    EncodedTrades,
    TradeArtifactError,
    decode_trades,
    encode_trades,
    load_trades,
    publish_artifact,
    strip_trades_from_raw_results,
)
from src.main import RalphEngine, convert_numpy_types


def _sample_trades():
    return [
        {"ExitTime": "2026-09-01T15:00:00", "Direction": "Long", "Profit": 12.5},
        {"ExitTime": "2026-09-01T16:00:00", "Direction": "Short", "Profit": -4.0},
    ]


def test_encode_decode_roundtrip():
    encoded = encode_trades(_sample_trades())
    assert encoded.codec == CODEC
    assert encoded.schema_version == SCHEMA_VERSION
    assert encoded.trade_count == 2
    assert encoded.byte_size == len(encoded.payload)
    assert encoded.checksum_sha256 == hashlib.sha256(encoded.payload).hexdigest()
    assert gzip.decompress(encoded.payload)
    assert decode_trades(
        encoded.payload, encoded.checksum_sha256, encoded.codec, encoded.schema_version
    ) == _sample_trades()


def test_checksum_mismatch_raises():
    encoded = encode_trades(_sample_trades())
    with pytest.raises(TradeArtifactError, match="checksum"):
        decode_trades(encoded.payload, "0" * 64, encoded.codec, encoded.schema_version)


def test_encode_turns_nan_into_null_so_node_can_parse():
    encoded = encode_trades([{"Profit": float("nan")}])
    decoded = decode_trades(encoded.payload, encoded.checksum_sha256)
    assert decoded == [{"Profit": None}]


def test_encode_sanitizes_numpy_scalars_from_parquet_records():
    np = pytest.importorskip("numpy")
    encoded = encode_trades([{"Profit": np.float64(1.5), "N": np.int64(3)}])
    decoded = decode_trades(encoded.payload, encoded.checksum_sha256)
    assert decoded == [{"Profit": 1.5, "N": 3}]


def test_unsupported_codec_and_schema_raise():
    encoded = encode_trades(_sample_trades())
    with pytest.raises(TradeArtifactError, match="codec"):
        decode_trades(encoded.payload, encoded.checksum_sha256, "parquet", SCHEMA_VERSION)
    with pytest.raises(TradeArtifactError, match="schema_version"):
        decode_trades(encoded.payload, encoded.checksum_sha256, CODEC, "v0")


def test_strip_trades_keeps_compact_keys():
    encoded = encode_trades(_sample_trades())
    raw = {
        "trades": _sample_trades(),
        "session_metrics": {"sharpe": 1.2},
        "metric_contract": {"metric_version": "session-return-v2"},
        "dsr_inputs": {"eligible": True},
        "apex": {"phase1": {"pr90": 0.5}},
    }
    cleaned = strip_trades_from_raw_results(raw, encoded)
    assert "trades" not in cleaned
    assert cleaned["session_metrics"]["sharpe"] == 1.2
    assert cleaned["trade_artifact"]["checksum_sha256"] == encoded.checksum_sha256
    assert cleaned["trade_artifact"]["trade_count"] == 2


class _CapturedRun:
    created = []

    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)
        self.id = uuid4()
        self.created.append(self)


def test_save_run_omits_jsonb_trades_and_publishes_artifact():
    _CapturedRun.created.clear()
    added = []
    committed = {"n": 0}

    class RecordingDatabase:
        def add(self, obj):
            added.append(obj)

        def flush(self):
            return None

        def commit(self):
            committed["n"] += 1

    class RecordingContext:
        def __enter__(self):
            return RecordingDatabase()

        def __exit__(self, exc_type, exc_value, traceback):
            return False

    engine = RalphEngine.__new__(RalphEngine)
    engine.mode = "eval"
    engine._pair_trial_cache = {}
    engine._instrument_trial_cache = {}
    trades_df = pd.DataFrame(_sample_trades())
    result = {
        "net_profit": 8.5,
        "total_trades": 2,
        "trades": trades_df,
        "session_metrics": {"sharpe": 0.4},
        "metric_contract": {"metric_version": "session-return-v2"},
    }

    with patch("src.main.Run", _CapturedRun), patch(
        "src.main.get_db", return_value=RecordingContext()
    ), patch("src.main._write_local_trade_cache"):
        run_id = engine.save_run(
            {"id": "orb"},
            {"id": "ES.v.0", "symbol": "ES"},
            {"parameter": 1},
            1,
            result,
            True,
            None,
            12.0,
        )

    assert str(run_id) == str(_CapturedRun.created[0].id)
    raw = _CapturedRun.created[0].raw_results
    assert "trades" not in raw
    assert raw["trade_artifact"]["schema_version"] == SCHEMA_VERSION
    assert raw["trade_artifact"]["codec"] == CODEC
    assert raw["trade_artifact"]["trade_count"] == 2
    assert raw["session_metrics"]["sharpe"] == 0.4
    assert any(type(obj).__name__ == "RunTradeArtifact" or getattr(obj, "payload", None) for obj in added)
    assert committed["n"] >= 1


def test_save_run_raises_when_publish_fails():
    _CapturedRun.created.clear()

    class BoomDatabase:
        def add(self, obj):
            if getattr(obj, "payload", None) is not None or type(obj).__name__ == "RunTradeArtifact":
                raise RuntimeError("artifact insert failed")

        def flush(self):
            return None

        def commit(self):
            raise AssertionError("must not commit after artifact failure")

    class BoomContext:
        def __enter__(self):
            return BoomDatabase()

        def __exit__(self, exc_type, exc_value, traceback):
            return False

    engine = RalphEngine.__new__(RalphEngine)
    engine.mode = "eval"
    engine._pair_trial_cache = {}
    engine._instrument_trial_cache = {}
    result = {
        "net_profit": 8.5,
        "total_trades": 2,
        "trades": pd.DataFrame(_sample_trades()),
    }

    with patch("src.main.Run", _CapturedRun), patch(
        "src.main.get_db", return_value=BoomContext()
    ), patch("src.main._write_local_trade_cache"):
        with pytest.raises(RuntimeError, match="artifact insert failed"):
            engine.save_run(
                {"id": "orb"},
                {"id": "ES.v.0", "symbol": "ES"},
                {"parameter": 1},
                1,
                result,
                True,
                None,
                12.0,
            )


def test_load_trades_prefers_artifact_row():
    encoded = encode_trades(_sample_trades())
    session = MagicMock()
    row = MagicMock()
    row.payload = encoded.payload
    row.checksum_sha256 = encoded.checksum_sha256
    row.codec = encoded.codec
    row.schema_version = encoded.schema_version
    session.get.return_value = row
    assert load_trades(session, uuid4()) == _sample_trades()
    session.get.return_value = None
    assert load_trades(session, uuid4()) is None


def test_convert_numpy_types_still_serializes_trade_records():
    df = pd.DataFrame(_sample_trades())
    records = convert_numpy_types(df.to_dict(orient="records"))
    encoded = encode_trades(records)
    assert decode_trades(encoded.payload, encoded.checksum_sha256) == records
