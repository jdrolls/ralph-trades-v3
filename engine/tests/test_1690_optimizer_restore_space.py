"""Issue #1690: optimizer restore must compare the real search space.

load_state used to restore a pickled Optimizer whenever dimension COUNT matched,
so a configured sl_ticks floor of 50 silently reverted to a saved floor of 2.
"""

import pickle

from src.learning.bayesian import BayesianParamOptimizer


def _optimizer(schema, **kwargs) -> BayesianParamOptimizer:
    return BayesianParamOptimizer(
        strategy_type_id="test_strategy",
        instrument_id="NQ",
        regime_id=1,
        parameter_schema=schema,
        **kwargs,
    )


def _sl_low(optimizer: BayesianParamOptimizer) -> int:
    return [d.low for d in optimizer.optimizer.space.dimensions if d.name == "sl_ticks"][0]


def test_raised_sl_floor_does_not_restore_obsolete_minimum():
    schema = {"sl_ticks": {"type": "int", "min": 2, "max": 200}}
    original = _optimizer(schema, sl_floor_ticks=2)
    original.record({"sl_ticks": 4}, 1.0)
    original.record({"sl_ticks": 60}, 3.0)
    state = original.save_state()

    restored = _optimizer(schema, sl_floor_ticks=50)
    restored.load_state(state)

    assert _sl_low(restored) == 50
    assert _sl_low(restored) != 2
    assert [d.low for d in restored.space if d.name == "sl_ticks"][0] == 50


def test_reordered_same_length_space_remaps_by_name():
    schema_a = {
        "a": {"type": "int", "min": 1, "max": 10},
        "b": {"type": "int", "min": 1, "max": 10},
    }
    schema_b = {
        "b": {"type": "int", "min": 1, "max": 10},
        "a": {"type": "int", "min": 1, "max": 10},
    }
    original = _optimizer(schema_a)
    original.record({"a": 3, "b": 9}, 12.0)
    state = original.save_state()

    restored = _optimizer(schema_b)
    restored.load_state(state)

    assert restored.param_names == ["b", "a"]
    assert restored.observation_count == 1
    point = list(restored.optimizer.Xi[0])
    assert point[restored.param_names.index("a")] == 3
    assert point[restored.param_names.index("b")] == 9
    # A positional zip of the saved [a=3, b=9] vector would leave [3, 9] here.
    assert point != [3, 9]
    assert point == [9, 3]


def test_changed_categories_do_not_restore_obsolete_space():
    original = _optimizer({"tf": {"type": "categorical", "choices": ["1m", "5m"]}})
    original.record({"tf": "1m"}, 5.0)
    state = original.save_state()

    restored = _optimizer({"tf": {"type": "categorical", "choices": ["15m", "30m"]}})
    restored.load_state(state)

    tf_dim = [d for d in restored.optimizer.space.dimensions if d.name == "tf"][0]
    assert set(tf_dim.categories) == {"15m", "30m"}
    assert "1m" not in tf_dim.categories
    assert restored.observation_count == 0
    assert restored.best_score is None
    assert list(getattr(restored.optimizer, "Xi", []) or []) == []


def test_compatible_in_range_observations_migrate_after_floor_raise():
    schema = {
        "sl_ticks": {"type": "int", "min": 2, "max": 200},
        "tp_ticks": {"type": "int", "min": 2, "max": 200},
    }
    original = _optimizer(schema, sl_floor_ticks=2)
    original.record({"sl_ticks": 4, "tp_ticks": 20}, 1.0)
    original.record({"sl_ticks": 80, "tp_ticks": 40}, 9.0)
    state = original.save_state()

    restored = _optimizer(schema, sl_floor_ticks=50)
    restored.load_state(state)

    assert restored.observation_count == 1
    sl_idx = restored.param_names.index("sl_ticks")
    assert restored.optimizer.Xi[0][sl_idx] == 80
    assert restored.best_score == 9.0
    assert restored.best_params["sl_ticks"] == 80
    assert restored.best_params["tp_ticks"] == 40
    assert _sl_low(restored) == 50


