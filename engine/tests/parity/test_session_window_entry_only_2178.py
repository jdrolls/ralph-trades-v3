"""#2178 (#1901 D4): in faithful mode a seat's session window is ENTRY-ONLY.

The selection backtest gates entries to the seat session
(``mask_signals_to_entry_session``) but its only forced exit is the 16:59 ET daily
close (``vectorized.session_close_mask``, holiday early closes applied). Live used to
flatten an RTH seat at 15:59 ET (``flatten_minutes_before_close`` before its 16:00 end),
so a position open at 15:59 exited at market instead of by TP/SL or the 16:59 close.

The replay drives the production forced-exit decisions — the session-flatten snapshot
(``_snapshot_session_flatten_candidates``) and the FL-10 post-session sweep
(``_post_session_sweep_due``) — so this test is red on the pre-#2178 executor and green
once the window is entry-only.
"""
from __future__ import annotations

import pandas as pd
import pytest

from tests.parity.cases import MR_1M, Case, replay, week_bars


def _fmt(diffs):
    return f"{len(diffs)} differences; first 8:\n" + "\n".join(diffs[:8])


@pytest.mark.asyncio
async def test_D4_rth_window_is_entry_only_hold_to_1659(monkeypatch):
    case = Case("D4", "mr", "NQ.v.0", MR_1M, week_bars(), warmup_bars=900)  # NULL session → RTH
    bt, result, diffs = await replay(case, monkeypatch)
    held = [t for t in bt if t.exit_bar is not None
            and pd.Timestamp(t.exit_bar).tz_localize("UTC").tz_convert("America/New_York").hour == 16]
    assert held, "fixture must hold a backtest position past the 16:00 ET window end"
    # No live entry outside the window: entries stay gated to 09:30-16:00 ET.
    for t in result.trades:
        et = pd.Timestamp(t.entry_bar).tz_localize("UTC").tz_convert("America/New_York")
        assert (et.hour, et.minute) >= (9, 30) and et.hour < 16, t
    assert diffs == [], _fmt(diffs)
