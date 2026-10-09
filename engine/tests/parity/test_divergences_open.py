"""#1901 part A — OPEN live-vs-backtest divergences found by the differential replay.

Every test here is a STRICT parity assertion that FAILS today. They are not xfailed
and nothing in the executor was changed for them; they are reported for routing.
``scripts/run_parity_suite.sh`` deselects the ``divergence_open`` marker explicitly
and prints these names, so the default suite stays green only by naming what it
excludes. Remove the marker from a test when its fix lands.

Run them directly:
    cd engine && PYTHONPYCACHEPREFIX=/tmp/parity <venv>/bin/python -m pytest -q \\
        tests/parity/test_divergences_open.py -m divergence_open

D3  #1854 signal-bar SL-overlap → entry WITHOUT brackets + market-flatten on fill.
    _send_order_now measures the overlap on the SIGNAL bar's range relative to the
    signal close; the backtest enters at the next open and only exits if the ENTRY
    bar (or a later bar) reaches entry±SL. Live closes the position immediately.
D4  RTH session flatten at 15:59 ET (flatten_minutes_before_close=1 before the seat's
    16:00 end). The selection backtest gates entries to the seat session
    (mask_signals_to_entry_session) but only force-exits at 16:59 ET, so positions
    open at 15:59 ET exit differently (FLATTEN vs later TP/SL/SESSION_CLOSE).
D5  entry_timing_mode='next_bar_open' dispatches after the NEXT 1m bar is final, so the
    fill lands one bar after the backtest's opens[i+1]. Dormant: no enabled seat uses
    this mode (prod query 2026-10-09).
D6  Session-open catch-up. Before the window opens can_enter() is False so
    generate_signal never runs and the watermark stays put; on the first in-session
    tick the widened lookback (≤30 bars, ≤30 min) enters a signal formed BEFORE the
    session. The backtest masks that signal (entry bar outside the session).
D7  #750 marketable-limit A/B entry (``RALPH_CROSSTRADE_LIMIT_FORMAT_SEATS`` /
    ``RALPH_CROSSTRADE_ORDER_FORMAT=limit``): the webhook carries
    ``order_type=limit`` + ``limit_price`` (signal close ± buffer) where the
    declared fill model assumes a MARKET entry at the next open. Dormant unless
    configured; see test_broker_adverse_1901.py for the detection proof.
D8  OCO over-fill observed as a net reversal is adopted as the seat's position
    ("trusting NinjaTrader") with the ledger row unchanged and no quarantine.
"""
from __future__ import annotations

import pytest

from tests.parity import harness as H
from tests.parity.cases import DONCHIAN_5M, MR_1M, NY_EXT, Case, replay, week_bars

pytestmark = pytest.mark.divergence_open


def _fmt(diffs):
    return f"{len(diffs)} differences; first 8:\n" + "\n".join(diffs[:8])


@pytest.mark.asyncio
async def test_D3_sl_overlap_flatten_on_fill(monkeypatch):
    params = dict(MR_1M, sl_ticks=20, tp_ticks=40)
    case = Case("D3", "mr", "NQ.v.0", params, week_bars(), warmup_bars=900,
                session_start=NY_EXT[0], session_end=NY_EXT[1])
    _bt, result, diffs = await replay(case, monkeypatch)
    overlap = [e for e in result.broker_events if e["kind"] == "sl_overlap_flatten"]
    assert overlap, "fixture must exercise the #1854 overlap path"
    assert diffs == [], _fmt(diffs)


@pytest.mark.asyncio
async def test_D4_rth_flatten_1559_not_in_backtest(monkeypatch):
    case = Case("D4", "mr", "NQ.v.0", MR_1M, week_bars(), warmup_bars=900)  # NULL session → RTH
    _bt, result, diffs = await replay(case, monkeypatch)
    assert any(t.exit_reason == "FLATTEN" for t in result.trades), "fixture must hold through 15:59 ET"
    assert diffs == [], _fmt(diffs)


