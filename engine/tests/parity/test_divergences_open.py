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
D7  #750 marketable-limit A/B entry (``RALPH_CROSSTRADE_LIMIT_FORMAT_SEATS`` /
    ``RALPH_CROSSTRADE_ORDER_FORMAT=limit``): the webhook carries
    ``order_type=limit`` + ``limit_price`` (signal close ± buffer) where the
    declared fill model assumes a MARKET entry at the next open. Dormant unless
    configured; see test_broker_adverse_1901.py for the detection proof.
(D8, OCO over-fill observed as a net reversal, was fixed by #2186 and now runs as
a normal parity test in test_broker_adverse_1901.py.)
(D6, session-open catch-up of a pre-session signal, was fixed by #2180 and now runs as
a normal parity test in test_session_open_catch_up_2180.py.)
"""
from __future__ import annotations

import pytest

from tests.parity.cases import MR_1M, NY_EXT, Case, replay, week_bars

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
async def test_D7_marketable_limit_entry_differs_from_declared_market_entry(monkeypatch):
    params = dict(MR_1M)
    case = Case("D7", "mr", "NQ.v.0", params, week_bars(), warmup_bars=900,
                session_start=NY_EXT[0], session_end=NY_EXT[1],
                settings_env={"RALPH_CROSSTRADE_LIMIT_FORMAT_SEATS": "1901"})
    _bt, result, diffs = await replay(case, monkeypatch)
    assert {o.order_type for o in result.orders if o.command == "place"} == {"limit"}
    assert diffs == [], _fmt(diffs)
