"""Tests for the firm_news_calendar module."""
from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from src.core.firm_news_calendar import (
    BULENOX_LOCKOUT_WINDOWS,
    NewsWindow,
    all_windows_for,
    get_active_window,
    is_in_lockout,
)

UTC = ZoneInfo("UTC")
ET = ZoneInfo("America/New_York")


def test_known_fomc_inside_window_returns_true() -> None:
    """FOMC press conf 2026-05-06 14:30 ET — 14:20 ET should be in lockout."""
    inside = datetime(2026, 5, 6, 14, 20, tzinfo=ET).astimezone(UTC)
    assert is_in_lockout("bulenox", inside) is True


def test_issue_186_evidence_15_00_et_in_lockout() -> None:
    """Issue #186 regression: BX103090-01 rejected at 15:00 ET on 2026-05-06.

    Pinning the exact rejected-order timestamp from the issue body so any
    future shrink of the FOMC trail window is caught at PR-review time
    rather than the next FOMC.
    """
    rejected = datetime(2026, 5, 6, 15, 0, tzinfo=ET).astimezone(UTC)
    assert is_in_lockout("bulenox", rejected) is True
    window = get_active_window("bulenox", rejected)
    assert window is not None
    assert "FOMC" in window.event_name
    assert "2026-05-06" in window.event_name


def test_issue_186_evidence_15_05_et_in_lockout() -> None:
    """Issue #186 regression: second cluster of rejections at 15:05 ET."""
    rejected = datetime(2026, 5, 6, 15, 5, tzinfo=ET).astimezone(UTC)
    assert is_in_lockout("bulenox", rejected) is True


def test_after_fomc_window_returns_false() -> None:
    """Past the FOMC trail (event + 90 min) should be out of lockout."""
    # FOMC press conf 14:30 ET, lockout_end = 14:30 + 90 min = 16:00 ET. 16:30 ET = clear.
    after = datetime(2026, 5, 6, 16, 30, tzinfo=ET).astimezone(UTC)
    assert is_in_lockout("bulenox", after) is False


def test_non_bulenox_firm_always_false() -> None:
    """Other firms have no calendar — they always return False."""
    inside = datetime(2026, 5, 6, 14, 30, tzinfo=ET).astimezone(UTC)
    assert is_in_lockout("apex", inside) is False
    assert is_in_lockout("tradeify", inside) is False
    assert is_in_lockout("mffu", inside) is False
    assert is_in_lockout("lucid", inside) is False
    assert is_in_lockout("blusky", inside) is False


def test_naive_ts_raises_value_error() -> None:
    """Module must reject naive datetimes — caller must pass tz-aware UTC."""
    naive = datetime(2026, 5, 6, 14, 30)
    with pytest.raises(ValueError):
        is_in_lockout("bulenox", naive)
    with pytest.raises(ValueError):
        get_active_window("bulenox", naive)


def test_window_symmetry() -> None:
    """Every window must satisfy lockout_start <= event <= lockout_end."""
    for window in BULENOX_LOCKOUT_WINDOWS:
        assert window.lockout_start_utc <= window.event_time_utc
        assert window.event_time_utc <= window.lockout_end_utc


def test_bulenox_calendar_populated() -> None:
    """Calendar should have at least 30+ windows across 2026-2027."""
    assert len(BULENOX_LOCKOUT_WINDOWS) >= 30


def test_only_bulenox_has_windows() -> None:
    """ISC-4: no other firm's windows are populated yet."""
    assert len(all_windows_for("bulenox")) > 0
    assert all_windows_for("apex") == []
    assert all_windows_for("tradeify") == []
    assert all_windows_for("mffu") == []
    assert all_windows_for("lucid") == []
    assert all_windows_for("blusky") == []
    assert all_windows_for("goat") == []


def test_get_active_window_returns_correct_event() -> None:
    """get_active_window must return the matching FOMC window."""
    inside = datetime(2026, 5, 6, 14, 30, tzinfo=ET).astimezone(UTC)
    window = get_active_window("bulenox", inside)
    assert window is not None
    assert "FOMC" in window.event_name
    assert "2026-05-06" in window.event_name


