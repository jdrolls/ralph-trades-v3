"""Verified evidence refresh: real SQL selection and compare-and-swap regressions."""
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, text

spec = importlib.util.spec_from_file_location(
    "anchor_verifier", Path(__file__).resolve().parents[2] / "scripts/execution_verify.py")
xv = importlib.util.module_from_spec(spec)
spec.loader.exec_module(xv)


@pytest.fixture
def db(monkeypatch):
    engine = create_engine("sqlite://")
    with engine.connect() as connection:
        connection.execute(text("""
            CREATE TABLE live_strategies (
              id INTEGER PRIMARY KEY, winner_id TEXT, sim_account_id INTEGER,
              role TEXT, is_enabled BOOLEAN, execution_status TEXT, inherited_status TEXT,
              contract_size REAL, session_start TEXT, session_end TEXT, trading_days TEXT,
              execution_evidence_reset_at TEXT, session_entry_model TEXT, entry_timing_mode TEXT,
              evidence_entry_model TEXT, t0_count INTEGER, t1_count INTEGER, t2_count INTEGER,
              matched_trades INTEGER, unmatched_bt INTEGER, unmatched_live INTEGER,
              regime_buckets_covered INTEGER, regime_buckets_seen TEXT, pnl_gap REAL,
              fail_reason TEXT, execution_verified_at TEXT)
        """))
        connection.execute(text("""
            CREATE TABLE winners (id TEXT PRIMARY KEY, strategy_type_id TEXT,
              instrument_id TEXT, parameters TEXT, best_session TEXT)
        """))
        connection.execute(text("INSERT INTO winners VALUES ('winner', 'trend', 'GC.v.0', '{}', NULL)"))
        connection.execute(text("""
            INSERT INTO live_strategies
              (id, winner_id, sim_account_id, role, is_enabled, execution_status,
               contract_size, session_entry_model, entry_timing_mode, matched_trades,
               regime_buckets_covered, regime_buckets_seen)
            VALUES (1, 'winner', 5, 'bench', true, 'execution_verified', 1,
                    'calendar_day', 'next_bar', 10, 1, NULL)
        """))
        connection.commit()
        monkeypatch.setattr(xv, "_has_gate_version_column", lambda db: False)
        yield connection
    engine.dispose()


def seat(db):
    return dict(db.execute(text("SELECT * FROM live_strategies WHERE id=1")).mappings().one())


def persist(db, original, status="execution_verified"):
    xv._persist(db, sid=1, current_status="execution_verified", verdict=status,
                t0=0, t1=0, t2=0, matched=14, unmatched_bt=2, unmatched_live=0,
                regimes=2, pnl_gap=0, fail_reason=None, dry_run=False,
                regime_labels="chop,trend", source_identity=xv._anchor_identity(original))


def test_default_cohort_refreshes_independent_verified_bench_only(db):
    args = SimpleNamespace(strategy_id=None, live_monitor=False, include_failed=False, limit=None)
    assert [row.id for row in xv._load_seats(db, args)] == [1]
    for column, value in [("inherited_status", "inherited_from_archetype"),
                          ("role", "live"), ("is_enabled", False),
                          ("execution_status", "exec_failed")]:
        original = seat(db)[column]
        db.execute(text(f"UPDATE live_strategies SET {column}=:v"), {"v": value})
        assert xv._load_seats(db, args) == []
        db.execute(text(f"UPDATE live_strategies SET {column}=:v"), {"v": original})
    db.execute(text("UPDATE live_strategies SET execution_status='exec_failed'"))
    args.include_failed = True
    assert [row.id for row in xv._load_seats(db, args)] == [1]


def test_refresh_persists_new_measured_regimes_and_can_revoke_a_pass(db):
    original = seat(db)
    persist(db, original)
    assert seat(db)["regime_buckets_seen"] == "chop,trend"
    assert seat(db)["matched_trades"] == 14
    persist(db, original, status="verifying")
    assert seat(db)["execution_verified_at"] is None
    assert seat(db)["execution_status"] == "verifying"


@pytest.mark.parametrize("column,value", [
    ("role", "live"), ("is_enabled", False), ("execution_status", "verifying"),
    ("inherited_status", "inherited_from_archetype"), ("winner_id", "replacement"),
    ("sim_account_id", 6), ("contract_size", 0.1), ("session_start", "09:30"),
    ("session_end", "12:00"), ("trading_days", "Mon,Tue"),
    ("execution_evidence_reset_at", "2026-09-14"),
    ("session_entry_model", "session_reset"), ("entry_timing_mode", "bar_close"),
])
def test_refresh_rejects_a_changed_scored_identity(db, column, value):
    original = seat(db)
    db.execute(text(f"UPDATE live_strategies SET {column}=:v WHERE id=1"), {"v": value})
    with pytest.raises(RuntimeError, match="touched 0 rows"):
        persist(db, original)
    assert seat(db)["matched_trades"] == 10
    assert seat(db)[column] == value


def test_defer_preserves_identity_for_the_same_guarded_write(db):
    original = seat(db)
    result = xv._defer_result_dict(original, "defer: no signals")
    assert result["source_identity"] == xv._anchor_identity(original)
    xv.persist_seat_result(db, result, SimpleNamespace(dry_run=False))
    assert seat(db)["execution_status"] == "verifying"
    assert seat(db)["regime_buckets_seen"] is None


def test_loader_threads_entry_timing_and_account_identity(db, monkeypatch):
    monkeypatch.setattr(xv, "_load_roundtrips_for_seat", lambda *a, **kw: (None, []))
    original = seat(db)
    scored = xv._seat_to_dict(original, db, None, None)
    assert xv._anchor_identity(scored) == xv._anchor_identity(original)


def test_verified_refresh_rejects_missing_identity(db):
    with pytest.raises(RuntimeError, match="requires its scored identity"):
        xv._persist(db, 1, "execution_verified", "execution_verified", 0, 0, 0, 14,
                    0, 0, 2, 0, None, False)
