"""Tests for issue #781: malformed-OHLC NG live bars abort the whole batch write.

The IBKR live feed occasionally emits an NG bar whose OHLC ordering violates the
`live_bars_ohlc_ordered` CHECK constraint (e.g. high < close). Pre-fix, the raw
INSERT raised psycopg2 CheckViolation, which aborted the ENTIRE `get_db()`
transaction — dropping every valid sibling bar in the batch and logging only a
bare ERROR with no values (~68/day, NG-only).

Fix: `_write_live_bars_rows` validates OHLC ordering per row, SKIPS a malformed
bar with a loud WARNING carrying the offending open/high/low/close + bar_start_utc
+ which predicate failed, and continues the batch. No clamped bar is fabricated
into the audit ledger.

These tests assert:
  * `_ohlc_violations` mirrors the SQL CHECK exactly (each inversion + valid + NaN);
  * a malformed bar is NOT inserted (db.execute never sees it);
  * a malformed bar does NOT drop valid sibling bars in the same batch;
  * the skip emits a WARNING with the actual O/H/L/C values (the issue's
    "diagnostic step 1" requirement — verified via caplog, not a mock);
  * the return tuple reports rows_malformed.
"""
from __future__ import annotations

import logging
from datetime import datetime

from src.tradovate.ibkr_feed import IBKRFeed


# --------------------------------------------------------------------------
# Helpers (mirror test_ibkr_feed_live_bars_snapshot.py)
# --------------------------------------------------------------------------


def _bar(ts: datetime, o: float, h: float, l: float, c: float, volume: int = 1000) -> dict:
    return {"timestamp": ts, "open": o, "high": h, "low": l, "close": c, "volume": volume}


def _good_bar(ts: datetime, close: float = 100.0) -> dict:
    return _bar(ts, o=close - 0.25, h=close + 0.25, l=close - 0.50, c=close)


class _FakeResult:
    def __init__(self, rowcount: int = 1) -> None:
        self.rowcount = rowcount