def test_cpi_window_inside_and_outside() -> None:
    """CPI 2026-05-14 at 8:30 ET ±5 min."""
    inside = datetime(2026, 5, 14, 8, 32, tzinfo=ET).astimezone(UTC)
    assert is_in_lockout("bulenox", inside) is True
    outside = datetime(2026, 5, 14, 8, 50, tzinfo=ET).astimezone(UTC)
    assert is_in_lockout("bulenox", outside) is False


def test_nfp_first_friday_2026() -> None:
    """NFP 2026-05-01 (first Friday of May 2026) at 8:30 ET."""
    inside = datetime(2026, 5, 1, 8, 30, tzinfo=ET).astimezone(UTC)
    assert is_in_lockout("bulenox", inside) is True


def test_nfp_first_friday_2026_jan() -> None:
    """NFP 2026-01-02 (first Friday of January 2026) at 8:30 ET."""
    inside = datetime(2026, 1, 2, 8, 30, tzinfo=ET).astimezone(UTC)
    assert is_in_lockout("bulenox", inside) is True


def test_window_construction_validates_tz_aware() -> None:
    """NewsWindow must reject naive timestamps."""
    naive_event = datetime(2026, 5, 6, 14, 30)
    with pytest.raises(ValueError):
        NewsWindow(
            event_name="bad",
            event_time_utc=naive_event,
            lockout_start_utc=naive_event - timedelta(minutes=5),
            lockout_end_utc=naive_event + timedelta(minutes=5),
        )


def test_window_construction_validates_symmetry() -> None:
    """NewsWindow must reject inverted start > event."""
    event_utc = datetime(2026, 5, 6, 18, 30, tzinfo=UTC)
    with pytest.raises(ValueError):
        NewsWindow(
            event_name="bad",
            event_time_utc=event_utc,
            lockout_start_utc=event_utc + timedelta(minutes=5),
            lockout_end_utc=event_utc + timedelta(minutes=10),
        )


def test_case_insensitive_firm_lookup() -> None:
    """Firm name lookup is case-insensitive."""
    inside = datetime(2026, 5, 6, 14, 30, tzinfo=ET).astimezone(UTC)
    assert is_in_lockout("BULENOX", inside) is True
    assert is_in_lockout("Bulenox", inside) is True


def test_calendar_pre_sorted_by_event_time() -> None:
    """Calendar must be pre-sorted for bisect lookup (ISC-22)."""
    times = [w.event_time_utc for w in BULENOX_LOCKOUT_WINDOWS]
    assert times == sorted(times)


def test_unknown_firm_returns_none_active_window() -> None:
    """Unknown firms return None from get_active_window."""
    inside = datetime(2026, 5, 6, 14, 30, tzinfo=ET).astimezone(UTC)
    assert get_active_window("does-not-exist", inside) is None


def test_dst_transition_handled_via_zoneinfo() -> None:
    """ZoneInfo handles DST automatically — March CPI is during DST.

    CPI 2026-03-11 at 8:30 ET is after the second-Sunday-March DST switch,
    so 8:30 EDT == 12:30 UTC (not 13:30 UTC as it would be in EST).
    """
    inside = datetime(2026, 3, 11, 8, 32, tzinfo=ET).astimezone(UTC)
    assert is_in_lockout("bulenox", inside) is True
    # The UTC hour reflects EDT (-4), confirming DST applied
    assert inside.hour == 12


def test_non_dst_window_in_january() -> None:
    """CPI 2026-01-14 at 8:30 ET is during EST (-5)."""
    inside = datetime(2026, 1, 14, 8, 30, tzinfo=ET).astimezone(UTC)
    assert is_in_lockout("bulenox", inside) is True
    assert inside.hour == 13  # EST = UTC-5


def test_just_outside_window_lower_bound() -> None:
    """1 second before lockout_start should NOT be in lockout."""
    # FOMC press conf 2026-05-06 14:30 ET, lockout_start = 14:30 - 30 min = 14:00 ET.
    just_before = datetime(2026, 5, 6, 13, 59, 59, tzinfo=ET).astimezone(UTC)
    assert is_in_lockout("bulenox", just_before) is False


def test_exactly_at_event_time() -> None:
    """Exactly at event_time_utc should be in lockout (inclusive)."""
    at_event = datetime(2026, 5, 6, 14, 30, tzinfo=ET).astimezone(UTC)
    assert is_in_lockout("bulenox", at_event) is True
