"""#1901 part A: adverse-path regressions through the differential replay harness.

Healthy execution must match the declared backtest model; genuine broker
rejections / partial fills must surface as TECHNICAL state (visible in the diff
and the broker/recorder evidence), never be counted as matched strategy trades.

Documented gaps (not faked here):
  * Late acknowledgements and sibling (TP/SL OCO) fills arrive through the NT
    ``nt_order_events``/``nt_executions`` feeds and ``_check_fills_crosstrade``;
    the harness books fills directly, so ack latency and sibling-leg races
    cannot be modeled honestly without those feeds.
  * Copy-trade follower mismatch is owned by #1617 and is not replayed.
  * The restart-with-unresolved-entry case (webhook sent, no fill evidence) is
    the #2134 quarantine path; ``LiveReplay.restart`` refuses to model it.
"""
from __future__ import annotations

import logging

import pandas as pd
import pytest

from tests.parity import harness as H
from tests.parity.cases import (
    DONCHIAN_5M, MR_1M, NY_EXT, Case, replay, replay_live, signal_bars, two_day_bars,
)

ONE_MIN = pd.Timedelta(minutes=1)


def _mr_case(df=None, **kw) -> Case:
    return Case("mr", "mr", "NQ.v.0", MR_1M, df if df is not None else two_day_bars(), warmup_bars=900,
                session_start=NY_EXT[0], session_end=NY_EXT[1], **kw)


@pytest.mark.asyncio
async def test_losing_streak_then_recovery_keeps_trading_the_frozen_strategy(monkeypatch):
    bt, result, diffs = await replay(_mr_case(), monkeypatch)
    assert diffs == [], diffs[:10]
    streaks, run = [], 0
    for i, t in enumerate(bt):
        run = run + 1 if t.exit_reason == "SL" else 0
        if run >= 3 and i + 1 < len(bt):
            streaks.append(bt[i + 1].entry_bar)
    assert streaks, "fixture must contain >=3 consecutive stop-outs followed by a further signal"
    live_entries = {t.entry_bar for t in result.trades}
    assert all(e in live_entries for e in streaks)
    assert min(p for p in [result.strategy.daily_pnl, result.strategy.total_pnl]) < 0 or result.strategy.total_pnl != 0
    blocked = {o.blocked for _, o in result.ticks if o.blocked}
    assert blocked <= {"session"}, f"live-only suppression after losses: {blocked}"


@pytest.mark.asyncio
async def test_dst_transition_week(monkeypatch):
    """US DST ends 2026-11-01: the 07:00 ET session open moves from 11:00 to 12:00 UTC."""
    df = H.synthetic_bars("2026-10-29 10:00", "2026-11-03 21:00", seed=23, start_price=20000.0,
                          tick_size=0.25, vol_ticks=6, quiet_et=(6, 7),
                          regimes=[("2026-10-29 10:00", 0.8, 1.0), ("2026-10-30 14:00", -0.8, 1.0),
                                   ("2026-11-02 12:00", 0.0, 1.0), ("2026-11-03 12:00", 1.0, 1.0)])
    bt, result, diffs = await replay(_mr_case(df), monkeypatch)
    assert diffs == [], diffs[:10]
    first = {}
    for t in result.trades:
        first.setdefault(t.entry_bar.date(), t.entry_bar)
    edt, est = pd.Timestamp("2026-10-30").date(), pd.Timestamp("2026-11-02").date()
    assert edt in first and est in first, sorted(first)
    for day, ts in first.items():
        et = ts.tz_localize("UTC").tz_convert("America/New_York")
        assert et.hour * 60 + et.minute >= 7 * 60 + 1, (day, et)
    # No session-blocked tick ever produced an order on either side of the change.
    in_session = [lbl for lbl, o in result.ticks if o.signal and o.blocked]
    assert in_session == []


