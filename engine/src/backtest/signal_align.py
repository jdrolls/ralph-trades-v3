"""Signal-frame alignment for 1m backtests."""

from __future__ import annotations

from typing import Any

import structlog

from src.config import get_settings

log = structlog.get_logger()


def align_signals_to_1m(
    signals: Any,
    index_1m: Any,
    base_timeframe: str | None = None,
    htf_fix: bool | None = None,
):
    """Reindex a base_tf signal frame onto the 1m index and report the correct entry offset.

    Returns ``(aligned_signals, entry_offset_bars)``. ``entry_offset_bars`` is
    zero only when a coarser signal frame was actually reindexed, its declared
    base timeframe is not 1m, and the HTF entry-index fix is enabled. Otherwise
    it is one, preserving native-1m next-bar-open semantics.
    """
    if htf_fix is None:
        htf_fix = get_settings().htf_entry_index_fix

    reindexed = len(signals) != len(index_1m)
    aligned = signals.reindex(index_1m, fill_value=False) if reindexed else signals

    assert len(aligned) == len(index_1m), (
        "signal/1m index length mismatch after alignment: "
        f"{len(aligned)} != {len(index_1m)}"
    )

    apply_fix = reindexed and base_timeframe not in (None, "1m") and bool(htf_fix)
    entry_offset_bars = 0 if apply_fix else 1
    if apply_fix:
        log.info(
            "htf_entry_index_fix_applied",
            base_timeframe=base_timeframe,
            signal_bars=len(signals),
            backtest_bars=len(index_1m),
            entry_offset_bars=entry_offset_bars,
        )

    return aligned, entry_offset_bars
