"""Durable gzip-json trade-series artifacts (#1704).

Full research trade rows used to live twice: JSONB TOAST on ``runs.raw_results``
and host-local parquet on ralph-discovery. PostgreSQL on ralph-live is the only
plane both discovery and the API can read after a discovery-host loss, so the
canonical copy is a checksummed BYTEA row in ``run_trade_artifacts``.
"""

from __future__ import annotations

import gzip
import hashlib
import json
from dataclasses import dataclass
from typing import Any, Mapping, Optional
from uuid import UUID

from sqlalchemy.orm import Session

from .models import RunTradeArtifact

SCHEMA_VERSION = "run-trades/v1"
CODEC = "gzip-json"
VALID_SOURCES = ("save_run", "backfill-json", "backfill-parquet", "rebacktest")


class TradeArtifactError(ValueError):
    """Malformed, mismatched, or unsupported trade artifact."""


@dataclass(frozen=True)
class EncodedTrades:
    payload: bytes
    checksum_sha256: str
    byte_size: int
    trade_count: int
    schema_version: str = SCHEMA_VERSION
    codec: str = CODEC

    def pointer(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "codec": self.codec,
            "checksum_sha256": self.checksum_sha256,
            "byte_size": self.byte_size,
            "trade_count": self.trade_count,
        }


def _jsonable(value: Any) -> Any:
    """Make trade records JSON-safe (no NaN; numpy/timestamps become primitives)."""
    import math
    from datetime import date, datetime

    try:
        import numpy as np
        import pandas as pd
    except ImportError:  # pragma: no cover
        np = None
        pd = None

    if pd is not None and isinstance(value, (pd.Timestamp, datetime, date)):
        return value.isoformat()
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if np is not None and isinstance(value, (np.bool_, bool)):
        return bool(value)
    if isinstance(value, bool):
        return value
    if np is not None and isinstance(value, np.integer):
        return int(value)
    if np is not None and isinstance(value, np.floating):
        if np.isnan(value):
            return None
        return float(value)
    if isinstance(value, float) and math.isnan(value):
        return None
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    return value


def encode_trades(trades: list[Any]) -> EncodedTrades:
    """Serialize a trade list to gzip-json. Empty input is allowed (count 0)."""
    if not isinstance(trades, list):
        raise TradeArtifactError("trades payload must be a list")
    safe = _jsonable(trades)
    if not isinstance(safe, list):
        raise TradeArtifactError("trades payload must be a list")
    # allow_nan=False so we never emit JSON that Node JSON.parse rejects.
    body = json.dumps(safe, separators=(",", ":"), default=str, allow_nan=False).encode("utf-8")
    payload = gzip.compress(body, compresslevel=6)
    return EncodedTrades(
        payload=payload,
        checksum_sha256=hashlib.sha256(payload).hexdigest(),
        byte_size=len(payload),
        trade_count=len(trades),
    )


def decode_trades(
    payload: bytes,
    checksum_sha256: str,
    codec: str = CODEC,
    schema_version: str = SCHEMA_VERSION,
) -> list[Any]:
    """Verify checksum/codec/schema then gunzip the trade list. Fail loud."""
    if schema_version != SCHEMA_VERSION:
        raise TradeArtifactError(f"unsupported schema_version {schema_version!r}")
    if codec != CODEC:
        raise TradeArtifactError(f"unsupported codec {codec!r}")
    if not isinstance(payload, (bytes, bytearray, memoryview)):
        raise TradeArtifactError("artifact payload is not bytes")
    stored = bytes(payload)
    digest = hashlib.sha256(stored).hexdigest()
    if digest != checksum_sha256:
        raise TradeArtifactError("checksum mismatch")
    raw = gzip.decompress(stored)
    decoded = json.loads(raw.decode("utf-8"))
    if not isinstance(decoded, list):
        raise TradeArtifactError("decoded artifact is not a list")
    return decoded


def artifact_pointer(encoded: EncodedTrades) -> dict[str, Any]:
    return encoded.pointer()


def publish_artifact(
    session: Session,
    run_id: UUID | str,
    encoded: EncodedTrades,
    source: str,
) -> RunTradeArtifact:
    """Insert the artifact row. Caller owns the transaction."""
    if source not in VALID_SOURCES:
        raise TradeArtifactError(f"unsupported artifact source {source!r}")
    row = RunTradeArtifact(
        run_id=run_id,
        schema_version=encoded.schema_version,
        codec=encoded.codec,
        checksum_sha256=encoded.checksum_sha256,
        byte_size=encoded.byte_size,
        trade_count=encoded.trade_count,
        payload=encoded.payload,
        source=source,
    )
    session.add(row)
    return row


def load_trades(session: Session, run_id: UUID | str) -> Optional[list[Any]]:
    """Return decoded trades from the artifact table, or None if no row."""
    row = session.get(RunTradeArtifact, run_id)
    if row is None:
        return None
    return decode_trades(row.payload, row.checksum_sha256, row.codec, row.schema_version)


def strip_trades_from_raw_results(
    raw_results: Optional[Mapping[str, Any]],
    encoded: EncodedTrades,
) -> dict[str, Any]:
    """Drop the legacy trades array; keep compact metrics + the pointer."""
    cleaned = dict(raw_results or {})
    cleaned.pop("trades", None)
    cleaned["trade_artifact"] = encoded.pointer()
    return cleaned
