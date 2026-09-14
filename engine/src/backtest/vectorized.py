"""
Vectorized Backtester for Ralph Trades V3.

A lightweight, high-performance backtest engine using NumPy/Pandas.
Optimized for speed in the discovery loop.

V3.6 UPDATE: Added mandatory 4:59 PM ET session close per Apex Trader Funding rules.
All trades MUST be closed by 4:59 PM ET - no overnight holds permitted.

V3.6.1 FIX: Properly converts UTC timestamps to Eastern Time for session close checks.
Data is stored in UTC, so we must convert before comparing to ET session close times.

V3.9 UPDATE: Major performance optimizations:
- Numba JIT compilation of core backtest loop (10-50x speedup)
- Signal pre-filtering to skip bars with no signals (5-10x fewer iterations)
- Combined: ~50-100x speedup on backtest loop
"""

import os

import pandas as pd
import numpy as np
import structlog
from typing import Dict, Any, Tuple, Optional
import pytz
from numba import njit
import time

from src.utils.trading_calendar import (
    APEX_HOLIDAY_EARLY_CLOSES,
    APEX_SESSION_CLOSE_HOUR,
    APEX_SESSION_CLOSE_MINUTE,
    TRADING_SESSION_REOPEN_HOUR,
    trading_session_dates,
)
from src.backtest.prepared_inputs import prepare_backtest_arrays
from src.backtest.execution_profile import (
    execution_assumptions,
    resolve_execution_assumptions,
)

log = structlog.get_logger()

# Eastern timezone for session close checks
EASTERN_TZ = pytz.timezone("America/New_York")

# Apex Trader Funding session close time
# All trades must be closed by 4:59 PM ET
SESSION_CLOSE_HOUR = APEX_SESSION_CLOSE_HOUR  # 4 PM
SESSION_CLOSE_MINUTE = APEX_SESSION_CLOSE_MINUTE  # :59
# CME Globex reopen — the futures trading day runs 18:00 ET -> 17:00 ET the next day.
# A bar at 18:00 ET is the START of the next trading day, not "after today's close".
SESSION_REOPEN_HOUR = TRADING_SESSION_REOPEN_HOUR  # 6 PM ET


def _env_trading_day_entries() -> bool:
    """Process-wide default for the trading-day entry model (issue #1388).

    OFF by default: the calendar-day entry block is what every stored winner metric,
    every execution_verify counterfactual, and the whole FT bench were computed under.
    Flipping it is a gated migration, not a code default.
    """
    return os.getenv("RALPH_TRADING_DAY_ENTRIES", "").strip().lower() in {
        "1", "true", "yes", "on",
    }


# Holiday early close times (hour, minute) - ET
# These are CME early closes where markets close before 4:59 PM
# Backward-compatible export for callers that import the old table from this
# module. The shared source of truth lives in utils.trading_calendar.
HOLIDAY_EARLY_CLOSES = APEX_HOLIDAY_EARLY_CLOSES


def get_session_close_time(bar_date: str) -> Tuple[int, int]:
    """
    Get the session close time for a given date.

    Args:
        bar_date: Date string in YYYY-MM-DD format

    Returns:
        Tuple of (hour, minute) for session close in ET
    """
    if bar_date in HOLIDAY_EARLY_CLOSES:
        return HOLIDAY_EARLY_CLOSES[bar_date]
    return (SESSION_CLOSE_HOUR, SESSION_CLOSE_MINUTE)


def session_close_mask(data: "pd.DataFrame") -> np.ndarray:
    """Bars at/after the Apex 16:59-ET daily session close (holiday early closes applied).

    SINGLE SOURCE OF TRUTH: `VectorizedBacktester.run()` gates ENTRIES on this mask
    (a signal on a masked bar can never open a position), and edge_validate's zero-trade
    diagnostic reads it to EXPLAIN a zero-trade backtest (#1366). Extracted so the two
    cannot drift — a duplicated re-derivation would silently mis-explain the defer.
    """
    # V3.9: Use pre-computed session close flags if available (from DataLoader)
    # This avoids the expensive TZ conversion at backtest time
    if "is_session_close" in data.columns:
        is_session_close_arr = data["is_session_close"].values.astype(np.bool_)
    else:
        # Fallback: compute session close flags (legacy path)
        # V3.8.2: Pre-compute session close flags VECTORIZED
        times = data.index.values
        times_idx = pd.DatetimeIndex(times)
        if times_idx.tzinfo is None:
            times_et = times_idx.tz_localize("UTC").tz_convert(EASTERN_TZ)
        else:
            times_et = times_idx.tz_convert(EASTERN_TZ)

        hours = times_et.hour.values
        minutes = times_et.minute.values
        # #538: integer YYYYMMDD day-codes instead of per-row strftime. The
        # strftime fallback costs ~260s on a 1.2M-row tz-aware index under
        # pandas 3.0 (year/month/day are C-level accessors → ~2000x faster,
        # byte-identical). Only used to match the HOLIDAY_EARLY_CLOSES keys.
        date_codes = (
            times_et.year.values * 10000
            + times_et.month.values * 100
            + times_et.day.values
        )

        is_session_close_arr = (hours > SESSION_CLOSE_HOUR) | (
            (hours == SESSION_CLOSE_HOUR) & (minutes >= SESSION_CLOSE_MINUTE)
        )

        for date_str, (close_h, close_m) in HOLIDAY_EARLY_CLOSES.items():
            mask = date_codes == int(date_str.replace("-", ""))
            if mask.any():
                is_session_close_arr[mask] = (hours[mask] > close_h) | (
                    (hours[mask] == close_h) & (minutes[mask] >= close_m)
                )

        is_session_close_arr = is_session_close_arr.astype(np.bool_)
    return is_session_close_arr


def _utc_datetime_index(times) -> pd.DatetimeIndex:
    """Normalize mappable timestamps to the backtest's UTC timestamp contract."""
    try:
        index = pd.DatetimeIndex(times)
    except (TypeError, ValueError) as error:
        raise ValueError("backtest timestamps must be datetime-coercible") from error
    if index.hasnans:
        raise ValueError("backtest timestamps must not contain NaT")
    if index.tz is None:
        return index.tz_localize("UTC")
    return index.tz_convert("UTC")


def apex_session_dates(times) -> pd.DatetimeIndex:
    """Return shared CME session IDs for backtest output and entry accounting."""
    return trading_session_dates(times)


def _eastern_hour_and_weekday(data: "pd.DataFrame") -> Tuple[np.ndarray, np.ndarray]:
    """ET hour-of-day and weekday per bar. Needed to locate the 18:00 ET Globex reopen.

    NOTE: neither can be derived from the cached `is_session_close` column — that column
    is a boolean with the clock fields already collapsed out — so the trading-day model
    pays one tz_convert per backtest. It is only paid when the model is ON.
    """
    times_idx = pd.DatetimeIndex(data.index.values)
    if times_idx.tzinfo is None:
        times_et = times_idx.tz_localize("UTC").tz_convert(EASTERN_TZ)
    else:
        times_et = times_idx.tz_convert(EASTERN_TZ)
    return times_et.hour.values, times_et.weekday.values


