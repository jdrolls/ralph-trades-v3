import ast
import importlib.util
import json
from pathlib import Path

import pytest

MODULE_PATH = Path(__file__).parents[1] / "src" / "learning" / "signal_cache.py"
SPEC = importlib.util.spec_from_file_location("signal_cache_under_test", MODULE_PATH)
assert SPEC is not None
assert SPEC.loader is not None
signal_cache = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(signal_cache)

FILL_ONLY_PARAMS = signal_cache.FILL_ONLY_PARAMS
SignalCache = signal_cache.SignalCache
compute_bars_fingerprint = signal_cache.compute_bars_fingerprint
make_signal_cache_key = signal_cache.make_signal_cache_key
normalize_signal_params = signal_cache.normalize_signal_params


def _signals(label):
    return (
        ("2026-06-19T09:31:00", "long", label),
        ("2026-06-19T10:04:00", "short", label),
    )


def test_strategy_level_key_ignores_fill_and_seat_context_params():
    cache = SignalCache()
    calls = {"count": 0}
    fingerprint = compute_bars_fingerprint(
        instrument_id="NQ.v.0",
        row_count=390,
        last_bar_timestamp="2026-06-19T16:00:00-04:00",
    )

    def compute_fn():
        calls["count"] += 1
        return _signals("winner-535")

    first = cache.get_or_compute(
        strategy_type_id="trend",
        instrument_id="NQ.v.0",
        params={
            "base_timeframe": "5m",
            "fast_period": 8,
            "slow_period": 21,
            "contract_size": 0.1,
            "tp_ticks": 20,
            "sl_ticks": 12,
        },
        base_timeframe="5m",
        bars_fingerprint=fingerprint,
        compute_fn=compute_fn,
    )
    second = cache.get_or_compute(
        strategy_type_id="trend",
        instrument_id="NQ.v.0",
        params={
            "base_timeframe": "5m",
            "fast_period": 8,
            "slow_period": 21,
            "contract_size": 2.0,
            "tp_ticks": 80,
            "sl_ticks": 40,
            # The public API has no seat/window fields; these assertions model
            # caller-provided context leaks and prove they are not part of the key.
            "seat_id": None,
            "window_start": None,
            "sim_account_id": None,
        },
        base_timeframe="5m",
        bars_fingerprint=fingerprint,
        compute_fn=compute_fn,
    )

    assert calls["count"] == 1
    assert first is second
    assert len(cache) == 1


def test_bars_fingerprint_change_forces_recompute():
    cache = SignalCache()
    calls = {"count": 0}
    params = {"range_period": 30}
    first_fingerprint = compute_bars_fingerprint(
        instrument_id="ES.v.0",
        row_count=390,
        last_bar_timestamp="2026-06-19T16:00:00-04:00",
    )
    second_fingerprint = compute_bars_fingerprint(
        instrument_id="ES.v.0",
        row_count=391,
        last_bar_timestamp="2026-06-19T16:01:00-04:00",
    )
    row_count_only_fingerprint = compute_bars_fingerprint(
        instrument_id="ES.v.0",
        row_count=391,
        last_bar_timestamp="2026-06-19T16:00:00-04:00",
    )
    timestamp_only_fingerprint = compute_bars_fingerprint(
        instrument_id="ES.v.0",
        row_count=390,
        last_bar_timestamp="2026-06-19T16:01:00-04:00",
    )

    assert first_fingerprint != row_count_only_fingerprint
    assert first_fingerprint != timestamp_only_fingerprint

    def compute_fn():
        calls["count"] += 1
        return _signals(f"compute-{calls['count']}")

    first = cache.get_or_compute(
        strategy_type_id="orb",
        instrument_id="ES.v.0",
        params=params,
        base_timeframe="1m",
        bars_fingerprint=first_fingerprint,
        compute_fn=compute_fn,
    )
    second = cache.get_or_compute(
        strategy_type_id="orb",
        instrument_id="ES.v.0",
        params=params,
        base_timeframe="1m",
        bars_fingerprint=second_fingerprint,
        compute_fn=compute_fn,
    )

    assert calls["count"] == 2
    assert first != second
    assert len(cache) == 2


def test_hit_returns_identical_signal_object_and_bytes():
    cache = SignalCache()
    expected = _signals("deterministic")
    fingerprint = compute_bars_fingerprint(
        instrument_id="RTY.v.0",
        row_count=120,
        last_bar_timestamp="2026-06-19T11:29:00-04:00",
    )

    first = cache.get_or_compute(
        strategy_type_id="mr",
        instrument_id="RTY.v.0",
        params={"window": 12, "dev": 1.75},
        base_timeframe=None,
        bars_fingerprint=fingerprint,
        compute_fn=lambda: expected,
    )
    second = cache.get_or_compute(
        strategy_type_id="mr",
        instrument_id="RTY.v.0",
        params={"dev": 1.75, "window": 12},
        base_timeframe="1m",
        bars_fingerprint=fingerprint,
        compute_fn=lambda: _signals("should-not-run"),
    )

    assert first is second
    assert json.dumps(second, sort_keys=True).encode() == json.dumps(
        expected,
        sort_keys=True,
    ).encode()


def test_normalized_params_are_order_independent_and_fill_params_are_ignored():
    params_a = {
        "b": 2,
        "a": 1,
        "threshold": 1.123456789,
        "contract_size": 0.1,
        "tp_ticks": 20,
        "sl_ticks": 10,
    }
    params_b = {
        "sl_ticks": 99,
        "tp_ticks": 88,
        "contract_size": 2.0,
        "threshold": 1.123456781,
        "a": 1,
        "b": 2,
    }
    fingerprint = "bars-fingerprint"

    assert normalize_signal_params(params_a) == {
        "a": 1,
        "b": 2,
        "threshold": 1.123457,
    }
    assert normalize_signal_params(params_a) == normalize_signal_params(params_b)
    assert FILL_ONLY_PARAMS == frozenset({"contract_size", "tp_ticks", "sl_ticks"})

    key_a = make_signal_cache_key(
        strategy_type_id="keltner",
        instrument_id="CL.v.0",
        params=params_a,
        base_timeframe="15m",
        bars_fingerprint=fingerprint,
    )
    key_b = make_signal_cache_key(
        strategy_type_id="keltner",
        instrument_id="CL.v.0",
        params=params_b,
        base_timeframe="15m",
        bars_fingerprint=fingerprint,
    )

    assert key_a == key_b


def test_missing_fingerprint_is_rejected():
    cache = SignalCache()

    with pytest.raises(ValueError, match="bars_fingerprint is required"):
        cache.get_or_compute(
            strategy_type_id="trend",
            instrument_id="YM.v.0",
            params={},
            base_timeframe="1m",
            bars_fingerprint=None,
            compute_fn=lambda: _signals("stale"),
        )


def test_module_and_tests_have_no_pandas_or_numpy_dependency():
    def imported_roots(source_text):
        roots = set()
        for node in ast.walk(ast.parse(source_text)):
            if isinstance(node, ast.Import):
                roots.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                roots.add(node.module.split(".")[0])
        return roots

    disallowed = {"pandas", "numpy"}
    assert imported_roots(Path(__file__).read_text()).isdisjoint(disallowed)
    assert imported_roots(MODULE_PATH.read_text()).isdisjoint(disallowed)
