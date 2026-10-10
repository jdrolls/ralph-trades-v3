"""
Session Management

Manages trading session windows per strategy:
- Configurable start/end times per strategy
- Pre-built presets (RTH, Extended, Globex 24/5)
- Flatten-before-close logic
- Trading day filtering
"""

import logging
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta, timezone
from typing import Mapping, Optional
from zoneinfo import ZoneInfo

log = logging.getLogger(__name__)

ET = ZoneInfo("America/New_York")

# CME daily maintenance halt (#644, EPIC #595 P3-D). The Globex maintenance break is
# ~17:00–18:00 ET for index futures (the executor already skips bar-delivery/resubscribe
# in that hour). For ENTRY suppression we use a slightly WIDER 16:55–18:05 ET buffer so an
# overnight window can't fire an entry into — or at the ragged edges of — the halt, where
# there is no live market and a fill would land at a stale/illiquid price. Fail-closed: the
# buffer is intentionally conservative (suppress on uncertainty). ET-anchored, so it is
# DST-correct automatically via et_in_window (which compares wall-clock ET only).
CME_MAINTENANCE_HALT_START = time(16, 55)
CME_MAINTENANCE_HALT_END = time(18, 5)

# A closeposition webhook may time out only after CrossTrade has accepted its
# cancel-and-close action. Leave more than the default 15-second webhook timeout
# before a known product close, rather than risking an OCO cancellation after the
# exchange has stopped accepting the market close.
CME_EXIT_SEND_BUFFER = timedelta(seconds=20)


def grain_session_close(instrument: Optional[str], dt: datetime) -> Optional[datetime]:
    """End of the currently open CBOT grain segment, or None during closure.

    CME grains trade Sun-Thu 20:00 ET through next-day 08:45 ET,
    then Mon-Fri 09:30-14:20 ET. Reuse the calendar's mapped grain roots.
    Like cme_globex_open, this is the regular weekly schedule; holidays
    and exceptional closures are not inferred from these hours.
    """
    if not instrument:
        return None
    from src.utils.trading_calendar import get_regular_close

    et = dt.replace(tzinfo=ET) if dt.tzinfo is None else dt.astimezone(ET)
    root = (instrument or "").split(".")[0].split(" ")[0].upper()
    day_close = get_regular_close(et.date(), root)
    if day_close is None:
        return None
    wd, wall = et.weekday(), et.time()
    if wd < 5 and wall < time(8, 45):
        return datetime.combine(et.date(), time(8, 45), tzinfo=ET)
    if wd < 5 and time(9, 30) <= wall < day_close.astimezone(ET).time():
        return day_close.astimezone(ET)
    if (wd < 4 or wd == 6) and wall >= time(20):
        return datetime.combine(et.date() + timedelta(days=1), time(8, 45), tzinfo=ET)
    return None


def is_grain_instrument(instrument: Optional[str]) -> bool:
    if not instrument:
        return False
    from src.utils.trading_calendar import CBOT_GRAIN_ROOTS

    root = instrument.split(".")[0].split(" ")[0].upper()
    return root in CBOT_GRAIN_ROOTS


def grain_exit_segment_close(instrument: Optional[str], dt: datetime) -> Optional[datetime]:
    """Return the currently open grain exit segment, including product early closes."""
    et = dt.replace(tzinfo=ET) if dt.tzinfo is None else dt.astimezone(ET)
    close = grain_session_close(instrument, et)
    if close is None:
        return None

    close_et = close.astimezone(ET)
    # Product early closes shorten the day segment only. The overnight segment
    # still ends at 08:45 ET, and an evening reopen belongs to the next session.
    if close_et.date() != et.date() or close_et.time() != time(14, 20):
        return close

    from src.utils.trading_calendar import get_early_close

    root = (instrument or "").split(".")[0].split(" ")[0].upper()
    early_close = get_early_close(et.date(), root, fail_closed=True)
    if early_close is None:
        return close
    early_et = early_close.astimezone(ET)
    if early_et.date() == et.date() and early_et < close_et:
        # A day segment past its authoritative early close is no longer open.
        return None if et >= early_et else early_et
    return close


