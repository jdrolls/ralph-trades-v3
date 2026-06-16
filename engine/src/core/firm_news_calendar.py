"""
Firm news-lockout calendar — V4.1.33.

Hardcoded list of high-impact news windows during which Bulenox firm-side
admin auto-locks eval/PA accounts and silently rejects orders ("Order can be
placed by administrators only").

Refresh policy: monthly via cron (`scripts/refresh_news_calendar.py` is a
freshness-check stub — actual refresh is manual against authoritative
sources). This module is hardcoded so the live executor never makes a network
call on the hot path.

Sources cited per event group:
  - FOMC: https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm
  - CPI/NFP: https://www.bls.gov/schedule/news_release/
  - ECB: https://www.ecb.europa.eu/press/calendars/
  - Treasury refunding:
    https://home.treasury.gov/policy-issues/financing-the-government/quarterly-refunding

This module only populates Bulenox windows in this PR. Other firms remain
empty by design. To enforce news lockout for another firm, add it to
_NEWS_ENFORCED_FIRMS (deploy-gate #599).
"""
from __future__ import annotations

import bisect
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal, Optional
from zoneinfo import ZoneInfo

log = logging.getLogger(__name__)

ET = ZoneInfo("America/New_York")
UTC = ZoneInfo("UTC")
CET = ZoneInfo("Europe/Berlin")

Severity = Literal["high", "medium", "low"]

_FOMC_URL = "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"
_BLS_URL = "https://www.bls.gov/schedule/news_release/"
_ECB_URL = "https://www.ecb.europa.eu/press/calendars/"
_TREASURY_URL = (
    "https://home.treasury.gov/policy-issues/financing-the-government/"
    "quarterly-refunding"
)


@dataclass(frozen=True)
class NewsWindow:
    """A single news-lockout window for a prop firm."""

    event_name: str
    event_time_utc: datetime
    lockout_start_utc: datetime
    lockout_end_utc: datetime
    severity: Severity = "high"
    source_url: str = ""

    def __post_init__(self) -> None:
        """Validate symmetry and tz-awareness for window timestamps."""
        if not (
            self.lockout_start_utc <= self.event_time_utc <= self.lockout_end_utc
        ):
            raise ValueError(
                "NewsWindow must satisfy lockout_start_utc <= event_time_utc <= "
                f"lockout_end_utc; got start={self.lockout_start_utc!r}, "
                f"event={self.event_time_utc!r}, end={self.lockout_end_utc!r}"
            )
        for label, ts in (
            ("event_time_utc", self.event_time_utc),
            ("lockout_start_utc", self.lockout_start_utc),
            ("lockout_end_utc", self.lockout_end_utc),
        ):
            if ts.tzinfo is None:
                raise ValueError(f"NewsWindow.{label} must be tz-aware; got {ts!r}")


def _et_window(
    local_dt_naive: datetime,
    lead_in_min: int,
    lead_out_min: int,
    event_name: str,
    severity: Severity,
    source_url: str,
) -> NewsWindow:
    """Build a `NewsWindow` from an ET-local naive datetime and minute offsets."""
    event_et = local_dt_naive.replace(tzinfo=ET)
    event_utc = event_et.astimezone(UTC)
    return NewsWindow(
        event_name=event_name,
        event_time_utc=event_utc,
        lockout_start_utc=event_utc - timedelta(minutes=lead_in_min),
        lockout_end_utc=event_utc + timedelta(minutes=lead_out_min),
        severity=severity,
        source_url=source_url,
    )


def _make_fomc_pressers() -> list[NewsWindow]:
    """Build FOMC press-conference windows.

    Window: event - 30 min through event + 90 min. The 90-min trail covers
    the full press-conference duration (presser ~14:30-15:00 ET, Q&A
    15:00-15:30 ET) plus buffer. Issue #186 evidence: 2026-05-06 Bulenox
    rejected orders at 15:00 ET and 15:05 ET — ±15 min around the 14:30 ET
    announcement would have missed both.

    DATE VERIFICATION STATUS:
    - 2026-05-06: VERIFIED via issue #186 (Jonathan observed real Bulenox
      rejections that day).
    - All other dates: TODO refresh — manually confirm against
      https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm at
      next monthly cron. The existing 2026 list is the project's best-known
      schedule but has not been independently re-verified for this PR.
    """
    fomc_dates = [
        (2026, 1, 28),
        (2026, 3, 18),
        (2026, 5, 6),    # VERIFIED via issue #186
        (2026, 6, 17),
        (2026, 7, 29),
        (2026, 9, 16),
        (2026, 10, 28),
        (2026, 12, 9),
        # TODO refresh — verify 2027 against https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm
        (2027, 1, 27),
        (2027, 3, 17),
        (2027, 4, 28),
        (2027, 6, 16),
        (2027, 7, 28),
        (2027, 9, 22),
        (2027, 11, 3),
        (2027, 12, 15),
    ]
    return [
        _et_window(
            datetime(year, month, day, 14, 30),
            lead_in_min=30,
            lead_out_min=90,
            event_name=f"FOMC press conference {year}-{month:02d}-{day:02d}",
            severity="high",
            source_url=_FOMC_URL,
        )
        for year, month, day in fomc_dates
    ]


