"""Attach bar/session clocks to verified vectorized equity paths.

The vectorized backtester deliberately stores compressed equity values.  This
adapter reconstructs their bar ownership from the original bar index and the
trade entry/exit indices; it never recalculates P&L or changes the simulator.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence

import numpy as np
import pandas as pd

from src.core.pa_lifecycle import TradePath
from src.utils.trading_calendar import trading_session_ordinals

try:
    # The canonical runtime type lives beside the evaluator.  Keep the local
    # fallback so this standalone artifact remains testable before that type is
    # cherry-picked into an older checkout.
    from src.core.evaluation_quality import TimedTradePath as _TimedTradePath
except ImportError:  # pragma: no cover - compatibility with pre-contract trees
    _TimedTradePath = None


@dataclass(frozen=True)
class TimedTradePath:
    """A TradePath plus the session owning each compressed path point."""

    trade_path: TradePath
    entry_session_day: int
    point_session_days: tuple[int, ...]
    closed: bool = True


def _utc(value: Any) -> pd.Timestamp:
    value = pd.to_datetime(value, utc=True, errors="coerce")
    if pd.isna(value):
        raise ValueError("trade timestamps must be valid UTC timestamps")
    return value


def build_timed_paths(
    trades: pd.DataFrame,
    bar_index: Sequence[Any],
    calendar: str,
    verified_values: np.ndarray,
    offsets: np.ndarray,
    costs: np.ndarray,
) -> tuple[TimedTradePath, ...]:
    """Reconstruct exact path-point session ownership from a verified replay.

    ``verified_values`` and ``offsets`` must come directly from
    ``_equity_paths_for_simulation``.  Each non-final bar contributes four
    points.  The final bar contributes 2/3 points for TP/SL, 4 for a session
    close, and 8 for DATA_END (the normal final-bar path plus the explicit
    data-end liquidation path).  Any mismatch is rejected rather than guessed.
    """
    required = {"EntryTime", "ExitTime", "ExitReason", "Profit", "MAE"}
    if not isinstance(trades, pd.DataFrame) or not required.issubset(trades.columns):
        raise ValueError("trades missing timed-path columns")
    idx = pd.DatetimeIndex(bar_index)
    if idx.tz is None:
        idx = idx.tz_localize("UTC")
    else:
        idx = idx.tz_convert("UTC")
    if idx.hasnans or not idx.is_unique or not idx.is_monotonic_increasing:
        raise ValueError("bar_index must be unique, ordered, and timestamped")
    lookup = {stamp: pos for pos, stamp in enumerate(idx)}
    sessions = np.asarray(trading_session_ordinals(idx, calendar_id=calendar), dtype=np.int64)
    values = np.asarray(verified_values, dtype=np.float64)
    off = np.asarray(offsets)
    fee = np.asarray(costs, dtype=np.float64)
    if off.ndim != 1 or len(off) != len(trades) + 1 or off[0] != 0:
        raise ValueError("path offsets are not row aligned")
    if np.any(off[1:] < off[:-1]) or off[-1] != len(values):
        raise ValueError("path offsets do not cover verified values")
    if fee.ndim != 1 or len(fee) != len(trades):
        raise ValueError("transaction costs are not row aligned")

    result: list[TimedTradePath] = []
    for row_number, (_, row) in enumerate(trades.reset_index(drop=True).iterrows()):
        entry = _utc(row["EntryTime"])
        exit_ = _utc(row["ExitTime"])
        try:
            entry_pos, exit_pos = lookup[entry], lookup[exit_]
        except KeyError as exc:
            raise ValueError("trade timestamps must map exactly to bar_index") from exc
        if exit_pos < entry_pos:
            raise ValueError("trade exits before entry")

        point_count = int(off[row_number + 1] - off[row_number])
        bars = exit_pos - entry_pos + 1
        reason = str(row["ExitReason"])
        raw_count = int(off[row_number + 1] - off[row_number])
        if reason == "DATA_END":
            # The kernel emits the ordinary final bar (4 points), then an
            # additional synthetic liquidation path (4 points).  Preserve the
            # observed path while marking the terminal result unrealized.
            final_points = 4
            if raw_count != 4 * bars + 4:
                raise ValueError("DATA_END path length cannot be mapped to bars")
        elif reason in {"TP", "SL"}:
            final_points = point_count - 4 * (bars - 1)
            if final_points not in (2, 3):
                raise ValueError("TP/SL path length cannot be mapped to bars")
        elif reason == "SESSION_CLOSE":
            final_points = 4
        else:
            raise ValueError(f"unsupported exit reason: {reason}")
        expected = 4 * (bars - 1) + final_points
        point_count = expected if reason == "DATA_END" else raw_count
        if reason != "DATA_END" and raw_count != expected:
            raise ValueError("equity path length does not match trade clock")

        point_days: list[int] = []
        for pos in range(entry_pos, exit_pos):
            point_days.extend([int(sessions[pos])] * 4)
        point_days.extend([int(sessions[exit_pos])] * final_points)
        if len(point_days) != point_count:
            raise AssertionError("internal timed-path length mismatch")
        raw_path = values[off[row_number]:off[row_number + 1]]
        path_values = raw_path[:-4] if reason == "DATA_END" else raw_path
        terminal = float(raw_path[-1]) if reason == "DATA_END" else float(row["Profit"])
        path = TradePath(
            session_day=int(sessions[exit_pos]),
            terminal_profit=terminal,
            path_points=tuple(float(x) for x in path_values),
            transaction_cost=float(fee[row_number]),
        )
        timed_type = _TimedTradePath or TimedTradePath
        kwargs = {
            "trade_path": path,
            "entry_session_day": int(sessions[entry_pos]),
            "point_session_days": tuple(point_days),
        }
        if reason == "DATA_END":
            kwargs["closed"] = False
        try:
            result.append(timed_type(**kwargs))
        except TypeError:
            # Compatibility with the local pre-contract fallback.
            result.append(TimedTradePath(**kwargs))
    return tuple(result)
