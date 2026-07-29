"""Issue #1336 regression coverage for per-instrument stop-loss floors.

Seat 755 proposed PL ``sl_ticks=14`` despite its 20-tick floor: the unplaceable
stop left a 50-minute naked position and caused a -$330 loss.
"""

from src.learning.bayesian import (
    SL_TARGET_MAX_USD,
    SL_TARGET_MIN_USD,
    BayesianParamOptimizer,
    OptimizerCache,
    effective_int_parameter_range,
)


SL_CONFIG = {"type": "int", "min": 4, "max": 100}


def test_sl_floor_raises_schema_minimum():
    minimum, maximum = effective_int_parameter_range(
        "sl_ticks", SL_CONFIG, sl_floor_ticks=20
    )

    assert minimum == 20
    assert maximum == 100


def test_sl_floor_beats_override():
    minimum, maximum = effective_int_parameter_range(
        "sl_ticks",
        SL_CONFIG,
        override={"min": 10, "max": 40},
        sl_floor_ticks=20,
    )

    assert minimum == 20
    assert maximum == 40


def test_sl_floor_beats_tick_value_scaling():
    tick_value = SL_TARGET_MIN_USD / 10

    minimum, maximum = effective_int_parameter_range(
        "sl_ticks", SL_CONFIG, tick_value=tick_value, sl_floor_ticks=20
    )

    assert minimum == 20
    assert maximum == int(SL_TARGET_MAX_USD / tick_value)


def test_sl_floor_above_maximum_collapses_range():
    minimum, maximum = effective_int_parameter_range(
        "sl_ticks", {"type": "int", "min": 4, "max": 10}, sl_floor_ticks=25
    )

    assert (minimum, maximum) == (25, 25)
    assert minimum <= maximum


def test_no_floor_preserves_schema_override_and_tick_scaled_ranges():
    tick_value = SL_TARGET_MIN_USD / 10
    cases = (
        (SL_CONFIG, {}, (4, 100)),
        (SL_CONFIG, {"override": {"min": 10, "max": 40}}, (10, 40)),
        (
            SL_CONFIG,
            {"tick_value": tick_value},
            (10, int(SL_TARGET_MAX_USD / tick_value)),
        ),
    )

    for config, kwargs, expected in cases:
        assert effective_int_parameter_range(
            "sl_ticks", config, sl_floor_ticks=None, **kwargs
        ) == expected
        assert effective_int_parameter_range(
            "sl_ticks", config, sl_floor_ticks=0, **kwargs
        ) == expected


def test_only_sl_ticks_is_floored():
    minimum, maximum = effective_int_parameter_range(
        "tp_ticks", {"type": "int", "min": 4, "max": 100}, sl_floor_ticks=20
    )

    assert (minimum, maximum) == (4, 100)


def test_optimizer_cache_uses_per_instrument_floor_map():
    cache = OptimizerCache(instrument_sl_floors={"PL.v.0": 20})

    assert cache.instrument_sl_floors.get("PL.v.0") == 20
    assert cache.instrument_sl_floors.get("ES.v.0") is None


def test_optimizer_sl_ticks_dimension_uses_floor_without_database():
    optimizer = BayesianParamOptimizer(
        strategy_type_id="test",
        instrument_id="PL.v.0",
        regime_id=1,
        parameter_schema={"sl_ticks": SL_CONFIG},
        sl_floor_ticks=20,
    )

    sl_dimension = [d for d in optimizer.space if d.name == "sl_ticks"][0]
    assert sl_dimension.low == 20
