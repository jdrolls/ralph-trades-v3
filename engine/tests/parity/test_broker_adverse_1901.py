"""#1901 GAP-2: adverse BROKER-STATE paths through the real executor.

These replays run with ``real_reconcile=True``: entries are booked by the REAL
``_check_fills_crosstrade`` → ``_preflight_ct_entry_booking`` →
``_create_position`` chain, the unconfirmed-entry gate is the REAL
``_quarantine_unconfirmed_entry`` / ``_clear_orphan_state`` against the durable
seat row, and the REAL ``_reconcile_positions`` runs on its 300 s cadence. Only
the NT-feed / broker seams are fake (``FakeNinjaTrader`` positions + native
executions; see ``harness._install_real_reconcile_seams``).

Principle under test (#1901 item 4): genuine broker rejection, stale/missing data
or unresolved order state must remain VISIBLE TECHNICAL failures with the
existing scoped containment and open-position reconciliation — never silently
counted as strategy losses or valid matches. ``harness.split_diffs`` attributes a
diff to a technical fault only inside the window production held the seat for
that fault; everything else must still match the backtest.
"""
from __future__ import annotations

import logging
import math

import pandas as pd
import pytest

from tests.parity import harness as H
from tests.parity.cases import MR_1M, NY_EXT, Case, replay, replay_live, two_day_bars

ONE_MIN = pd.Timedelta(minutes=1)


def _mr_case(df=None, **kw) -> Case:
    return Case("mr", "mr", "NQ.v.0", MR_1M, df if df is not None else two_day_bars(), warmup_bars=900,
                session_start=NY_EXT[0], session_end=NY_EXT[1], **kw)


def _places(result, since=None, until=None):
    return [o for o in result.orders if o.command == "place"
            and (since is None or o.sent_at >= since) and (until is None or o.sent_at <= until)]


@pytest.mark.asyncio
async def test_real_reconciler_reproduces_the_healthy_replay(monkeypatch):
    """Control: the real entry booker changes nothing on a healthy tape."""
    bt, result, diffs, live = await replay_live(_mr_case(), monkeypatch, real_reconcile=True)
    assert live.store.unexpected == [], live.store.unexpected[:3]
    assert diffs == [], diffs[:10]
    assert len(result.trades) >= 5
    # Every trip was booked by the real reconciler from native evidence, once.
    assert len(result.recorder.booked_receipts) == len(result.trades)
    assert result.technical == []
    # The pre-send unconfirmed-entry gate was claimed and released for every entry.
    assert live.store.orphan_quarantined_at is None or result.trades[-1].exit_reason == "OPEN"


# ---------------------------------------------------------------------------
# 1. Late acknowledgement
# ---------------------------------------------------------------------------


async def _late_ack(monkeypatch, caplog, delay):
    bt0, _r, _d = await replay(_mr_case(), monkeypatch)
    victim = bt0[2]
    decision = victim.entry_bar - ONE_MIN
    seen = {}

    async def _hook(live, label):
        if label == decision:
            live.broker.ack_delay_next = delay
        seen[label] = (live.store.orphan_quarantined_at, len(live.ex._pending_orders),
                       live.strategy.current_position)

    caplog.set_level(logging.INFO, logger="src.live.executor")
    bt, result, diffs, live = await replay_live(_mr_case(), monkeypatch, on_step=_hook, real_reconcile=True)
    assert live.store.unexpected == [], live.store.unexpected[:3]
    return victim, decision, seen, bt, result, diffs, live


@pytest.mark.asyncio
async def test_late_ack_holds_the_seat_without_a_duplicate_and_is_reconciled_when_it_lands(monkeypatch, caplog):
    victim, decision, seen, _bt, result, diffs, _live = await _late_ack(monkeypatch, caplog, 3)
    late = next(t for t in result.trades if t.technical == "late_ack")
    assert late.entry_bar == victim.entry_bar + 3 * ONE_MIN
    # No duplicate entry while the first webhook was unacknowledged.
    assert len(_places(result, since=decision, until=late.exit_bar)) == 1
    # Production holds the seat: the pre-send unconfirmed-entry quarantine is
    # durable and the pending receipt is retained until fill evidence exists.
    held = [lbl for lbl in seen if victim.entry_bar <= lbl < late.entry_bar]
    assert held and all(seen[lbl][0] is not None and seen[lbl][1] == 1 for lbl in held)
    assert {o.blocked for lbl, o in result.ticks if victim.entry_bar <= lbl < late.entry_bar} == {"orphan_quarantined"}
    # The 60 s timeout ran the exact-evidence recovery, found nothing, kept the gate.
    assert "nt_entry_only_recovery_unresolved" in caplog.text
    # When the fill lands the REAL booker books it from native evidence and the
    # quarantine it served is released (seat flat-gate takes over).
    after = seen[late.entry_bar + ONE_MIN]
    assert after[0] is None and after[1] == 0 and after[2] != 0
    assert "ct_entry_fill_detected" in caplog.text
    # Technical, not a strategy match or a strategy diff.
    strategy_diffs, technical_diffs = H.split_diffs(diffs, result)
    assert strategy_diffs == [], strategy_diffs[:6]
    assert f"MISSING_LIVE entry_bar={victim.entry_bar}" in technical_diffs[0]
    assert any(d.startswith(f"EXTRA_LIVE entry_bar={late.entry_bar}") for d in technical_diffs)