def cme_exit_market_status(et: datetime, instrument: Optional[str] = None) -> Optional[bool]:
    """Return whether this product is currently tradable for an exit.

    This intentionally differs from :func:`cme_globex_open`, which is the
    conservative entry/feed-health gate and suppresses its 16:55–18:05 ET
    maintenance buffer. It keeps the actual Mon–Thu 17:00–18:00 ET halt, but
    index futures remain tradable through the Friday 17:00 ET weekly close, so
    an emergency ``closeposition`` at 16:59 must not be blocked by that buffer.

    Unlike entry/feed suppression, a ``closeposition`` can cancel protective
    OCO legs even when its market order cannot trade. Therefore this guard
    fails closed for authoritative calendar closures. In particular, an
    early-close calendar proves that the product closed, but does not prove an
    18:00 reopen; a closeposition is unsafe until a product schedule can prove
    otherwise. Unmapped roots retain regular hours; unavailable mapped-product
    calendar data fails closed.
    """
    from src.utils.trading_calendar import get_early_close, is_trading_day

    try:
        if is_grain_instrument(instrument):
            wall = et.time()
            evening_reopen = wall >= time(20, 0)
            session_date = et.date() + timedelta(days=1) if evening_reopen else et.date()
            if not is_trading_day(session_date):
                return False
            if evening_reopen and et.weekday() != 6:
                # A product-specific early close does not prove an evening
                # reopen. Preserve OCO legs until a later regular session has
                # established a safe segment; don't infer today's evening
                # session from the ordinary weekly hours alone. Sunday has no
                # same-date product schedule, so Monday's trading-day proof
                # above is the authoritative check for its weekly reopen.
                root = (instrument or "").split(".")[0].split(" ")[0].upper()
                if get_early_close(et.date(), root, fail_closed=True) is not None:
                    return False
            # None means a known closed segment; calendar exceptions remain
            # unknown so session-close callers may retry without sending.
            return grain_exit_segment_close(instrument, et) is not None
    except Exception as exc:  # noqa: BLE001 — uncertainty must never authorize a send
        log.error(
            "cme_exit_market_calendar_unavailable: instrument=%s time=%s error_type=%s",
            instrument, et.isoformat(), type(exc).__name__,
        )
        return None

    wd = et.weekday()  # Mon=0 .. Sat=5 .. Sun=6
    wall = et.time()
    root = (instrument or "").split(".")[0].split(" ")[0].upper()
    if wd == 5:  # Saturday
        return False
    if wd == 6:  # Sunday
        if wall < time(18, 0):
            return False
        try:
            if not is_trading_day(et.date() + timedelta(days=1)):
                return False
            # The broad CME calendar can say Monday is a trading day while a
            # mapped product has no scheduled session. Unknown remains distinct
            # from a known closure so the session monitor can retry before cutoff.
            get_early_close(et.date() + timedelta(days=1), root, fail_closed=True)
            return True
        except Exception as exc:  # noqa: BLE001 — no proven product reopen
            log.error(
                "cme_exit_market_calendar_unavailable: root=%s date=%s error_type=%s",
                root, et.date() + timedelta(days=1), type(exc).__name__,
            )
            return None
    if wd == 4 and wall >= time(17, 0):  # Friday weekly close
        return False
    # The actual Mon–Thu maintenance halt is 17:00–18:00. The wider
    # 16:55–18:05 band remains exclusively in cme_globex_open for entry/feed.
    if wd < 4 and time(17, 0) <= wall < time(18, 0):
        return False
    try:
        if not is_trading_day(et.date()):
            return False
        if wd < 4 and wall >= time(18, 0):
            # The evening session belongs to the next trade date. A full
            # closure tomorrow means there is no proved post-halt reopen;
            # sending closeposition could cancel a working protective OCO.
            next_date = et.date() + timedelta(days=1)
            if not is_trading_day(next_date):
                return False
            # A generic trading-day result is insufficient for a mapped
            # product whose schedule is unavailable or empty.
            get_early_close(next_date, root, fail_closed=True)
        # A mapped-product calendar outage cannot be interpreted as a normal
        # 17:00 session: the product may already have halted early, and a
        # closeposition can cancel its protective OCO before the market rejects it.
        early_close = get_early_close(et.date(), root, fail_closed=True)
    except Exception as exc:  # noqa: BLE001 — an unknown close means no safe send
        log.error(
            "cme_exit_market_calendar_unavailable: root=%s date=%s error_type=%s",
            root, et.date(), type(exc).__name__,
        )
        return None
    if early_close is not None:
        # An authoritative same-date early close does not establish that the
        # product reopens at 18:00. Refuse the exit after that boundary rather
        # than speculatively canceling protective OCO legs.
        if wall >= time(18, 0):
            return False
        if et >= early_close.astimezone(ET):
            return False
    return True


def cme_exit_market_open(et: datetime, instrument: Optional[str] = None) -> bool:
    """Boolean fail-closed compatibility wrapper for exit-market checks."""
    return cme_exit_market_status(et, instrument) is True


def instrument_market_open(instrument: Optional[str], dt: datetime) -> bool:
    """Product hours for safety exits; independent of entry/feed suppression."""
    et = dt.replace(tzinfo=ET) if dt.tzinfo is None else dt.astimezone(ET)
    return cme_exit_market_open(et, instrument)


