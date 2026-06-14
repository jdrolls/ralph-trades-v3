from __future__ import annotations

import os
import sys
import types as _types
from datetime import datetime
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

# Sibling-pollution immunity (graduated FixIssue gotcha): test_bar_export_alert et al.
# stub `src.live.session` (among others) as a MagicMock at import time, and pytest caches
# it during collection. Drop ONLY the MagicMock-contaminated module(s) THIS test imports —
# NOT a blanket `src.*` wipe, which would also evict the polluter's own `src.config` mock
# (that it never re-imports) and break the polluter's tests under combined collection.
# Real ModuleType entries are KEPT.
for _prefix in ("src.live.session",):
    for _k in [k for k in list(sys.modules) if k == _prefix or k.startswith(_prefix + ".")]:
        if not isinstance(sys.modules[_k], _types.ModuleType):
            del sys.modules[_k]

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


def test_bands_are_a_gapless_nonoverlapping_24h_partition():
    """Every ET minute-of-day maps to EXACTLY one band (no gap -> a real bar would
    silently take the 1.0 fallback and under-charge slippage; no overlap -> ambiguous
    last-write-wins). Guards future SESSION_SLIPPAGE_BANDS edits — the verifier stack on
    #606 flagged that this 24h-coverage invariant was prose-only. Also asserts every
    multiplier is >= 1.0 (conservative: a window is never made LESS adverse than RTH)."""
    from datetime import time

    from src.live.session import SESSION_SLIPPAGE_BANDS

    def _in(minute: int, start_t: time, end_t: time) -> bool:
        s = start_t.hour * 60 + start_t.minute
        e = end_t.hour * 60 + end_t.minute
        return (s <= minute < e) if s <= e else (minute >= s or minute < e)

    for minute in range(24 * 60):
        hits = sum(1 for st, en, _m in SESSION_SLIPPAGE_BANDS if _in(minute, st, en))
        assert hits == 1, f"ET minute {minute} maps to {hits} bands (want exactly 1)"

    assert all(m >= 1.0 for _s, _e, m in SESSION_SLIPPAGE_BANDS)
