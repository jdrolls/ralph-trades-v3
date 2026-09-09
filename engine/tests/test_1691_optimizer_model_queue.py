"""Focused #1691 GP model-queue bound and dirty-checkpoint tests."""

from pathlib import Path
from types import SimpleNamespace
import os
import pickle

import pytest
from sqlalchemy import text
from skopt import Optimizer

from src.learning.bayesian import BayesianParamOptimizer
from src.database import connection


SCHEMA = {"period": {"type": "int", "min": 5, "max": 50}}


def _optimizer(worker: str = "eval-1") -> BayesianParamOptimizer:
    return BayesianParamOptimizer(
        "trial", "NQ", 1, SCHEMA, worker_id=worker, mode="eval",
        dataset_hash="dataset", objective_identity="objective",
    )


def _record_periods(opt: BayesianParamOptimizer, periods) -> None:
    for i, period in enumerate(periods):
        opt.record({"period": int(period)}, float(i + 1))


def test_fitted_model_queue_is_bounded():
    opt = _optimizer()
    _record_periods(opt, range(5, 30))  # 25 distinct periods
    assert len(opt.optimizer.models) <= BayesianParamOptimizer.MODEL_QUEUE_SIZE
    assert opt.optimizer.max_model_queue_size == 1


def test_pickle_is_smaller_than_unbounded_history():
    bounded = _optimizer()
    periods = list(range(5, 30))
    _record_periods(bounded, periods)

    unbounded = Optimizer(
        dimensions=bounded.space,
        base_estimator="GP",
        acq_func="EI",
        n_initial_points=10,
        random_state=bounded.seed,
        model_queue_size=None,
    )
    for i, period in enumerate(periods):
        unbounded.tell([period], -float(i + 1))

    bounded_bytes = pickle.dumps(bounded.optimizer)
    unbounded_bytes = pickle.dumps(unbounded)
    bounded_n = len(bounded.optimizer.models)
    unbounded_n = len(unbounded.models)
    assert bounded_n <= 1
    assert unbounded_n > 10  # 25 obs / n_initial_points=10 → ~16 models
    assert len(bounded_bytes) < len(unbounded_bytes), (
        f"bounded={len(bounded_bytes)} unbounded={len(unbounded_bytes)} "
        f"models={bounded_n} vs {unbounded_n}"
    )
    material = (
        len(bounded_bytes) < 0.5 * len(unbounded_bytes)
        or (len(unbounded_bytes) - len(bounded_bytes) > 50_000)
    )
    assert material, (
        f"bounded={len(bounded_bytes)} unbounded={len(unbounded_bytes)} "
        f"models={bounded_n} vs {unbounded_n}"
    )


def test_ask_tell_restart_reproducible():
    a = _optimizer()
    _record_periods(a, range(5, 17))  # 12 points
    blob = a.save_state()
    b = _optimizer()
    b.load_state(blob)
    assert [tuple(point) for point in b.optimizer.Xi] == [
        tuple(point) for point in a.optimizer.Xi
    ]
    assert b.seed == a.seed
    assert b.suggest().suggested_params == a.suggest().suggested_params
    assert b.observation_count == a.observation_count
    assert b.best_score == a.best_score


def test_unchanged_cell_is_not_dirty_after_checkpoint():
    opt = _optimizer()
    opt.record({"period": 10}, 1.0)
    assert opt.needs_checkpoint is True
    opt.mark_checkpointed()
    assert opt.needs_checkpoint is False
    opt.mark_checkpointed()
    assert opt.needs_checkpoint is False
    opt.record({"period": 11}, 2.0)
    assert opt.needs_checkpoint is True


def test_load_of_bounded_checkpoint_is_not_dirty():
    opt = _optimizer()
    opt.record({"period": 10}, 1.0)
    blob = opt.save_state()
    fresh = _optimizer()
    fresh.load_state(blob)
    assert fresh.needs_checkpoint is False


def test_load_trims_legacy_unbounded_models_and_marks_dirty():
    host = _optimizer()
    raw = Optimizer(
        dimensions=host.space,
        base_estimator="GP",
        acq_func="EI",
        n_initial_points=10,
        random_state=host.seed,
        model_queue_size=None,
    )
    for i, period in enumerate(range(5, 20)):  # 15 points
        raw.tell([period], -float(i + 1))
    assert len(raw.models) > 1

    blob = pickle.dumps({
        "optimizer": raw,
        "observation_count": 15,
        "best_score": 15.0,
        "best_params": {"period": 19},
        "no_improvement_count": 0,
        "exhausted": False,
        "cooldown_until": None,
        "enable_timeframe_exploration": False,
        "exploration_timeframes": ["1m", "5m", "15m"],
        "enable_contract_size_exploration": False,
        "contract_sizes": [0.1, 0.2, 0.5, 1.0, 2.0],
        "seed": host.seed,
    })
    loaded = _optimizer()
    loaded.load_state(blob)
    assert len(loaded.optimizer.models) <= BayesianParamOptimizer.MODEL_QUEUE_SIZE
    assert loaded.needs_checkpoint is True


