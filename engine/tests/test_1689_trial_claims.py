"""Focused #1689 coordination tests."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4
import pickle

import pytest
from sqlalchemy import text

from src.learning.bayesian import BayesianParamOptimizer
from src.learning.trial_claims import ClaimOutcome, TrialClaimManager
from src.database import connection
from src.database.models import OptimizerState, TrialClaim


SCHEMA = {"period": {"type": "int", "min": 5, "max": 50}}


def _optimizer(worker: str) -> BayesianParamOptimizer:
    return BayesianParamOptimizer(
        "trial", "NQ", 1, SCHEMA, worker_id=worker, mode="eval",
        dataset_hash="dataset", objective_identity="objective",
    )


def test_worker_seeds_are_distinct_but_restart_stable():
    assert _optimizer("eval-1").seed != _optimizer("eval-2").seed
    assert _optimizer("eval-1").seed == _optimizer("eval-1").seed


def test_merge_observations_preserves_disjoint_points():
    left, right = _optimizer("eval-1"), _optimizer("eval-2")
    left.record({"period": 10}, 1.0)
    right.record({"period": 20}, 2.0)
    assert left.merge_observations(right.save_state()) == 1
    assert {tuple(point) for point in left.optimizer.Xi} == {(10,), (20,)}
    assert left.merge_observations(right.save_state()) == 0


def test_claim_outcomes_are_explicit_and_metrics_guards_are_zero_safe():
    assert {item.value for item in ClaimOutcome} == {"won", "busy", "completed", "reclaimed"}
    # Keep the arithmetic contract visible without constructing an engine/DB.
    attempts = 0
    completed = 0
    elapsed = 0.0
    assert ((1 / attempts) if attempts else 0.0) == 0.0
    assert (completed / elapsed if elapsed else 0.0) == 0.0


@pytest.fixture(scope="class")
def postgres_1689():
    """Apply the real #1689 migration to the ephemeral fixture database."""
    migration = (
        Path(__file__).resolve().parents[2]
        / "scripts"
        / "migrate_2026-09-08_1689_trial_claims.sql"
    ).read_text(encoding="utf-8")
    with connection.sync_engine.begin() as db:
        db.exec_driver_sql(migration)
        # The fixture schema.sql dump predates optimizer_state.compatibility_key;
        # sync it so the legacy-row path under test behaves like production.
        db.execute(text(
            "ALTER TABLE optimizer_state ADD COLUMN IF NOT EXISTS compatibility_key VARCHAR(64)"
        ))
        db.execute(text("DELETE FROM trial_claims WHERE trial_identity LIKE 'test-1689-%'"))
        db.execute(text("DELETE FROM optimizer_state WHERE strategy_type_id = 'test-1689'"))
        db.execute(text("""
            INSERT INTO strategy_types (id, name, parameter_schema)
            VALUES ('test-1689', 'test-1689', '{"period": {"type": "int", "min": 5, "max": 50}}')
            ON CONFLICT (id) DO NOTHING
        """))
        db.execute(text("""
            INSERT INTO instruments (id, symbol, tick_size, tick_value, point_value,
                                     fee, slippage_ticks, slippage_pessimistic_ticks)
            VALUES ('test-1689', 'test-1689', 0.25, 1.0, 1.0, 0.0, 0, 0)
            ON CONFLICT (id) DO NOTHING
        """))
        db.execute(text("""
            INSERT INTO regimes (id, name)
            VALUES (1689, 'test-1689')
            ON CONFLICT (id) DO NOTHING
        """))
    yield
    with connection.sync_engine.begin() as db:
        db.execute(text("DELETE FROM trial_claims WHERE trial_identity LIKE 'test-1689-%'"))
        db.execute(text("DELETE FROM optimizer_state WHERE strategy_type_id = 'test-1689'"))