def cme_exit_segment_close(instrument: Optional[str], dt: datetime) -> Optional[datetime]:
    """Return the current exit segment's known close, if it has one.

    This is intentionally narrow: it models the ordinary 17:00 ET maintenance/
    weekly close and an explicitly sourced, product-specific early close. It
    does not infer closures from generic holidays or unmapped products. A
    missing calendar result therefore leaves the documented regular boundary
    intact instead of inventing a product schedule.
    """
    et = dt.replace(tzinfo=ET) if dt.tzinfo is None else dt.astimezone(ET)
    if is_grain_instrument(instrument):
        return grain_exit_segment_close(instrument, et)

    wall = et.time()
    weekday = et.weekday()
    if weekday < 5 and wall < time(17):
        close = datetime.combine(et.date(), time(17), tzinfo=ET)
    else:
        return None

    # get_early_close only returns a close for roots with an explicit product
    # calendar. Unknown roots remain on their regular close; no holiday guess
    # can silently broaden this safety gate to another product.
    from src.utils.trading_calendar import get_early_close

    root = (instrument or "").split(".")[0].split(" ")[0].upper()
    # This is only called after cme_exit_market_open has established a healthy
    # calendar read. Keep this strict too so a race/provider failure can never
    # turn into the regular-close fallback.
    early_close = get_early_close(et.date(), root, fail_closed=True)
    if early_close is None:
        return close
    early_et = early_close.astimezone(ET)
    if early_et.date() == et.date() and early_et <= close:
        return early_et
    return close


def cme_exit_send_status(instrument: Optional[str], dt: datetime) -> Optional[bool]:
    """Whether a CrossTrade close can be sent before the known segment close.

    The buffer covers CrossTrade's 15-second webhook timeout plus scheduler
    overhead. All closeposition paths use this guard because even an emergency
    close cancels protective orders before the market order can fill. An
    unproven reopen fails closed and pages for attended broker verification.
    """
    et = dt.replace(tzinfo=ET) if dt.tzinfo is None else dt.astimezone(ET)
    try:
        market_status = cme_exit_market_status(et, instrument)
        if market_status is None:
            return None
        if not market_status:
            return False
        close = cme_exit_segment_close(instrument, et)
        if is_grain_instrument(instrument) and close is None:
            return False
        return close is None or et < close - CME_EXIT_SEND_BUFFER
    except Exception as exc:  # noqa: BLE001 — fail closed before canceling OCO legs
        log.error(
            "cme_exit_send_calendar_unavailable: instrument=%s time=%s error_type=%s",
            instrument, et.isoformat(), type(exc).__name__,
        )
        return None


def cme_exit_send_safe(instrument: Optional[str], dt: datetime) -> bool:
    """Boolean fail-closed compatibility wrapper for session-close sends."""
    return cme_exit_send_status(instrument, dt) is True


def grain_can_enter(instrument: Optional[str], dt: datetime, cutoff_minutes: int = 5) -> bool:
    """Product entry cutoff, including deferred entries sent after the signal."""
    if not is_grain_instrument(instrument):
        return True
    et = dt.replace(tzinfo=ET) if dt.tzinfo is None else dt.astimezone(ET)
    close = grain_session_close(instrument, et)
    return close is not None and et < close - timedelta(minutes=cutoff_minutes)