@pytest.fixture(scope="class")
def postgres_1691():
    """Apply the #1689 columns to the ephemeral fixture database for #1691."""
    try:
        with connection.sync_engine.connect() as db:
            row = db.execute(text("SELECT current_database(), inet_server_port()")).one()
            dbname, _server_port = row[0], int(row[1])
    except Exception as exc:
        pytest.skip(f"no ephemeral postgres fixture: {exc}")
    host_port = os.environ.get("POSTGRES_PORT", "")
    if not str(dbname).endswith("_test"):
        pytest.skip(f"refusing non-test database {dbname!r}")
    # inet_server_port() is 5432 *inside* the docker container; the host mapping
    # is the published POSTGRES_PORT (conftest refuses mapping it to 5432).
    if host_port == "5432" or not host_port:
        pytest.skip("refusing default/unmapped postgres host port 5432")

    migration = (
        Path(__file__).resolve().parents[2]
        / "scripts"
        / "migrate_2026-09-08_1689_trial_claims.sql"
    ).read_text(encoding="utf-8")
    with connection.sync_engine.begin() as db:
        db.exec_driver_sql(migration)
        db.execute(text(
            "ALTER TABLE optimizer_state ADD COLUMN IF NOT EXISTS compatibility_key VARCHAR(64)"
        ))
        db.execute(text("DELETE FROM optimizer_state WHERE strategy_type_id = 'test-1691'"))
        db.execute(text("""
            INSERT INTO strategy_types (id, name, parameter_schema)
            VALUES ('test-1691', 'test-1691', '{"period": {"type": "int", "min": 5, "max": 50}}')
            ON CONFLICT (id) DO NOTHING
        """))
        db.execute(text("""
            INSERT INTO instruments (id, symbol, tick_size, tick_value, point_value,
                                     fee, slippage_ticks, slippage_pessimistic_ticks)
            VALUES ('test-1691', 'test-1691', 0.25, 1.0, 1.0, 0.0, 0, 0)
            ON CONFLICT (id) DO NOTHING
        """))
        db.execute(text("""
            INSERT INTO regimes (id, name)
            VALUES (1691, 'test-1691')
            ON CONFLICT (id) DO NOTHING
        """))
    yield
    with connection.sync_engine.begin() as db:
        db.execute(text("DELETE FROM optimizer_state WHERE strategy_type_id = 'test-1691'"))


class TestOptimizerSkipWritePostgres:
    """Clean cells must not rewrite optimizer_state."""

    @pytest.fixture(autouse=True)
    def _db(self, postgres_1691):
        del postgres_1691

    def test_unchanged_cell_does_not_increment_version(self):
        from src.main import RalphEngine

        key = ("test-1691", "test-1691", 1691)
        opt = _optimizer("worker-1691")
        opt.record({"period": 10}, 1.0)
        engine = RalphEngine.__new__(RalphEngine)
        engine.mode = "eval"
        engine.worker_id = "worker-1691"
        engine._research_objective_identity = "unused"
        engine.code_revision = "unused"
        engine._optimizer_compatibility_key = lambda _instrument: "test-1691-compat"
        engine.optimizer_cache = SimpleNamespace(cache={key: opt})
        engine.optimizer_state_versions = {}

        engine.save_optimizer_states()
        with connection.sync_engine.connect() as db:
            first = db.execute(text("""
                SELECT version, last_updated, observation_count
                FROM optimizer_state
                WHERE strategy_type_id = 'test-1691' AND instrument_id = 'test-1691'
                  AND regime_id = 1691 AND mode = 'eval'
            """)).one()
        assert first.version == 1
        assert opt.needs_checkpoint is False

        engine.save_optimizer_states()
        with connection.sync_engine.connect() as db:
            second = db.execute(text("""
                SELECT version, last_updated, observation_count
                FROM optimizer_state
                WHERE strategy_type_id = 'test-1691' AND instrument_id = 'test-1691'
                  AND regime_id = 1691 AND mode = 'eval'
            """)).one()
        assert second.version == 1
        assert second.last_updated == first.last_updated
        assert second.observation_count == first.observation_count

        opt.record({"period": 11}, 2.0)
        engine.save_optimizer_states()
        with connection.sync_engine.connect() as db:
            third = db.execute(text("""
                SELECT version, observation_count
                FROM optimizer_state
                WHERE strategy_type_id = 'test-1691' AND instrument_id = 'test-1691'
                  AND regime_id = 1691 AND mode = 'eval'
            """)).one()
        assert third.version == 2
        assert third.observation_count == 2
        assert opt.needs_checkpoint is False
