"""
Issue #169 — Per-instrument Bayesian parameter range overrides.

Tests that override entries in INSTRUMENT_PARAM_OVERRIDES win over both
the strategy-type schema default AND V3.15.1 tick-value scaling, while
non-overridden instruments still get tick-scaled ranges.
"""

from skopt.space import Integer

from src.config import INSTRUMENT_PARAM_OVERRIDES
from src.learning.bayesian import BayesianParamOptimizer, OptimizerCache


SCHEMA = {
    "tp_ticks": {"type": "int", "min": 4, "max": 200},
    "sl_ticks": {"type": "int", "min": 4, "max": 100},
}


def _dim_by_name(optimizer: BayesianParamOptimizer, name: str) -> Integer:
    """Pick a named dimension from the optimizer's space."""
    for dim in optimizer.space:
        if dim.name == name:
            assert isinstance(dim, Integer), f"{name} should be an Integer dimension"
            return dim
    raise AssertionError(f"dimension {name!r} not found in optimizer.space")


def test_6e_override_applies_to_tp_ticks():
    optimizer = BayesianParamOptimizer(
        strategy_type_id="orb",
        instrument_id="6E.v.0",
        regime_id=1,
        parameter_schema=SCHEMA,
        tick_value=6.25,
        param_overrides=INSTRUMENT_PARAM_OVERRIDES["6E.v.0"],
    )
    tp = _dim_by_name(optimizer, "tp_ticks")
    assert tp.low == 20
    assert tp.high == 80


def test_6e_override_applies_to_sl_ticks():
    optimizer = BayesianParamOptimizer(
        strategy_type_id="orb",
        instrument_id="6E.v.0",
        regime_id=1,
        parameter_schema=SCHEMA,
        tick_value=6.25,
        param_overrides=INSTRUMENT_PARAM_OVERRIDES["6E.v.0"],
    )
    sl = _dim_by_name(optimizer, "sl_ticks")
    assert sl.low == 10
    assert sl.high == 40


def test_cl_no_override_falls_back_to_tick_scaling():
    # CL.v.0 is not in INSTRUMENT_PARAM_OVERRIDES — must keep V3.15.1 tick-scaling.
    optimizer = BayesianParamOptimizer(
        strategy_type_id="orb",
        instrument_id="CL.v.0",
        regime_id=1,
        parameter_schema=SCHEMA,
        tick_value=10.0,
    )
    tp = _dim_by_name(optimizer, "tp_ticks")
    # Tick-scaling: tp_min = max(2, $50/$10) = 5, tp_max ≥ $2500/$10 = 250
    assert tp.low >= 5
    assert tp.high >= 250


def test_optimizer_cache_forwards_override():
    cache = OptimizerCache(instrument_param_overrides=INSTRUMENT_PARAM_OVERRIDES)
    optimizer = cache.get_or_create("orb", "6E.v.0", 1, SCHEMA)
    assert optimizer.param_overrides == INSTRUMENT_PARAM_OVERRIDES["6E.v.0"]


def test_optimizer_cache_no_override_for_non_fx():
    cache = OptimizerCache(instrument_param_overrides=INSTRUMENT_PARAM_OVERRIDES)
    optimizer = cache.get_or_create("orb", "CL.v.0", 1, SCHEMA)
    assert optimizer.param_overrides == {}