class _FakeDB:
    """Captures executed (sql_text, params) pairs; returns rowcount=1 each."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    def execute(self, stmt, params):  # noqa: ANN001 - matches SQLAlchemy shape
        self.calls.append((str(stmt), params))
        return _FakeResult(rowcount=1)


class _FakeDBContext:
    def __init__(self, db) -> None:
        self._db = db

    def __enter__(self):
        return self._db

    def __exit__(self, *exc) -> bool:
        return False


def _run_write(records: list[dict], upsert: bool = False) -> tuple[_FakeDB, tuple[int, int, int]]:
    feed = IBKRFeed()
    fake_db = _FakeDB()
    counts = feed._write_live_bars_rows(
        fake_db, "NG.v.0", records, executor_version="test", upsert=upsert
    )
    return fake_db, counts


# --------------------------------------------------------------------------
# _ohlc_violations mirrors the SQL CHECK exactly
# --------------------------------------------------------------------------


def test_ohlc_violations_valid_bar_is_clean():
    # low<=open, low<=close, high>=open, high>=close, high>=low
    assert IBKRFeed._ohlc_violations(o=99.75, h=100.25, l=99.5, c=100.0) == []


def test_ohlc_violations_high_below_close():
    bad = IBKRFeed._ohlc_violations(o=100.0, h=99.0, l=98.0, c=100.5)
    assert "high>=close" in bad
    assert "high>=open" in bad  # 99 < 100 too


def test_ohlc_violations_high_below_low():
    bad = IBKRFeed._ohlc_violations(o=100.0, h=99.0, l=101.0, c=100.0)
    assert "high>=low" in bad
    assert "low<=open" in bad
    assert "low<=close" in bad


def test_ohlc_violations_low_above_open():
    bad = IBKRFeed._ohlc_violations(o=100.0, h=102.0, l=100.5, c=101.0)
    assert bad == ["low<=open"]


def test_ohlc_violations_equal_values_ok():
    # A flat bar (o==h==l==c) satisfies every >= / <= predicate.
    assert IBKRFeed._ohlc_violations(o=100.0, h=100.0, l=100.0, c=100.0) == []


def test_ohlc_violations_nan_is_flagged():
    # NaN comparisons are all False → every predicate fails → bar is flagged
    # (and would otherwise violate the NOT-NULL/CHECK contract).
    bad = IBKRFeed._ohlc_violations(o=float("nan"), h=100.0, l=99.0, c=100.0)
    assert bad, "NaN open must be flagged malformed"


# --------------------------------------------------------------------------
# _live_bar_violations covers the FULL CHECK surface (ordering + volume + finiteness)
# --------------------------------------------------------------------------


def test_live_bar_violations_valid_bar_is_clean():
    assert IBKRFeed._live_bar_violations(o=99.75, h=100.25, l=99.5, c=100.0, volume=1000) == []


def test_live_bar_violations_negative_volume_flagged():
    # Valid OHLC ordering, but volume < 0 violates live_bars_volume_nonneg —
    # the SIBLING CHECK that the ordering-only guard missed (Forge/Engineer HIGH).
    bad = IBKRFeed._live_bar_violations(o=99.75, h=100.25, l=99.5, c=100.0, volume=-5)
    assert "volume>=0" in bad
    # ordering is fine, so that's the ONLY violation
    assert bad == ["volume>=0"]


def test_live_bar_violations_inf_flagged():
    # inf high PASSES every ordering predicate but is a garbage DOUBLE PRECISION.
    bad = IBKRFeed._live_bar_violations(o=100.0, h=float("inf"), l=99.0, c=100.0, volume=10)
    assert "nonfinite_ohlc" in bad


def test_live_bar_violations_nan_flagged():
    bad = IBKRFeed._live_bar_violations(o=float("nan"), h=100.0, l=99.0, c=100.0, volume=10)
    assert "nonfinite_ohlc" in bad


def test_live_bar_violations_ordering_and_volume_both():
    bad = IBKRFeed._live_bar_violations(o=100.0, h=99.0, l=98.0, c=100.5, volume=-1)
    assert "high>=close" in bad
    assert "volume>=0" in bad


# --------------------------------------------------------------------------
# Write path: malformed bar is skipped, not inserted
# --------------------------------------------------------------------------


def test_malformed_bar_is_not_inserted():
    bad = _bar(datetime(2026, 6, 24, 18, 0), o=2.5, h=2.4, l=2.45, c=2.55)  # high<open,close,low
    fake_db, (attempted, affected, malformed) = _run_write([bad])
    assert fake_db.calls == [], "malformed bar must not be sent to the DB"
    assert attempted == 0
    assert affected == 0
    assert malformed == 1


def test_malformed_does_not_drop_valid_siblings():
    """The core regression: one bad bar must NOT abort the whole batch."""
    records = [
        _good_bar(datetime(2026, 6, 24, 18, 0), close=2.50),
        _bar(datetime(2026, 6, 24, 18, 1), o=2.5, h=2.3, l=2.4, c=2.55),  # malformed
        _good_bar(datetime(2026, 6, 24, 18, 2), close=2.52),
    ]
    fake_db, (attempted, affected, malformed) = _run_write(records)
    assert attempted == 2, "both good bars should be attempted"
    assert affected == 2, "both good bars should be written"
    assert malformed == 1
    written_minutes = {p["bar_start_utc"].minute for _s, p in fake_db.calls}
    assert written_minutes == {0, 2}, f"good siblings dropped: {written_minutes}"


def test_valid_bar_inserts_normally():
    fake_db, (attempted, affected, malformed) = _run_write(
        [_good_bar(datetime(2026, 6, 24, 18, 0), close=2.50)]
    )
    assert len(fake_db.calls) == 1
    assert (attempted, affected, malformed) == (1, 1, 0)


def test_negative_volume_bar_skipped_not_inserted():
    """Valid ordering + negative volume must be skipped (live_bars_volume_nonneg),
    NOT sent raw to abort the batch (Forge/Engineer HIGH)."""
    records = [
        _good_bar(datetime(2026, 6, 24, 18, 0), close=2.50),
        _bar(datetime(2026, 6, 24, 18, 1), o=2.49, h=2.51, l=2.48, c=2.50, volume=-3),
        _good_bar(datetime(2026, 6, 24, 18, 2), close=2.52),
    ]
    fake_db, (attempted, affected, malformed) = _run_write(records)
    assert attempted == 2 and affected == 2 and malformed == 1
    written_minutes = {p["bar_start_utc"].minute for _s, p in fake_db.calls}
    assert written_minutes == {0, 2}


def test_inf_bar_skipped_not_inserted():
    bad = _bar(datetime(2026, 6, 24, 18, 0), o=2.5, h=float("inf"), l=2.4, c=2.5)
    fake_db, (attempted, affected, malformed) = _run_write([bad])
    assert fake_db.calls == []
    assert malformed == 1


def test_unparseable_record_missing_key_skipped():
    """A malformed dict (missing key) must be skipped, not raise mid-loop and
    abort the batch (Forge MED — parse not isolated from the write loop)."""
    records = [
        _good_bar(datetime(2026, 6, 24, 18, 0), close=2.50),
        {"timestamp": datetime(2026, 6, 24, 18, 1), "open": 2.5, "high": 2.6, "low": 2.4},  # no close/volume
        _good_bar(datetime(2026, 6, 24, 18, 2), close=2.52),
    ]
    fake_db, (attempted, affected, malformed) = _run_write(records)
    assert attempted == 2 and affected == 2 and malformed == 1
    written_minutes = {p["bar_start_utc"].minute for _s, p in fake_db.calls}
    assert written_minutes == {0, 2}


def test_unparseable_record_none_value_skipped():
    bad = {"timestamp": datetime(2026, 6, 24, 18, 0), "open": None, "high": 2.6,
           "low": 2.4, "close": 2.5, "volume": 10}
    fake_db, (attempted, affected, malformed) = _run_write([bad])
    assert fake_db.calls == []
    assert malformed == 1


def test_none_timestamp_skipped_not_inserted():
    """A None timestamp passes _normalize_bar_start_utc unchanged (no raise) —
    it must still be skipped, not sent as bar_start_utc=NULL to abort the batch
    on TIMESTAMPTZ NOT NULL (Forge re-verify residual)."""
    records = [
        _good_bar(datetime(2026, 6, 24, 18, 0), close=2.50),
        {"timestamp": None, "open": 2.49, "high": 2.51, "low": 2.48, "close": 2.50, "volume": 10},
        _good_bar(datetime(2026, 6, 24, 18, 2), close=2.52),
    ]
    fake_db, (attempted, affected, malformed) = _run_write(records)
    assert attempted == 2 and affected == 2 and malformed == 1
    written_minutes = {p["bar_start_utc"].minute for _s, p in fake_db.calls}
    assert written_minutes == {0, 2}


def test_non_datetime_timestamp_skipped():
    bad = {"timestamp": "2026-06-24T18:00", "open": 2.49, "high": 2.51,
           "low": 2.48, "close": 2.50, "volume": 10}  # string, not datetime
    fake_db, (attempted, affected, malformed) = _run_write([bad])
    assert fake_db.calls == []
    assert malformed == 1


# --------------------------------------------------------------------------
# Diagnostic logging (issue's "step 1") — verified via caplog, not a mock
# --------------------------------------------------------------------------


def test_malformed_skip_logs_offending_values(caplog):
    caplog.set_level(logging.WARNING, logger="src.tradovate.ibkr_feed")
    bad = _bar(datetime(2026, 6, 24, 18, 0), o=2.50, h=2.40, l=2.45, c=2.55, volume=7)
    _run_write([bad])
    msg = caplog.text
    assert "live_bars_malformed_ohlc_skipped" in msg
    assert "instrument=NG.v.0" in msg
    # The actual OHLC values must be present (the whole point of the diagnostic).
    assert "open=2.5" in msg
    assert "high=2.4" in msg
    assert "low=2.45" in msg
    assert "close=2.55" in msg
    # And which predicate(s) were violated.
    assert "violated=" in msg
    assert "high>=close" in msg