def session_masks(
    data: "pd.DataFrame", trading_day_entries: bool = False
) -> Tuple[np.ndarray, np.ndarray]:
    """Return `(force_exit_arr, entry_block_arr)` for a bar frame (issue #1388).

    `trading_day_entries=False` (default) reproduces the legacy calendar-day model
    byte-for-byte: BOTH arrays are `session_close_mask(data)`, so the numba kernel and the
    legacy loop behave exactly as they did before this split existed.

    `trading_day_entries=True` narrows BOTH arms to the window
    `[session_close_time, 18:00) ET`:

      * entry-block — 16:59-17:59 ET rejected (close + CME maintenance halt);
        18:00-23:59 ET admitted, because that is the Globex reopen and therefore the
        start of the NEXT trading day, not the tail of this one.
      * force-exit — must narrow with it. Leaving the exit arm on the wide
        calendar-day mask would force-exit every newly-permitted 18:00+ entry on its own
        next bar. Narrowed, a position open at 16:58 ET still exits at 16:59 ET, and a
        position opened 19:00 ET Monday is force-exited at 16:59 ET Tuesday — which is
        exactly the Apex "flat by 4:59 PM ET" rule, enforced by the exit arm alone.

    WEEKEND GUARD: 18:00 ET is only a reopen Sunday through Thursday. CME closes Friday
    17:00 ET and does not reopen until Sunday 18:00 ET, so a Friday-evening or Saturday
    bar is NOT the start of a trading day — admitting one would open a position that
    cannot be managed and would be held across the weekend, which the Apex rule forbids.
    Real CME data carries no such bars, so this guard is inert today; it exists because
    a resampled/forward-filled or synthetic frame can manufacture them, and the failure
    mode is a weekend-held position rather than a visible error.

    The two arrays are equal by construction today; they are returned separately because
    they encode two different rules that may diverge later.
    """
    close_arr = session_close_mask(data)
    if not trading_day_entries:
        return close_arr, close_arr
    hours_et, weekday_et = _eastern_hour_and_weekday(data)
    # Monday=0 ... Friday=4, Saturday=5. Friday evening and Saturday are not reopens.
    is_reopen = (
        (hours_et >= SESSION_REOPEN_HOUR) & (weekday_et != 4) & (weekday_et != 5)
    )
    window = close_arr & ~is_reopen
    window = window.astype(np.bool_)
    return window, window


# ==============================================================================
# V3.9: Numba JIT-compiled backtest core
# ==============================================================================

# Exit reason constants for Numba (can't use strings in @njit)
EXIT_NONE = 0
EXIT_TP = 1
EXIT_SL = 2
EXIT_SESSION_CLOSE = 3
EXIT_DATA_END = 4
# Conservative fallback when an open-time entry has no completed bar yet.
# This preserves the existing volatility-normalization fallback without
# consulting the entry bar's as-yet unknown high/low (#1680).
ENTRY_VOLATILITY_FALLBACK = 0.001