@dataclass
class SessionConfig:
    """Trading session configuration."""

    start_time: time
    end_time: time
    trading_days: list[str]
    timezone: str = "America/New_York"
    flatten_minutes_before_close: int = 1  # Flatten 1 min before session end
    no_new_entries_minutes: int = 5  # No entries in last 5 minutes
    instrument: Optional[str] = None

    def is_active(self, dt: Optional[datetime] = None) -> bool:
        """Check if the trading session is currently active."""
        dt = dt or datetime.now(ZoneInfo(self.timezone))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ZoneInfo(self.timezone))
        else:
            dt = dt.astimezone(ZoneInfo(self.timezone))

        if is_grain_instrument(self.instrument) and not instrument_market_open(self.instrument, dt):
            return False

        # Check day of week
        day_name = dt.strftime("%a")  # Mon, Tue, etc.
        if day_name not in self.trading_days:
            return False

        current_time = dt.time()

        # Handle overnight sessions (start > end means crosses midnight)
        if self.start_time > self.end_time:
            return current_time >= self.start_time or current_time < self.end_time
        else:
            return self.start_time <= current_time < self.end_time

    def should_flatten(self, dt: Optional[datetime] = None) -> bool:
        """Check if we should flatten positions (near session end)."""
        dt = dt or datetime.now(ZoneInfo(self.timezone))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ZoneInfo(self.timezone))
        else:
            dt = dt.astimezone(ZoneInfo(self.timezone))

        current_time = dt.time()

        # Product closes can precede the configured strategy close, including
        # the morning break in overnight grain sessions.
        market_close = grain_session_close(self.instrument, dt)
        if market_close is not None and timedelta(0) < market_close - dt <= timedelta(
            minutes=self.flatten_minutes_before_close
        ):
            return True

        # Calculate flatten time
        end_dt = datetime.combine(dt.date(), self.end_time)
        flatten_dt = end_dt - timedelta(minutes=self.flatten_minutes_before_close)
        flatten_time = flatten_dt.time()

        # For non-overnight sessions
        if self.start_time < self.end_time:
            return flatten_time <= current_time < self.end_time

        return False

    def can_enter(self, dt: Optional[datetime] = None) -> bool:
        """Check if new entries are allowed.

        Two gates: (1) the daily CME maintenance-halt suppression (#644) and
        (2) the existing not-too-close-to-session-end cutoff.

        The halt gate applies to EVERY instrument and session ahead of the
        is_active/cutoff logic. RTH (09:30–16:00 ET) never overlaps the
        16:55–18:05 ET halt buffer, so RTH seats stay byte-identical; only
        overnight/wrap sessions get the boundary slivers (16:55–17:00 and
        18:00–18:05 ET) suppressed. Fail-closed (suppress on uncertainty).
        """
        # CME maintenance-halt suppression (#644) — ET-anchored, DST-correct.
        halt_dt = dt or datetime.now(ZoneInfo(self.timezone))
        if halt_dt.tzinfo is None:
            halt_dt = halt_dt.replace(tzinfo=ZoneInfo(self.timezone))
        if in_cme_maintenance_halt(halt_dt.astimezone(ET)):
            return False

        if not grain_can_enter(self.instrument, halt_dt, self.no_new_entries_minutes):
            return False

        if not self.is_active(dt):
            return False

        dt = dt or datetime.now(ZoneInfo(self.timezone))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ZoneInfo(self.timezone))
        else:
            dt = dt.astimezone(ZoneInfo(self.timezone))

        current_time = dt.time()

        # No entries in last N minutes
        end_dt = datetime.combine(dt.date(), self.end_time)
        cutoff_dt = end_dt - timedelta(minutes=self.no_new_entries_minutes)
        cutoff_time = cutoff_dt.time()

        if self.start_time < self.end_time:
            return current_time < cutoff_time

        return True

    def minutes_until_close(self, dt: Optional[datetime] = None) -> int:
        """Minutes remaining until session close."""
        dt = dt or datetime.now(ZoneInfo(self.timezone))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ZoneInfo(self.timezone))
        else:
            dt = dt.astimezone(ZoneInfo(self.timezone))

        end_dt = datetime.combine(dt.date(), self.end_time, tzinfo=dt.tzinfo)

        if end_dt < dt:
            end_dt += timedelta(days=1)

        return int((end_dt - dt).total_seconds() / 60)


# Pre-built session presets
RTH = SessionConfig(
    start_time=time(9, 30),
    end_time=time(16, 0),
    trading_days=["Mon", "Tue", "Wed", "Thu", "Fri"],
)

EXTENDED = SessionConfig(
    start_time=time(6, 0),
    end_time=time(17, 0),
    trading_days=["Mon", "Tue", "Wed", "Thu", "Fri"],
)

GLOBEX_24 = SessionConfig(
    start_time=time(18, 0),
    end_time=time(17, 0),
    trading_days=["Sun", "Mon", "Tue", "Wed", "Thu"],
)

# Map preset names to configs
SESSION_PRESETS = {
    "RTH": RTH,
    "EXTENDED": EXTENDED,
    "GLOBEX_24": GLOBEX_24,
}


# #2178: the Globex trading day the selection backtest force-exits on. Its only
# forced exit is the 16:59 ET Apex daily close (``vectorized.session_close_mask``,
# holiday early closes applied); a position opened at 18:00+ belongs to the NEXT
# trading day and is held to that day's 16:59 ET close (#1388).
GLOBEX_DAILY_CLOSE = time(17, 0)
GLOBEX_DAILY_REOPEN = time(18, 0)
# The backtest's forced exit: the 16:59 ET session-close bar.
BACKTEST_FLATTEN_AT_ET = time(16, 59)


def firm_flatten_at(
    firms, declared_flat_by_et: "Mapping[str, time]", *, has_prop_account: bool = False,
) -> Optional[time]:
    """Faithful-mode forced-exit time (ET) for a seat's prop firms (#2178).

    ``firms`` is every non-terminal ``prop_farm_accounts.firm`` on the seat's sim
    account (NOT filtered on ``account_name``); ``has_prop_account`` is whether
    any such row exists.

    * NO prop account at all (sim / bench seat): the backtest close, 16:59 ET;
    * every firm has a declared ``flat_by_et``: the earliest of those and 16:59;
    * otherwise ``None`` — the caller keeps the legacy ``session_end`` flatten
      (fail closed): a prop account whose firm is missing/blank or undeclared,
      or ``has_prop_account`` with no firm resolved, never holds to 16:59.
    Firm names are compared lower-cased and stripped.
    """
    raw = list(firms or ())
    if any(f is None or not str(f).strip() for f in raw):
        return None
    names = {str(f).strip().lower() for f in raw}
    if not names:
        return None if has_prop_account else BACKTEST_FLATTEN_AT_ET
    if any(name not in declared_flat_by_et for name in names):
        return None
    return min([BACKTEST_FLATTEN_AT_ET] + [declared_flat_by_et[name] for name in names])


