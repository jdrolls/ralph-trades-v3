"""Hermetic Phase 1 contract tests for exact-instrument live-bar audit sources."""
from __future__ import annotations

import sys
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = REPO_ROOT / "scripts"
ENGINE_DIR = REPO_ROOT / "engine"
for path in (str(SCRIPTS_DIR), str(ENGINE_DIR)):
    if path not in sys.path:
        sys.path.insert(0, path)

from live_bar_source_contract import (  # noqa: E402
    AuditBar,
    FreshExactLiveAttestation,
    ReconciliationStatus,
    SelectionReason,
    SelectionStatus,
    SourceSelectionRequest,
    reconcile_cache_daily_live,
    select_exact_live_bars,
)
from src.live.session import SessionConfig  # noqa: E402

UTC = timezone.utc
TARGET_DATE = date(2026, 7, 1)
SESSION = SessionConfig(
    start_time=time(9, 30),
    end_time=time(9, 33),
    trading_days=["Mon", "Tue", "Wed", "Thu", "Fri"],
)
SESSION_START = datetime(2026, 7, 1, 13, 30, tzinfo=UTC)
AS_OF = datetime(2026, 7, 1, 14, 0, tzinfo=UTC)


def _request(*, requested_instrument_id: str = "NQ.v.0") -> SourceSelectionRequest:
    return SourceSelectionRequest(
        strategy_instrument_id="NQ.v.0",
        requested_live_instrument_id=requested_instrument_id,
        target_session_date=TARGET_DATE,
        timeframe="1m",
        session=SESSION,
    )


def _session_bounds(_target_date: date, _session: SessionConfig) -> tuple[datetime, datetime]:
    """Hermetic seam standing in for post_market_audit._session_bounds_utc."""
    return SESSION_START, SESSION_START + timedelta(minutes=3)


def _select(request: SourceSelectionRequest, reader, *, as_of_utc: datetime = AS_OF):
    return select_exact_live_bars(
        request,
        reader,
        as_of_utc=as_of_utc,
        session_bounds_resolver=_session_bounds,
    )


def _rows(*, instrument_id: str = "NQ.v.0") -> list[dict]:
    return [
        {
            "instrument_id": instrument_id,
            "timeframe": "1m",
            "bar_start_utc": SESSION_START + timedelta(minutes=offset),
            "open": 100.0 + offset,
            "high": 101.0 + offset,
            "low": 99.0 + offset,
            "close": 100.5 + offset,
            "volume": 10 + offset,
            "captured_at": SESSION_START + timedelta(minutes=offset, seconds=61),
            "executor_version": "test-live-bars",
        }
        for offset in range(3)
    ]


def test_select_exact_live_bars_attests_full_exact_valid_control():
    calls = []
    rows = _rows()

    def reader(query):
        calls.append(query)
        return rows

    result = _select(_request(), reader)

    assert result.status is SelectionStatus.SELECTED
    assert result.reason is SelectionReason.EXACT_VALID
    assert result.fresh_exact_live_attested is FreshExactLiveAttestation.ATTESTED
    assert result.strategy_instrument_id == "NQ.v.0"
    assert result.requested_live_instrument_id == "NQ.v.0"
    assert result.exact_live_instrument_id == "NQ.v.0"
    assert result.target_session_date == TARGET_DATE
    assert result.timeframe == "1m"
    assert result.capture_provenance.bar_count == 3
    assert result.capture_provenance.executor_versions == ("test-live-bars",)
    assert result.session_start_utc == SESSION_START
    assert result.session_end_utc == SESSION_START + timedelta(minutes=3)
    assert len(calls) == 1
    assert calls[0].instrument_id == "NQ.v.0"
    assert calls[0].timeframe == "1m"
    assert rows == _rows(), "selection is audit-only and must not mutate reader rows"


@pytest.mark.parametrize(
    ("requested_instrument_id", "row_instrument_id", "expected_reason"),
    [
        ("NQ", "NQ.v.0", SelectionReason.REQUESTED_INSTRUMENT_NOT_EXACT),
        ("NQ.v.0", "MNQ.v.0", SelectionReason.ROW_INSTRUMENT_MISMATCH),
        ("NQ.v.0", "NQ.v.1", SelectionReason.ROW_INSTRUMENT_MISMATCH),
    ],
)
def test_select_exact_live_bars_rejects_root_sibling_and_wrong_contract(
    requested_instrument_id, row_instrument_id, expected_reason
):
    calls = []

    def reader(query):
        calls.append(query)
        return _rows(instrument_id=row_instrument_id)

    result = _select(_request(requested_instrument_id=requested_instrument_id), reader)

    assert result.status is SelectionStatus.UNATTESTED
    assert result.reason is expected_reason
    assert result.fresh_exact_live_attested is FreshExactLiveAttestation.UNATTESTED
    assert result.bars == ()
    if expected_reason is SelectionReason.REQUESTED_INSTRUMENT_NOT_EXACT:
        assert calls == [], "an inexact request must not reach a source reader"
    else:
        assert len(calls) == 1


