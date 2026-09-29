"""Tests for the CME daily maintenance-halt entry suppression (#644, EPIC #595 P3-D).

`SessionConfig.can_enter` must return False during the ~16:55–18:05 ET maintenance-halt
buffer for every instrument/session, ahead of the is_active/cutoff logic — fail-closed so an
overnight window can't fire an entry into the halt (no live market → stale/illiquid fill).

Pollution-immune: a sibling test (test_bar_export_alert.py) stubs
``sys.modules["src.live.session"] = MagicMock()`` at import time so executor can import
without a live DB. Under suite collection that would make THIS module import a mock instead of
the real session module (every assert would then compare against a MagicMock). Drop that stub
(if present) before importing the module under test — same defense as test_session_close.

Boundary instants are asserted in BOTH EDT (summer) and EST (winter) to prove the window is
ET-anchored and DST-correct, not a fixed UTC band.
"""
from __future__ import annotations

import logging
import sys
from datetime import date, datetime, time, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo


def _drop_if_mocked(mod: str) -> None:
    cur = sys.modules.get(mod)
    if cur is not None and type(cur).__name__ == "MagicMock":
        for key in [k for k in list(sys.modules) if k == mod or k.startswith(mod + ".")]:
            sys.modules.pop(key, None)


_drop_if_mocked("src.live.session")  # a sibling stubs this very module

import pytest  # noqa: E402

from src.live.session import (  # noqa: E402
    CME_MAINTENANCE_HALT_END,
    CME_MAINTENANCE_HALT_START,
    GLOBEX_24,
    RTH,
    SESSION_GRID_NAMES,
    SessionConfig,
    cme_exit_market_open,
    cme_exit_send_safe,
    cme_globex_open,
    instrument_market_open,
    in_cme_maintenance_halt,
    session_name_to_config,
)

ET = ZoneInfo("America/New_York")

# A summer (EDT, UTC-4) and a winter (EST, UTC-5) date — same ET wall-clock window, different
# UTC offsets. Asserting both proves DST handling.
EDT_DAY = (2026, 7, 15)  # Wed, EDT
EST_DAY = (2026, 1, 14)  # Wed, EST


def _et(y, mo, d, h, mi, s=0) -> datetime:
    return datetime(y, mo, d, h, mi, s, tzinfo=ET)


# --------------------------------------------------------------------------------------
# Pure helper: in_cme_maintenance_halt on the halt-boundary instants (EDT + EST)
# --------------------------------------------------------------------------------------

def test_halt_window_constants():
    assert CME_MAINTENANCE_HALT_START == time(16, 55)
    assert CME_MAINTENANCE_HALT_END == time(18, 5)


def test_in_halt_boundaries_edt():
    y, mo, d = EDT_DAY
    # just-before -> not in halt
    assert in_cme_maintenance_halt(_et(y, mo, d, 16, 54, 59)) is False
    # start inclusive
    assert in_cme_maintenance_halt(_et(y, mo, d, 16, 55, 0)) is True
    # squarely inside
    assert in_cme_maintenance_halt(_et(y, mo, d, 17, 30, 0)) is True
    # last instant inside
    assert in_cme_maintenance_halt(_et(y, mo, d, 18, 4, 59)) is True
    # end exclusive -> just-after, not in halt
    assert in_cme_maintenance_halt(_et(y, mo, d, 18, 5, 0)) is False


def test_in_halt_boundaries_est():
    y, mo, d = EST_DAY
    assert in_cme_maintenance_halt(_et(y, mo, d, 16, 54, 59)) is False
    assert in_cme_maintenance_halt(_et(y, mo, d, 16, 55, 0)) is True
    assert in_cme_maintenance_halt(_et(y, mo, d, 17, 30, 0)) is True
    assert in_cme_maintenance_halt(_et(y, mo, d, 18, 4, 59)) is True
    assert in_cme_maintenance_halt(_et(y, mo, d, 18, 5, 0)) is False


def test_dst_anchored_not_utc_band():
    # 17:30 ET is 21:30Z in summer (EDT) and 22:30Z in winter (EST). Both are suppressed,
    # which a hardcoded UTC band could not do for both — proves ET-anchoring.
    edt = _et(*EDT_DAY, 17, 30)
    est = _et(*EST_DAY, 17, 30)
    assert edt.utctimetuple().tm_hour == 21
    assert est.utctimetuple().tm_hour == 22
    assert in_cme_maintenance_halt(edt) is True
    assert in_cme_maintenance_halt(est) is True