@dataclass
class DailyCloseExitSession(SessionConfig):
    """Forced-exit session for faithful mode (#2178): the Globex trading day.

    A seat's configured window is ENTRY-ONLY in faithful mode, exactly like the
    backtest. Exits are TP/SL or the 16:59 ET daily close; this object answers
    the forced-exit questions (``is_active`` / ``should_flatten`` /
    ``minutes_until_close``) the executor asks of a seat's session. It is never
    used for entry gating.

    Trading day: 18:00 ET (prior evening) to ``end_time``: 17:00 ET for a sim
    seat, or the prop firm's close (its declared ``flat_by_et`` plus
    ``flatten_minutes_before_close``) when that is earlier. ``trading_days`` keeps
    the session-START convention of the GLOBEX_24 preset (Sun-Thu starts), which
    the executor's missed-close walk relies on. ``is_active`` is evaluated by the
    trading day an instant belongs to, so Friday 18:00+ and Saturday are closed
    and Sunday 18:00+ is Monday's session.
    """

    def is_active(self, dt: Optional[datetime] = None) -> bool:
        dt = dt or datetime.now(ZoneInfo(self.timezone))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ZoneInfo(self.timezone))
        et = dt.astimezone(ET)
        if is_grain_instrument(self.instrument) and not instrument_market_open(self.instrument, et):
            return False
        t = et.time()
        if self.end_time <= t < self.start_time:
            return False  # daily close -> reopen gap
        trading_date = et.date() + timedelta(days=1) if t >= self.start_time else et.date()
        return trading_date.weekday() < 5

    def should_flatten(self, dt: Optional[datetime] = None) -> bool:
        dt = dt or datetime.now(ZoneInfo(self.timezone))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ZoneInfo(self.timezone))
        # Product closes (grain segments) keep their existing pre-close flatten.
        if super().should_flatten(dt):
            return True
        et = dt.astimezone(ET)
        if not self.is_active(et):
            return False
        return forced_exit_flatten_time(self) <= et.time() < self.end_time


def forced_exit_flatten_time(session: SessionConfig) -> time:
    """Wall-clock instant a session's forced flatten fires (#2178).

    ``end_time - flatten_minutes_before_close``: 16:59 for a sim seat in
    faithful mode, a firm's ``flat_by_et``, or 15:59 for a legacy 16:00 window.
    Shared by ``DailyCloseExitSession.should_flatten`` and the audit replay so
    the reconstructed exit lands on the same minute as the live flatten.
    """
    return (
        datetime.combine(date(2000, 1, 3), session.end_time)
        - timedelta(minutes=max(0, int(session.flatten_minutes_before_close or 0)))
    ).time()


def exit_session_for(
    session: Optional[SessionConfig],
    *,
    backtest_faithful: bool,
    firms=(),
    declared_flat_by_et: "Optional[Mapping[str, time]]" = None,
    has_prop_account: bool = False,
) -> Optional[SessionConfig]:
    """The session that governs a seat's FORCED session exits (#2178).

    Non-faithful mode: the seat's own window (flatten before ``session_end``),
    unchanged. Faithful mode: the window is entry-only and the forced exit is
    ``firm_flatten_at`` — 16:59 ET (the selection backtest's close) for a sim
    seat, a prop firm's declared earlier close, or the legacy seat window when
    a firm's close is undeclared. Holiday early closes stay with the executor's
    product-calendar check, which runs first, so an earlier one still wins.
    """
    if session is None or not backtest_faithful:
        return session
    flatten_at = firm_flatten_at(
        firms, declared_flat_by_et or {}, has_prop_account=has_prop_account,
    )
    if flatten_at is None:
        return session
    close = (
        datetime.combine(date(2000, 1, 3), flatten_at)
        + timedelta(minutes=max(0, int(session.flatten_minutes_before_close or 0)))
    ).time()
    if not (time(12, 0) <= close <= GLOBEX_DAILY_CLOSE):
        # A declared close outside the afternoon would wrap the trading day;
        # fail toward the seat's own (earlier, legacy) window.
        return session
    return DailyCloseExitSession(
        start_time=GLOBEX_DAILY_REOPEN,
        end_time=close,
        trading_days=["Sun", "Mon", "Tue", "Wed", "Thu"],
        timezone="America/New_York",
        flatten_minutes_before_close=session.flatten_minutes_before_close,
        no_new_entries_minutes=session.no_new_entries_minutes,
        instrument=session.instrument,
    )