@njit(cache=True)
def run_backtest_equity_path_numba(
    opens: np.ndarray,
    highs: np.ndarray,
    lows: np.ndarray,
    closes: np.ndarray,
    entry_long: np.ndarray,
    entry_short: np.ndarray,
    is_session_close_arr: np.ndarray,
    entry_block_arr: np.ndarray,
    volatility: np.ndarray,
    signal_indices: np.ndarray,
    tp_dist: float,
    sl_dist: float,
    point_value: float,
    fee: float,
    eta: float,
    eta_mult: np.ndarray,
    conservative_tp_fill: bool,
    realistic_fill: bool = False,
    entry_offset_bars: int = 1,
) -> Tuple[
    np.ndarray,  # entry_indices
    np.ndarray,  # exit_indices
    np.ndarray,  # directions (1=Long, -1=Short)
    np.ndarray,  # entry_prices
    np.ndarray,  # exit_prices
    np.ndarray,  # exit_reasons (0=None, 1=TP, 2=SL, 3=SESSION_CLOSE, 4=DATA_END)
    np.ndarray,  # profits
    np.ndarray,  # maes
    int,  # num_trades
    np.ndarray,
    np.ndarray,
    np.ndarray,
]:
    """
    Numba JIT-compiled backtest loop with signal pre-filtering.

    V3.9: Combines two optimizations:
    1. Numba JIT: Compiles to native machine code (~10-50x speedup)
    2. Signal pre-filtering: Only checks bars with signals when flat (~5-10x fewer iterations)

    Args:
        opens, highs, lows, closes: OHLC price arrays
        entry_long, entry_short: Boolean signal arrays
        is_session_close_arr: Bars on which an open position is force-flattened
        entry_block_arr: Bars on which no new position may open
        volatility: Pre-computed volatility for slippage
        signal_indices: Pre-filtered indices where signals exist (optimization!)
        tp_dist, sl_dist: Take profit / stop loss in price terms
        point_value, fee, eta: Instrument config
        eta_mult: Per-bar eta multiplier. All-ones preserves prior slippage exactly.
        conservative_tp_fill: When True, a touched resting limit requires
            trade-through by the modeled impact (or an open already beyond the
            limit) before filling. A fill remains at the limit price, never an
            impossible worse price. When False, a touch fills at the limit.
        entry_offset_bars: Number of 1m bars after a signal-bar label at which
            to enter. Native 1m signals use 1 because their bar must close first;
            right-edge-labelled HTF signals use 0 because their label is already
            the completed bucket's first knowable instant.
        realistic_fill: When True, model STOP-LOSS gap-through — if a bar OPENS
            already beyond the resting stop (a true gap: overnight/session
            reopen or a fast bar), the fill is anchored to that gapped open
            (the worse price), not to the stop. Long fills at
            min(stop, open)*(1 - impact); short at max(stop, open)*(1 + impact).
            When False (default for every existing caller) the SL always fills
            at stop*(1 ∓ impact), byte-identical to prior behavior. Issue #834
            (H8): losses were tail-truncated because the fill was anchored to
            the stop even when the bar traded far beyond it, overstating Apex
            trailing-DD survival. TP realism is governed separately by
            ``conservative_tp_fill``. Round-trip fee normalization is independent
            of both switches in ``VectorizedBacktester.__init__``.

    Returns:
        Tuple of result arrays and trade count
    """
    n = len(opens)
    max_trades = 50000  # Pre-allocate for efficiency (V3.9: increased from 10k)

    # Result arrays (pre-allocated)
    entry_indices = np.zeros(max_trades, dtype=np.int64)
    exit_indices = np.zeros(max_trades, dtype=np.int64)
    directions = np.zeros(max_trades, dtype=np.int64)
    entry_prices = np.zeros(max_trades, dtype=np.float64)
    exit_prices = np.zeros(max_trades, dtype=np.float64)
    exit_reasons = np.zeros(max_trades, dtype=np.int64)
    profits = np.zeros(max_trades, dtype=np.float64)
    maes = np.zeros(max_trades, dtype=np.float64)
    path_values = np.zeros(max(1, n * 4), dtype=np.float64)
    path_offsets = np.zeros(max_trades + 1, dtype=np.int64)
    path_ambiguous = np.zeros(max_trades, dtype=np.bool_)

    # State
    position = 0  # 1=Long, -1=Short, 0=Flat
    entry_price = 0.0
    entry_idx = 0
    max_mae = 0.0
    path_count = 0
    trade_path_start = 0
    trade_count = 0

    # Signal pre-filtering: track which signal we're looking at
    signal_ptr = 0
    num_signals = len(signal_indices)

    i = 0
    while i < n - 1:
        is_session_close = is_session_close_arr[i]
        is_entry_blocked = entry_block_arr[i]

        if position == 0:
            # FLAT: Use signal pre-filtering to skip bars without signals
            # Jump to next signal bar if we're behind
            if signal_ptr < num_signals:
                next_signal_idx = signal_indices[signal_ptr]

                # If next signal is ahead and no session close in between, jump
                if next_signal_idx > i:
                    # Check if we can safely skip (no session close concerns when flat)
                    # Just jump to the signal bar
                    i = next_signal_idx
                    continue

                # We're at or past a signal bar
                if i == next_signal_idx:
                    signal_ptr += 1  # Move to next signal for future

            # Skip entry signals during the entry-block window.
            if is_entry_blocked:
                i += 1
                continue

            # A delayed signal at the end of the frame has no executable bar.
            # This is normally unreachable with offset=1 because the loop stops
            # at n-1, but remains required when callers select another offset.
            next_entry_idx = i + entry_offset_bars
            if next_entry_idx < 0 or next_entry_idx >= n:
                i += 1
                continue

            # Check for entry
            if entry_long[i]:
                position = 1
                # Entry slippage is priced at the execution bar's OPEN.  Only
                # the preceding bar is complete at that instant; using
                # volatility[i] would include the execution bar's future H/L
                # (especially visible for HTF offset=0 entries, #1680).
                vol = (volatility[next_entry_idx - 1]
                       if next_entry_idx > 0 else ENTRY_VOLATILITY_FALLBACK)
                impact = eta * eta_mult[i] * vol
                entry_price = opens[next_entry_idx] * (1.0 + impact)
                entry_idx = next_entry_idx
                max_mae = 0.0
                trade_path_start = path_count
                # Resume ON the entry bar, not after it: the entry bar's own
                # high/low must still be tested for TP/SL. With offset=1 this is
                # identical to `i += 1` (next_entry_idx == i + 1); with offset=0
                # `i += 1` would skip the entry bar's exit check entirely and
                # make the backtest optimistic (#1323).
                i = next_entry_idx
                continue
            elif entry_short[i]:
                position = -1
                # See the long-entry branch above: open-time slippage must be
                # based on the last completed bar, never the execution bar.
                vol = (volatility[next_entry_idx - 1]
                       if next_entry_idx > 0 else ENTRY_VOLATILITY_FALLBACK)
                impact = eta * eta_mult[i] * vol
                entry_price = opens[next_entry_idx] * (1.0 - impact)
                entry_idx = next_entry_idx
                max_mae = 0.0
                trade_path_start = path_count
                i = next_entry_idx
                continue
            else:
                i += 1
                continue

        # IN POSITION: Check for exit on every bar (can't skip)
        current_high = highs[i]
        current_low = lows[i]
        current_close = closes[i]

        exit_price = 0.0
        exit_reason = EXIT_NONE
        bar_adverse = 0.0
        exit_at_open = False
        ambiguous_exit = False
        tp_filled = False

        if position == 1:
            stop_price = entry_price - sl_dist
            target_price = entry_price + tp_dist
            if current_low <= stop_price:
                exit_at_open = opens[i] <= stop_price
                ambiguous_exit = (
                    not exit_at_open
                    and current_high >= target_price
                )
                vol = volatility[i]
                impact = eta * eta_mult[i] * vol
                if realistic_fill and opens[i] < stop_price:
                    fill_ref = opens[i]
                else:
                    fill_ref = stop_price
                exit_price = fill_ref * (1.0 - impact)
                exit_reason = EXIT_SL
                bar_adverse = max(0.0, entry_price - fill_ref)
            else:
                vol = volatility[i]
                impact = eta * eta_mult[i] * vol
                tp_filled = current_high >= target_price and (
                    not conservative_tp_fill
                    or opens[i] >= target_price
                    or current_high >= target_price * (1.0 + impact)
                )
            if exit_reason == EXIT_NONE and tp_filled:
                exit_at_open = opens[i] >= target_price
                # A resting sell-limit cannot fill below its limit. The stress
                # model changes fill/no-fill via trade-through, never the price.
                exit_price = target_price
                exit_reason = EXIT_TP
                if not exit_at_open:
                    bar_adverse = max(0.0, entry_price - current_low)
            elif exit_reason == EXIT_NONE:
                bar_adverse = max(0.0, entry_price - current_low)
                if is_session_close:
                    vol = volatility[i]
                    impact = eta * eta_mult[i] * vol
                    exit_price = current_close * (1.0 - impact)
                    exit_reason = EXIT_SESSION_CLOSE
        else:
            stop_price = entry_price + sl_dist
            target_price = entry_price - tp_dist
            if current_high >= stop_price:
                exit_at_open = opens[i] >= stop_price
                ambiguous_exit = (
                    not exit_at_open
                    and current_low <= target_price
                )
                vol = volatility[i]
                impact = eta * eta_mult[i] * vol
                if realistic_fill and opens[i] > stop_price:
                    fill_ref = opens[i]
                else:
                    fill_ref = stop_price
                exit_price = fill_ref * (1.0 + impact)
                exit_reason = EXIT_SL
                bar_adverse = max(0.0, fill_ref - entry_price)
            else:
                vol = volatility[i]
                impact = eta * eta_mult[i] * vol
                tp_filled = current_low <= target_price and (
                    not conservative_tp_fill
                    or opens[i] <= target_price
                    or current_low <= target_price * (1.0 - impact)
                )
            if exit_reason == EXIT_NONE and tp_filled:
                exit_at_open = opens[i] <= target_price
                # A resting buy-limit cannot fill above its limit.
                exit_price = target_price
                exit_reason = EXIT_TP
                if not exit_at_open:
                    bar_adverse = max(0.0, current_high - entry_price)
            elif exit_reason == EXIT_NONE:
                bar_adverse = max(0.0, current_high - entry_price)
                if is_session_close:
                    vol = volatility[i]
                    impact = eta * eta_mult[i] * vol
                    exit_price = current_close * (1.0 + impact)
                    exit_reason = EXIT_SESSION_CLOSE

        if bar_adverse > max_mae:
            max_mae = bar_adverse

        if position == 1:
            open_pnl = (opens[i] - entry_price) * point_value - fee
            favorable_pnl = (current_high - entry_price) * point_value - fee
            adverse_pnl = (current_low - entry_price) * point_value - fee
            close_pnl = (current_close - entry_price) * point_value - fee
        else:
            open_pnl = (entry_price - opens[i]) * point_value - fee
            favorable_pnl = (entry_price - current_low) * point_value - fee
            adverse_pnl = (entry_price - current_high) * point_value - fee
            close_pnl = (entry_price - current_close) * point_value - fee

        path_values[path_count] = open_pnl
        path_count += 1
        if exit_reason == EXIT_SL:
            if not exit_at_open and not ambiguous_exit:
                path_values[path_count] = favorable_pnl
                path_count += 1
        elif exit_reason == EXIT_TP:
            if not exit_at_open:
                path_values[path_count] = adverse_pnl
                path_count += 1
        else:
            path_values[path_count] = favorable_pnl
            path_values[path_count + 1] = adverse_pnl
            path_count += 2

        if exit_reason != EXIT_NONE:
            if position == 1:
                pnl_points = exit_price - entry_price
            else:
                pnl_points = entry_price - exit_price
            pnl_dollar = (pnl_points * point_value) - fee
            path_values[path_count] = pnl_dollar
            path_count += 1
            if trade_count < max_trades:
                entry_indices[trade_count] = entry_idx
                exit_indices[trade_count] = i
                directions[trade_count] = position
                entry_prices[trade_count] = entry_price
                exit_prices[trade_count] = exit_price
                exit_reasons[trade_count] = exit_reason
                profits[trade_count] = pnl_dollar
                maes[trade_count] = max_mae * point_value
                path_offsets[trade_count] = trade_path_start
                path_offsets[trade_count + 1] = path_count
                path_ambiguous[trade_count] = ambiguous_exit
                trade_count += 1
            position = 0
            entry_price = 0.0
            if trade_count == max_trades:
                break
        else:
            path_values[path_count] = close_pnl
            path_count += 1

        i += 1

    # Handle position still open at end of data
    if position != 0:
        i = n - 1
        current_close = closes[i]
        vol = volatility[i]
        impact = eta * eta_mult[i] * vol

        if position == 1:
            exit_price = current_close * (1.0 - impact)
            pnl_points = exit_price - entry_price
            final_adverse = max(0.0, entry_price - lows[i])
            open_pnl = (opens[i] - entry_price) * point_value - fee
            favorable_pnl = (highs[i] - entry_price) * point_value - fee
            adverse_pnl = (lows[i] - entry_price) * point_value - fee
        else:
            exit_price = current_close * (1.0 + impact)
            pnl_points = entry_price - exit_price
            final_adverse = max(0.0, highs[i] - entry_price)
            open_pnl = (entry_price - opens[i]) * point_value - fee
            favorable_pnl = (entry_price - lows[i]) * point_value - fee
            adverse_pnl = (entry_price - highs[i]) * point_value - fee
        pnl_dollar = (pnl_points * point_value) - fee
        max_mae = max(max_mae, final_adverse)
        path_values[path_count] = open_pnl
        path_values[path_count + 1] = favorable_pnl
        path_values[path_count + 2] = adverse_pnl
        path_values[path_count + 3] = pnl_dollar
        path_count += 4

        if trade_count < max_trades:
            entry_indices[trade_count] = entry_idx
            exit_indices[trade_count] = i
            directions[trade_count] = position
            entry_prices[trade_count] = entry_price
            exit_prices[trade_count] = exit_price
            exit_reasons[trade_count] = EXIT_DATA_END
            profits[trade_count] = pnl_dollar
            maes[trade_count] = max_mae * point_value
            path_offsets[trade_count] = trade_path_start
            path_offsets[trade_count + 1] = path_count
            trade_count += 1

    return (
        entry_indices,
        exit_indices,
        directions,
        entry_prices,
        exit_prices,
        exit_reasons,
        profits,
        maes,
        trade_count,
        path_values[:path_count],
        path_offsets[:trade_count + 1],
        path_ambiguous[:trade_count],
    )