def test_exit_market_closes_during_the_actual_mon_thu_maintenance_halt():
    # Exit policy is intentionally narrower than cme_globex_open's 16:55–18:05
    # entry/feed buffer, but it must never permit a closeposition in 17:00–18:00.
    for day in ((2026, 7, 13), (2026, 7, 14), (2026, 7, 15), (2026, 7, 16)):
        assert cme_exit_market_open(_et(*day, 16, 59, 59)) is True
        assert cme_exit_market_open(_et(*day, 17, 0)) is False
        assert cme_exit_market_open(_et(*day, 17, 59, 59)) is False
        assert cme_exit_market_open(_et(*day, 18, 0)) is True


def test_exit_send_cutoff_uses_a_known_product_early_close(monkeypatch):
    # Only an explicit product-calendar result advances the regular 17:00
    # deadline; an NQ early close at 13:00 ET receives the same 20-second guard.
    from src.utils import trading_calendar

    monkeypatch.setattr(
        trading_calendar,
        "get_early_close",
        lambda _date, root, **_kwargs: datetime(2026, 7, 15, 17, 0, tzinfo=ZoneInfo("UTC"))
        if root == "NQ" else None,
    )
    assert cme_exit_send_safe("NQ SEP26", _et(2026, 7, 15, 12, 59, 39)) is True
    assert cme_exit_send_safe("NQ SEP26", _et(2026, 7, 15, 12, 59, 40)) is False


def test_exit_send_calendar_failure_redacts_exception_text(monkeypatch, caplog):
    from src.live.session import cme_exit_send_status
    from src.utils import trading_calendar

    def unavailable(*_args, **_kwargs):
        raise RuntimeError("credential-bearing provider URL")

    monkeypatch.setattr(trading_calendar, "get_early_close", unavailable)
    with caplog.at_level(logging.ERROR, logger="src.live.session"):
        assert cme_exit_send_status("NQ SEP26", _et(2026, 7, 15, 12, 59)) is None
    assert "RuntimeError" in caplog.text
    assert "credential-bearing provider URL" not in caplog.text


def test_grain_exit_guards_reject_closed_segments_and_allow_the_20_et_reopen():
    """Every exit wrapper follows ZS hours, not the broader index-futures envelope."""
    day = (2026, 7, 15)  # ordinary Wednesday
    assert cme_exit_market_open(_et(*day, 14, 19, 39), "ZS SEP26") is True
    assert cme_exit_send_safe("ZS SEP26", _et(*day, 14, 19, 39)) is True
    assert cme_exit_send_safe("ZS SEP26", _et(*day, 14, 19, 40)) is False

    for hour, minute in ((14, 20), (18, 0), (19, 59)):
        instant = _et(*day, hour, minute)
        assert cme_exit_market_open(instant, "ZS SEP26") is False
        assert instrument_market_open("ZS SEP26", instant) is False
        assert cme_exit_send_safe("ZS SEP26", instant) is False

    reopen = _et(*day, 20, 0)
    assert cme_exit_market_open(reopen, "ZS SEP26") is True
    assert instrument_market_open("ZS SEP26", reopen) is True
    assert cme_exit_send_safe("ZS SEP26", reopen) is True


def test_grain_exit_guards_apply_product_early_close_and_its_send_buffer(monkeypatch):
    """An authoritative grain early close is the segment deadline, including buffer."""
    from src.utils import trading_calendar

    early_close_et = _et(2026, 7, 15, 13, 0)
    monkeypatch.setattr(
        trading_calendar,
        "get_early_close",
        lambda d, root, **_kwargs: early_close_et.astimezone(timezone.utc)
        if d == early_close_et.date() and root == "ZS" else None,
    )
    assert cme_exit_market_open(_et(2026, 7, 15, 12, 59, 39), "ZS SEP26") is True
    assert cme_exit_send_safe("ZS SEP26", _et(2026, 7, 15, 12, 59, 39)) is True
    assert cme_exit_send_safe("ZS SEP26", _et(2026, 7, 15, 12, 59, 40)) is False
    for instant in (_et(2026, 7, 15, 13, 0), _et(2026, 7, 15, 18, 0)):
        assert cme_exit_market_open(instant, "ZS SEP26") is False
        assert cme_exit_send_safe("ZS SEP26", instant) is False
    assert cme_exit_market_open(_et(2026, 7, 15, 20, 0), "ZS SEP26") is False
    assert cme_exit_send_safe("ZS SEP26", _et(2026, 7, 15, 20, 0)) is False
    # Once the next regular trading date arrives, its evening reopen is proven
    # independently of the prior date's early close.
    assert cme_exit_send_safe("ZS SEP26", _et(2026, 7, 16, 20, 0)) is True