def previous_forced_exit_close(exit_session: SessionConfig, now: datetime) -> datetime:
    """The latest weekday forced-exit close at or before ``now`` (ET) (#2178).

    Dedup key for the faithful missed-close page; holidays are not modelled
    (the key only needs to be stable for one trading day).
    """
    et = now.astimezone(ET) if now.tzinfo else now.replace(tzinfo=ET)
    for days_ago in range(8):
        d = et.date() - timedelta(days=days_ago)
        if d.weekday() >= 5:
            continue
        close = datetime.combine(d, exit_session.end_time, tzinfo=ET)
        if close <= et:
            return close
    return datetime.combine(et.date(), exit_session.end_time, tzinfo=ET)


def held_across_daily_close(
    opened_at: Optional[datetime], now: datetime, exit_session: Optional[SessionConfig],
) -> bool:
    """True when a position opened in an earlier forced-exit trading day (#2178).

    Only meaningful for ``DailyCloseExitSession``: the backtest never carries a
    position across 16:59 ET, so one that did missed its daily close and is a
    post-session sweep candidate even though the next trading day is active.
    An unknown ``opened_at`` returns False (never flatten on a guess; the
    missed-close monitor pages instead).
    """
    if not isinstance(exit_session, DailyCloseExitSession) or opened_at is None:
        return False
    return session_date(opened_at, exit_session) != session_date(now, exit_session)


def get_session_config(
    session_start: Optional[time] = None,
    session_end: Optional[time] = None,
    trading_days: Optional[str] = None,
    preset: Optional[str] = None,
    instrument: Optional[str] = None,
) -> SessionConfig:
    """Get a session config from parameters or a preset name."""
    if preset and preset in SESSION_PRESETS:
        return replace(SESSION_PRESETS[preset], instrument=instrument)

    return SessionConfig(
        start_time=session_start or time(9, 30),
        end_time=session_end or time(16, 0),
        trading_days=(trading_days or "Mon,Tue,Wed,Thu,Fri").split(","),
        instrument=instrument,
    )


# ---------------------------------------------------------------------------
# Session grid (EPIC #595 / #598): the discovered-session parameter's candidate
# windows. ONE shared name->SessionConfig translation so discovery, validation,
# firm-scoring, the shortlist spike, and the live executor all agree on what a
# session name means. Times are ET (America/New_York); both the live can_enter()
# gate and the backtest filter convert entry timestamps to ET before comparing,
# so a SessionConfig's wall-clock window is DST-correct automatically.
# ---------------------------------------------------------------------------

# Window (start, end) in ET. ASIA wraps (start > end -> overnight). GLOBEX is the
# unfiltered 24/5 baseline and has NO window (session_name_to_config -> None).
SESSION_GRID: dict[str, Optional[tuple[time, time]]] = {
    "RTH":     (time(9, 30), time(16, 0)),   # US cash
    "NY_EXT":  (time(7, 0),  time(17, 0)),
    "LONDON":  (time(3, 0),  time(11, 30)),   # 03:00 is thin pre-cash
    "OVERLAP": (time(8, 0),  time(11, 30)),   # London/NY overlap — most probe edge, liquid
    "ASIA":    (time(19, 0), time(4, 0)),     # start > end -> overnight wrap
    "GLOBEX":  None,                          # 24/5 — no session filter (the baseline)
}

# Canonical grid names. Keep IN SYNC with the winners_best_session_chk CHECK in
# scripts/migrate_2026-06-13_winners_session_columns.sql.
SESSION_GRID_NAMES: tuple[str, ...] = tuple(SESSION_GRID.keys())

# Grid vintage marker (#598). Bump whenever SESSION_GRID's windows change OR the session-grid
# scoring METHODOLOGY changes, so the session-grid scorer can stamp winners.session_grid_version
# and a future vintage-aware picker can treat an older-vintage (or NULL) winner as
# ineligible-for-session-rank. A vintage bump forces those winners to be re-scored under the new
# gate (the scorer's default loader re-scores any winner whose session_grid_version != this).
#   v1 — initial grid + selection-aware 2-way OOS gate (#605).
#   v2 — third never-touched holdout: TRAIN selects / SELECT-VALIDATION confirms / FINAL-OOS
#        certifies (#598 sub-task). Default scoring differs from v1, so the vintage bumps.
#   v3 — per-winner one-sided OOS p-value recorded + block-level Benjamini–Hochberg FDR gate
#        (#625): a 'discovered' verdict now ALSO needs to survive a q=0.05 FDR correction across
#        the whole candidate block (a separate --bh-fdr finalizer pass). The per-winner verdict
#        records session_oos_pvalue, so the vintage bumps to force a re-score that populates it.
SESSION_GRID_VERSION: int = 3
# Keep in sync with current_session_grid_version() in scripts/migrate_2026-06-23_candidate_leaderboard.sql.

