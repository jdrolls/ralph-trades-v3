"""Bounded, deterministic candidate-signal evidence for post-market audit.

Receipts retain only a human-inspectable tail of source bars.  They fingerprint
(they do not retain) the complete source window which the executor evaluated.
Persistence is observational and is deliberately isolated from order state.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
from datetime import datetime, timezone
from typing import Any, Callable, Mapping, Sequence

from sqlalchemy import text

# 64 bars bounds each receipt's human-inspection payload. Aggregate storage is
# bounded separately by time, with a small purge batch on every off-loop write.
MAX_SOURCE_BARS = 64
EVIDENCE_RETENTION_DAYS = 90
EVIDENCE_RETENTION_PURGE_BATCH = 1000
# #2191: receipt writes run on a small dedicated thread pool with retries. A
# wedged DB must fail the attempt (and let the retry loop back off) rather than
# pin a writer thread forever. One-row insert + bounded purge: 3s is ample.
EVIDENCE_WRITE_STATEMENT_TIMEOUT = "3s"
EVIDENCE_WRITE_LOCK_TIMEOUT = "1s"


def _canonical_json(value: Any) -> str:
    """Return stable JSON or reject values that cannot be audited exactly."""
    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError("evidence value must be canonical JSON") from exc


def _sha256(value: Any) -> str:
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def _utc_iso(value: Any) -> str:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        else:
            value = value.astimezone(timezone.utc)
        return value.isoformat().replace("+00:00", "Z")
    text_value = str(value)
    if not text_value:
        raise ValueError("bar timestamp is required")
    return text_value


def _number(value: Any, field: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"bar {field} must be numeric") from exc
    if not math.isfinite(number):
        raise ValueError(f"bar {field} must be finite")
    return number


def _bar_value(bar: Mapping[str, Any], upper: str, lower: str) -> Any:
    if upper in bar:
        return bar[upper]
    if lower in bar:
        return bar[lower]
    raise ValueError(f"bar {lower} is required")


def normalize_source_bars(source_bars: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Canonicalize OHLCV bars before fingerprinting or bounded retention."""
    if not source_bars:
        raise ValueError("source window must contain at least one bar")
    normalized: list[dict[str, Any]] = []
    for bar in source_bars:
        if not isinstance(bar, Mapping):
            raise ValueError("source bar must be a mapping")
        normalized.append({
            "timestamp": _utc_iso(_bar_value(bar, "timestamp", "timestamp")),
            "open": _number(_bar_value(bar, "Open", "open"), "open"),
            "high": _number(_bar_value(bar, "High", "high"), "high"),
            "low": _number(_bar_value(bar, "Low", "low"), "low"),
            "close": _number(_bar_value(bar, "Close", "close"), "close"),
            "volume": _number(_bar_value(bar, "Volume", "volume"), "volume"),
        })
    return normalized


def source_bars_from_dataframe(frame: Any) -> list[dict[str, Any]]:
    """Materialize the executor/audit raw-frame contract before resampling.

    Both sides hash these same index-labelled, OHLCV-cased records.  Keep this
    conversion in the receipt module rather than duplicating it in the executor
    and audit: changing either the source-frame shape or its column order must
    change both consumers together.
    """
    if frame is None or getattr(frame, "empty", True):
        return []
    required = ("Open", "High", "Low", "Close", "Volume")
    columns = getattr(frame, "columns", ())
    if any(column not in columns for column in required):
        return []
    return [
        {
            "timestamp": timestamp,
            "Open": row["Open"],
            "High": row["High"],
            "Low": row["Low"],
            "Close": row["Close"],
            "Volume": row["Volume"],
        }
        for timestamp, row in frame.loc[:, required].iterrows()
    ]