def _make_cpi() -> list[NewsWindow]:
    """Build CPI release windows."""
    cpi_dates = [
        (2026, 1, 14),
        (2026, 2, 12),
        (2026, 3, 11),
        (2026, 4, 14),
        (2026, 5, 14),
        (2026, 6, 12),
        (2026, 7, 16),
        (2026, 8, 13),
        (2026, 9, 11),
        (2026, 10, 15),
        (2026, 11, 13),
        (2026, 12, 11),
        # TODO refresh — verify 2027 CPI against https://www.bls.gov/schedule/news_release/
        (2027, 1, 13),
        (2027, 2, 11),
        (2027, 3, 10),
        (2027, 4, 13),
        (2027, 5, 13),
        (2027, 6, 11),
        (2027, 7, 14),
        (2027, 8, 12),
        (2027, 9, 14),
        (2027, 10, 14),
        (2027, 11, 12),
        (2027, 12, 13),
    ]
    return [
        _et_window(
            datetime(year, month, day, 8, 30),
            lead_in_min=5,
            lead_out_min=5,
            event_name=f"CPI release {year}-{month:02d}-{day:02d}",
            severity="high",
            source_url=_BLS_URL,
        )
        for year, month, day in cpi_dates
    ]


def _make_nfp() -> list[NewsWindow]:
    """Build NFP release windows."""
    nfp_dates = [
        (2026, 1, 2),
        (2026, 2, 6),
        (2026, 3, 6),
        (2026, 4, 3),
        (2026, 5, 1),
        (2026, 6, 5),
        (2026, 7, 3),
        (2026, 8, 7),
        (2026, 9, 4),
        (2026, 10, 2),
        (2026, 11, 6),
        (2026, 12, 4),
        # TODO refresh — verify 2027 NFP first-Friday dates against https://www.bls.gov/schedule/news_release/
        (2027, 1, 1),
        (2027, 2, 5),
        (2027, 3, 5),
        (2027, 4, 2),
        (2027, 5, 7),
        (2027, 6, 4),
        (2027, 7, 2),
        (2027, 8, 6),
        (2027, 9, 3),
        (2027, 10, 1),
        (2027, 11, 5),
        (2027, 12, 3),
    ]
    return [
        _et_window(
            datetime(year, month, day, 8, 30),
            lead_in_min=5,
            lead_out_min=5,
            event_name=f"NFP release {year}-{month:02d}-{day:02d}",
            severity="high",
            source_url=_BLS_URL,
        )
        for year, month, day in nfp_dates
    ]


def _make_ecb() -> list[NewsWindow]:
    """Build ECB rate-decision windows."""
    ecb_dates_2026 = [
        # TODO refresh — verify ECB calendar against https://www.ecb.europa.eu/press/calendars/
        (2026, 1, 22),
        (2026, 3, 12),
        (2026, 4, 16),
        (2026, 6, 4),
        (2026, 7, 23),
        (2026, 9, 10),
        (2026, 10, 29),
        (2026, 12, 17),
    ]
    windows: list[NewsWindow] = []
    for year, month, day in ecb_dates_2026:
        event_cet = datetime(year, month, day, 14, 30, tzinfo=CET)
        event_utc = event_cet.astimezone(UTC)
        windows.append(
            NewsWindow(
                event_name=f"ECB rate decision {year}-{month:02d}-{day:02d}",
                event_time_utc=event_utc,
                lockout_start_utc=event_utc - timedelta(minutes=5),
                lockout_end_utc=event_utc + timedelta(minutes=5),
                severity="high",
                source_url=_ECB_URL,
            )
        )
    return windows