@pytest.mark.parametrize(
    ("mutate_rows", "expected_reason"),
    [
        (
            lambda rows: rows.append(dict(rows[0])),
            SelectionReason.DUPLICATE_BAR_TIMESTAMP,
        ),
        (
            lambda rows: rows.pop(1),
            SelectionReason.NONCONTIGUOUS_1M_COVERAGE,
        ),
        (
            lambda rows: rows.__setitem__(
                1,
                dict(rows[1], bar_start_utc=rows[1]["bar_start_utc"] + timedelta(seconds=30)),
            ),
            SelectionReason.OFF_GRID_BAR_TIMESTAMP,
        ),
    ],
)
def test_select_exact_live_bars_rejects_duplicate_gap_and_off_grid_rows(
    mutate_rows, expected_reason
):
    rows = _rows()
    mutate_rows(rows)

    result = _select(_request(), lambda _query: rows)

    assert result.status is SelectionStatus.UNATTESTED
    assert result.reason is expected_reason
    assert result.fresh_exact_live_attested is FreshExactLiveAttestation.UNATTESTED


@pytest.mark.parametrize(
    ("captured_at", "expected_reason"),
    [
        (SESSION_START + timedelta(seconds=59), SelectionReason.CAPTURE_BEFORE_BAR_COMPLETED),
        (SESSION_START + timedelta(minutes=6, seconds=1), SelectionReason.CAPTURE_TOO_LATE),
        (AS_OF + timedelta(seconds=1), SelectionReason.CAPTURE_IN_FUTURE),
        ("not-a-timestamp", SelectionReason.INVALID_CAPTURE_TIMESTAMP),
    ],
)
def test_select_exact_live_bars_rejects_row_aligned_capture_timestamp_failures(
    captured_at, expected_reason
):
    rows = _rows()
    rows[0]["captured_at"] = captured_at

    result = _select(_request(), lambda _query: rows)

    assert result.status is SelectionStatus.UNATTESTED
    assert result.reason is expected_reason
    assert result.fresh_exact_live_attested is FreshExactLiveAttestation.UNATTESTED


def test_select_exact_live_bars_rejects_invalid_ohlcv_without_reader_side_effects():
    rows = _rows()
    rows[0]["high"] = 99.0
    calls = []

    result = _select(_request(), lambda query: calls.append(query) or rows)

    assert result.status is SelectionStatus.UNATTESTED
    assert result.reason is SelectionReason.INVALID_OHLCV
    assert result.fresh_exact_live_attested is FreshExactLiveAttestation.UNATTESTED
    assert len(calls) == 1


def test_select_exact_live_bars_never_infers_a_fixed_session_close():
    request = SourceSelectionRequest(
        strategy_instrument_id="NQ.v.0",
        requested_live_instrument_id="NQ.v.0",
        target_session_date=TARGET_DATE,
        timeframe="1m",
        session=None,
    )

    result = _select(request, lambda _query: pytest.fail("reader must not be called"))

    assert result.status is SelectionStatus.UNATTESTED
    assert result.reason is SelectionReason.SESSION_UNAVAILABLE
    assert "no fixed close was inferred" in result.detail


def test_reconciliation_receipt_exposes_daily_live_disagreement_without_merging():
    timestamp = SESSION_START
    cache = [AuditBar(timestamp, 100.0, 101.0, 99.0, 100.5, 10)]
    daily = [AuditBar(timestamp, 100.0, 101.0, 99.0, 100.5, 10)]
    live = [AuditBar(timestamp, 100.0, 101.0, 99.0, 100.75, 10)]

    reconciliation = reconcile_cache_daily_live(cache, daily, live)

    assert reconciliation.status is ReconciliationStatus.DISAGREEMENT
    assert reconciliation.disagreement_count == 1
    receipt = reconciliation.receipts[0]
    assert receipt.status is ReconciliationStatus.DISAGREEMENT
    assert receipt.disagreement_fields == ("close",)
    assert receipt.cache_bar == cache[0]
    assert receipt.daily_bar == daily[0]
    assert receipt.live_bar == live[0]
    assert receipt.live_bar.close == 100.75
    assert receipt.daily_bar.close == 100.5


def test_select_exact_live_bars_rejects_naive_as_of_before_reader_invocation():
    calls = []

    result = _select(
        _request(),
        lambda query: calls.append(query) or _rows(),
        as_of_utc=datetime(2026, 7, 1, 14, 0),
    )

    assert result.status is SelectionStatus.UNATTESTED
    assert result.reason is SelectionReason.INVALID_AS_OF_TIMESTAMP
    assert result.fresh_exact_live_attested is FreshExactLiveAttestation.UNATTESTED
    assert calls == []


def test_reader_exception_returns_explicit_unattested_result_without_propagating():
    def reader(_query):
        raise RuntimeError("database unavailable")

    result = _select(_request(), reader)

    assert result.status is SelectionStatus.UNATTESTED
    assert result.reason is SelectionReason.READER_FAILED
    assert result.fresh_exact_live_attested is FreshExactLiveAttestation.UNATTESTED
    assert result.bars == ()
    assert "database unavailable" in result.detail
