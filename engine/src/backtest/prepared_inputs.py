"""Parameter-independent backtest arrays, cached across discovery trials.

OHLC, causal 14-period ATR/open volatility, and session masks do not depend on
signals or tp/sl. Caching them avoids repeating the same pandas/tz work on
every trial. Fill, session, and resample formulas stay in their existing
owners; this module only snapshots their outputs.
"""

from __future__ import annotations

import hashlib
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd

from src.utils.research_provenance import FILL_MODEL_VERSION
from src.utils import trading_calendar as _trading_calendar

MAX_PREPARED_CACHE = 8

_PREPARED_CACHE: OrderedDict[tuple, "PreparedBacktestInputs"] = OrderedDict()
_PREPARED_HITS = 0
_PREPARED_MISSES = 0


@dataclass(frozen=True)
class PreparedBacktestInputs:
    """Immutable-or-isolated arrays consumed by VectorizedBacktester.run."""

    time_index: pd.DatetimeIndex
    opens: np.ndarray
    highs: np.ndarray
    lows: np.ndarray
    closes: np.ndarray
    volatility: np.ndarray
    is_session_close_arr: np.ndarray
    entry_block_arr: np.ndarray
    n: int
    content_stamp: tuple[float, ...]


def clear_prepared_cache() -> None:
    """Drop every prepared-input entry and reset hit/miss counters."""
    global _PREPARED_HITS, _PREPARED_MISSES
    _PREPARED_CACHE.clear()
    _PREPARED_HITS = 0
    _PREPARED_MISSES = 0


def get_prepared_cache_stats() -> dict[str, int]:
    """Return cache size and hit/miss counters for tests and diagnostics."""
    return {
        "size": len(_PREPARED_CACHE),
        "hits": _PREPARED_HITS,
        "misses": _PREPARED_MISSES,
    }


