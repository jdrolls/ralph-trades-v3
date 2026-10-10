"""#2181 F4: a transient dispatch refusal no longer consumes the signal bar.

``execute_signal`` arms the signal-bar dedup mark before ``_send_order_now``.
Before the fix, a transient refusal that provably sent nothing (here: a stale
#2134 dispatcher lease on the decision tick) still left the mark armed, so the
next bar's lookback skipped the signal bar with ``signal_bar_dedup_skip`` and the
backtest's trade was lost for good unless the strategy happened to re-signal on
a later bar.

In faithful mode the executor now restores the prior mark when the dispatch
disposition is an allowlisted ``_TransientEntryRefusal``. The next bar rescans
the signal bar and takes the entry one bar late (still subject to the #837
chased-price gate, the 30-minute max age and the session gates).

What the differential harness reports, honestly: ``diff_trades`` keys trades by
entry bar, so a one-bar-late catch-up is NOT a ``MISMATCH`` — it appears as a
``MISSING_LIVE`` at the backtest entry bar paired with an ``EXTRA_LIVE`` one bar
later whose ``signal_bar`` is the backtest's signal bar. On origin/main the
same replay has no live trade on that signal bar at all (the signal is lost and
the seat stays out of phase for the rest of the session). Victim ``bt0[3]`` is
chosen because the mean-reversion fixture does NOT re-signal on the decision
bar there, so only the re-armed mark can recover it (for several other victims
a fresh next-bar signal masks the defect on both base and branch).
"""
from __future__ import annotations

import logging

import pandas as pd
import pytest

from tests.parity.cases import replay, replay_live
from tests.parity.test_adverse_paths import _mr_case

ONE_MIN = pd.Timedelta(minutes=1)


@pytest.mark.asyncio
async def test_transient_lease_refusal_is_caught_up_on_the_next_bar(monkeypatch, caplog):
    bt0, _r, clean = await replay(_mr_case(), monkeypatch)
    assert clean == [], clean[:5]
    victim = bt0[3]
    signal_bar = victim.entry_bar - ONE_MIN
    decision = signal_bar  # the tick whose dispatch the backtest fills at victim.entry_bar
    state = {"armed": False, "calls": 0}

    async def _stale_lease_once(live, label):
        if label != decision or state["armed"]:
            return
        state["armed"] = True
        fresh = live.ex._dispatcher_lease_fresh

        def _lease():
            state["calls"] += 1
            return False if state["calls"] == 1 else fresh()

        live.ex._dispatcher_lease_fresh = _lease

    caplog.set_level(logging.INFO, logger="src.live.executor")
    _bt, result, diffs, _live = await replay_live(_mr_case(), monkeypatch, on_step=_stale_lease_once)

    assert state["calls"] >= 2, "the stale lease must refuse exactly one real dispatch"
    assert "ct_entry_dispatch_blocked_dispatcher_lease" in caplog.text

    # The refused signal bar is traded on the catch-up bar (one bar late).
    caught_up = [t for t in result.trades if t.signal_bar == signal_bar]
    assert len(caught_up) == 1, [(t.entry_bar, t.signal_bar) for t in result.trades][:10]
    late = caught_up[0]
    assert late.entry_bar == victim.entry_bar + ONE_MIN
    assert late.side == victim.side
    assert f"signal_bar_dedup_rearmed: strategy_id=1901 bar_time={signal_bar}" in caplog.text
    assert "reason=dispatcher_lease_stale" in caplog.text

    # Harness view: MISSING_LIVE at the backtest bar + EXTRA_LIVE one bar later.
    assert any(d.startswith(f"MISSING_LIVE entry_bar={victim.entry_bar}") for d in diffs), diffs[:6]
    assert any(
        d.startswith(f"EXTRA_LIVE entry_bar={late.entry_bar}") and f"signal_bar={signal_bar}" in d
        for d in diffs
    ), diffs[:6]

    # The replay re-converges with the frozen strategy by the next session day.
    next_day = (victim.entry_bar + pd.Timedelta(days=1)).normalize()
    late_diffs = [d for d in diffs
                  if pd.Timestamp(" ".join(d.split("entry_bar=")[1].split(" ")[:2])) >= next_day]
    assert late_diffs == [], late_diffs[:5]