def test_grain_evening_reopen_respects_next_day_full_closure():
    # Thursday's 20:00 grain session would run into Good Friday, a full CME
    # closure. The generic weekly grain hours are not proof of that reopen.
    thursday_before_good_friday = _et(2028, 4, 13, 20, 0)
    assert cme_exit_market_open(thursday_before_good_friday, "ZS MAY28") is False
    assert instrument_market_open("ZS MAY28", thursday_before_good_friday) is False
    assert cme_exit_send_safe("ZS MAY28", thursday_before_good_friday) is False


def test_index_evening_reopen_requires_next_trading_date():
    """A Thursday Globex reopen before Good Friday cannot safely send a close."""
    holiday_eve = _et(2026, 4, 2, 18, 1)
    assert cme_exit_market_open(holiday_eve, "NQ JUN26") is False
    assert instrument_market_open("NQ JUN26", holiday_eve) is False
    assert cme_exit_send_safe("NQ JUN26", holiday_eve) is False

    ordinary_eve = _et(2026, 9, 24, 18, 1)
    assert cme_exit_market_open(ordinary_eve, "NQ DEC26") is True
    assert cme_exit_send_safe("NQ DEC26", ordinary_eve) is True


def test_grain_early_close_calendar_maps_cbot_products_and_sunday_reopen():
    """The real product calendar supplies grain holiday closes and Sunday has no date row."""
    from src.utils.trading_calendar import get_early_close

    # CBOT_Agriculture has the same normal 13:20 CT (=14:20 ET) grain close,
    # and carries the 12:00 CT (=13:00 ET) shortened Black Friday close.
    black_friday = date(2026, 11, 27)
    expected_early_close = _et(2026, 11, 27, 13, 0).astimezone(timezone.utc)
    for root in ("ZC", "ZW", "ZO", "ZS", "ZM", "ZL"):
        actual = get_early_close(black_friday, root, fail_closed=True)
        assert actual == expected_early_close

    assert cme_exit_market_open(_et(2026, 11, 27, 12, 59), "ZS DEC26") is True
    assert cme_exit_market_open(_et(2026, 11, 27, 13, 0), "ZS DEC26") is False

    # PMC has no Sunday calendar row; the ordinary Monday product session
    # proves the Sunday 20:00 ET reopen without querying Sunday's early-close row.
    sunday_reopen = _et(2026, 9, 27, 20, 0)
    assert cme_exit_market_open(sunday_reopen, "ZS DEC26") is True
    assert cme_exit_send_safe("ZS DEC26", sunday_reopen) is True


def test_exit_market_rejects_nq_after_authoritative_black_friday_early_close(monkeypatch):
    """All closeposition guards share this product-specific early-close gate."""
    from src.utils import trading_calendar

    black_friday = datetime(2026, 11, 27, 18, 0, tzinfo=ZoneInfo("UTC"))
    monkeypatch.setattr(
        trading_calendar,
        "get_early_close",
        lambda d, root, **_kwargs: black_friday if d == black_friday.date() and root == "NQ" else None,
    )

    assert instrument_market_open("NQ SEP26", _et(2026, 11, 27, 12, 59, 59)) is True
    assert instrument_market_open("NQ SEP26", _et(2026, 11, 27, 13, 0)) is False
    assert instrument_market_open("NQ SEP26", _et(2026, 11, 27, 14, 0)) is False
    assert cme_exit_send_safe("NQ SEP26", _et(2026, 11, 27, 13, 0)) is False


def test_exit_market_rejects_authoritative_full_cme_closure():
    # The full-closure calendar applies to every product, unlike the
    # product-mapped early-close calendar. Christmas 2026 is in its seed.
    assert instrument_market_open("NQ SEP26", _et(2026, 12, 25, 12, 0)) is False


def test_exit_market_fails_closed_when_mapped_early_close_calendar_is_unavailable(monkeypatch):
    from src.utils import trading_calendar

    def broken_schedule(_date, _root, **_kwargs):
        raise RuntimeError("calendar provider unavailable")

    monkeypatch.setattr(trading_calendar, "get_early_close", broken_schedule)
    when = _et(2026, 7, 15, 12, 0)
    assert cme_exit_market_open(when, "NQ SEP26") is False
    assert cme_exit_send_safe("NQ SEP26", when) is False