@njit(cache=True)
def run_backtest_numba(
    opens: np.ndarray,
    highs: np.ndarray,
    lows: np.ndarray,
    closes: np.ndarray,
    entry_long: np.ndarray,
    entry_short: np.ndarray,
    is_session_close_arr: np.ndarray,
    entry_block_arr: np.ndarray,
    volatility: np.ndarray,
    signal_indices: np.ndarray,
    tp_dist: float,
    sl_dist: float,
    point_value: float,
    fee: float,
    eta: float,
    eta_mult: np.ndarray,
    conservative_tp_fill: bool,
    realistic_fill: bool = False,
    entry_offset_bars: int = 1,
):
    """Run the stable nine-item compiled backtest ABI."""
    result = run_backtest_equity_path_numba(
        opens, highs, lows, closes, entry_long, entry_short,
        is_session_close_arr, entry_block_arr, volatility, signal_indices,
        tp_dist, sl_dist, point_value, fee, eta, eta_mult,
        conservative_tp_fill, realistic_fill, entry_offset_bars,
    )
    return (
        result[0], result[1], result[2], result[3], result[4], result[5],
        result[6], result[7], result[8],
    )


def build_eta_mult(times, symbol: str = None) -> np.ndarray:
    """Build the per-bar time-of-day slippage eta-multiplier array (#598 sub-task 3, #607).

    Single source of truth for the VECTORIZED (numpy) band assignment. Mirrors the scalar
    ``src.live.session.session_slippage_multiplier`` exactly — same band edges, same wrap-
    aware [start,end) windows, same per-instrument override seam, same last-write-wins on
    overlap — but vectorized over a whole index. ``session.py`` stays stdlib-only (the
    depless Mac test imports it without numpy/pandas), so the numpy build lives HERE and is
    shared by ``VectorizedBacktester.run`` AND the drift-guard test instead of being copied.

    Args:
        times: a pandas DatetimeIndex (or DatetimeIndex-coercible). Naive indexes are read
            as UTC and converted to ET — the production shape (#590); tz-aware indexes are
            converted to ET. Behavior is byte-identical to the prior inline build.
        symbol: instrument symbol; consults ``SESSION_SLIPPAGE_INSTRUMENT_OVERRIDES``
            (empty today → base bands for every symbol). ``None`` → base bands.

    Returns:
        ``np.ndarray`` of float64, one multiplier per bar (1.0 = baseline). Higher = thinner
        session = more adverse slippage.
    """
    from src.live.session import (
        SESSION_SLIPPAGE_BANDS, SESSION_SLIPPAGE_INSTRUMENT_OVERRIDES,
    )

    times_idx = pd.DatetimeIndex(times)
    if times_idx.tzinfo is None:
        times_et = times_idx.tz_localize("UTC").tz_convert(EASTERN_TZ)
    else:
        times_et = times_idx.tz_convert(EASTERN_TZ)
    mod = times_et.hour.values.astype(np.int64) * 60 + times_et.minute.values.astype(np.int64)
    bands = SESSION_SLIPPAGE_INSTRUMENT_OVERRIDES.get(symbol, SESSION_SLIPPAGE_BANDS) if symbol else SESSION_SLIPPAGE_BANDS
    eta_mult = np.ones(len(times_idx), dtype=np.float64)
    for start_t, end_t, mult in bands:
        s = start_t.hour * 60 + start_t.minute
        e = end_t.hour * 60 + end_t.minute
        if s <= e:
            band_mask = (mod >= s) & (mod < e)
        else:  # wrap past midnight
            band_mask = (mod >= s) | (mod < e)
        eta_mult[band_mask] = float(mult)
    return eta_mult.astype(np.float64)


def _time_of_day_assumption_contract(
    symbol: str | None, enabled: bool
) -> dict[str, object]:
    """Return the serializable identity of the applied multiplier table."""
    if not enabled:
        return {"enabled": False, "version": None, "bands": []}

    from src.live.session import (
        SESSION_SLIPPAGE_BANDS,
        SESSION_SLIPPAGE_INSTRUMENT_OVERRIDES,
        SESSION_SLIPPAGE_VERSION,
    )

    base_symbol = symbol.split(".")[0] if symbol else None
    bands = SESSION_SLIPPAGE_INSTRUMENT_OVERRIDES.get(
        base_symbol, SESSION_SLIPPAGE_BANDS
    )
    return {
        "enabled": True,
        "version": f"session-slippage/v{SESSION_SLIPPAGE_VERSION}",
        "instrument": base_symbol,
        "bands": [
            {
                "start": start.isoformat(timespec="minutes"),
                "end": end.isoformat(timespec="minutes"),
                "multiplier": float(multiplier),
            }
            for start, end, multiplier in bands
        ],
    }