@pytest.mark.asyncio
async def test_same_bar_sl_and_tp_resolve_stop_first_like_the_backtest(monkeypatch):
    base = two_day_bars()
    bt0, _r, _d = await replay(_mr_case(base), monkeypatch)
    target = bt0[3]
    o = float(base.loc[target.entry_bar, "Open"])
    t = 0.25
    df = H.synthetic_bars("2026-10-05 12:00", "2026-10-07 23:30", seed=11, start_price=20000.0, tick_size=t,
                          vol_ticks=6, quiet_et=(6, 7),
                          regimes=[("2026-10-05 12:00", 0, 1.0), ("2026-10-06 14:00", 1.2, 1.0),
                                   ("2026-10-06 18:00", -1.2, 1.2), ("2026-10-07 15:00", 0, 0.8)],
                          overrides={str(target.entry_bar): (o, o + 84 * t, o - 64 * t, o)})
    bt, result, diffs = await replay(_mr_case(df), monkeypatch)
    assert diffs == [], diffs[:10]
    b = next(x for x in bt if x.entry_bar == target.entry_bar)
    l = next(x for x in result.trades if x.entry_bar == target.entry_bar)
    assert (b.exit_reason, b.exit_bar) == (l.exit_reason, l.exit_bar) == ("SL", target.entry_bar)


@pytest.mark.asyncio
async def test_gap_through_stop_fills_at_gapped_open(monkeypatch):
    base = two_day_bars()
    bt0, _r, _d = await replay(_mr_case(base), monkeypatch)
    target = next(x for x in bt0 if x.exit_bar is not None and x.exit_bar > x.entry_bar + 2 * ONE_MIN)
    t, sgn = 0.25, (1 if target.side == "Long" else -1)
    stop = target.entry_price - sgn * 60 * t
    gap_open = stop - sgn * 12 * t
    gap_bar = target.entry_bar + ONE_MIN
    df = H.synthetic_bars("2026-10-05 12:00", "2026-10-07 23:30", seed=11, start_price=20000.0, tick_size=t,
                          vol_ticks=6, quiet_et=(6, 7),
                          regimes=[("2026-10-05 12:00", 0, 1.0), ("2026-10-06 14:00", 1.2, 1.0),
                                   ("2026-10-06 18:00", -1.2, 1.2), ("2026-10-07 15:00", 0, 0.8)],
                          overrides={str(gap_bar): (gap_open, max(gap_open, gap_open + sgn * 2 * t),
                                                    min(gap_open, gap_open + sgn * 2 * t), gap_open)})
    bt, result, diffs = await replay(_mr_case(df), monkeypatch)
    assert diffs == [], diffs[:10]
    l = next(x for x in result.trades if x.entry_bar == target.entry_bar)
    assert (l.exit_reason, l.exit_bar, l.exit_price) == ("SL", gap_bar, gap_open)


@pytest.mark.asyncio
async def test_restart_on_the_exit_bar_does_not_reenter_it(monkeypatch, caplog):
    """#2173 restart-safety: the fresh process hydrates the exit from live_positions."""
    base = two_day_bars()
    sigs = signal_bars(base, "mr", MR_1M)
    bt0, _r, _d = await replay(_mr_case(base), monkeypatch)
    exits = [t.exit_bar for t in bt0 if t.exit_bar in sigs and t.exit_reason in ("SL", "TP")]
    assert exits, "fixture must have an exit bar that also carries a signal"
    caplog.set_level(logging.INFO, logger="src.live.executor")
    bt, result, diffs, live = await replay_live(_mr_case(base), monkeypatch, restart_after_fills=exits[:3])
    assert getattr(live, "restarts", 0) == len(exits[:3])
    assert diffs == [], diffs[:10]
    assert "signal_exit_bar_skip" in caplog.text