def _make_treasury_refunding() -> list[NewsWindow]:
    """Build Treasury refunding announcement windows."""
    refunding_dates = [
        # TODO refresh — verify exact dates against https://home.treasury.gov/policy-issues/financing-the-government/quarterly-refunding
        (2026, 2, 4),
        (2026, 5, 6),
        (2026, 8, 5),
        (2026, 11, 4),
    ]
    return [
        _et_window(
            datetime(year, month, day, 8, 30),
            lead_in_min=5,
            lead_out_min=5,
            event_name=(
                "Treasury refunding announcement "
                f"{year}-{month:02d}-{day:02d}"
            ),
            severity="medium",
            source_url=_TREASURY_URL,
        )
        for year, month, day in refunding_dates
    ]


def _make_powell_pressers() -> list[NewsWindow]:
    """Build non-FOMC Powell event windows."""
    # TODO refresh — Powell ad-hoc pressers; refresh when scheduled.
    return []


def _build_macro_windows() -> list[NewsWindow]:
    """Build and sort macro lockout windows once at module load."""
    windows = (
        _make_fomc_pressers()
        + _make_cpi()
        + _make_nfp()
        + _make_ecb()
        + _make_treasury_refunding()
        + _make_powell_pressers()
    )
    windows.sort(key=lambda window: window.event_time_utc)
    return windows


def _validate_sorted_non_overlapping(
    firm: str,
    windows: list[NewsWindow],
) -> None:
    """Fail fast if the hardcoded calendar is unsorted or overlapping."""
    for idx, window in enumerate(windows):
        if idx > 0:
            prev = windows[idx - 1]
            if prev.event_time_utc > window.event_time_utc:
                raise ValueError(
                    f"{firm} windows must be sorted by event_time_utc: "
                    f"{prev.event_name!r} then {window.event_name!r}"
                )
            if prev.lockout_end_utc > window.lockout_start_utc:
                raise ValueError(
                    f"{firm} windows overlap: {prev.event_name!r} and "
                    f"{window.event_name!r}"
                )


_NEWS_ENFORCED_FIRMS: tuple[str, ...] = ("bulenox",)
_MACRO_WINDOWS: list[NewsWindow] = _build_macro_windows()
BULENOX_LOCKOUT_WINDOWS: list[NewsWindow] = _MACRO_WINDOWS

for _firm in _NEWS_ENFORCED_FIRMS:
    _validate_sorted_non_overlapping(_firm, _MACRO_WINDOWS)

_FIRM_WINDOWS: dict[str, list[NewsWindow]] = {
    firm: _MACRO_WINDOWS for firm in _NEWS_ENFORCED_FIRMS
}
_FIRM_EVENT_TIMES: dict[str, list[datetime]] = {
    firm: [window.event_time_utc for window in windows]
    for firm, windows in _FIRM_WINDOWS.items()
}

log.info(
    "firm_news_calendar_loaded: firms=%s windows=%d",
    ",".join(_NEWS_ENFORCED_FIRMS),
    len(_MACRO_WINDOWS),
)


def _validate_tz_aware_utc(ts: datetime, label: str = "ts") -> datetime:
    """Validate a datetime is tz-aware and normalize it to UTC."""
    if ts.tzinfo is None:
        raise ValueError(f"{label} must be tz-aware (UTC); got naive {ts!r}")
    return ts.astimezone(UTC)


def all_windows_for(firm: str) -> list[NewsWindow]:
    """Return all configured news windows for `firm`, or an empty list."""
    return list(_FIRM_WINDOWS.get(firm.lower(), ()))


def news_enforced_firms() -> tuple[str, ...]:
    """Return firms currently enrolled in the news lockout calendar."""
    return _NEWS_ENFORCED_FIRMS


def get_active_window(firm: str, ts: datetime) -> Optional[NewsWindow]:
    """Return the currently active lockout window for `firm` at `ts`.

    Lookup is O(log n) via bisect on the pre-sorted per-firm event times,
    then at most two candidate window checks.
    """
    ts_utc = _validate_tz_aware_utc(ts, "ts")
    windows = _FIRM_WINDOWS.get(firm.lower())
    event_times = _FIRM_EVENT_TIMES.get(firm.lower())
    if not windows or not event_times:
        return None

    idx = bisect.bisect_left(event_times, ts_utc)
    candidate_indexes = []
    if idx < len(windows):
        candidate_indexes.append(idx)
    if idx > 0:
        candidate_indexes.append(idx - 1)

    for candidate_idx in candidate_indexes:
        candidate = windows[candidate_idx]
        if candidate.lockout_start_utc <= ts_utc <= candidate.lockout_end_utc:
            return candidate
    return None


def is_in_lockout(firm: str, ts: datetime) -> bool:
    """Return `True` when `firm` has an active lockout at `ts`."""
    return get_active_window(firm, ts) is not None