_DEFAULT_TRADING_DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri"]


def session_name_to_config(
    name: str,
    trading_days: Optional[list[str]] = None,
) -> Optional[SessionConfig]:
    """Translate a session-grid NAME into a SessionConfig.

    Returns:
      * a SessionConfig for the five windowed sessions
        (RTH / NY_EXT / LONDON / OVERLAP / ASIA), or
      * None for GLOBEX — the 24/5 baseline has no window, so callers apply NO
        session filter (use the full trade set).

    Raises ValueError on any name outside the grid: a typo must NEVER silently
    fall through to RTH (adversarial-review #18). Match is case-insensitive; the
    canonical UPPERCASE form is what the CHECK constraint stores.
    """
    if name is None:
        raise ValueError(
            "session name is None; expected one of " + ", ".join(SESSION_GRID_NAMES)
        )
    key = name.strip().upper()
    if key not in SESSION_GRID:
        raise ValueError(
            f"unknown session name {name!r}; expected one of {', '.join(SESSION_GRID_NAMES)}"
        )
    window = SESSION_GRID[key]
    if window is None:  # GLOBEX -> no filter
        return None
    start_t, end_t = window
    return SessionConfig(
        start_time=start_t,
        end_time=end_t,
        trading_days=list(trading_days) if trading_days else list(_DEFAULT_TRADING_DAYS),
    )


def et_in_window(et: datetime, start_t: time, end_t: time) -> bool:
    """ET time-of-day membership in [start, end), wrap-aware. Canonical shared home.

    PURE window check — NO day-of-week filter and NO close cutoff. Those belong to the
    live executor (SessionConfig.can_enter); they must NOT be applied when comparing one
    grid WINDOW against another (e.g. the session-grid scorer's window-vs-24/5 baseline).
    Using can_enter here would add a Mon-Fri trading-day filter + a 5-min close cutoff that
    carry terms correlated with the session dimension being measured (the futures week opens
    Sunday evening ET, so an overnight window's population would be silently asymmetric to
    the 24/5 baseline) — a confound, not a detail (#598 adversarial-review / Forge MED-1).

    `et` must already be in America/New_York. Both operands compare by wall-clock time only,
    so the result is DST-correct as long as `et` was tz-converted to ET first.
    """
    t = et.time()
    if start_t <= end_t:
        return start_t <= t < end_t
    return t >= start_t or t < end_t  # overnight wrap (ASIA: start > end)


def in_cme_maintenance_halt(et: datetime) -> bool:
    """True if an ET datetime falls inside the daily CME maintenance-halt buffer (#644).

    `et` must already be in America/New_York (the caller converts). The buffer is a
    non-wrap window 16:55 <= t < 18:05 ET, evaluated via the canonical et_in_window
    helper, so it is DST-correct as long as `et` was tz-converted to ET first. Reuse
    this single helper everywhere — do NOT hardcode a parallel UTC band that drifts
    under DST (#644 OBSERVE caveat).
    """
    return et_in_window(et, CME_MAINTENANCE_HALT_START, CME_MAINTENANCE_HALT_END)


def cme_globex_open(et: datetime) -> bool:
    """True if CME Globex is OPEN at this ET instant (weekly envelope + daily halt).

    Used to suppress feed-health escalation alerts (dark / stale-bar / subscription
    self-heal FAILING) when the market is legitimately closed: with no live market
    data to deliver, a failed resubscribe is EXPECTED, not actionable. Those alerts
    still fire during live trading hours, when a dark feed with open risk matters.

    Mirrors the ralph-live-heartbeat.sh Globex envelope (#643), ET-anchored and
    DST-correct (compares wall-clock ET only, like et_in_window — `et` must already
    be tz-converted to America/New_York):
      - Sunday: closed until the 18:00 ET weekly (re)open.
      - Mon-Thu: continuous, minus the 16:55-18:05 ET daily maintenance buffer.
      - Friday: open until the 17:00 ET weekly close.
      - Saturday: closed.

    Errs toward OPEN on the only ambiguous axis (CME holidays are NOT modelled): a
    holiday closure simply leaves the alert un-suppressed, the safe direction for a
    real-money feed. Conservative on the daily/weekly edges (suppress).
    """
    wd = et.weekday()  # Mon=0 .. Sat=5, Sun=6
    t = et.time()
    if wd == 5:  # Saturday — closed all day.
        return False
    if wd == 6:  # Sunday — closed until the 18:00 ET reopen (no daily-halt gate at open).
        return t >= time(18, 0)
    if wd == 4 and t >= time(17, 0):  # Friday after the 17:00 ET weekly close.
        return False
    # Mon-Thu (and Fri before 17:00): open except inside the daily maintenance buffer.
    return not in_cme_maintenance_halt(et)


