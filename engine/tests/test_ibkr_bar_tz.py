"""Tests for IBKR bar timestamp tz handling (issue #218).

IBKR returns tz-aware bar timestamps in the exchange timezone. CME futures
arrive tagged ``US/Central``. The internal pipeline (live executor signal
generation, dataframe joins, ``get_stale_instruments``, daily-bar export)
expects **UTC-naive** ``datetime`` values — that contract is documented at
``engine/src/live/executor.py::_ensure_tz_naive_utc``.

Pre-fix: ``_bar_to_dict`` stripped ``tzinfo`` with ``replace(tzinfo=None)``
without converting to UTC first. A bar tagged ``2026-05-13 08:04 US/Central``
became naive ``2026-05-13 08:04`` (which represents 13:04 UTC in clock terms
but was being compared against ``datetime.utcnow()`` directly). The staleness
watchdog then saw every bar as ~5 h stale and triggered a resubscribe loop.

This test pins the corrected behaviour: the produced timestamp must be the
true UTC clock time, naive.
"""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from src.tradovate.ibkr_feed import IBKRFeed


def _make_bar(ts) -> SimpleNamespace:
    """Build a duck-typed BarData stand-in.

    ``_bar_to_dict`` only reads ``.date``, ``.open``, ``.high``, ``.low``,
    ``.close``, ``.volume`` so we avoid pulling ib_async ``BarData`` (which
    refuses construction without its full event loop).
    """
    return SimpleNamespace(
        date=ts,
        open=100.25,
        high=100.50,
        low=100.00,
        close=100.40,
        volume=1234,
    )


# --------------------------------------------------------------------------
# Issue #218 — the main bug
# --------------------------------------------------------------------------


def test_us_central_aware_datetime_converts_to_utc_naive():
    """CME bars arrive tz-aware in US/Central → produced ts must be UTC naive.

    Pre-fix behaviour: ``2026-05-13 08:04 US/Central`` → naive ``08:04``
    (wrong; staleness watchdog compares against UTC ``now`` and sees ~5 h gap).
    Post-fix behaviour: ``2026-05-13 08:04 US/Central`` → naive ``13:04`` UTC.
    """
    central = ZoneInfo("US/Central")
    aware = datetime(2026, 5, 13, 8, 4, tzinfo=central)

    out = IBKRFeed._bar_to_dict(_make_bar(aware))
    ts_out = out["timestamp"]

    # UTC-naive
    assert ts_out.tzinfo is None, f"expected naive, got tz={ts_out.tzinfo!r}"
    # Correct UTC wall-clock (CDT = UTC-5 on 2026-05-13)
    assert ts_out == datetime(2026, 5, 13, 13, 4)


def test_utc_aware_datetime_is_preserved():
    """Bars already tz-aware in UTC must remain UTC-naive with no shift."""
    aware = datetime(2026, 5, 13, 13, 4, tzinfo=timezone.utc)

    out = IBKRFeed._bar_to_dict(_make_bar(aware))
    ts_out = out["timestamp"]

    assert ts_out.tzinfo is None
    assert ts_out == datetime(2026, 5, 13, 13, 4)


def test_naive_datetime_passes_through():
    """If the upstream ever sends a naive datetime, leave it alone.

    Defensive: should not happen with real IBKR feed (always tz-aware), but
    if a unit-test or shim passes a naive value, we must not crash.
    """
    naive = datetime(2026, 5, 13, 13, 4)

    out = IBKRFeed._bar_to_dict(_make_bar(naive))
    ts_out = out["timestamp"]

    assert ts_out.tzinfo is None
    assert ts_out == datetime(2026, 5, 13, 13, 4)


# --------------------------------------------------------------------------
# pd.Timestamp branch (older ib_async builds and the historical-fetch path
# can hand back pandas.Timestamp objects)
# --------------------------------------------------------------------------


def test_pandas_timestamp_us_central_aware_converts_to_utc_naive():
    """pd.Timestamp tagged US/Central → UTC-naive pd.Timestamp."""
    ts = pd.Timestamp("2026-05-13 08:04", tz="US/Central")

    out = IBKRFeed._bar_to_dict(_make_bar(ts))
    ts_out = out["timestamp"]

    # The pd.Timestamp branch may keep or strip tzinfo depending on the
    # downstream path; we care that the wall-clock value is UTC. Both naive
    # and UTC-zero offsets represent the same instant.
    if isinstance(ts_out, pd.Timestamp):
        assert ts_out.tz is None
        assert ts_out == pd.Timestamp("2026-05-13 13:04")
    else:
        # If converted to plain datetime, must be naive and at UTC clock.
        assert ts_out.tzinfo is None
        assert ts_out == datetime(2026, 5, 13, 13, 4)


def test_pandas_timestamp_naive_passes_through():
    """Naive pd.Timestamp keeps wall-clock value, stays naive."""
    ts = pd.Timestamp("2026-05-13 13:04")

    out = IBKRFeed._bar_to_dict(_make_bar(ts))
    ts_out = out["timestamp"]

    if isinstance(ts_out, pd.Timestamp):
        assert ts_out.tz is None
        assert ts_out == pd.Timestamp("2026-05-13 13:04")
    else:
        assert ts_out.tzinfo is None
        assert ts_out == datetime(2026, 5, 13, 13, 4)


# --------------------------------------------------------------------------
# Field passthrough — the fix must not change OHLCV semantics
# --------------------------------------------------------------------------


def test_ohlcv_fields_passthrough_unchanged():
    """OHLCV fields are copied verbatim; volume is coerced to int."""
    aware = datetime(2026, 5, 13, 8, 4, tzinfo=ZoneInfo("US/Central"))
    bar = SimpleNamespace(
        date=aware, open=10.1, high=10.5, low=9.9, close=10.3, volume=42.0,
    )

    out = IBKRFeed._bar_to_dict(bar)

    assert out["open"] == 10.1
    assert out["high"] == 10.5
    assert out["low"] == 9.9
    assert out["close"] == 10.3
    assert out["volume"] == 42  # int coercion preserved
    assert isinstance(out["volume"], int)


# --------------------------------------------------------------------------
# Regression — pinpoint the exact 5h shift that caused issue #218
# --------------------------------------------------------------------------


def test_does_not_treat_central_clock_as_utc():
    """Regression: pre-fix produced naive ``08:04`` from US/Central 08:04.

    That collapsed a 5 h offset, looked stale against ``datetime.utcnow()``
    and triggered the resubscribe storm. This guards that we never ship a
    bar whose naive clock matches the *exchange* clock rather than UTC.
    """
    cdt = ZoneInfo("US/Central")  # CDT in May → UTC-5
    aware = datetime(2026, 5, 13, 8, 4, tzinfo=cdt)

    out = IBKRFeed._bar_to_dict(_make_bar(aware))
    ts_out = out["timestamp"]

    # The buggy value was 08:04 — explicitly assert we do NOT produce that.
    assert ts_out != datetime(2026, 5, 13, 8, 4), (
        "regression: bar timestamp still in US/Central clock — "
        "should have been converted to UTC before stripping tzinfo"
    )
