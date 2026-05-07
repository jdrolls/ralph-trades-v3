"""
Issue #169 — Per-instrument Bayesian parameter range overrides.

Tests that override entries win over both the strategy-type schema default AND
V3.15.1 tick-value scaling, while non-overridden instruments still get
tick-scaled ranges. Also asserts that the live INSTRUMENT_PARAM_OVERRIDES dict
in src.config carries the exact FX ranges prescribed by issue #169.

Test isolation note: a sibling test file (test_live_risk.py) does
`sys.modules.setdefault("src.config", MagicMock())` at import time, polluting
src.config for the rest of the pytest session when collected first. The
config-shape test below defends with importlib.reload before importing.
"""

import importlib
import sys

import pytest
from skopt.space import Integer

from src.learning.bayesian import BayesianParamOptimizer, OptimizerCache


SCHEMA = {
    "tp_ticks": {"type": "int", "min": 4, "max": 200},
    "sl_ticks": {"type": "int", "min": 4, "max": 100},
}


# Test fixture: literal copy of issue #169's prescribed FX ranges. Decoupled
# from src.config so a polluted import doesn't break behavioural tests.
FX_OVERRIDES: dict[str, dict[str, dict[str, int]]] = {
    "6E.v.0":  {"tp_ticks": {"min": 20, "max": 80},  "sl_ticks": {"min": 10, "max": 40}},
    "6J.v.0":  {"tp_ticks": {"min": 30, "max": 120}, "sl_ticks": {"min": 15, "max": 60}},
    "M6E.v.0": {"tp_ticks": {"min": 20, "max": 80},  "sl_ticks": {"min": 10, "max": 40}},
    "6A.v.0":  {"tp_ticks": {"min": 15, "max": 60},  "sl_ticks": {"min": 10, "max": 40}},
    "6B.v.0":  {"tp_ticks": {"min": 25, "max": 100}, "sl_ticks": {"min": 12, "max": 50}},
}


def _dim_by_name(optimizer: BayesianParamOptimizer, name: str) -> Integer:
    for dim in optimizer.space:
        if dim.name == name:
            assert isinstance(dim, Integer), f"{name} should be an Integer dimension"
            return dim
    raise AssertionError(f"dimension {name!r} not found in optimizer.space")


@pytest.mark.parametrize(
    "instrument_id,tp_low,tp_high,sl_low,sl_high",
    [
        ("6E.v.0",  20, 80,  10, 40),
        ("6J.v.0",  30, 120, 15, 60),
        ("M6E.v.0", 20, 80,  10, 40),
        ("6A.v.0",  15, 60,  10, 40),
        ("6B.v.0",  25, 100, 12, 50),
    ],
)
def test_fx_override_applies_to_tp_and_sl_ticks(
    instrument_id, tp_low, tp_high, sl_low, sl_high
):
    """Each FX override produces the prescribed Integer dimensions."""
    optimizer = BayesianParamOptimizer(
        strategy_type_id="orb",
        instrument_id=instrument_id,
        regime_id=1,
        parameter_schema=SCHEMA,
        tick_value=6.25,
        param_overrides=FX_OVERRIDES[instrument_id],
    )
    tp = _dim_by_name(optimizer, "tp_ticks")
    sl = _dim_by_name(optimizer, "sl_ticks")
    assert tp.low == tp_low and tp.high == tp_high
    assert sl.low == sl_low and sl.high == sl_high


def test_cl_no_override_falls_back_to_tick_scaling():
    """CL.v.0 has no override — V3.15.1 dollar-target scaling still fires."""
    optimizer = BayesianParamOptimizer(
        strategy_type_id="orb",
        instrument_id="CL.v.0",
        regime_id=1,
        parameter_schema=SCHEMA,
        tick_value=10.0,
    )
    tp = _dim_by_name(optimizer, "tp_ticks")
    sl = _dim_by_name(optimizer, "sl_ticks")
    # V3.15.1: tp_min = max(2, $50/$10) = 5, tp_max = max(15, $2500/$10) = 250
    assert tp.low == 5 and tp.high == 250
    # V3.15.1: sl_min = max(2, $25/$10) = 2, sl_max = max(12, $1250/$10) = 125
    assert sl.low == 2 and sl.high == 125


def test_optimizer_cache_forwards_override():
    cache = OptimizerCache(instrument_param_overrides=FX_OVERRIDES)
    optimizer = cache.get_or_create("orb", "6E.v.0", 1, SCHEMA)
    assert optimizer.param_overrides == FX_OVERRIDES["6E.v.0"]


def test_optimizer_cache_no_override_for_non_fx():
    cache = OptimizerCache(instrument_param_overrides=FX_OVERRIDES)
    optimizer = cache.get_or_create("orb", "CL.v.0", 1, SCHEMA)
    assert optimizer.param_overrides == {}


def test_optimizer_cache_default_init_has_empty_overrides():
    """Backward-compat: callers that don't pass instrument_param_overrides still work."""
    cache = OptimizerCache()
    optimizer = cache.get_or_create("orb", "6E.v.0", 1, SCHEMA)
    assert optimizer.param_overrides == {}


def test_config_has_expected_fx_overrides():
    """src.config.INSTRUMENT_PARAM_OVERRIDES matches issue #169's prescribed ranges.

    Defended against test_live_risk.py's `sys.modules.setdefault("src.config",
    MagicMock())` pollution: drop any non-ModuleType entry before importing.
    """
    import types

    cached = sys.modules.get("src.config")
    if cached is not None and not isinstance(cached, types.ModuleType):
        del sys.modules["src.config"]

    config_module = importlib.import_module("src.config")
    assert config_module.INSTRUMENT_PARAM_OVERRIDES == FX_OVERRIDES