def session_date(instant: Optional[datetime], session: Optional["SessionConfig"]) -> Optional[date]:
    """Session-START trading date for a fill — the ONE shared BT+live keying path (#629).

    `execution_verify._map_bt_to_live` buckets the backtest and live legs by `session_date`
    and pairs mutual-nearest WITHIN a bucket. For a cross-midnight (wrap) session
    (``start_time > end_time``, e.g. ASIA 19:00->04:00 ET), a fill in the post-midnight tail
    (ET time-of-day < end) belongs to the session that STARTED the prior evening, so its
    ``session_date`` is the previous ET calendar day. Without that shift a 19:58-ET backtest
    leg and a 20:02-ET live leg of the SAME ASIA session split across two calendar dates
    (under EDT the window straddles UTC-midnight at 20:00 ET) and never pair.

    For non-wrap sessions (RTH / NY_EXT / LONDON / OVERLAP) and the GLOBEX / ``None`` baseline
    this is BYTE-IDENTICAL to the prior naive ``instant.date()`` keying: those windows sit
    entirely within one ET (and one UTC) calendar day, so no shift applies and the raw
    ``.date()`` is returned unchanged. Computed IDENTICALLY on both sides → the same fill keys
    to the same date BT and live.

    ``instant`` may be tz-aware or tz-naive; a naive instant is treated as UTC (the DB stores
    ``live_positions.opened_at`` and the backtest ``EntryTime`` as naive-UTC). Reuses the module
    ET zone — no second tz path. Returns ``None`` for a missing/dateless instant (caller defers).
    """
    if instant is None or not hasattr(instant, "date"):
        return None
    # Non-wrap (or no session resolved): preserve the EXACT prior naive-date keying. This makes
    # every NON-WRAP session (start <= end) byte-identical and a resolve-failure (session=None)
    # fail-safe back to the pre-#629 behavior rather than crash. Any wrap session (start > end —
    # ASIA today, or a future custom overnight window) correctly takes the session-START shift
    # below; the byte-identical guarantee is scoped to non-wrap, NOT to "non-ASIA".
    if session is None or session.start_time <= session.end_time:
        return instant.date()
    # Cross-midnight wrap: key by the session-START ET calendar date.
    aware = instant if instant.tzinfo is not None else instant.replace(tzinfo=timezone.utc)
    et = aware.astimezone(ET)
    d = et.date()
    if et.time() < session.end_time:
        # post-midnight tail -> belongs to the session that started the PRIOR evening.
        d = d - timedelta(days=1)
    return d


# Session slippage multipliers (#598 sub-task 3). Conservative time-of-day eta
# multipliers for the BACKTEST slippage model: thinner sessions get a HIGHER eta
# multiplier so a window whose uplift only exists under single-eta fantasy fills is
# demoted by the session-grid scorer. RE-RANK / RESEARCH ONLY — applied ONLY when a
# caller opts in (the scorer); edge_validate/execution_verify/discovery stay byte-
# identical. CONSERVATIVE STATIC DEFAULTS pending measured cross-broker slippage (#599).
# A non-overlapping 24h ET partition (NOT the overlapping SESSION_GRID); higher = thinner.
SESSION_SLIPPAGE_BANDS: tuple[tuple[time, time, float], ...] = (
    (time(9, 30), time(16, 0), 1.0),   # RTH US cash — most liquid (baseline)
    (time(16, 0), time(18, 0), 1.5),   # post-cash into the Globex maintenance break
    (time(18, 0), time(3, 0),  2.5),   # overnight Asia — thinnest (wraps midnight)
    (time(3, 0),  time(9, 30), 1.5),   # London into US pre-open
)

# Per-instrument override SEAM (empty pending #599 measured data — base bands apply to all).
SESSION_SLIPPAGE_INSTRUMENT_OVERRIDES: dict[str, tuple[tuple[time, time, float], ...]] = {}

# Bump alongside SESSION_GRID_VERSION when the bands change.
SESSION_SLIPPAGE_VERSION: int = 1


def session_slippage_multiplier(et: datetime, instrument: Optional[str] = None) -> float:
    """Conservative time-of-day slippage eta multiplier for an ET datetime.

    `et` must already be in America/New_York. Returns the multiplier of the FIRST
    non-overlapping band whose [start,end) window (wrap-aware) contains the bar's ET
    time-of-day. The bands cover 24h, so a match always exists; falls back to 1.0
    defensively. `instrument` consults SESSION_SLIPPAGE_INSTRUMENT_OVERRIDES (empty
    today → base bands for every instrument). Higher = thinner = more adverse slippage.
    """
    bands = SESSION_SLIPPAGE_INSTRUMENT_OVERRIDES.get(instrument, SESSION_SLIPPAGE_BANDS) if instrument else SESSION_SLIPPAGE_BANDS
    for start_t, end_t, mult in bands:
        if et_in_window(et, start_t, end_t):
            return float(mult)
    return 1.0
