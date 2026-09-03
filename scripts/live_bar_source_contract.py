"""Audit-local exact-instrument live-bar source contract.

Phase 1 deliberately provides evidence only.  It is not imported by the shipped
post-market verdict pipeline and cannot change execution, subscriptions, schema,
or audit classifications.  A future integration may choose to consume an
``ExactLiveSourceEvidence`` result only when ``fresh_exact_live_attested`` is
``ATTESTED``.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from enum import Enum
from typing import Any, Callable, Iterable, Mapping, Protocol

UTC = timezone.utc
ONE_MINUTE = timedelta(minutes=1)
MAX_CAPTURE_LAG = timedelta(minutes=5)


class SelectionStatus(str, Enum):
    """Whether an exact live source may be selected by a future audit phase."""

    SELECTED = "selected"
    UNATTESTED = "unattested"


class FreshExactLiveAttestation(str, Enum):
    """Future integration gate; Phase 1 never activates a fallback."""

    ATTESTED = "attested"
    UNATTESTED = "unattested"


class SelectionReason(str, Enum):
    """Stable, machine-readable explanation for a selection outcome."""

    EXACT_VALID = "exact_valid"
    MISSING_STRATEGY_INSTRUMENT = "missing_strategy_instrument"
    REQUESTED_INSTRUMENT_NOT_EXACT = "requested_instrument_not_exact"
    UNSUPPORTED_TIMEFRAME = "unsupported_timeframe"
    SESSION_UNAVAILABLE = "session_unavailable"
    SESSION_BOUNDS_UNAVAILABLE = "session_bounds_unavailable"
    READER_FAILED = "reader_failed"
    EMPTY_SOURCE = "empty_source"
    INVALID_ROW = "invalid_row"
    INVALID_AS_OF_TIMESTAMP = "invalid_as_of_timestamp"
    ROW_INSTRUMENT_MISMATCH = "row_instrument_mismatch"
    ROW_TIMEFRAME_MISMATCH = "row_timeframe_mismatch"
    INVALID_BAR_TIMESTAMP = "invalid_bar_timestamp"
    BAR_OUTSIDE_SESSION = "bar_outside_session"
    OFF_GRID_BAR_TIMESTAMP = "off_grid_bar_timestamp"
    DUPLICATE_BAR_TIMESTAMP = "duplicate_bar_timestamp"
    NONCONTIGUOUS_1M_COVERAGE = "noncontiguous_1m_coverage"
    SESSION_COVERAGE_INCOMPLETE = "session_coverage_incomplete"
    INVALID_OHLCV = "invalid_ohlcv"
    INVALID_CAPTURE_TIMESTAMP = "invalid_capture_timestamp"
    CAPTURE_BEFORE_BAR_COMPLETED = "capture_before_bar_completed"
    CAPTURE_TOO_LATE = "capture_too_late"
    CAPTURE_IN_FUTURE = "capture_in_future"


class ReconciliationStatus(str, Enum):
    """A source comparison never silently chooses one bar over another."""

    AGREED = "agreed"
    DISAGREEMENT = "disagreement"


@dataclass(frozen=True)
class AuditBar:
    """A normalized OHLCV bar used for cache/daily/live comparison."""

    bar_start_utc: datetime
    open: float
    high: float
    low: float
    close: float
    volume: int


@dataclass(frozen=True)
class LiveBar:
    """One `live_bars`-shaped row with the capture provenance needed to attest it."""

    instrument_id: str
    timeframe: str
    bar: AuditBar
    captured_at: datetime
    executor_version: str


@dataclass(frozen=True)
class SourceSelectionRequest:
    """Exact identity and session context a future audit must provide explicitly."""

    strategy_instrument_id: str
    requested_live_instrument_id: str
    target_session_date: date
    timeframe: str
    session: Any | None


@dataclass(frozen=True)
class LiveBarReadQuery:
    """The only query shape exposed to a source reader: exact id plus bounded window."""

    instrument_id: str
    timeframe: str
    session_start_utc: datetime
    session_end_utc: datetime


class ExactLiveBarReader(Protocol):
    """Injection seam for a read-only `live_bars` adapter or hermetic fixture."""

    def __call__(self, query: LiveBarReadQuery) -> Iterable[Mapping[str, Any]]:
        """Return raw rows without changing source state."""


SessionBoundsResolver = Callable[[date, Any], tuple[datetime, datetime]]


@dataclass(frozen=True)
class CaptureProvenance:
    """Observational provenance for the selected raw live-bar sequence."""

    source: str
    bar_count: int
    first_bar_start_utc: datetime | None
    last_bar_start_utc: datetime | None
    earliest_captured_at: datetime | None
    latest_captured_at: datetime | None
    executor_versions: tuple[str, ...]


@dataclass(frozen=True)
class ExactLiveSourceEvidence:
    """Immutable-ish audit evidence; a failed proof returns an explicit null selection."""

    strategy_instrument_id: str
    requested_live_instrument_id: str
    exact_live_instrument_id: str | None
    target_session_date: date
    timeframe: str
    session_start_utc: datetime | None
    session_end_utc: datetime | None
    status: SelectionStatus
    reason: SelectionReason
    detail: str
    fresh_exact_live_attested: FreshExactLiveAttestation
    bars: tuple[LiveBar, ...]
    capture_provenance: CaptureProvenance


@dataclass(frozen=True)
class ReconciliationReceipt:
    """One timestamp's complete source picture; conflicting values remain visible."""

    bar_start_utc: datetime
    cache_bar: AuditBar | None
    daily_bar: AuditBar | None
    live_bar: AuditBar | None
    status: ReconciliationStatus
    disagreement_fields: tuple[str, ...]
    missing_sources: tuple[str, ...]