def test_non_strict_empty_schedule_cannot_poison_strict_exit_cache(monkeypatch):
    from src.utils import trading_calendar

    requested = date(2026, 7, 15)
    monkeypatch.setattr(trading_calendar, "_early_close_cache", {})
    empty_calendar = SimpleNamespace(schedule=lambda *_args: SimpleNamespace(empty=True))
    monkeypatch.setitem(
        sys.modules, "pandas_market_calendars",
        SimpleNamespace(get_calendar=lambda _name: empty_calendar),
    )

    assert trading_calendar.get_early_close(requested, "NQ") is None
    assert not trading_calendar._early_close_cache
    with pytest.raises(RuntimeError, match="early-close schedule unavailable"):
        trading_calendar.get_early_close(requested, "NQ", fail_closed=True)


def test_sunday_reopen_requires_a_product_session_on_monday(monkeypatch):
    from src.utils import trading_calendar

    monday = date(2026, 9, 28)

    def no_product_session(day, root, **_kwargs):
        if day == monday and root == "NQ":
            raise RuntimeError("mapped product schedule is empty")
        return None

    monkeypatch.setattr(trading_calendar, "get_early_close", no_product_session)
    assert cme_exit_market_open(_et(2026, 9, 27, 18, 0), "NQ SEP26") is False


def test_exit_market_fails_closed_after_an_authoritative_midweek_early_close(monkeypatch):
    """Thanksgiving Thursday is an early-close date, not proof of an 18:00 reopen."""
    from src.utils import trading_calendar

    thanksgiving = date(2026, 11, 26)
    early_close = datetime(2026, 11, 26, 18, 0, tzinfo=timezone.utc)  # NQ 13:00 ET
    monkeypatch.setattr(
        trading_calendar,
        "get_early_close",
        lambda d, root, **_kwargs: early_close if d == thanksgiving and root == "NQ" else None,
    )
    after_reopen_boundary = _et(2026, 11, 26, 18, 0)

    assert cme_exit_market_open(after_reopen_boundary, "NQ SEP26") is False
    assert instrument_market_open("NQ SEP26", after_reopen_boundary) is False
    assert cme_exit_send_safe("NQ SEP26", after_reopen_boundary) is False


def test_exit_market_rejects_sunday_before_calendar_confirmed_full_monday_closure():
    """The 2028 Christmas Monday closure means Sunday 18:00 has no session to open."""
    from src.utils.trading_calendar import is_trading_day

    sunday_reopen = _et(2028, 12, 24, 18, 0)
    assert is_trading_day(date(2028, 12, 25)) is False  # canonical calendar fact
    assert cme_exit_market_open(sunday_reopen, "NQ SEP26") is False
    assert instrument_market_open("NQ SEP26", sunday_reopen) is False
    assert cme_exit_send_safe("NQ SEP26", sunday_reopen) is False

    ordinary_sunday_reopen = _et(2026, 9, 27, 18, 0)
    assert cme_exit_market_open(ordinary_sunday_reopen, "NQ SEP26") is True
    assert instrument_market_open("NQ SEP26", ordinary_sunday_reopen) is True
    assert cme_exit_send_safe("NQ SEP26", ordinary_sunday_reopen) is True


def test_globex_open_envelope_covers_weekend_and_daily_halt():
    # Recovery uses this global market predicate, rather than a seat's own
    # RTH/ASIA session, so a post-session safety exit is only parked while no
    # CME order could possibly execute.
    assert cme_globex_open(_et(2026, 7, 11, 12, 0)) is False  # Saturday
    assert cme_globex_open(_et(2026, 7, 12, 17, 59)) is False  # Sunday pre-open
    assert cme_globex_open(_et(2026, 7, 12, 18, 0)) is True    # Sunday reopen
    assert cme_globex_open(_et(*EDT_DAY, 17, 30)) is False     # daily halt buffer
    assert cme_globex_open(_et(*EDT_DAY, 18, 5)) is True       # resumed
    assert cme_globex_open(_et(2026, 7, 17, 16, 54, 59)) is True  # Friday pre-buffer
    assert cme_globex_open(_et(2026, 7, 17, 16, 55)) is False     # conservative buffer
    assert cme_globex_open(_et(2026, 7, 17, 17, 0)) is False   # Friday close


# --------------------------------------------------------------------------------------
# can_enter: suppressed during halt for an overnight/wrap session (GLOBEX 24/5)
# --------------------------------------------------------------------------------------

def test_globex_can_enter_suppressed_in_halt():
    y, mo, d = EDT_DAY
    # GLOBEX_24 is is_active at 16:55–17:00 and 18:00–18:05 (wrap session); without the halt
    # gate can_enter would return True there. The halt gate must suppress those slivers.
    assert GLOBEX_24.is_active(_et(y, mo, d, 16, 56)) is True
    assert GLOBEX_24.can_enter(_et(y, mo, d, 16, 56)) is False  # 16:55–17:00 sliver
    assert GLOBEX_24.can_enter(_et(y, mo, d, 18, 2)) is False   # 18:00–18:05 sliver
    # just-after the halt, still inside Globex -> entries resume
    assert GLOBEX_24.can_enter(_et(y, mo, d, 18, 6)) is True
    # well before the halt, normal overnight -> entries allowed
    assert GLOBEX_24.can_enter(_et(y, mo, d, 12, 0)) is True