def max_adverse_session_gap_ticks(
    data: pd.DataFrame,
    tick_size: float,
    *,
    min_boundary_minutes: float = 20.0,
    boundary_interval_factor: float = 3.0,
) -> Optional[float]:
    """Gate E (#637) producer — worst historical adverse price gap (in TICKS) across
    session boundaries / overnight halts, for the held-overnight deploy kill-test.

    A position held across a session boundary is filled at the GAPPED reopen price, not its
    resting stop. This measures, over the supplied bars, the largest absolute jump between a
    bar's Close and the NEXT bar's Open whenever those bars straddle a real session break
    (overnight halt, weekend, Sunday CME reopen), expressed in ticks. It is DIRECTION-AGNOSTIC
    (``abs`` — a long gaps down, a short gaps up; the kill-test assumes the gap goes against
    the held position), which is the conservative worst case.

    Boundary detection is RESOLUTION-ADAPTIVE so a coarse timeframe cannot mistake every
    normal bar step for a session boundary (Forge HIGH): a boundary is a bar-to-bar delta
    larger than BOTH ``min_boundary_minutes`` (absolute floor, default 20) AND the data's own
    typical (median) bar interval × ``boundary_interval_factor`` (default 3). On 1m bars the
    median is ~1 so the 20-min floor binds (unchanged); on 30m bars the median×3 = 90-min term
    binds so an ordinary 30-min step is NOT a boundary — a continuous coarse frame correctly
    yields no boundary → ``None``.

    Returns the max boundary gap in ticks (a non-negative float; 0.0 only if every detected
    boundary reopened at exactly the prior close). Returns ``None`` — uncomputable, so the
    Gate E predicate fail-closes — when: ``data`` is None/empty, Open/Close columns are
    missing, fewer than 2 bars, ``tick_size`` is non-finite or <= 0, the index is not
    datetime-coercible, NO session boundary is detected, OR ANY detected boundary carries a
    non-finite Open/Close (incomplete gap history must fail-closed, NOT silently drop the
    bad boundary and under-report risk — Forge CRITICAL). Never assume-safe.
    """
    if data is None or tick_size is None:
        return None
    try:
        ts = float(tick_size)
    except (TypeError, ValueError):
        return None
    if not np.isfinite(ts) or ts <= 0.0:
        return None
    if not hasattr(data, "columns") or "Open" not in data.columns or "Close" not in data.columns:
        return None
    if len(data) < 2:
        return None

    # A non-datetime / non-coercible index cannot yield bar intervals -> fail-closed (the
    # docstring's "not datetime-coercible -> None" contract; pd.DatetimeIndex would otherwise
    # raise rather than return None).
    try:
        idx = pd.DatetimeIndex(data.index)
        ns = idx.values.astype("datetime64[ns]").astype("int64")
    except (TypeError, ValueError):
        return None
    # Bar-to-bar deltas in minutes. Force ns resolution explicitly — under pandas 3.0 a
    # DatetimeIndex's native unit can be microseconds, so idx.asi8 is unit-dependent;
    # .astype('datetime64[ns]') normalizes it (tz-aware values are returned as UTC int64,
    # which is fine — deltas are tz-invariant).
    delta_minutes = np.diff(ns) / 6.0e10  # ns -> minutes (1 min = 6e10 ns)
    if delta_minutes.size == 0:
        return None

    # Resolution-adaptive threshold: the larger of the absolute floor and (typical bar
    # interval × factor), so a coarse frame's ordinary steps never read as boundaries.
    positive = delta_minutes[delta_minutes > 0.0]
    if positive.size == 0:
        return None  # degenerate index (no forward progression) -> uncomputable
    typical_interval = float(np.median(positive))
    threshold = max(float(min_boundary_minutes), typical_interval * float(boundary_interval_factor))
    boundary_mask = delta_minutes > threshold
    if not boundary_mask.any():
        # No session boundary in the window -> cannot characterize gap risk -> fail-closed.
        return None

    closes = data["Close"].to_numpy(dtype=np.float64)
    opens = data["Open"].to_numpy(dtype=np.float64)
    # boundary_mask[i] marks the gap between bar i (prev Close) and bar i+1 (next Open).
    prev_close = closes[:-1][boundary_mask]
    next_open = opens[1:][boundary_mask]
    gaps_price = np.abs(next_open - prev_close)
    if gaps_price.size == 0 or not np.all(np.isfinite(gaps_price)):
        # ANY detected boundary with non-finite OHLC = incomplete gap history -> fail-closed.
        # (Dropping the bad boundary and returning the max of the FINITE survivors would
        # under-report the gap risk and could ADMIT a held seat — fail-OPEN, Forge CRITICAL.)
        return None
    return float(np.max(gaps_price) / ts)


