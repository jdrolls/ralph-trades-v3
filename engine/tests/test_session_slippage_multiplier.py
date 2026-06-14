from __future__ import annotations

import os
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from src.live.session import session_slippage_multiplier  # noqa: E402


ET = ZoneInfo("America/New_York")


def _et(hour: int, minute: int = 0, month: int = 6, day: int = 1) -> datetime:
    return datetime(2026, month, day, hour, minute, tzinfo=ET)


def test_session_slippage_multiplier_bands():
    assert session_slippage_multiplier(_et(10, 0)) == 1.0
    assert session_slippage_multiplier(_et(16, 30)) == 1.5
    assert session_slippage_multiplier(_et(4, 0)) == 1.5
    assert session_slippage_multiplier(_et(20, 0)) == 2.5
    assert session_slippage_multiplier(_et(2, 0)) == 2.5


def test_session_slippage_multiplier_boundaries_are_start_inclusive():
    assert session_slippage_multiplier(_et(9, 30)) == 1.0
    assert session_slippage_multiplier(_et(16, 0)) == 1.5
    assert session_slippage_multiplier(_et(18, 0)) == 2.5
    assert session_slippage_multiplier(_et(3, 0)) == 1.5


def test_session_slippage_multiplier_dst_wall_clock():
    assert session_slippage_multiplier(_et(10, 0, month=3, day=8)) == 1.0