@pytest.mark.asyncio
async def test_ack_that_never_lands_quarantines_the_seat_as_a_technical_failure(monkeypatch, caplog):
    victim, decision, _seen, _bt, result, diffs, live = await _late_ack(monkeypatch, caplog, math.inf)
    assert len(_places(result, since=decision)) == 1, "no resend / duplicate entry"
    assert live.store.orphan_quarantined_at is not None and len(live.ex._pending_orders) == 1
    in_session_after = [o.blocked for lbl, o in result.ticks if lbl >= victim.entry_bar and o.blocked != "session"]
    assert in_session_after and set(in_session_after) == {"orphan_quarantined"}
    assert not [t for t in result.trades if t.entry_bar >= victim.entry_bar], "no trip may be counted"
    # Session end: the unresolved receipt stays pending + quarantined and is paged.
    assert "post_session_pending_entry_unresolved" in caplog.text
    assert any(p["kw"].get("alert_class") == "entry_identity_unresolved" for p in result.recorder.pages)
    assert [e["kind"] for e in result.technical] == ["unresolved_entry"]
    strategy_diffs, technical_diffs = H.split_diffs(diffs, result)
    assert strategy_diffs == [], strategy_diffs[:6]
    assert technical_diffs and all(d.startswith("MISSING_LIVE") for d in technical_diffs)


# ---------------------------------------------------------------------------
# 3. Restart while an entry is unresolved
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_restart_with_unresolved_entry_keeps_the_durable_gate_and_never_duplicates(monkeypatch, caplog):
    bt0, _r, _d = await replay(_mr_case(), monkeypatch)
    victim = bt0[2]
    decision = victim.entry_bar - ONE_MIN
    restart_at = victim.entry_bar + ONE_MIN       # webhook accepted, no fill yet
    seen = {}

    async def _hook(live, label):
        if label == decision:
            live.broker.ack_delay_next = 4        # the fill lands AFTER the restart
        seen[label] = (live.store.orphan_quarantined_at, len(live.ex._pending_orders))

    caplog.set_level(logging.INFO, logger="src.live.executor")
    _bt, result, diffs, live = await replay_live(_mr_case(), monkeypatch, on_step=_hook,
                                                 restart_after_fills=[restart_at], real_reconcile=True)
    assert live.store.unexpected == [], live.store.unexpected[:3]
    assert getattr(live, "restarts", 0) == 1
    assert [e["kind"] for e in result.technical][:1] == ["restart_with_unresolved_entry"]
    # Hydration restores the durable unconfirmed-entry gate; the in-memory
    # receipt is gone (production does not rebuild _pending_orders).
    assert "orphan_quarantine_restored" in caplog.text
    assert seen[restart_at + ONE_MIN][0] is not None and seen[restart_at + ONE_MIN][1] == 0
    # No new entry ever: not before the fill, not after it (seat stays held).
    assert len(_places(result, since=decision)) == 1
    assert not [t for t in result.trades if t.entry_bar >= victim.entry_bar]
    # The late fill reaches an executor with no receipt: reconcile sees an
    # unledgered broker position on a quarantined seat, pages and sends nothing.
    assert "reconcile_orphan_flatten_suppressed_unresolved_quarantine" in caplog.text
    assert any(p["kind"] == "reconcile_mismatch" for p in result.recorder.pages)
    assert [o for o in result.orders if o.command != "place"] == [], "no automatic close"
    # NT's own brackets close it: visible as technical, never a strategy trade.
    assert any(e["kind"] == "unbooked_broker_exit" for e in result.technical)
    strategy_diffs, _technical_diffs = H.split_diffs(diffs, result)
    assert strategy_diffs == [], strategy_diffs[:6]