def test_globex_can_enter_suppressed_in_halt_est():
    y, mo, d = EST_DAY
    assert GLOBEX_24.can_enter(_et(y, mo, d, 16, 56)) is False
    assert GLOBEX_24.can_enter(_et(y, mo, d, 18, 2)) is False
    assert GLOBEX_24.can_enter(_et(y, mo, d, 18, 6)) is True


def test_can_enter_naive_dt_treated_as_session_tz():
    # A naive dt is treated as the session timezone (ET for the grid), same convention as
    # is_active — so a naive 17:30 must still be suppressed.
    naive = datetime(*EDT_DAY, 17, 30)
    assert GLOBEX_24.can_enter(naive) is False


# --------------------------------------------------------------------------------------
# RTH byte-identical: the halt never overlaps RTH (09:30–16:00 ET)
# --------------------------------------------------------------------------------------

def test_rth_can_enter_byte_identical():
    y, mo, d = EDT_DAY
    # Normal RTH entry window unchanged.
    assert RTH.can_enter(_et(y, mo, d, 10, 0)) is True
    assert RTH.can_enter(_et(y, mo, d, 15, 50)) is True
    # Within the last no_new_entries minutes -> still False via the existing cutoff.
    assert RTH.can_enter(_et(y, mo, d, 15, 56)) is False
    # RTH is already inactive during the halt; result is False either way (unchanged).
    assert RTH.is_active(_et(y, mo, d, 17, 30)) is False
    assert RTH.can_enter(_et(y, mo, d, 17, 30)) is False


def test_rth_unaffected_by_halt_logic_across_session():
    # Sweep every RTH minute boundary the halt could conceivably touch — none do, so RTH
    # can_enter equals the pre-#644 expectation (active & before the 5-min cutoff).
    y, mo, d = EDT_DAY
    for h, mi, expected in [
        (9, 30, True), (9, 31, True), (12, 0, True),
        (15, 54, True), (15, 55, False), (15, 59, False), (16, 0, False),
    ]:
        assert RTH.can_enter(_et(y, mo, d, h, mi)) is expected, f"{h}:{mi}"


# --------------------------------------------------------------------------------------
# ASIA remains excluded — the halt change does not enable ASIA, and ASIA's own window
# (19:00–04:00 ET) does not overlap the halt buffer.
# --------------------------------------------------------------------------------------

def test_asia_unchanged_by_halt():
    asia = session_name_to_config("ASIA")
    assert asia is not None
    y, mo, d = EDT_DAY
    # ASIA's window starts at 19:00 ET, after the 18:05 halt end — no overlap. A normal ASIA
    # entry time is gated only by ASIA's own rules (allowed), proving no side-effect.
    assert asia.is_active(_et(y, mo, d, 17, 30)) is False  # halt hour: ASIA not even active
    assert asia.can_enter(_et(y, mo, d, 20, 0)) is True    # ASIA window: unaffected by halt


def test_globex_name_maps_to_no_session():
    # GLOBEX baseline has no SessionConfig (None) -> SessionConfig.can_enter is never called
    # on it; the executor's session-INDEPENDENT _send_order_now halt gate (#644) covers that
    # path instead (tested in test_cme_halt_executor_gate.py).
    assert session_name_to_config("GLOBEX") is None


@pytest.mark.parametrize("name", [n for n in SESSION_GRID_NAMES if n != "GLOBEX"])
def test_can_enter_suppressed_in_halt_for_every_windowed_grid_session(name):
    # AC#1 literally: for EVERY windowed grid session, can_enter at an in-halt instant is
    # False. For RTH/NY_EXT/LONDON/OVERLAP this is currently a no-op of is_active (they end
    # <= 17:00 ET), but pinning it means a FUTURE grid window extending into the halt can't
    # silently rely on is_active without this test catching the regression.
    cfg = session_name_to_config(name)
    assert cfg is not None
    # 17:30 ET is squarely inside the 16:55-18:05 halt buffer, both DST regimes.
    assert cfg.can_enter(_et(*EDT_DAY, 17, 30)) is False, name
    assert cfg.can_enter(_et(*EST_DAY, 17, 30)) is False, name