@pytest.mark.asyncio
async def test_restart_hydration_failure_fails_open_and_is_logged(monkeypatch, caplog):
    """Documented choice: a failed ledger read never blocks entries; it is logged."""
    base = two_day_bars()
    sigs = signal_bars(base, "mr", MR_1M)
    bt0, _r, _d = await replay(_mr_case(base), monkeypatch)
    exit_bar = next(t.exit_bar for t in bt0 if t.exit_bar in sigs and t.exit_reason in ("SL", "TP"))
    caplog.set_level(logging.WARNING, logger="src.live.executor")

    def _fail(live):
        live.store.hydration_error = RuntimeError("statement timeout")

    _bt, result, diffs, _live = await replay_live(_mr_case(base), monkeypatch, configure=_fail,
                                                  restart_after_fills=[exit_bar])
    assert "last_exit_hydration_failed" in caplog.text
    # Fail-open: the restarted process may take the exit bar's own signal (the
    # residual risk named in _hydrate_last_exits) — and it is visible in the diff.
    reentered = [t for t in result.trades if t.signal_bar == exit_bar]
    assert reentered and any("EXTRA_LIVE" in d for d in diffs)


@pytest.mark.asyncio
async def test_restart_mid_position_keeps_brackets_and_strategy(monkeypatch):
    base = two_day_bars()
    bt0, _r, _d = await replay(_mr_case(base), monkeypatch)
    holds = [t.entry_bar + ONE_MIN for t in bt0 if t.exit_bar is not None and t.exit_bar > t.entry_bar + 3 * ONE_MIN]
    bt, result, diffs, live = await replay_live(_mr_case(base), monkeypatch, restart_after_fills=holds[:3])
    assert getattr(live, "restarts", 0) == 3
    assert diffs == [], diffs[:10]


@pytest.mark.asyncio
async def test_duplicate_bar_delivery_does_not_double_enter(monkeypatch):
    def _dup(live):
        live.feed.duplicate_last = 1

    bt, result, diffs, _live = await replay_live(_mr_case(), monkeypatch, configure=_dup)
    assert diffs == [], diffs[:10]
    assert len(result.orders) == len(result.trades) + sum(1 for o in result.orders if o.command == "flatten")


@pytest.mark.asyncio
async def test_broker_rejection_is_technical_state_not_a_matched_trade(monkeypatch):
    bt0, _r, _d = await replay(_mr_case(), monkeypatch)
    victim = bt0[2]
    decision = victim.entry_bar - ONE_MIN

    async def _reject(live, label):
        if label == decision:
            live.broker.reject_next = "Order rejected by risk manager"

    bt, result, diffs, live = await replay_live(_mr_case(), monkeypatch, on_step=_reject)
    assert f"MISSING_LIVE entry_bar={victim.entry_bar}" in diffs[0]
    assert any(e["kind"] == "rejected" for e in result.broker_events)
    assert any(o["status"] == "Rejected" for o in result.recorder.orders)
    # The rejected entry is a technical failure, not a strategy loss or match. The
    # seat, being flat where the backtest was positioned, may take other signals
    # in the meantime, but the replay must re-converge with the frozen strategy:
    # no difference on the following session day.
    next_day = (victim.entry_bar + pd.Timedelta(days=1)).normalize()
    late = [d for d in diffs if pd.Timestamp(" ".join(d.split("entry_bar=")[1].split(" ")[:2])) >= next_day]
    assert late == [], late[:5]


@pytest.mark.asyncio
async def test_partial_fill_is_reported_as_quantity_difference(monkeypatch):
    case = Case("don", "donchian", "MNQ.v.0", DONCHIAN_5M, two_day_bars(), warmup_bars=900, contract_size=2,
                expected_qty=2, expected_contract_prefix="MNQ", session_start=NY_EXT[0], session_end=NY_EXT[1])
    bt0, _r, _d = await replay(case, monkeypatch)
    victim = bt0[1]

    async def _partial(live, label):
        if label == victim.entry_bar - ONE_MIN:
            live.broker.partial_fill_next = 1

    _bt, result, diffs, _live = await replay_live(case, monkeypatch, on_step=_partial)
    assert diffs == [f"MISMATCH entry_bar={victim.entry_bar} quantity: backtest=2 live=1"], diffs
    assert any(e["kind"] == "partial_fill" for e in result.broker_events)
