"""#472: unit tests for the gold basis-drift boundary-survival guard.

Pure-logic tests for ``_basis_drift_boundary_risk`` — the side-effect-free
predicate behind the ``_update_position_prices`` tripwire (#472, a #461
follow-up). The helper never touches pandas/numpy at call time, so it is
naturally immune to sibling import-time mocking; we additionally evict our OWN
imported modules (executor/session) by exact name before importing so a
polluting sibling that MagicMock'd them is replaced by the real module on
import — the graduated sibling-pollution defense (drop ONLY what we import,
never a blanket ``src.*``/pandas/numpy wipe that would break a polluter's stubs).
"""
import sys
from datetime import datetime, timezone, time

# Surgically evict only the two modules THIS test imports (+ their submodules),
# so a polluting sibling's MagicMock of them does not poison the real import.
for _m in list(sys.modules):
    if _m == "src.live.executor" or _m.startswith("src.live.executor."):
        del sys.modules[_m]
    if _m == "src.live.session" or _m.startswith("src.live.session."):
        del sys.modules[_m]

from src.live.executor import (  # noqa: E402
    _basis_drift_boundary_risk,
    _basis_drift_throttle_open,
    BASIS_DRIFT_ALERT_MIN_DOLLARS,
)
from src.live.session import RTH, SessionConfig  # noqa: E402

# A cross-midnight (wrap) overnight session like ASIA (19:00 -> 04:00 ET).
ASIA = SessionConfig(
    start_time=time(19, 0),
    end_time=time(4, 0),
    trading_days=["Sun", "Mon", "Tue", "Wed", "Thu", "Fri"],
)

# Gold full-size: ~25pt basis * $100/pt = $2500/contract >> threshold.
GC_POINT_VALUE = 100.0
GOLD_V0 = 2525.0
GOLD_AVG = 2500.0

# ES: ~0 basis * $50/pt -> below threshold, never material.
ES_POINT_VALUE = 50.0

# 2026-06-16 Tue, 2026-06-17 Wed — both weekdays so RTH (09:30-16:00 ET) is
# day-active. June = EDT (UTC-4): 14:00 UTC = 10:00 ET, 18:00 UTC = 14:00 ET,
# 22:00 UTC = 18:00 ET (RTH closed), 23:00 UTC = 19:00 ET.


def test_material_basis_multi_day_hold_trips():
    """Signal (a): a gold position opened a prior ET day and still open trips."""
    opened = datetime(2026, 6, 16, 14, 0, tzinfo=timezone.utc)  # 10:00 ET 06-16
    now = datetime(2026, 6, 17, 14, 0, tzinfo=timezone.utc)     # 10:00 ET 06-17 (RTH active)
    assert _basis_drift_boundary_risk(GOLD_V0, GOLD_AVG, GC_POINT_VALUE, opened, RTH, now) is True


def test_material_basis_session_inactive_trips():
    """Signal (b): same ET day but now outside the session -> survived close."""
    opened = datetime(2026, 6, 17, 14, 0, tzinfo=timezone.utc)  # 10:00 ET (in RTH)
    now = datetime(2026, 6, 17, 22, 0, tzinfo=timezone.utc)     # 18:00 ET (RTH closed)
    assert _basis_drift_boundary_risk(GOLD_V0, GOLD_AVG, GC_POINT_VALUE, opened, RTH, now) is True


def test_material_basis_intraday_in_session_does_not_trip():
    """The common, safe case: same ET day, both inside RTH -> no alert."""
    opened = datetime(2026, 6, 17, 14, 0, tzinfo=timezone.utc)  # 10:00 ET
    now = datetime(2026, 6, 17, 18, 0, tzinfo=timezone.utc)     # 14:00 ET (still RTH)
    assert _basis_drift_boundary_risk(GOLD_V0, GOLD_AVG, GC_POINT_VALUE, opened, RTH, now) is False


def test_zero_basis_instrument_never_trips_even_across_boundary():
    """ES (~0 basis) is below the material threshold -> never alerts, even on a
    multi-day hold that is also session-inactive."""
    opened = datetime(2026, 6, 16, 14, 0, tzinfo=timezone.utc)
    now = datetime(2026, 6, 17, 22, 0, tzinfo=timezone.utc)     # different day AND inactive
    assert _basis_drift_boundary_risk(5000.25, 5000.0, ES_POINT_VALUE, opened, RTH, now) is False


def test_naive_opened_at_treated_as_utc():
    """#473 trap: live_positions.opened_at is tz-NAIVE UTC. A naive prior-day
    timestamp must still trip — no TypeError, correct ET-day comparison."""
    opened_naive = datetime(2026, 6, 16, 14, 0)  # naive == 14:00 UTC == 10:00 ET 06-16
    now = datetime(2026, 6, 17, 14, 0, tzinfo=timezone.utc)
    assert _basis_drift_boundary_risk(GOLD_V0, GOLD_AVG, GC_POINT_VALUE, opened_naive, RTH, now) is True