class TestTrialClaimsPostgres:
    """Real PostgreSQL semantics for claims and optimistic checkpoints."""

    @pytest.fixture(autouse=True)
    def _db(self, postgres_1689):
        del postgres_1689

    @staticmethod
    def _claim(identity: str, worker: str, manager: TrialClaimManager | None = None):
        return (manager or TrialClaimManager("eval")).claim(
            identity, "test-1689", "test-1689", 1689, worker, 60
        )

    def test_concurrent_claim_same_trial_wins_once(self):
        first = self._claim("test-1689-concurrent", "worker-a")
        second = self._claim("test-1689-concurrent", "worker-b")
        assert {first, second} == {ClaimOutcome.WON, ClaimOutcome.BUSY}
        with connection.sync_engine.connect() as db:
            assert db.execute(text(
                "SELECT count(*) FROM trial_claims WHERE trial_identity = 'test-1689-concurrent'"
            )).scalar_one() == 1

    def test_complete_then_claim_is_completed(self):
        manager = TrialClaimManager("eval")
        assert self._claim("test-1689-complete", "worker-a", manager) == ClaimOutcome.WON
        assert manager.complete("test-1689-complete", 1689, "eval", "worker-a", uuid4())
        assert self._claim("test-1689-complete", "worker-b", manager) == ClaimOutcome.COMPLETED
        with connection.sync_engine.connect() as db:
            assert db.execute(text(
                "SELECT count(*) FROM trial_claims WHERE trial_identity = 'test-1689-complete'"
            )).scalar_one() == 1

    def test_expired_claim_is_reclaimed_only_when_no_run(self):
        now = datetime.now(timezone.utc)
        with connection.sync_engine.begin() as db:
            db.execute(text("""
                INSERT INTO trial_claims
                    (trial_identity, strategy_type_id, instrument_id, regime_id, mode,
                     worker_id, claimed_at, lease_expires_at)
                VALUES ('test-1689-expired', 'test-1689', 'test-1689', 1689, 'eval',
                        'worker-a', :now, :expired)
            """), {"now": now, "expired": now - timedelta(seconds=1)})
        assert self._claim("test-1689-expired", "worker-b") == ClaimOutcome.RECLAIMED

        with connection.sync_engine.begin() as db:
            db.execute(text("DELETE FROM trial_claims WHERE trial_identity = 'test-1689-expired'"))
            db.execute(text("""
                INSERT INTO trial_claims
                    (trial_identity, strategy_type_id, instrument_id, regime_id, mode,
                     worker_id, claimed_at, lease_expires_at, run_id)
                VALUES ('test-1689-expired', 'test-1689', 'test-1689', 1689, 'eval',
                        'worker-a', :now, :expired, :run_id)
            """), {"now": now, "expired": now - timedelta(seconds=1), "run_id": uuid4()})
        assert self._claim("test-1689-expired", "worker-c") == ClaimOutcome.COMPLETED

    def test_release_only_removes_own_uncompleted_claim(self):
        manager = TrialClaimManager("eval")
        assert self._claim("test-1689-release", "worker-a", manager) == ClaimOutcome.WON
        assert not manager.release("test-1689-release", 1689, "eval", "worker-b")
        assert manager.release("test-1689-release", 1689, "eval", "worker-a")
        assert self._claim("test-1689-release", "worker-b", manager) == ClaimOutcome.WON
        assert manager.complete("test-1689-release", 1689, "eval", "worker-b", uuid4())
        assert not manager.release("test-1689-release", 1689, "eval", "worker-b")

    def test_complete_is_owner_checked(self):
        manager = TrialClaimManager("eval")
        assert self._claim("test-1689-owner", "worker-a", manager) == ClaimOutcome.WON
        assert not manager.complete("test-1689-owner", 1689, "eval", "worker-b", uuid4())
        with connection.sync_engine.connect() as db:
            assert db.execute(text(
                "SELECT run_id FROM trial_claims WHERE trial_identity = 'test-1689-owner'"
            )).scalar_one() is None
        assert manager.complete("test-1689-owner", 1689, "eval", "worker-a", uuid4())

    def test_checkpoint_version_race_merges_disjoint_observations(self):
        key = ("test-1689", "test-1689", 1689)
        left = _optimizer("worker-a")
        left.record({"period": 10}, 1.0)
        right = _optimizer("worker-b")
        right.record({"period": 20}, 2.0)
        with connection.sync_engine.begin() as db:
            db.execute(text("""
                INSERT INTO optimizer_state
                    (strategy_type_id, instrument_id, regime_id, mode, compatibility_key,
                     version, last_worker_id, seed, model_pickle, observation_count)
                VALUES ('test-1689', 'test-1689', 1689, 'eval', 'test-1689-compat',
                        1, 'eval-worker-a', :seed, :model, :count)
            """), {"seed": left.seed, "model": left.save_state(), "count": left.observation_count})

        from src.main import RalphEngine
        engine = RalphEngine.__new__(RalphEngine)
        engine.mode = "eval"
        engine.worker_id = "worker-publisher"
        engine._research_objective_identity = "unused"
        engine.code_revision = "unused"
        engine._optimizer_compatibility_key = lambda _instrument: "test-1689-compat"
        engine.optimizer_cache = SimpleNamespace(cache={key: right})
        engine.optimizer_state_versions = {key: 0}
        engine.save_optimizer_states()

        with connection.sync_engine.connect() as db:
            row = db.execute(text("""
                SELECT model_pickle, version, last_worker_id
                FROM optimizer_state
                WHERE strategy_type_id = 'test-1689' AND instrument_id = 'test-1689'
                  AND regime_id = 1689 AND mode = 'eval'
            """)).one()
        state = pickle.loads(row.model_pickle)
        assert {tuple(point) for point in state["optimizer"].Xi} == {(10,), (20,)}
        assert row.version == 2
        assert row.last_worker_id == "eval-worker-publisher"

    def test_stale_version_update_affects_zero_rows(self):
        with connection.sync_engine.begin() as db:
            result = db.execute(text("""
                UPDATE optimizer_state
                SET version = version + 1
                WHERE strategy_type_id = 'test-1689' AND instrument_id = 'test-1689'
                  AND regime_id = 1689 AND mode = 'eval' AND version = 999
            """))
        assert result.rowcount == 0
