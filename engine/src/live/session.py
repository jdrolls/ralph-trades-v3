"""
Session Management

Manages trading session windows per strategy:
- Configurable start/end times per strategy
- Pre-built presets (RTH, Extended, Globex 24/5)
- Flatten-before-close logic
- Trading day filtering
"""

import logging
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

log = logging.getLogger(__name__)

ET = ZoneInfo("America/New_York")


@dataclass
class SessionConfig:
    """Trading session configuration."""

    start_time: time
    end_time: time
    trading_days: list[str]
    timezone: str = "America/New_York"
    flatten_minutes_before_close: int = 1  # Flatten 1 min before session end
    no_new_entries_minutes: int = 5  # No entries in last 5 minutes

    def is_active(self, dt: Optional[datetime] = None) -> bool:
        """Check if the trading session is currently active."""
        dt = dt or datetime.now(ZoneInfo(self.timezone))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ZoneInfo(self.timezone))
        else:
            dt = dt.astimezone(ZoneInfo(self.timezone))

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

        # Calculate flatten time
        end_dt = datetime.combine(dt.date(), self.end_time)
        flatten_dt = end_dt - timedelta(minutes=self.flatten_minutes_before_close)
        flatten_time = flatten_dt.time()

        # For non-overnight sessions
        if self.start_time < self.end_time:
            return flatten_time <= current_time < self.end_time

        return False

    def can_enter(self, dt: Optional[datetime] = None) -> bool:
        """Check if new entries are allowed (not too close to session end)."""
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


def get_session_config(
    session_start: Optional[time] = None,
    session_end: Optional[time] = None,
    trading_days: Optional[str] = None,
    preset: Optional[str] = None,
) -> SessionConfig:
    """Get a session config from parameters or a preset name."""
    if preset and preset in SESSION_PRESETS:
        return SESSION_PRESETS[preset]

    return SessionConfig(
        start_time=session_start or time(9, 30),
        end_time=session_end or time(16, 0),
        trading_days=(trading_days or "Mon,Tue,Wed,Thu,Fri").split(","),
    )