def test_none_inputs_fail_closed():
    now = datetime(2026, 6, 17, 22, 0, tzinfo=timezone.utc)
    prior = datetime(2026, 6, 16, tzinfo=timezone.utc)
    assert _basis_drift_boundary_risk(None, GOLD_AVG, GC_POINT_VALUE, prior, RTH, now) is False
    assert _basis_drift_boundary_risk(GOLD_V0, None, GC_POINT_VALUE, prior, RTH, now) is False
    assert _basis_drift_boundary_risk(GOLD_V0, GOLD_AVG, GC_POINT_VALUE, None, RTH, now) is False


def test_session_none_falls_back_to_calendar_day():
    """With session unknown, only the multi-ET-day signal remains."""
    opened_prior = datetime(2026, 6, 16, 14, 0, tzinfo=timezone.utc)
    opened_same = datetime(2026, 6, 17, 14, 0, tzinfo=timezone.utc)
    now_diff_day = datetime(2026, 6, 17, 14, 0, tzinfo=timezone.utc)
    now_same_day = datetime(2026, 6, 17, 23, 0, tzinfo=timezone.utc)  # 19:00 ET same day
    assert _basis_drift_boundary_risk(GOLD_V0, GOLD_AVG, GC_POINT_VALUE, opened_prior, None, now_diff_day) is True
    assert _basis_drift_boundary_risk(GOLD_V0, GOLD_AVG, GC_POINT_VALUE, opened_same, None, now_same_day) is False


def test_threshold_boundary_value():
    """At the threshold trips (>=); a hair below is safe. point_value=1 so
    basis_dollars == |v0 - avg|."""
    opened = datetime(2026, 6, 16, 14, 0, tzinfo=timezone.utc)
    now = datetime(2026, 6, 17, 14, 0, tzinfo=timezone.utc)
    at = BASIS_DRIFT_ALERT_MIN_DOLLARS
    assert _basis_drift_boundary_risk(at, 0.0, 1.0, opened, RTH, now) is True
    assert _basis_drift_boundary_risk(at - 0.01, 0.0, 1.0, opened, RTH, now) is False


# --- Forge MEDIUM: overnight/wrap session must not false-trip signal (a) ---

def test_overnight_intraday_hold_across_midnight_does_not_trip():
    """An ASIA position opened 19:00 ET and still open at 02:00 ET (across
    midnight ET, but the SAME session, still active) must NOT page — the raw-ET
    -date signal (a) used to false-trip this; session_date keys it correctly."""
    opened = datetime(2026, 6, 16, 23, 0, tzinfo=timezone.utc)  # 19:00 ET 06-16 (ASIA open)
    now = datetime(2026, 6, 17, 6, 0, tzinfo=timezone.utc)      # 02:00 ET 06-17 (ASIA active)
    assert _basis_drift_boundary_risk(GOLD_V0, GOLD_AVG, GC_POINT_VALUE, opened, ASIA, now) is False


def test_overnight_position_past_close_trips():
    """An ASIA position held past its 04:00 ET close (08:00 ET) DID survive a
    boundary and must page — via signal (b), session inactive."""
    opened = datetime(2026, 6, 16, 23, 0, tzinfo=timezone.utc)  # 19:00 ET 06-16
    now = datetime(2026, 6, 17, 12, 0, tzinfo=timezone.utc)     # 08:00 ET 06-17 (ASIA closed)
    assert _basis_drift_boundary_risk(GOLD_V0, GOLD_AVG, GC_POINT_VALUE, opened, ASIA, now) is True


# --- Forge HIGH / pr-test MEDIUM: throttle first-fire must not depend on
#     time.monotonic()'s undefined epoch ---

def test_throttle_first_alert_always_fires_even_with_small_monotonic():
    """Regression for the boot-clock fail-open: with no prior alert (None) the
    gate opens regardless of now_monotonic — even a tiny value (process started
    < cooldown ago, e.g. seconds after a #643/#649 overnight auto-restart)."""
    assert _basis_drift_throttle_open(None, 5.0) is True       # boot-clock < 3600
    assert _basis_drift_throttle_open(None, 0.0) is True
    assert _basis_drift_throttle_open(None, 10_000.0) is True


def test_throttle_suppresses_within_cooldown_and_reopens_after():
    last = 1000.0
    assert _basis_drift_throttle_open(last, 1000.0 + 1800) is False   # 30 min < 1 hr
    assert _basis_drift_throttle_open(last, 1000.0 + 3599) is False   # just under
    assert _basis_drift_throttle_open(last, 1000.0 + 3600) is True    # exactly at cooldown
    assert _basis_drift_throttle_open(last, 1000.0 + 7200) is True    # well past
