"""Tests for the shared session-START keying helper src.live.session.session_date (#629).

This is the ONE code path both execution_verify keying sites (live `opened_at` and backtest
`EntryTime`) call, so testing it here proves BT<->live pairing parity for cross-midnight (ASIA)
sessions without depending on _map_bt_to_live's internal timing tolerance.

Pure stdlib — pollution-immune by construction (mirrors test_session_slippage_multiplier.py:
drop ONLY a MagicMock-contaminated `src.live.session`, never a blanket `src.*` wipe).
"""

from __future__ import annotations

import os
import sys
import types as _types
from datetime import datetime, time, timezone
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

for _prefix in ("src.live.session",):
    for _k in [k for k in list(sys.modules) if k == _prefix or k.startswith(_prefix + ".")]:
        if not isinstance(sys.modules[_k], _types.ModuleType):
            del sys.modules[_k]

from src.live.session import (  # noqa: E402
    SessionConfig,
    session_date,
    session_name_to_config,
)

ET = ZoneInfo("America/New_York")


def _asia() -> SessionConfig:
    # 19:00 -> 04:00 ET, start_time > end_time => cross-midnight wrap.
    return SessionConfig(start_time=time(19, 0), end_time=time(4, 0),
                         trading_days=["Sun", "Mon", "Tue", "Wed", "Thu"])


def _rth() -> SessionConfig:
    return SessionConfig(start_time=time(9, 30), end_time=time(16, 0),
                         trading_days=["Mon", "Tue", "Wed", "Thu", "Fri"])


def _naive_utc_from_et(year, month, day, hour, minute) -> datetime:
    """A naive-UTC datetime equal to the given ET wall-clock — what the DB (opened_at) and
    _normalize_time_series (EntryTime) both produce."""
    aware_et = datetime(year, month, day, hour, minute, tzinfo=ET)
    return aware_et.astimezone(timezone.utc).replace(tzinfo=None)


# --- byte-identical for non-wrap / None ---------------------------------------------------

def test_non_wrap_rth_is_byte_identical_naive_date():
    # An RTH-time fill: ET date == UTC date, and session_date must equal the raw naive .date().
    inst = _naive_utc_from_et(2026, 6, 15, 11, 0)  # 11:00 ET (EDT) = 15:00 UTC same day
    assert session_date(inst, _rth()) == inst.date()


def test_none_session_is_byte_identical_naive_date():
    inst = _naive_utc_from_et(2026, 6, 15, 11, 0)
    assert session_date(inst, None) == inst.date()


def test_none_instant_returns_none():
    assert session_date(None, _asia()) is None


# --- ASIA wrap keying ---------------------------------------------------------------------

def test_asia_evening_keys_to_that_et_date():
    # 20:00 ET (EDT) evening entry -> session started that evening -> ET date 06-15.
    inst = _naive_utc_from_et(2026, 6, 15, 20, 0)
    from datetime import date
    assert session_date(inst, _asia()) == date(2026, 6, 15)


def test_asia_post_midnight_tail_keys_to_prior_evening():
    # 02:00 ET on 06-16 is in the post-midnight tail (< 04:00) -> prior evening's session 06-15.
    inst = _naive_utc_from_et(2026, 6, 16, 2, 0)
    from datetime import date
    assert session_date(inst, _asia()) == date(2026, 6, 15)


# --- THE pairing regression (AC: 02:00-ET cross-midnight pairs; old per-day keying fails) ---

def test_asia_straddle_pairs_under_new_keying_but_split_under_old():
    """BT leg 19:58 ET and live leg 20:02 ET of the SAME ASIA session, EDT date 2026-06-15.

    Under EDT the ASIA window straddles UTC-midnight at 20:00 ET, so the old naive-UTC
    `.date()` keying SPLITS these two legs across two calendar dates (06-15 vs 06-16) and
    _map_bt_to_live (per-day) never pairs them. The shared session_date helper keys BOTH to
    the session-START date 06-15 -> same bucket -> they pair.
    """
    bt_leg = _naive_utc_from_et(2026, 6, 15, 19, 58)   # 23:58 UTC 06-15
    live_leg = _naive_utc_from_et(2026, 6, 15, 20, 2)  # 00:02 UTC 06-16

    # Regression proof: the OLD keying (raw naive-UTC .date()) DID split them.
    assert bt_leg.date() != live_leg.date()

    # The fix: identical session-START key on both legs -> same bucket.
    k_bt = session_date(bt_leg, _asia())
    k_live = session_date(live_leg, _asia())
    assert k_bt == k_live
    from datetime import date
    assert k_bt == date(2026, 6, 15)


# --- DST boundary days ---------------------------------------------------------------------

def test_dst_spring_forward_tail_and_evening():
    # Spring forward 2026-03-08 02:00 ET -> 03:00 ET (02:00-03:00 ET does not exist).
    from datetime import date
    # 03:30 ET (EDT, exists) is in the post-midnight tail -> prior evening 03-07.
    tail = _naive_utc_from_et(2026, 3, 8, 3, 30)
    assert session_date(tail, _asia()) == date(2026, 3, 7)
    # 21:00 ET same day starts a NEW session -> 03-08 (distinct key, no double-count).
    evening = _naive_utc_from_et(2026, 3, 8, 21, 0)
    assert session_date(evening, _asia()) == date(2026, 3, 8)
    assert session_date(tail, _asia()) != session_date(evening, _asia())


def test_dst_fall_back_ambiguous_tail_keys_to_prior_evening():
    # Fall back 2026-11-01 02:00 EDT -> 01:00 EST (01:00-02:00 ET occurs twice).
    from datetime import date
    aware_fold0 = datetime(2026, 11, 1, 1, 30, tzinfo=ET, fold=0)  # first (EDT)
    aware_fold1 = datetime(2026, 11, 1, 1, 30, tzinfo=ET, fold=1)  # second (EST)
    naive0 = aware_fold0.astimezone(timezone.utc).replace(tzinfo=None)
    naive1 = aware_fold1.astimezone(timezone.utc).replace(tzinfo=None)
    # Both folds are in the tail (< 04:00) -> both belong to the 10-31 evening session.
    assert session_date(naive0, _asia()) == date(2026, 10, 31)
    assert session_date(naive1, _asia()) == date(2026, 10, 31)
    # Evening entry on 11-01 starts a distinct session -> 11-01.
    evening = _naive_utc_from_et(2026, 11, 1, 21, 0)
    assert session_date(evening, _asia()) == date(2026, 11, 1)


def test_tz_aware_instant_handled():
    # An already-aware ET instant must key the same as its naive-UTC equivalent.
    from datetime import date
    aware_et = datetime(2026, 6, 16, 2, 0, tzinfo=ET)
    assert session_date(aware_et, _asia()) == date(2026, 6, 15)


# --- ASIA-wrap on the shared name->SessionConfig translation fn (AC #4) --------------------

def test_session_name_to_config_asia_wrap():
    cfg = session_name_to_config("ASIA")
    assert cfg is not None
    assert cfg.start_time == time(19, 0)
    assert cfg.end_time == time(4, 0)
    assert cfg.start_time > cfg.end_time  # the wrap the keying depends on


def test_session_name_to_config_asia_case_insensitive_drives_keying():
    from datetime import date
    cfg = session_name_to_config("asia")  # case-insensitive
    assert cfg is not None and cfg.start_time > cfg.end_time
    tail = _naive_utc_from_et(2026, 6, 16, 2, 0)
    assert session_date(tail, cfg) == date(2026, 6, 15)


if __name__ == "__main__":
    import pytest
    sys.exit(pytest.main([__file__, "-v"]))