class VectorizedBacktester:
    """
    Fast vectorized backtester for strategy discovery.

    V3.6: Enforces Apex Trader Funding session close rules.
    All positions must be closed by 4:59 PM ET (or earlier on holidays).

    V3.9: Numba JIT + signal pre-filtering for 50-100x speedup.
    """

    def __init__(self, instrument_config: Dict[str, Any]):
        """
        Args:
            instrument_config: Dict containing tick_size, point_value, fee
        """
        self.tick_size = instrument_config.get("tick_size", 0.25)
        self.point_value = instrument_config.get("point_value", 20.0)
        self.eta = instrument_config.get(
            "slippage_eta", 0.1
        )  # Volatility impact constant
        # #1900: costs and fills are independently resolved, explicitly
        # versioned contracts.  The Numba kernel receives an already-normalized
        # full round-trip fee and must never normalize it again.
        self.cost_model, self.fill_model = resolve_execution_assumptions(instrument_config)
        self.fee = self.cost_model.round_trip_per_contract
        self.stop_gap_through = self.fill_model.stop_gap_model == "observed_open"
        self.conservative_tp_fill = self.fill_model.tp_limit_model == "trade_through"
        self.tod_slippage = self.fill_model.time_of_day_impact
        self.symbol = instrument_config.get("symbol")
        # Backward-compatible public attribute; it now means only the supported
        # gap-through mechanic and no longer controls fees or sibling levers.
        self.realistic_fill = self.stop_gap_through
        self.execution_assumptions = execution_assumptions(
            self.cost_model,
            self.fill_model,
            tick_size=self.tick_size,
            point_value=self.point_value,
            slippage_eta=self.eta,
            time_of_day_contract=_time_of_day_assumption_contract(
                self.symbol, self.tod_slippage
            ),
        )
        self.equity_path_contract = {
            "ambiguity_policy": self.fill_model.intrabar_order,
            "fill_model_version": self.fill_model.version,
            "fill_model_hash": self.fill_model.identity_hash,
            "execution_assumptions_hash": self.execution_assumptions["identity_hash"],
        }
        # #1388: trading-day entry model. OFF by default -> byte-identical to the
        # calendar-day model every stored winner metric was computed under.
        self.trading_day_entries = bool(
            instrument_config.get("trading_day_entries", _env_trading_day_entries())
        )

        # V3.9: Performance timing (optional debug)
        self._last_timing = {}

    def run(
        self,
        data: pd.DataFrame,
        signals: pd.DataFrame,
        tp_ticks: int,
        sl_ticks: int,
        *,
        entry_offset_bars: int = 1,
    ) -> pd.DataFrame:
        """
        Execute trades based on signals.

        V3.6: Enforces 4:59 PM ET session close per Apex rules.
        V3.9: Uses Numba JIT + signal pre-filtering for major speedup.

        Args:
            data: DataFrame with Open, High, Low, Close (1m bars)
            signals: DataFrame with 'entry_long', 'entry_short', 'exit_long', 'exit_short' (bools)
            tp_ticks: Take Profit in ticks
            sl_ticks: Stop Loss in ticks
            entry_offset_bars: Bars after the signal label at which to enter.
                Defaults to 1 for byte-identical native-1m behavior.

        Returns:
            DataFrame of trades with CloseTime, Profit, MAE, and TransactionCost.
            Profit is net of TransactionCost; MAE is the gross price excursion.
            TransactionCost is the known full round-trip amount deducted from
            each Profit and is required to model cost-adjusted DLL liquidation.
        """
        t_start = time.perf_counter()

        if isinstance(entry_offset_bars, bool) or not isinstance(entry_offset_bars, (int, np.integer)):
            raise TypeError("entry_offset_bars must be an integer")
        if entry_offset_bars < 0:
            raise ValueError("entry_offset_bars must be non-negative")

        prepared = prepare_backtest_arrays(
            data, trading_day_entries=self.trading_day_entries
        )
        time_index = prepared.time_index
        opens = prepared.opens
        highs = prepared.highs
        lows = prepared.lows
        closes = prepared.closes
        times = time_index.values
        volatility = prepared.volatility
        is_session_close_arr = prepared.is_session_close_arr
        entry_block_arr = prepared.entry_block_arr

        entry_long = signals["entry_long"].values.astype(np.bool_)
        entry_short = signals["entry_short"].values.astype(np.bool_)

        # Convert TP/SL to price distance
        tp_dist = float(tp_ticks * self.tick_size)
        sl_dist = float(sl_ticks * self.tick_size)

        t_prep = time.perf_counter()

        # V3.9: Pre-filter signal bars for Numba optimization
        # This reduces iterations by 90-95% when flat (most of the time)
        signal_indices = np.where(entry_long | entry_short)[0].astype(np.int64)

        t_filter = time.perf_counter()

        if not self.tod_slippage:
            eta_mult = np.ones(len(opens), dtype=np.float64)
        else:
            # #607: single source of truth for the vectorized band assignment.
            eta_mult = build_eta_mult(times, self.symbol)

        # V3.9: Call Numba JIT-compiled backtest core
        (
            entry_indices,
            exit_indices,
            directions,
            entry_prices,
            exit_prices,
            exit_reasons,
            profits,
            maes,
            trade_count,
            path_values,
            path_offsets,
            path_ambiguous,
        ) = run_backtest_equity_path_numba(
            opens,
            highs,
            lows,
            closes,
            entry_long,
            entry_short,
            is_session_close_arr,
            entry_block_arr,
            volatility,
            signal_indices,
            tp_dist,
            sl_dist,
            float(self.point_value),
            float(self.fee),
            float(self.eta),
            eta_mult,
            bool(self.conservative_tp_fill),
            bool(self.stop_gap_through),
            int(entry_offset_bars),
        )

        t_numba = time.perf_counter()

        # Convert results to DataFrame
        if trade_count == 0:
            df = pd.DataFrame(
                columns=[
                    "EntryTime",
                    "ExitTime",
                    "Direction",
                    "EntryPrice",
                    "ExitPrice",
                    "ExitReason",
                    "Profit",
                    "MAE",
                    "TransactionCost",
                    "CostModelVersion",
                    "FillModelVersion",
                    "CostModelHash",
                    "CostModelInstrument",
                    "CostModelContractQuantity",
                    "FillModelHash",
                    "ExecutionAssumptionsHash",
                    "SourceContractQuantity",
                    "ContractQuantity",
                    "ContractQuantityUnit",
                    "EquityPath",
                    "EquityPathVersion",
                    "EquityPathAmbiguous",
                    "EquityPathAmbiguityPolicy",
                    "SessionDate",
                    "Duration",
                    "CloseTime",
                ]
            )
        else:
            # Map exit reasons back to strings
            reason_map = {
                EXIT_TP: "TP",
                EXIT_SL: "SL",
                EXIT_SESSION_CLOSE: "SESSION_CLOSE",
                EXIT_DATA_END: "DATA_END",
            }

            session_dates = apex_session_dates(time_index)
            trades_data = {
                "EntryTime": [
                    time_index[idx] for idx in entry_indices[:trade_count]
                ],
                "ExitTime": [
                    time_index[idx] for idx in exit_indices[:trade_count]
                ],
                "Direction": [
                    "Long" if d == 1 else "Short" for d in directions[:trade_count]
                ],
                "EntryPrice": entry_prices[:trade_count],
                "ExitPrice": exit_prices[:trade_count],
                "ExitReason": [
                    reason_map.get(r, "UNKNOWN") for r in exit_reasons[:trade_count]
                ],
                "Profit": profits[:trade_count],
                "MAE": maes[:trade_count],
                "TransactionCost": np.full(trade_count, float(self.fee)),
                "CostModelVersion": np.full(trade_count, self.cost_model.version, dtype=object),
                "FillModelVersion": np.full(trade_count, self.fill_model.version, dtype=object),
                "CostModelHash": np.full(trade_count, self.cost_model.identity_hash, dtype=object),
                "CostModelInstrument": np.full(
                    trade_count, self.cost_model.instrument, dtype=object
                ),
                "CostModelContractQuantity": np.ones(trade_count, dtype=np.float64),
                "FillModelHash": np.full(trade_count, self.fill_model.identity_hash, dtype=object),
                "ExecutionAssumptionsHash": np.full(
                    trade_count, self.execution_assumptions["identity_hash"], dtype=object
                ),
                "SourceContractQuantity": np.ones(trade_count, dtype=np.float64),
                "ContractQuantity": np.ones(trade_count, dtype=np.float64),
                "ContractQuantityUnit": np.full(
                    trade_count, "mini_contract_equivalent", dtype=object
                ),
                "EquityPath": [
                    path_values[path_offsets[trade_index]:path_offsets[trade_index + 1]].copy()
                    for trade_index in range(trade_count)
                ],
                # v2 makes the already-declared stop-first dual-touch policy
                # self-describing at the per-trade path boundary.  The source
                # bar remains marked ambiguous; the selected conservative
                # ordering is not.
                "EquityPathVersion": np.full(trade_count, 2, dtype=np.int64),
                "EquityPathAmbiguous": path_ambiguous,
                "EquityPathAmbiguityPolicy": np.full(
                    trade_count, self.fill_model.intrabar_order, dtype=object
                ),
                "SessionDate": [
                    session_dates[idx] for idx in exit_indices[:trade_count]
                ],
                "Duration": exit_indices[:trade_count] - entry_indices[:trade_count],
            }

            df = pd.DataFrame(trades_data)
            df["CloseTime"] = df["ExitTime"]  # Apex compatibility

        t_df = time.perf_counter()

        # Store timing for diagnostics
        self._last_timing = {
            "prep_ms": (t_prep - t_start) * 1000,
            "filter_ms": (t_filter - t_prep) * 1000,
            "numba_ms": (t_numba - t_filter) * 1000,
            "df_ms": (t_df - t_numba) * 1000,
            "total_ms": (t_df - t_start) * 1000,
            "bars": len(data),
            "signals": len(signal_indices),
            "trades": trade_count,
        }

        return df


def _legacy_equity_paths(
    data: pd.DataFrame,
    trades: pd.DataFrame,
    point_value: float,
    fee: float,
    tp_dist: float,
    sl_dist: float,
) -> list[np.ndarray]:
    """Build conservative, exit-truncated paths matching the compiled contract."""
    time_index = _utc_datetime_index(data.index)
    index_positions = {timestamp: position for position, timestamp in enumerate(time_index)}
    paths = []
    for _, trade in trades.iterrows():
        entry_time = _utc_datetime_index([trade["EntryTime"]])[0]
        exit_time = _utc_datetime_index([trade["ExitTime"]])[0]
        try:
            entry_index = index_positions[entry_time]
            exit_index = index_positions[exit_time]
        except KeyError as error:
            raise ValueError("trade timestamps must map to backtest bars") from error
        entry_price = float(trade["EntryPrice"])
        is_long = trade["Direction"] == "Long"
        path = []
        for bar_index in range(entry_index, exit_index + 1):
            row = data.iloc[bar_index]
            if is_long:
                open_pnl = (float(row["Open"]) - entry_price) * point_value - fee
                favorable_pnl = (float(row["High"]) - entry_price) * point_value - fee
                adverse_pnl = (float(row["Low"]) - entry_price) * point_value - fee
                close_pnl = (float(row["Close"]) - entry_price) * point_value - fee
            else:
                open_pnl = (entry_price - float(row["Open"])) * point_value - fee
                favorable_pnl = (entry_price - float(row["Low"])) * point_value - fee
                adverse_pnl = (entry_price - float(row["High"])) * point_value - fee
                close_pnl = (entry_price - float(row["Close"])) * point_value - fee
            if bar_index != exit_index:
                path.extend((open_pnl, favorable_pnl, adverse_pnl, close_pnl))
            elif trade["ExitReason"] == "SL":
                stop_price = entry_price - sl_dist if is_long else entry_price + sl_dist
                exit_at_open = (
                    float(row["Open"]) <= stop_price if is_long
                    else float(row["Open"]) >= stop_price
                )
                if exit_at_open or bool(trade.get("EquityPathAmbiguous", False)):
                    path.extend((open_pnl, float(trade["Profit"])))
                else:
                    path.extend((open_pnl, favorable_pnl, float(trade["Profit"])))
            elif trade["ExitReason"] == "TP":
                target_price = entry_price + tp_dist if is_long else entry_price - tp_dist
                exit_at_open = (
                    float(row["Open"]) >= target_price if is_long
                    else float(row["Open"]) <= target_price
                )
                if exit_at_open:
                    path.extend((open_pnl, float(trade["Profit"])))
                else:
                    path.extend((open_pnl, adverse_pnl, float(trade["Profit"])))
            else:
                path.extend((open_pnl, favorable_pnl, adverse_pnl, float(trade["Profit"])))
        paths.append(np.asarray(path, dtype=np.float64))
    return paths