@pytest.mark.asyncio
async def test_D5_next_bar_open_fills_one_bar_late(monkeypatch):
    case = Case("D5", "mr", "NQ.v.0", MR_1M, week_bars(), warmup_bars=900, entry_timing_mode="next_bar_open",
                session_start=NY_EXT[0], session_end=NY_EXT[1])
    _bt, _result, diffs = await replay(case, monkeypatch)
    assert diffs == [], _fmt(diffs)


@pytest.mark.asyncio
async def test_D6_session_open_catch_up_of_pre_session_signal(monkeypatch):
    df = H.synthetic_bars(
        "2026-10-05 12:00", "2026-10-09 20:00", seed=11, start_price=20000.0, tick_size=0.25, vol_ticks=6,
        regimes=[("2026-10-05 12:00", 0, 1.0), ("2026-10-06 14:00", 1.2, 1.0), ("2026-10-06 18:00", -1.2, 1.2),
                 ("2026-10-07 15:00", 0, 0.8), ("2026-10-08 14:00", 1.0, 1.0), ("2026-10-09 14:00", -1.0, 1.0)],
    )  # no flat pre-session tape
    case = Case("D6", "donchian", "MNQ.v.0", DONCHIAN_5M, df, warmup_bars=900,
                expected_contract_prefix="MNQ")  # RTH
    _bt, result, diffs = await replay(case, monkeypatch)
    open_entries = [t for t in result.trades if t.signal_bar is not None
                    and t.entry_bar.tz_localize("UTC").tz_convert("America/New_York").strftime("%H:%M") == "09:30"
                    and t.signal_bar < t.entry_bar - __import__("pandas").Timedelta(minutes=10)]
    assert open_entries, "fixture must contain a pre-session signal caught up at the open"
    assert diffs == [], _fmt(diffs)


@pytest.mark.asyncio
async def test_D8_oco_over_fill_reversal_adopted_without_containment(monkeypatch, caplog):
    """D8 (#1901 GAP-2): both OCO bracket legs fill before the next poll, so the
    executor only sees the net REVERSED broker position. ``_check_fills_crosstrade``
    matches the open position by instrument only (still_open), and the periodic
    ``_reconcile_positions`` takes the ``db != 0 and nt != 0`` branch:
    ``reconcile_position_mismatch — trusting NinjaTrader`` sets
    ``current_position`` to the reversed quantity. The open ``live_positions`` row
    still carries the original side/basis, and the seat is NOT quarantined, so an
    unresolved broker state becomes the strategy's position of record (the
    eventual close is booked through ``_close_position`` against that row).
    Invariant asserted: after reconciliation the runtime position must agree with
    the open ledger row, or the seat must be held by quarantine.
    """
    from tests.parity.test_broker_adverse_1901 import _before_session_close, _oco

    _target, _bt, result, _diffs, live = await _oco(monkeypatch, caplog, "observed_reversed",
                                                    end_label=_before_session_close)
    open_rows = [p for p in live.store.positions.values() if p.closed_at is None]
    assert len(open_rows) == 1
    runtime, ledger = int(result.strategy.current_position), int(open_rows[0].quantity)
    contained = live.store.orphan_quarantined_at is not None
    assert runtime == ledger or contained, (
        f"runtime current_position={runtime} contradicts open ledger quantity={ledger} "
        f"and the seat is not quarantined (broker net={live.broker.position and live.broker.position.side})"
    )


@pytest.mark.asyncio
async def test_D7_marketable_limit_entry_differs_from_declared_market_entry(monkeypatch):
    params = dict(MR_1M)
    case = Case("D7", "mr", "NQ.v.0", params, week_bars(), warmup_bars=900,
                session_start=NY_EXT[0], session_end=NY_EXT[1],
                settings_env={"RALPH_CROSSTRADE_LIMIT_FORMAT_SEATS": "1901"})
    _bt, result, diffs = await replay(case, monkeypatch)
    assert {o.order_type for o in result.orders if o.command == "place"} == {"limit"}
    assert diffs == [], _fmt(diffs)
