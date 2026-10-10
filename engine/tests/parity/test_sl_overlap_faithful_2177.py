"""#2177 (#1901 D3): a signal-bar SL overlap no longer strips the bracket and
flattens on fill in backtest-faithful mode; the trade is held under the
backtest's declared fill model.

``_send_order_now`` measures the overlap on the SIGNAL bar's range relative to
the signal close. The backtest enters at the next open with the stop at
``fill ± sl_ticks`` and only exits if the ENTRY bar (or a later bar) reaches that
stop, so the overlap has no backtest counterpart. Before #2177 live sent these
entries without brackets and closed them at the fill (``sl_overlap_flatten``):
10 trade differences on this fixture. The replay runs with the production
``RALPH_LIVE_BACKTEST_FAITHFUL=true``.
"""
from __future__ import annotations

import logging

import pytest

from tests.parity.cases import MR_1M, NY_EXT, Case, replay, week_bars


def _fmt(diffs):
    return f"{len(diffs)} differences; first 8:\n" + "\n".join(diffs[:8])


@pytest.mark.asyncio
async def test_D3_sl_overlap_entries_keep_bracket_and_match_backtest(monkeypatch, caplog):
    params = dict(MR_1M, sl_ticks=20, tp_ticks=40)
    case = Case("D3", "mr", "NQ.v.0", params, week_bars(), warmup_bars=900,
                session_start=NY_EXT[0], session_end=NY_EXT[1])
    with caplog.at_level(logging.INFO, logger="src.live.executor"):
        _bt, result, diffs = await replay(case, monkeypatch)
    assert diffs == [], _fmt(diffs)
    kept = [r for r in caplog.records if "sl_bar_overlap_bracket_kept" in r.getMessage()]
    assert kept, "fixture must exercise a signal-bar SL overlap"
    assert not [e for e in result.broker_events if e["kind"] == "sl_overlap_flatten"]
    assert "sl_bar_overlap_flatten_planned" not in caplog.text
    places = [o for o in result.orders if o.command == "place"]
    assert places and all(o.sl_ticks == 20 and o.tp_ticks == 40 for o in places), (
        "every entry, overlap or not, carries the designed bracket")