@dataclass(frozen=True)
class CacheDailyLiveReconciliation:
    """Explicit cache/daily/live receipt collection without a merge winner."""

    status: ReconciliationStatus
    receipts: tuple[ReconciliationReceipt, ...]
    disagreement_count: int


def _empty_provenance() -> CaptureProvenance:
    return CaptureProvenance(
        source="live_bars",
        bar_count=0,
        first_bar_start_utc=None,
        last_bar_start_utc=None,
        earliest_captured_at=None,
        latest_captured_at=None,
        executor_versions=(),
    )


def _unattested(
    request: SourceSelectionRequest,
    reason: SelectionReason,
    detail: str,
    *,
    session_start_utc: datetime | None = None,
    session_end_utc: datetime | None = None,
) -> ExactLiveSourceEvidence:
    return ExactLiveSourceEvidence(
        strategy_instrument_id=request.strategy_instrument_id,
        requested_live_instrument_id=request.requested_live_instrument_id,
        exact_live_instrument_id=None,
        target_session_date=request.target_session_date,
        timeframe=request.timeframe,
        session_start_utc=session_start_utc,
        session_end_utc=session_end_utc,
        status=SelectionStatus.UNATTESTED,
        reason=reason,
        detail=detail,
        fresh_exact_live_attested=FreshExactLiveAttestation.UNATTESTED,
        bars=(),
        capture_provenance=_empty_provenance(),
    )


def _as_utc(value: Any) -> datetime:
    """Require a timezone-bearing value and normalize it to UTC without guessing."""
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    else:
        raise ValueError("timestamp must be a datetime or ISO-8601 string")
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("timestamp must carry an explicit timezone")
    return parsed.astimezone(UTC)