def test_objective_identity_mismatch_rejects_checkpoint():
    schema = {"period": {"type": "int", "min": 5, "max": 50}}
    original = _optimizer(schema, objective_identity="old")
    original.record({"period": 10}, 25.0)
    state = original.save_state()

    restored = _optimizer(schema, objective_identity="new")
    restored.load_state(state)

    assert restored.observation_count == 0
    assert restored.best_score is None
    assert list(getattr(restored.optimizer, "Xi", []) or []) == []


def test_legacy_pickle_without_identities_restores_matching_space():
    """Pre-#1690 rows have no identity keys; do not wipe them on first deploy."""
    schema = {"period": {"type": "int", "min": 5, "max": 50}}
    original = _optimizer(schema)
    original.record({"period": 10}, 25.0)
    payload = pickle.loads(original.save_state())
    payload.pop("dataset_hash", None)
    payload.pop("objective_identity", None)

    restored = _optimizer(schema, objective_identity="production-hash")
    restored.load_state(pickle.dumps(payload))

    assert restored.observation_count == 1
    assert restored.best_score == 25.0
    assert restored.best_params == {"period": 10}


def test_identical_space_still_restores():
    schema = {
        "fast_period": {"type": "int", "min": 5, "max": 50},
        "slow_period": {"type": "int", "min": 20, "max": 200},
    }
    original = _optimizer(schema)
    original.record({"fast_period": 10, "slow_period": 50}, 25.0)
    original.record({"fast_period": 15, "slow_period": 60}, 35.0)
    original.record({"fast_period": 20, "slow_period": 70}, 30.0)
    state = original.save_state()

    loaded = pickle.loads(state)
    assert loaded["dataset_hash"] == ""
    assert loaded["objective_identity"] == ""
    assert "sl_floor_ticks" in loaded
    assert "param_overrides" in loaded

    restored = _optimizer(schema)
    restored.load_state(state)

    assert restored.observation_count == 3
    assert restored.best_score == 35.0
    assert restored.best_params == {"fast_period": 15, "slow_period": 60}


def test_merge_observations_remaps_reordered_space_by_name():
    schema_a = {
        "a": {"type": "int", "min": 1, "max": 10},
        "b": {"type": "int", "min": 1, "max": 10},
    }
    schema_b = {
        "b": {"type": "int", "min": 1, "max": 10},
        "a": {"type": "int", "min": 1, "max": 10},
    }
    left = _optimizer(schema_b)
    left.record({"a": 1, "b": 2}, 1.0)
    right = _optimizer(schema_a)
    right.record({"a": 3, "b": 9}, 2.0)

    assert left.merge_observations(right.save_state()) == 1
    points = {tuple(point) for point in left.optimizer.Xi}
    assert (2, 1) in points
    assert (9, 3) in points
    assert (3, 9) not in points


def test_merge_observations_rejects_identity_mismatch():
    schema = {"period": {"type": "int", "min": 5, "max": 50}}
    left = _optimizer(schema, objective_identity="new")
    left.record({"period": 10}, 1.0)
    right = _optimizer(schema, objective_identity="old")
    right.record({"period": 20}, 2.0)

    assert left.merge_observations(right.save_state()) == 0
    assert {tuple(point) for point in left.optimizer.Xi} == {(10,)}


def test_merge_observations_skips_out_of_space_after_floor_raise():
    schema = {"sl_ticks": {"type": "int", "min": 2, "max": 200}}
    local = _optimizer(schema, sl_floor_ticks=50)
    local.record({"sl_ticks": 80}, 4.0)
    remote = _optimizer(schema, sl_floor_ticks=2)
    remote.record({"sl_ticks": 4}, 1.0)
    remote.record({"sl_ticks": 90}, 5.0)

    assert local.merge_observations(remote.save_state()) == 1
    values = {int(point[0]) for point in local.optimizer.Xi}
    assert values == {80, 90}