# ==============================================================================
# Legacy Python fallback (for debugging/comparison)
# ==============================================================================


class VectorizedBacktesterLegacy:
    """
    Original Python-only backtester (V3.8.2).
    Kept for debugging and comparison purposes.
    """

    def __init__(self, instrument_config: Dict[str, Any]):
        self.tick_size = instrument_config.get("tick_size", 0.25)
        self.point_value = instrument_config.get("point_value", 20.0)
        self.eta = instrument_config.get("slippage_eta", 0.1)
        self.cost_model, self.fill_model = resolve_execution_assumptions(instrument_config)
        self.fee = self.cost_model.round_trip_per_contract
        self.stop_gap_through = self.fill_model.stop_gap_model == "observed_open"
        self.realistic_fill = self.stop_gap_through
        self.conservative_tp_fill = self.fill_model.tp_limit_model == "trade_through"
        self.tod_slippage = self.fill_model.time_of_day_impact
        self.symbol = instrument_config.get("symbol")
        if self.tod_slippage:
            raise ValueError(
                "VectorizedBacktesterLegacy does not support time_of_day_impact; "
                "use the primary backend or a compatible fill profile"
            )
        self.execution_assumptions = execution_assumptions(
            self.cost_model,
            self.fill_model,
            tick_size=self.tick_size,
            point_value=self.point_value,
            slippage_eta=self.eta,
            time_of_day_contract=_time_of_day_assumption_contract(
                self.symbol, self.tod_slippage
            ),
        )
        self.equity_path_contract = {
            "ambiguity_policy": self.fill_model.intrabar_order,
            "fill_model_version": self.fill_model.version,
            "fill_model_hash": self.fill_model.identity_hash,
            "execution_assumptions_hash": self.execution_assumptions["identity_hash"],
        }
        # #1388: trading-day entry model. OFF by default -> byte-identical to the
        # calendar-day model every stored winner metric was computed under.
        self.trading_day_entries = bool(
            instrument_config.get("trading_day_entries", _env_trading_day_entries())
        )
        # #598: tod_slippage is primary-path-only and is rejected above.

    def run(
        self,
        data: pd.DataFrame,
        signals: pd.DataFrame,
        tp_ticks: int,
        sl_ticks: int,
        *,
        entry_offset_bars: int = 1,
    ) -> pd.DataFrame:
        """Legacy Python implementation - see V3.8.2 for original code."""
        if isinstance(entry_offset_bars, bool) or not isinstance(entry_offset_bars, (int, np.integer)):
            raise TypeError("entry_offset_bars must be an integer")
        if entry_offset_bars < 0:
            raise ValueError("entry_offset_bars must be non-negative")

        # Prepare arrays for speed
        time_index = _utc_datetime_index(data.index)
        opens = data["Open"].values
        highs = data["High"].values
        lows = data["Low"].values
        closes = data["Close"].values
        times = time_index.values

        h_l = highs - lows
        previous_closes = np.empty_like(closes)
        if len(previous_closes):
            previous_closes[0] = closes[0]
            previous_closes[1:] = closes[:-1]
        h_cp = np.abs(highs - previous_closes)
        l_cp = np.abs(lows - previous_closes)
        tr = np.maximum(h_l, np.maximum(h_cp, l_cp))

        vol_series = pd.Series(tr).rolling(window=14, min_periods=1).mean()
        volatility = (vol_series / pd.Series(opens)).fillna(0.001).values

        entry_long = signals["entry_long"].values
        entry_short = signals["entry_short"].values

        tp_dist = tp_ticks * self.tick_size
        sl_dist = sl_ticks * self.tick_size

        trades = []

        i = 0
        n = len(data)

        position = 0
        entry_price = 0.0
        entry_idx = 0
        max_mae = 0.0

        times_idx = pd.DatetimeIndex(times)
        if times_idx.tzinfo is None:
            times_et = times_idx.tz_localize("UTC").tz_convert(EASTERN_TZ)
        else:
            times_et = times_idx.tz_convert(EASTERN_TZ)

        hours = times_et.hour.values
        minutes = times_et.minute.values
        # #538: integer YYYYMMDD day-codes instead of per-row strftime (see the
        # VectorizedBacktester.run note above — same pandas-3.0 strftime trap).
        date_codes = (
            times_et.year.values * 10000
            + times_et.month.values * 100
            + times_et.day.values
        )

        is_session_close_arr = (hours > SESSION_CLOSE_HOUR) | (
            (hours == SESSION_CLOSE_HOUR) & (minutes >= SESSION_CLOSE_MINUTE)
        )

        for date_str, (close_h, close_m) in HOLIDAY_EARLY_CLOSES.items():
            mask = date_codes == int(date_str.replace("-", ""))
            if mask.any():
                is_session_close_arr[mask] = (hours[mask] > close_h) | (
                    (hours[mask] == close_h) & (minutes[mask] >= close_m)
                )

        if self.trading_day_entries:
            # #1388: narrow BOTH arms to [close, 18:00) ET — see session_masks().
            is_session_close_arr = is_session_close_arr & (
                hours < SESSION_REOPEN_HOUR
            )
        entry_block_arr = is_session_close_arr

        while i < n - 1:
            is_session_close = is_session_close_arr[i]

            if entry_block_arr[i] and position == 0:
                i += 1
                continue

            if position == 0:
                next_entry_idx = i + entry_offset_bars
                if next_entry_idx < 0 or next_entry_idx >= n:
                    i += 1
                    continue
                if entry_long[i]:
                    position = 1
                    vol = (volatility[next_entry_idx - 1]
                           if next_entry_idx > 0 else ENTRY_VOLATILITY_FALLBACK)
                    impact = self.eta * vol
                    entry_price = opens[next_entry_idx] * (1 + impact)
                    entry_idx = next_entry_idx
                    max_mae = 0.0
                    # See the njit kernel: resume ON the entry bar so its own
                    # high/low is tested for TP/SL (#1323).
                    i = next_entry_idx
                    continue
                elif entry_short[i]:
                    position = -1
                    vol = (volatility[next_entry_idx - 1]
                           if next_entry_idx > 0 else ENTRY_VOLATILITY_FALLBACK)
                    impact = self.eta * vol
                    entry_price = opens[next_entry_idx] * (1 - impact)
                    entry_idx = next_entry_idx
                    max_mae = 0.0
                    i = next_entry_idx
                    continue
                else:
                    i += 1
                    continue

            current_high = highs[i]
            current_low = lows[i]
            current_close = closes[i]

            exit_price = 0.0
            exit_reason = ""
            ambiguous_exit = False
            prior_max_mae = max_mae

            if position == 1:
                stop_price = entry_price - sl_dist
                target_price = entry_price + tp_dist

                ambiguous_exit = (
                    opens[i] > stop_price
                    and current_low <= stop_price
                    and current_high >= target_price
                )
                if current_low <= stop_price:
                    vol = volatility[i]
                    impact = self.eta * vol
                    # #834 (H8): gap-through — fill at gapped open if bar opened
                    # below the stop, else at the resting stop.
                    if self.stop_gap_through and opens[i] < stop_price:
                        fill_ref = opens[i]
                    else:
                        fill_ref = stop_price
                    exit_price = fill_ref * (1 - impact)
                    exit_reason = "SL"
                    mae = (entry_price - current_low) if self.stop_gap_through else sl_dist
                elif current_high >= target_price and (
                    not self.conservative_tp_fill
                    or opens[i] >= target_price
                    or current_high >= target_price * (1 + self.eta * volatility[i])
                ):
                    exit_price = target_price
                    exit_reason = "TP"
                    mae = max(0.0, entry_price - current_low)
                elif is_session_close:
                    vol = volatility[i]
                    impact = self.eta * vol
                    exit_price = current_close * (1 - impact)
                    exit_reason = "SESSION_CLOSE"
                    mae = max(0.0, entry_price - current_low)

            elif position == -1:
                stop_price = entry_price + sl_dist
                target_price = entry_price - tp_dist

                ambiguous_exit = (
                    opens[i] < stop_price
                    and current_high >= stop_price
                    and current_low <= target_price
                )
                if current_high >= stop_price:
                    vol = volatility[i]
                    impact = self.eta * vol
                    # #834 (H8): gap-through — fill at gapped open if bar opened
                    # above the stop, else at the resting stop.
                    if self.stop_gap_through and opens[i] > stop_price:
                        fill_ref = opens[i]
                    else:
                        fill_ref = stop_price
                    exit_price = fill_ref * (1 + impact)
                    exit_reason = "SL"
                    mae = (current_high - entry_price) if self.stop_gap_through else sl_dist
                elif current_low <= target_price and (
                    not self.conservative_tp_fill
                    or opens[i] <= target_price
                    or current_low <= target_price * (1 - self.eta * volatility[i])
                ):
                    exit_price = target_price
                    exit_reason = "TP"
                    mae = max(0.0, current_high - entry_price)
                elif is_session_close:
                    vol = volatility[i]
                    impact = self.eta * vol
                    exit_price = current_close * (1 + impact)
                    exit_reason = "SESSION_CLOSE"
                    mae = max(0.0, current_high - entry_price)

            if exit_reason == "SL":
                if position == 1:
                    max_mae = max(prior_max_mae, max(0.0, entry_price - fill_ref))
                else:
                    max_mae = max(prior_max_mae, max(0.0, fill_ref - entry_price))
            elif exit_reason == "TP":
                if position == 1:
                    target_at_open = opens[i] >= target_price
                    bar_mae = 0.0 if target_at_open else max(0.0, entry_price - current_low)
                else:
                    target_at_open = opens[i] <= target_price
                    bar_mae = 0.0 if target_at_open else max(0.0, current_high - entry_price)
                max_mae = max(prior_max_mae, bar_mae)
            elif position == 1:
                max_mae = max(prior_max_mae, max(0.0, entry_price - current_low))
            else:
                max_mae = max(prior_max_mae, max(0.0, current_high - entry_price))

            if exit_price != 0.0:
                pnl_points = (
                    (exit_price - entry_price)
                    if position == 1
                    else (entry_price - exit_price)
                )
                pnl_dollar = (pnl_points * self.point_value) - self.fee

                trades.append(
                    {
                        "EntryTime": time_index[entry_idx],
                        "ExitTime": time_index[i],
                        "Direction": "Long" if position == 1 else "Short",
                        "EntryPrice": entry_price,
                        "ExitPrice": exit_price,
                        "ExitReason": exit_reason,
                        "Profit": pnl_dollar,
                        "MAE": max_mae * self.point_value,
                        "TransactionCost": float(self.fee),
                        "EquityPathAmbiguous": ambiguous_exit,
                        "Duration": i - entry_idx,
                    }
                )

                position = 0
                entry_price = 0.0

            i += 1

        if position != 0:
            i = n - 1
            current_close = closes[i]
            vol = volatility[i]
            impact = self.eta * vol

            if position == 1:
                exit_price = current_close * (1 - impact)
                max_mae = max(max_mae, max(0.0, entry_price - lows[i]))
            else:
                exit_price = current_close * (1 + impact)
                max_mae = max(max_mae, max(0.0, highs[i] - entry_price))

            pnl_points = (
                (exit_price - entry_price)
                if position == 1
                else (entry_price - exit_price)
            )
            pnl_dollar = (pnl_points * self.point_value) - self.fee

            trades.append(
                {
                    "EntryTime": time_index[entry_idx],
                    "ExitTime": time_index[i],
                    "Direction": "Long" if position == 1 else "Short",
                    "EntryPrice": entry_price,
                    "ExitPrice": exit_price,
                    "ExitReason": "DATA_END",
                    "Profit": pnl_dollar,
                    "MAE": max_mae * self.point_value,
                    "TransactionCost": float(self.fee),
                    "EquityPathAmbiguous": False,
                    "Duration": i - entry_idx,
                }
            )

        df = pd.DataFrame(trades)

        if df.empty:
            return pd.DataFrame(
                columns=[
                    "EntryTime",
                    "ExitTime",
                    "Direction",
                    "EntryPrice",
                    "ExitPrice",
                    "ExitReason",
                    "Profit",
                    "MAE",
                    "TransactionCost",
                    "CostModelVersion",
                    "FillModelVersion",
                    "CostModelHash",
                    "CostModelInstrument",
                    "CostModelContractQuantity",
                    "FillModelHash",
                    "ExecutionAssumptionsHash",
                    "SourceContractQuantity",
                    "ContractQuantity",
                    "ContractQuantityUnit",
                    "EquityPath",
                    "EquityPathVersion",
                    "EquityPathAmbiguous",
                    "EquityPathAmbiguityPolicy",
                    "SessionDate",
                    "Duration",
                    "CloseTime",
                ]
            )

        if "ExitTime" in df.columns:
            df["CloseTime"] = df["ExitTime"]
            df["EquityPath"] = _legacy_equity_paths(
                data,
                df,
                float(self.point_value),
                float(self.fee),
                float(tp_dist),
                float(sl_dist),
            )
            df["EquityPathVersion"] = 2
            df["EquityPathAmbiguityPolicy"] = self.fill_model.intrabar_order
            df["SessionDate"] = apex_session_dates(df["ExitTime"])
            df["CostModelVersion"] = self.cost_model.version
            df["FillModelVersion"] = self.fill_model.version
            df["CostModelHash"] = self.cost_model.identity_hash
            df["CostModelInstrument"] = self.cost_model.instrument
            df["CostModelContractQuantity"] = 1.0
            df["FillModelHash"] = self.fill_model.identity_hash
            df["ExecutionAssumptionsHash"] = self.execution_assumptions["identity_hash"]
            df["SourceContractQuantity"] = 1.0
            df["ContractQuantity"] = 1.0
            df["ContractQuantityUnit"] = "mini_contract_equivalent"

        return df
