"""Concurrency and rollback coverage for issue #1688."""
from __future__ import annotations

from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import threading

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from src.database.models import BanditWeight, GlobalStat, Run
import src.main as main_module


@pytest.fixture
def counter_db(tmp_path, monkeypatch):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'counters.sqlite'}",
        connect_args={"check_same_thread": False, "timeout": 30},
    )
    BanditWeight.__table__.create(engine)
    GlobalStat.__table__.create(engine)
    # Run has PostgreSQL-only JSON/ARRAY/UUID columns.  Preserve its complete
    # column list for the ORM count query, but use SQLite-compatible types.
    run_columns = ", ".join(
        f'"{column.name}" VARCHAR' + (" PRIMARY KEY" if column.primary_key else "")
        for column in Run.__table__.columns
    )
    with engine.begin() as connection:
        connection.execute(text(f"CREATE TABLE runs ({run_columns})"))
    factory = sessionmaker(bind=engine)

    @contextmanager
    def get_db():
        session = factory()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    monkeypatch.setattr(main_module, "get_db", get_db)
    yield engine
    engine.dispose()


def _engine(mode="eval"):
    engine = main_module.RalphEngine.__new__(main_module.RalphEngine)
    engine.mode = mode
    return engine


def _cell(engine, strategy="s", instrument="i", regime=1, mode=None):
    with engine.connect() as connection:
        row = connection.execute(
            BanditWeight.__table__.select().where(
                BanditWeight.strategy_type_id == strategy,
                BanditWeight.instrument_id == instrument,
                BanditWeight.regime_id == regime,
                BanditWeight.mode == (mode or "eval"),
            )
        ).mappings().one()
    return row


def test_concurrent_bandit_updates_are_exact(counter_db):
    worker = _engine()
    calls = [(i % 3 == 0) for i in range(80)]
    barrier = threading.Barrier(len(calls))

    def update(success):
        barrier.wait()
        worker.update_bandit_in_db("s", "i", 1, success)

    with ThreadPoolExecutor(max_workers=len(calls)) as pool:
        list(pool.map(update, calls))

    row = _cell(counter_db)
    successes = sum(calls)
    assert row["alpha"] == pytest.approx(1.0 + successes)
    assert row["beta"] == pytest.approx(1.0 + (len(calls) - successes))
    assert row["total_trials"] == len(calls)
    assert row["total_wins"] == successes


def test_first_insert_race_has_one_exact_cell(counter_db):
    worker = _engine()
    count = 24
    barrier = threading.Barrier(count)

    def update(_):
        barrier.wait()
        worker.update_bandit_in_db("new", "i", 2, True)

    with ThreadPoolExecutor(max_workers=count) as pool:
        list(pool.map(update, range(count)))

    with counter_db.connect() as connection:
        mode_rows = connection.execute(
            BanditWeight.__table__.select().where(
                BanditWeight.strategy_type_id == "new",
                BanditWeight.instrument_id == "i",
                BanditWeight.regime_id == 2,
                BanditWeight.mode == "eval",
            )
        ).all()
        total_rows = connection.execute(
            text("SELECT COUNT(*) FROM bandit_weights WHERE strategy_type_id = 'new'")
        ).scalar_one()
    assert len(mode_rows) == 1
    assert mode_rows[0].total_trials == count
    assert mode_rows[0].total_wins == count
    assert total_rows == 1


def test_global_counter_is_exact_and_coalesces_legacy_null(counter_db):
    with counter_db.begin() as connection:
        connection.execute(GlobalStat.__table__.insert().values(key="total_trials", value_int=None))
    worker = _engine()
    count = 64
    with ThreadPoolExecutor(max_workers=16) as pool:
        list(pool.map(lambda _: worker.increment_global_trials(), range(count)))
    assert worker.get_global_trials() == count


def test_failed_commit_rolls_back_before_retry(counter_db, monkeypatch):
    worker = _engine()
    original = main_module.get_db
    failed = False

    @contextmanager
    def get_db_once_fails():
        nonlocal failed
        with original() as session:
            real_commit = session.commit

            def commit():
                nonlocal failed
                if not failed:
                    failed = True
                    raise RuntimeError("forced commit failure")
                return real_commit()

            session.commit = commit
            yield session

    # A non-transient failure must be visible; no SQL increment may be retried
    # implicitly by the production method.
    monkeypatch.setattr(main_module, "get_db", get_db_once_fails)
    with pytest.raises(RuntimeError):
        worker.increment_global_trials()
    assert worker.get_global_trials() == 0

    monkeypatch.setattr(main_module, "get_db", original)
    worker.increment_global_trials()
    assert worker.get_global_trials() == 1


def test_count_trials_remains_run_row_count_and_mode_scoped(counter_db):
    with counter_db.begin() as connection:
        connection.execute(text("""
            INSERT INTO runs
                (id, strategy_type_id, instrument_id, regime_id,
                 optimization_mode, dataset_hash, objective_identity)
            VALUES
                ('r1', 's', 'i', 1, 'eval', 'hash', 'obj'),
                ('r2', 's', 'i', 1, 'pa', 'hash', 'obj')
        """))
    worker = _engine()
    worker._research_objective_identity = "obj"
    worker.data_loader = type("Loader", (), {"get_dataset_provenance": lambda _, __: {"dataset_hash": "hash"}})()
    worker.update_bandit_in_db("s", "i", 1, True)
    assert worker.count_trials("s", "i", 1) == 1


def test_modes_have_independent_cells(counter_db):
    eval_worker = _engine("eval")
    pa_worker = _engine("pa")
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda args: args[0].update_bandit_in_db("s", "i", 1, args[1]),
                      [(eval_worker, True), (pa_worker, False)]))
    assert _cell(counter_db, mode="eval")["total_wins"] == 1
    assert _cell(counter_db, mode="pa")["total_wins"] == 0