def _content_stamp(
    opens: np.ndarray, highs: np.ndarray, lows: np.ndarray, closes: np.ndarray
) -> tuple[float, ...]:
    """Order-sensitive identity for a bar frame.

    Endpoint+sum stamps collide when the same delta is applied to different
    bars (two 7-bar frames that each bump one high by 0.01 hash identically).
    A position-weighted dot distinguishes which bar moved without hashing
    the full OHLC payload.
    """
    n = int(len(opens))
    if n == 0:
        return (0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
    weights = np.arange(1, n + 1, dtype=np.float64)
    mid = n // 2
    return (
        float(opens[0]),
        float(opens[-1]),
        float(opens[mid]),
        float(closes[-1]),
        float(np.max(highs)),
        float(np.dot(opens, weights)),
        float(np.dot(highs, weights)),
        float(np.dot(lows, weights)),
        float(np.dot(closes, weights)),
    )


def _protect(arr: np.ndarray, dtype: Any) -> np.ndarray:
    out = np.array(arr, dtype=dtype, copy=True)
    out.setflags(write=False)
    return out


def _index_bound(index: pd.DatetimeIndex, position: int) -> str:
    value = index[position]
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


def _session_close_stamp(data: pd.DataFrame, n: int) -> tuple:
    """Cheap identity for a baked-in is_session_close column.

    Presence alone is not enough: two frames can share OHLC/index and still
    carry different close flags (holiday vs regular, or a test override).
    """
    if n == 0 or "is_session_close" not in data.columns:
        return (False, "")
    flags = np.asarray(data["is_session_close"].values, dtype=np.bool_)
    if flags.size == 0:
        return (True, "")
    packed = np.packbits(flags, bitorder="little")
    digest = hashlib.blake2b(packed.tobytes(), digest_size=16).hexdigest()
    return (True, digest)


def _cache_key(
    *,
    n: int,
    time_index: pd.DatetimeIndex,
    trading_day_entries: bool,
    session_close_stamp: tuple,
    stamp: tuple[float, ...],
) -> tuple:
    if n == 0:
        first_iso = ""
        last_iso = ""
    else:
        first_iso = _index_bound(time_index, 0)
        last_iso = _index_bound(time_index, -1)
    return (
        int(n),
        first_iso,
        last_iso,
        bool(trading_day_entries),
        _trading_calendar.TRADING_SESSION_CALENDAR_VERSION,
        _trading_calendar.APEX_ENTRY_WINDOW_VERSION,
        _trading_calendar.APEX_EARLY_CLOSES_VERSION,
        FILL_MODEL_VERSION,
        stamp,
        session_close_stamp,
    )


def _causal_atr_volatility(opens: np.ndarray, highs: np.ndarray, lows: np.ndarray, closes: np.ndarray) -> np.ndarray:
    """Match VectorizedBacktester.run: previous_closes[0]=closes[0], rolling min_periods=1, fillna 0.001."""
    h_l = highs - lows
    previous_closes = np.empty_like(closes)
    if len(previous_closes):
        previous_closes[0] = closes[0]
        previous_closes[1:] = closes[:-1]
    h_cp = np.abs(highs - previous_closes)
    l_cp = np.abs(lows - previous_closes)
    tr = np.maximum(h_l, np.maximum(h_cp, l_cp))
    vol_series = pd.Series(tr).rolling(window=14, min_periods=1).mean()
    return (vol_series / pd.Series(opens)).fillna(0.001).values.astype(np.float64)


def _compute(data: pd.DataFrame, *, trading_day_entries: bool) -> PreparedBacktestInputs:
    from src.backtest.vectorized import _utc_datetime_index, session_masks

    time_index = _utc_datetime_index(data.index)
    opens = data["Open"].values.astype(np.float64)
    highs = data["High"].values.astype(np.float64)
    lows = data["Low"].values.astype(np.float64)
    closes = data["Close"].values.astype(np.float64)
    volatility = _causal_atr_volatility(opens, highs, lows, closes)
    is_session_close_arr, entry_block_arr = session_masks(
        data, trading_day_entries=trading_day_entries
    )
    protected_opens = _protect(opens, np.float64)
    protected_highs = _protect(highs, np.float64)
    protected_lows = _protect(lows, np.float64)
    protected_closes = _protect(closes, np.float64)
    return PreparedBacktestInputs(
        time_index=time_index.copy(),
        opens=protected_opens,
        highs=protected_highs,
        lows=protected_lows,
        closes=protected_closes,
        volatility=_protect(volatility, np.float64),
        is_session_close_arr=_protect(is_session_close_arr, np.bool_),
        entry_block_arr=_protect(entry_block_arr, np.bool_),
        n=int(len(protected_opens)),
        content_stamp=_content_stamp(
            protected_opens, protected_highs, protected_lows, protected_closes
        ),
    )


def prepare_backtest_arrays(
    data: pd.DataFrame, *, trading_day_entries: bool
) -> PreparedBacktestInputs:
    """Return cached (or freshly computed) parameter-independent backtest arrays."""
    global _PREPARED_HITS, _PREPARED_MISSES

    from src.backtest.vectorized import _utc_datetime_index

    time_index = _utc_datetime_index(data.index)
    opens = data["Open"].values.astype(np.float64)
    highs = data["High"].values.astype(np.float64)
    lows = data["Low"].values.astype(np.float64)
    closes = data["Close"].values.astype(np.float64)
    n = int(len(opens))
    stamp = _content_stamp(opens, highs, lows, closes)
    key = _cache_key(
        n=n,
        time_index=time_index,
        trading_day_entries=trading_day_entries,
        session_close_stamp=_session_close_stamp(data, n),
        stamp=stamp,
    )

    cached = _PREPARED_CACHE.get(key)
    if cached is not None:
        if cached.n == n and cached.content_stamp == stamp:
            _PREPARED_CACHE.move_to_end(key)
            _PREPARED_HITS += 1
            return cached
        del _PREPARED_CACHE[key]

    _PREPARED_MISSES += 1
    prepared = _compute(data, trading_day_entries=trading_day_entries)
    _PREPARED_CACHE[key] = prepared
    _PREPARED_CACHE.move_to_end(key)
    while len(_PREPARED_CACHE) > MAX_PREPARED_CACHE:
        _PREPARED_CACHE.popitem(last=False)
    return prepared
