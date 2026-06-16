"""Tests for the per-firm news-calendar registry generalization (#599)."""
from __future__ import annotations

import sys
from pathlib import Path

ENGINE_ROOT = Path(__file__).resolve().parents[1]
if str(ENGINE_ROOT) not in sys.path:
    sys.path.insert(0, str(ENGINE_ROOT))

sys.modules.pop("src.core.firm_news_calendar", None)

from src.core.firm_news_calendar import (  # noqa: E402
    all_windows_for,
    get_active_window,
    news_enforced_firms,
)


def test_bulenox_active_window_unchanged_at_known_macro_event() -> None:
    event_time = all_windows_for("bulenox")[0].event_time_utc
    window = get_active_window("bulenox", event_time)
    assert window is not None
    assert window.event_time_utc == event_time


def test_unregistered_firm_has_no_window_at_same_instant() -> None:
    event_time = all_windows_for("bulenox")[0].event_time_utc
    assert get_active_window("apex", event_time) is None
    assert all_windows_for("apex") == []


def test_news_enforced_firms_only_bulenox_today() -> None:
    assert news_enforced_firms() == ("bulenox",)


def test_macro_windows_nonempty_and_sorted_by_event_time() -> None:
    windows = all_windows_for("bulenox")
    event_times = [window.event_time_utc for window in windows]
    assert len(windows) > 0
    assert event_times == sorted(event_times)