def build_source_window_receipt(source_bars: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Fingerprint an exact full raw source window without retaining it."""
    normalized = normalize_source_bars(source_bars)
    return {
        "fingerprint": _sha256(normalized),
        "count": len(normalized),
        "start": normalized[0]["timestamp"],
        "end": normalized[-1]["timestamp"],
    }


def build_strategy_snapshot(
    parameters: Mapping[str, Any], base_timeframe: str,
) -> dict[str, Any]:
    """Canonicalize the effective strategy settings that governed a decision."""
    if not isinstance(parameters, Mapping):
        raise ValueError("strategy parameters must be a mapping")
    if not isinstance(base_timeframe, str) or not base_timeframe.strip():
        raise ValueError("base timeframe is required")
    snapshot = {
        "base_timeframe": base_timeframe.strip(),
        "parameters": json.loads(_canonical_json(dict(parameters))),
    }
    snapshot["fingerprint"] = _sha256(snapshot)
    return snapshot


def build_candidate_decision_evidence(
    *,
    live_strategy_id: int,
    candidate_time: Any,
    action: str,
    reason: str | None,
    source_bars: Sequence[Mapping[str, Any]],
    strategy_parameters: Mapping[str, Any],
    base_timeframe: str,
) -> dict[str, Any]:
    """Return a deterministic receipt for the exact candidate input.

    ``source_bars`` is the full raw window evaluated by the executor.  Only its
    final ``MAX_SOURCE_BARS`` bars are persisted.  Callers must not pre-trim it:
    doing so changes the source-window fingerprint and makes the receipt honest
    about the smaller input actually supplied.
    """
    if not isinstance(live_strategy_id, int) or live_strategy_id <= 0:
        raise ValueError("live_strategy_id must be a positive integer")
    if action not in {"Buy", "Sell"}:
        raise ValueError("candidate action must be Buy or Sell")

    normalized = normalize_source_bars(source_bars)
    candidate = {
        "candidate_time": _utc_iso(candidate_time),
        "action": action,
        "reason": str(reason or "")[:512],
    }
    source_window = {
        "fingerprint": _sha256(normalized),
        "count": len(normalized),
        "start": normalized[0]["timestamp"],
        "end": normalized[-1]["timestamp"],
    }
    strategy_snapshot = build_strategy_snapshot(strategy_parameters, base_timeframe)
    canonical = {
        "live_strategy_id": live_strategy_id,
        "candidate": candidate,
        "source_window": source_window,
        "strategy_snapshot": strategy_snapshot,
        "source_bars": normalized[-MAX_SOURCE_BARS:],
    }
    canonical["decision_fingerprint"] = _sha256(canonical)
    return canonical


def persist_candidate_decision_evidence(
    session_factory: Callable[[], Any], evidence: Mapping[str, Any], *, logger=None
) -> bool:
    """Insert one receipt through a dedicated session; never raise into trading.

    A missing migration, DB outage, or serialization failure is logged and
    returns ``False``.  The supplied factory must not be the order transaction.
    Idempotent: ``ON CONFLICT DO NOTHING`` makes a retry of an already-committed
    receipt a successful no-op (#2191 retries rely on this).
    """
    logger = logger or logging.getLogger(__name__)
    try:
        with session_factory() as session:
            # set_config(..., true) == SET LOCAL: scoped to this transaction so
            # it cannot leak onto the next checkout of a pooled connection.
            session.execute(
                text(
                    "SELECT set_config('statement_timeout', :statement_timeout, true), "
                    "set_config('lock_timeout', :lock_timeout, true)"
                ),
                {
                    "statement_timeout": EVIDENCE_WRITE_STATEMENT_TIMEOUT,
                    "lock_timeout": EVIDENCE_WRITE_LOCK_TIMEOUT,
                },
            )
            session.execute(text("""
                INSERT INTO live_signal_decisions (
                    live_strategy_id, candidate_time, action, signal_reason,
                    decision_fingerprint, source_bars, source_window,
                    strategy_snapshot, candidate
                ) VALUES (
                    :live_strategy_id, :candidate_time, :action, :signal_reason,
                    :decision_fingerprint, CAST(:source_bars AS jsonb),
                    CAST(:source_window AS jsonb), CAST(:strategy_snapshot AS jsonb),
                    CAST(:candidate AS jsonb)
                )
                ON CONFLICT (live_strategy_id, candidate_time, action, decision_fingerprint)
                DO NOTHING
            """), {
                "live_strategy_id": evidence["live_strategy_id"],
                "candidate_time": evidence["candidate"]["candidate_time"],
                "action": evidence["candidate"]["action"],
                "signal_reason": evidence["candidate"]["reason"],
                "decision_fingerprint": evidence["decision_fingerprint"],
                "source_bars": _canonical_json(evidence["source_bars"]),
                "source_window": _canonical_json(evidence["source_window"]),
                "strategy_snapshot": _canonical_json(evidence["strategy_snapshot"]),
                "candidate": _canonical_json(evidence["candidate"]),
            })
            if evidence.get("_canary_exercise") is not None:
                try:
                    # A missing canary migration must not discard the existing
                    # candidate receipt. Missing canary proof still blocks SLOs.
                    with session.begin_nested():
                        from src.live.canary_signal_evidence import persist_signal_context
                        persist_signal_context(session, evidence)
                except Exception as exc:
                    logger.error("canary_signal_evidence_persist_failed: %s", exc)
            try:
                # SAVEPOINT isolation matters: a lock timeout or other purge
                # failure must not abort the receipt INSERT's outer transaction.
                with session.begin_nested():
                    session.execute(
                        text("SET LOCAL lock_timeout = '250ms'"), {}
                    )
                    session.execute(text("""
                        WITH expired AS (
                            SELECT id
                            FROM live_signal_decisions
                            WHERE captured_at < CURRENT_TIMESTAMP
                                - (:retention_days * INTERVAL '1 day')
                            ORDER BY captured_at, id
                            LIMIT :purge_batch_size
                            FOR UPDATE SKIP LOCKED
                        )
                        DELETE FROM live_signal_decisions AS decisions
                        USING expired
                        WHERE decisions.id = expired.id
                    """), {
                        "retention_days": EVIDENCE_RETENTION_DAYS,
                        "purge_batch_size": EVIDENCE_RETENTION_PURGE_BATCH,
                    })
            except Exception as exc:
                logger.warning(
                    "candidate_decision_evidence_retention_purge_failed: %s", exc
                )
            session.commit()
        return True
    except Exception as exc:  # evidence is non-blocking by contract
        logger.warning("candidate_decision_evidence_persist_failed: %s", exc)
        return False