def _finite_number(value: Any, field: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be numeric") from exc
    if not math.isfinite(number):
        raise ValueError(f"{field} must be finite")
    return number


def _nonnegative_integral_volume(value: Any) -> int:
    number = _finite_number(value, "volume")
    if number < 0 or not number.is_integer():
        raise ValueError("volume must be a non-negative integer")
    return int(number)


def _value(row: Mapping[str, Any], *names: str) -> Any:
    for name in names:
        if name in row:
            return row[name]
    raise ValueError(f"missing required field {names[0]}")


def _coerce_live_bar(row: Mapping[str, Any]) -> LiveBar:
    if not isinstance(row, Mapping):
        raise ValueError("source row must be a mapping")
    instrument_id = str(_value(row, "instrument_id")).strip()
    timeframe = str(_value(row, "timeframe")).strip()
    executor_version = str(_value(row, "executor_version")).strip()
    if not instrument_id or not timeframe or not executor_version:
        raise ValueError("instrument_id, timeframe, and executor_version are required")

    try:
        bar_start_utc = _as_utc(_value(row, "bar_start_utc"))
    except ValueError as exc:
        raise ValueError(f"bar_start_utc timestamp invalid: {exc}") from exc
    try:
        bar = AuditBar(
            bar_start_utc=bar_start_utc,
            open=_finite_number(_value(row, "open", "Open"), "open"),
            high=_finite_number(_value(row, "high", "High"), "high"),
            low=_finite_number(_value(row, "low", "Low"), "low"),
            close=_finite_number(_value(row, "close", "Close"), "close"),
            volume=_nonnegative_integral_volume(_value(row, "volume", "Volume")),
        )
    except ValueError as exc:
        raise ValueError(f"OHLCV invalid: {exc}") from exc
    try:
        captured_at = _as_utc(_value(row, "captured_at"))
    except ValueError as exc:
        raise ValueError(f"captured_at timestamp invalid: {exc}") from exc
    return LiveBar(
        instrument_id=instrument_id,
        timeframe=timeframe,
        bar=bar,
        captured_at=captured_at,
        executor_version=executor_version,
    )


def _default_session_bounds_utc(target_date: date, session: Any) -> tuple[datetime, datetime]:
    """Delegate to the audit's existing session-bound helper; never infer a session."""
    from post_market_audit import _session_bounds_utc

    start, end = _session_bounds_utc(target_date, session)
    return _as_utc(start.to_pydatetime() if hasattr(start, "to_pydatetime") else start), _as_utc(
        end.to_pydatetime() if hasattr(end, "to_pydatetime") else end
    )


def validate_live_bar_row(
    row: LiveBar,
    *,
    request: SourceSelectionRequest,
    session_start_utc: datetime,
    session_end_utc: datetime,
    as_of_utc: datetime,
) -> SelectionReason | None:
    """Validate exact identity, UTC/session placement, OHLCV, and row-aligned capture."""
    if row.instrument_id != request.strategy_instrument_id:
        return SelectionReason.ROW_INSTRUMENT_MISMATCH
    if row.timeframe != request.timeframe:
        return SelectionReason.ROW_TIMEFRAME_MISMATCH

    bar = row.bar
    if not (session_start_utc <= bar.bar_start_utc < session_end_utc):
        return SelectionReason.BAR_OUTSIDE_SESSION
    if bar.bar_start_utc.second or bar.bar_start_utc.microsecond:
        return SelectionReason.OFF_GRID_BAR_TIMESTAMP
    if (bar.bar_start_utc - session_start_utc) % ONE_MINUTE != timedelta(0):
        return SelectionReason.OFF_GRID_BAR_TIMESTAMP
    if not (bar.low <= bar.open <= bar.high and bar.low <= bar.close <= bar.high):
        return SelectionReason.INVALID_OHLCV

    bar_completed_at = bar.bar_start_utc + ONE_MINUTE
    if row.captured_at < bar_completed_at:
        return SelectionReason.CAPTURE_BEFORE_BAR_COMPLETED
    if row.captured_at > as_of_utc:
        return SelectionReason.CAPTURE_IN_FUTURE
    if row.captured_at - bar_completed_at > MAX_CAPTURE_LAG:
        return SelectionReason.CAPTURE_TOO_LATE
    return None


def validate_1m_coverage(
    rows: tuple[LiveBar, ...],
    *,
    session_start_utc: datetime,
    session_end_utc: datetime,
) -> SelectionReason | None:
    """Require an unambiguous full one-minute session sequence; no imputed bars."""
    if not rows:
        return SelectionReason.EMPTY_SOURCE
    timestamps = [row.bar.bar_start_utc for row in rows]
    if len(set(timestamps)) != len(timestamps):
        return SelectionReason.DUPLICATE_BAR_TIMESTAMP
    ordered = sorted(timestamps)
    if any(current - prior != ONE_MINUTE for prior, current in zip(ordered, ordered[1:])):
        return SelectionReason.NONCONTIGUOUS_1M_COVERAGE
    if ordered[0] != session_start_utc or ordered[-1] != session_end_utc - ONE_MINUTE:
        return SelectionReason.SESSION_COVERAGE_INCOMPLETE
    return None


def _capture_provenance(rows: tuple[LiveBar, ...]) -> CaptureProvenance:
    ordered = tuple(sorted(rows, key=lambda row: row.bar.bar_start_utc))
    return CaptureProvenance(
        source="live_bars",
        bar_count=len(ordered),
        first_bar_start_utc=ordered[0].bar.bar_start_utc,
        last_bar_start_utc=ordered[-1].bar.bar_start_utc,
        earliest_captured_at=min(row.captured_at for row in ordered),
        latest_captured_at=max(row.captured_at for row in ordered),
        executor_versions=tuple(sorted({row.executor_version for row in ordered})),
    )


def select_exact_live_bars(
    request: SourceSelectionRequest,
    reader: ExactLiveBarReader,
    *,
    as_of_utc: datetime,
    session_bounds_resolver: SessionBoundsResolver = _default_session_bounds_utc,
) -> ExactLiveSourceEvidence:
    """Read and attest exact 1m `live_bars` without fallback, merging, or side effects.

    Identity is intentionally comparison-only: this function never strips roots,
    appends a ``.v.0`` suffix, or looks up a sibling contract.  Any ambiguity is
    an explicit unattested result for a later integration phase to handle safely.
    """
    if not isinstance(request.strategy_instrument_id, str) or not request.strategy_instrument_id.strip():
        return _unattested(request, SelectionReason.MISSING_STRATEGY_INSTRUMENT, "strategy instrument id is required")
    if request.requested_live_instrument_id != request.strategy_instrument_id:
        return _unattested(
            request,
            SelectionReason.REQUESTED_INSTRUMENT_NOT_EXACT,
            "requested live instrument id must exactly equal the strategy instrument id",
        )
    if request.timeframe != "1m":
        return _unattested(request, SelectionReason.UNSUPPORTED_TIMEFRAME, "Phase 1 attests completed 1m rows only")
    if request.session is None:
        return _unattested(request, SelectionReason.SESSION_UNAVAILABLE, "strategy session was not supplied; no fixed close was inferred")

    try:
        session_start_utc, session_end_utc = session_bounds_resolver(
            request.target_session_date, request.session
        )
        session_start_utc = _as_utc(session_start_utc)
        session_end_utc = _as_utc(session_end_utc)
    except Exception as exc:
        return _unattested(
            request,
            SelectionReason.SESSION_BOUNDS_UNAVAILABLE,
            f"existing session-bound resolver failed: {type(exc).__name__}: {str(exc)[:160]}",
        )
    if session_end_utc <= session_start_utc:
        return _unattested(
            request,
            SelectionReason.SESSION_BOUNDS_UNAVAILABLE,
            "existing session-bound resolver returned a non-positive window",
            session_start_utc=session_start_utc,
            session_end_utc=session_end_utc,
        )
    try:
        normalized_as_of_utc = _as_utc(as_of_utc)
    except ValueError as exc:
        return _unattested(
            request,
            SelectionReason.INVALID_AS_OF_TIMESTAMP,
            f"as_of_utc is invalid: {str(exc)[:160]}",
            session_start_utc=session_start_utc,
            session_end_utc=session_end_utc,
        )

    query = LiveBarReadQuery(
        instrument_id=request.strategy_instrument_id,
        timeframe=request.timeframe,
        session_start_utc=session_start_utc,
        session_end_utc=session_end_utc,
    )
    try:
        raw_rows = tuple(reader(query))
    except Exception as exc:
        return _unattested(
            request,
            SelectionReason.READER_FAILED,
            f"exact live-bar reader failed: {type(exc).__name__}: {str(exc)[:160]}",
            session_start_utc=session_start_utc,
            session_end_utc=session_end_utc,
        )
    if not raw_rows:
        return _unattested(
            request,
            SelectionReason.EMPTY_SOURCE,
            "exact live-bar reader returned no rows",
            session_start_utc=session_start_utc,
            session_end_utc=session_end_utc,
        )

    rows: list[LiveBar] = []
    for raw_row in raw_rows:
        try:
            row = _coerce_live_bar(raw_row)
        except ValueError as exc:
            field = str(exc).lower()
            reason = (
                SelectionReason.INVALID_CAPTURE_TIMESTAMP
                if "captured_at" in field
                else SelectionReason.INVALID_BAR_TIMESTAMP
                if "bar_start_utc" in field
                else SelectionReason.INVALID_OHLCV
                if "ohlcv" in field
                else SelectionReason.INVALID_ROW
            )
            return _unattested(
                request,
                reason,
                str(exc),
                session_start_utc=session_start_utc,
                session_end_utc=session_end_utc,
            )
        reason = validate_live_bar_row(
            row,
            request=request,
            session_start_utc=session_start_utc,
            session_end_utc=session_end_utc,
            as_of_utc=normalized_as_of_utc,
        )
        if reason is not None:
            return _unattested(
                request,
                reason,
                f"row at {row.bar.bar_start_utc.isoformat()} failed {reason.value}",
                session_start_utc=session_start_utc,
                session_end_utc=session_end_utc,
            )
        rows.append(row)

    immutable_rows = tuple(sorted(rows, key=lambda row: row.bar.bar_start_utc))
    coverage_reason = validate_1m_coverage(
        immutable_rows,
        session_start_utc=session_start_utc,
        session_end_utc=session_end_utc,
    )
    if coverage_reason is not None:
        return _unattested(
            request,
            coverage_reason,
            f"exact live-bar sequence failed {coverage_reason.value}",
            session_start_utc=session_start_utc,
            session_end_utc=session_end_utc,
        )

    return ExactLiveSourceEvidence(
        strategy_instrument_id=request.strategy_instrument_id,
        requested_live_instrument_id=request.requested_live_instrument_id,
        exact_live_instrument_id=request.strategy_instrument_id,
        target_session_date=request.target_session_date,
        timeframe=request.timeframe,
        session_start_utc=session_start_utc,
        session_end_utc=session_end_utc,
        status=SelectionStatus.SELECTED,
        reason=SelectionReason.EXACT_VALID,
        detail="exact 1m live-bar coverage and capture provenance attested",
        fresh_exact_live_attested=FreshExactLiveAttestation.ATTESTED,
        bars=immutable_rows,
        capture_provenance=_capture_provenance(immutable_rows),
    )


def _index_source(source_name: str, bars: Iterable[AuditBar]) -> dict[datetime, AuditBar]:
    indexed: dict[datetime, AuditBar] = {}
    for bar in bars:
        timestamp = _as_utc(bar.bar_start_utc)
        if timestamp in indexed:
            raise ValueError(f"{source_name} supplied duplicate timestamp {timestamp.isoformat()}")
        indexed[timestamp] = AuditBar(
            bar_start_utc=timestamp,
            open=bar.open,
            high=bar.high,
            low=bar.low,
            close=bar.close,
            volume=bar.volume,
        )
    return indexed


def _disagreement_fields(bars: tuple[AuditBar | None, ...]) -> tuple[str, ...]:
    present = tuple(bar for bar in bars if bar is not None)
    if len(present) <= 1:
        return ()
    fields = ("open", "high", "low", "close", "volume")
    return tuple(
        field
        for field in fields
        if len({getattr(bar, field) for bar in present}) > 1
    )


def reconcile_cache_daily_live(
    cache_bars: Iterable[AuditBar],
    daily_bars: Iterable[AuditBar],
    live_bars: Iterable[AuditBar],
) -> CacheDailyLiveReconciliation:
    """Return a receipt for every timestamp and preserve every source's values.

    Duplicate rows raise instead of becoming a last-write-wins merge.  A missing
    source or any OHLCV disagreement is represented in the receipt and leaves
    the reconciliation in ``DISAGREEMENT``.
    """
    cache = _index_source("cache", cache_bars)
    daily = _index_source("daily", daily_bars)
    live = _index_source("live", live_bars)
    receipts: list[ReconciliationReceipt] = []
    for timestamp in sorted(set(cache) | set(daily) | set(live)):
        source_bars = (cache.get(timestamp), daily.get(timestamp), live.get(timestamp))
        missing = tuple(
            source_name
            for source_name, bar in zip(("cache", "daily", "live"), source_bars)
            if bar is None
        )
        fields = _disagreement_fields(source_bars)
        status = ReconciliationStatus.AGREED if not missing and not fields else ReconciliationStatus.DISAGREEMENT
        receipts.append(
            ReconciliationReceipt(
                bar_start_utc=timestamp,
                cache_bar=source_bars[0],
                daily_bar=source_bars[1],
                live_bar=source_bars[2],
                status=status,
                disagreement_fields=fields,
                missing_sources=missing,
            )
        )
    immutable_receipts = tuple(receipts)
    disagreements = sum(
        receipt.status is ReconciliationStatus.DISAGREEMENT for receipt in immutable_receipts
    )
    status = ReconciliationStatus.DISAGREEMENT if disagreements else ReconciliationStatus.AGREED
    return CacheDailyLiveReconciliation(
        status=status,
        receipts=immutable_receipts,
        disagreement_count=disagreements,
    )
