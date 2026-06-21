"""
Run-scoped cache for deterministic strategy signal generation.

The FT-pipeline can evaluate the same winner across multiple seats and fill
models. Strategy signal generation is shared across those jobs because
``strategy.generate_signals()`` reads the 1m or MTF bar set plus signal
parameters, while TP/SL, contract size, and per-job slippage/eta differences
are consumed later by the backtester. This cache stores only the raw signal set
returned by the caller-supplied compute function. It never stores trades,
fills, or fill-model output.

Fork-safety model: this is a per-process in-memory dict, populated post-fork.
Chunk 1 intentionally has no cross-process sharing and no on-disk artifact.
Each ProcessPoolExecutor worker should own its own SignalCache instance, so
deduplication happens within that worker's batch. A future disk-backed cache
would need atomic writes plus the same bars-fingerprint guard.

Signals are treated as opaque immutable values. The cache returns the identical
object produced on the first compute and does not deep-copy or mutate it; this
avoids pandas-specific behavior and keeps the module byte-safe. Consumers must
not mutate cached signal objects.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping
from typing import Any


FILL_ONLY_PARAMS = frozenset({"contract_size", "tp_ticks", "sl_ticks"})
DEFAULT_BASE_TIMEFRAME = "1m"


def normalize_signal_params(params: Mapping[str, Any] | None) -> dict[str, Any]:
    """
    Normalize signal parameters for stable cache-key comparison.

    Mirrors ``engine.src.utils.hashing.normalize_params``: omit None values,
    round floats to 6 decimal places, normalize nested dicts, and sort keys.
    ``contract_size``, ``tp_ticks``, and ``sl_ticks`` are excluded because repo
    grep shows no ``generate_signals`` body reads them; ``refresh_winner_scores``
    also drops ``contract_size`` before signal generation and passes TP/SL only
    to the backtester.
    """
    if not params:
        return {}

    normalized: dict[str, Any] = {}
    for key, value in params.items():
        if key in FILL_ONLY_PARAMS or value is None:
            continue
        if isinstance(value, float):
            normalized[key] = round(value, 6)
        elif isinstance(value, Mapping):
            normalized[key] = normalize_signal_params(value)
        else:
            normalized[key] = value

    return dict(sorted(normalized.items()))


def make_signal_cache_key(
    *,
    strategy_type_id: str,
    instrument_id: str,
    params: Mapping[str, Any] | None,
    base_timeframe: str | None,
    bars_fingerprint: str,
) -> str:
    """
    Build the strategy-level cache key.

    The key deliberately excludes seat/account/window context and fill-only
    sizing params. ``bars_fingerprint`` must be derived by the caller from the
    actual bar set used for signal generation.
    """
    if bars_fingerprint is None:
        raise ValueError("bars_fingerprint is required")

    normalized_params = normalize_signal_params(params)
    serialized_params = json.dumps(
        normalized_params,
        sort_keys=True,
        default=str,
    )
    timeframe = base_timeframe or DEFAULT_BASE_TIMEFRAME
    content = (
        f"{strategy_type_id}|{instrument_id}|{timeframe}|"
        f"{bars_fingerprint}|{serialized_params}"
    )
    return hashlib.sha256(content.encode()).hexdigest()


def compute_bars_fingerprint(
    *,
    instrument_id: str,
    row_count: int,
    last_bar_timestamp: Any,
) -> str:
    """
    Compute a cheap deterministic fingerprint for the caller's actual bar set.

    The caller must pass values from the bars used for ``generate_signals``.
    Changing either row count or last-bar timestamp changes the fingerprint,
    preventing a stale-bars entry from serving newer signals.
    """
    if row_count is None:
        raise ValueError("row_count is required")
    if row_count < 0:
        raise ValueError("row_count must be non-negative")
    if last_bar_timestamp is None:
        raise ValueError("last_bar_timestamp is required")

    payload = {
        "instrument_id": instrument_id,
        "last_bar_timestamp": last_bar_timestamp,
        "row_count": row_count,
    }
    serialized = json.dumps(payload, sort_keys=True, default=str)
    return hashlib.sha256(serialized.encode()).hexdigest()


class SignalCache:
    """Process-local cache for opaque strategy signal objects."""

    def __init__(self) -> None:
        self._signals_by_key: dict[str, Any] = {}

    def get_or_compute(
        self,
        *,
        strategy_type_id: str,
        instrument_id: str,
        params: Mapping[str, Any] | None,
        base_timeframe: str | None,
        bars_fingerprint: str,
        compute_fn: Callable[[], Any],
    ) -> Any:
        """
        Return cached signals or compute, store, and return fresh signals.

        A different bars fingerprint is a different key, so changed input bars
        force a recompute. ``compute_fn`` is only called on misses.
        """
        key = make_signal_cache_key(
            strategy_type_id=strategy_type_id,
            instrument_id=instrument_id,
            params=params,
            base_timeframe=base_timeframe,
            bars_fingerprint=bars_fingerprint,
        )
        if key not in self._signals_by_key:
            self._signals_by_key[key] = compute_fn()
        return self._signals_by_key[key]

    def clear(self) -> None:
        """Drop all cached signal objects."""
        self._signals_by_key.clear()

    def __len__(self) -> int:
        return len(self._signals_by_key)
