"""
DB-path integration tests for scripts/archetype_verify.py (issue #526).

The pure tests (test_archetype_verify.py) cover the verdict logic; this file
exercises the ~40% of the producer that touches a real DB session — the
orchestration glue the verifiers flagged as unverified:

    _load_seats  ->  _build_shadow_rows  ->  _insert_shadow_rows

Uses an in-memory SQLite database via a real SQLAlchemy session (not pg) so the
test is hermetic and runs on any host with the engine venv. SQLite is lenient on
the pg-only types (bigserial/uuid/numeric) — the producer's text()-bound SQL is
portable, which is exactly what these tests assert.

Run on dora's real py3.12 venv (the authoritative env):
    cd engine && .venv/bin/python -m pytest tests/test_archetype_verify_dbpath.py -q
"""

import argparse
import importlib.util
import json
import os
import sys
import types

import pytest

# A sibling test (e.g. tests/test_bar_export_alert.py) stubs heavy deps as bare
# MagicMocks in sys.modules at import time. If such a sibling is collected BEFORE
# this file, sys.modules['sqlalchemy'] is a non-package mock and the real
# `from sqlalchemy.orm import ...` below fails with "sqlalchemy is not a package".
# Drop any mocked sqlalchemy entry + cached submodules so the genuine package
# (present in the engine venv) loads. Real ModuleType entries are kept untouched.
for _m in [k for k in list(sys.modules) if k == "sqlalchemy" or k.startswith("sqlalchemy.")]:
    if not isinstance(sys.modules.get(_m), types.ModuleType):
        del sys.modules[_m]

sqlalchemy = pytest.importorskip("sqlalchemy")
from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402


_HERE = os.path.dirname(os.path.abspath(__file__))
_MOD_PATH = os.path.join(_HERE, "..", "..", "scripts", "archetype_verify.py")
_spec = importlib.util.spec_from_file_location("archetype_verify_dbpath", _MOD_PATH)
av = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(av)


# Minimal slices of the real schema — only the columns _load_seats SELECTs and
# _insert_shadow_rows writes. Types are SQLite-friendly stand-ins for the pg
# bigserial/uuid/numeric the migration uses; the point is the SQL path, not types.
_DDL = [
    """
    CREATE TABLE winners (
        id TEXT PRIMARY KEY,
        edge_status TEXT,
        strategy_type_id TEXT,
        instrument_id TEXT,
        parameters TEXT
    )
    """,
    """
    CREATE TABLE live_strategies (
        id INTEGER PRIMARY KEY,
        role TEXT,
        is_enabled INTEGER,
        execution_status TEXT,
        inherited_status TEXT,
        contract_size REAL,
        winner_id TEXT,
        matched_trades INTEGER,
        t0_count INTEGER,
        t1_count INTEGER,
        t2_count INTEGER,
        regime_buckets_covered INTEGER,
        last_signal_time TEXT
    )
    """,
    """
    CREATE TABLE archetype_shadow_verdicts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        run_at TEXT DEFAULT CURRENT_TIMESTAMP,
        archetype_key TEXT NOT NULL,
        key_schema_version TEXT,
        execution_fingerprint TEXT,
        fingerprint_schema_version TEXT,
        live_strategy_id INTEGER NOT NULL,
        winner_id TEXT,
        instrument_root TEXT,
        entry_mechanic TEXT,
        bracket_band TEXT,
        contract_scale TEXT,
        pooled_matched INTEGER,
        pooled_t0 INTEGER,
        pooled_t1 INTEGER,
        pooled_t2 INTEGER,
        pooled_regimes INTEGER,
        distinct_seats INTEGER,
        pooled_t1_rate REAL,
        archetype_status TEXT,
        seat_matched INTEGER,
        seat_t0 INTEGER,
        seat_t1 INTEGER,
        seat_t1_rate REAL,
        seat_execution_status TEXT,
        seat_edge_status TEXT,
        inherited_status TEXT,
        inherit_reason TEXT,
        gold_gated INTEGER DEFAULT 0,
        soak_outcome TEXT
    )
    """,
]


def _winner(wid, instrument, stype="donchian", sl_ticks=10, edge="edge_validated"):
    return {
        "id": wid,
        "edge_status": edge,
        "strategy_type_id": stype,
        "instrument_id": instrument,
        "parameters": json.dumps({"sl_ticks": sl_ticks}),
    }


def _seat(sid, wid, role="bench", matched=10, t1=10, t0=0, t2=0,
          contract_size=1.0, execution_status="verifying", regimes=2,
          is_enabled=True, inherited_status=None):
    return {
        "id": sid, "role": role, "is_enabled": is_enabled,
        "execution_status": execution_status, "inherited_status": inherited_status,
        "contract_size": contract_size, "winner_id": wid,
        "matched_trades": matched, "t0_count": t0, "t1_count": t1,
        "t2_count": t2, "regime_buckets_covered": regimes,
    }


@pytest.fixture()
def db():
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        for ddl in _DDL:
            conn.execute(text(ddl))
    Session = sessionmaker(bind=engine)
    session = Session()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _seed(db, winners, seats):
    for w in winners:
        db.execute(text(
            "INSERT INTO winners (id, edge_status, strategy_type_id, instrument_id, parameters) "
            "VALUES (:id, :edge_status, :strategy_type_id, :instrument_id, :parameters)"
        ), w)
    for s in seats:
        db.execute(text(
            "INSERT INTO live_strategies (id, role, is_enabled, execution_status, inherited_status, contract_size, winner_id, "
            "matched_trades, t0_count, t1_count, t2_count, regime_buckets_covered) VALUES "
            "(:id, :role, :is_enabled, :execution_status, :inherited_status, :contract_size, :winner_id, :matched_trades, "
            ":t0_count, :t1_count, :t2_count, :regime_buckets_covered)"
        ), s)
    db.commit()


def _args(strategy_id=None, limit=None):
    return argparse.Namespace(dry_run=False, strategy_id=strategy_id, limit=limit)


def _build_cohort(db):
    # 4 bench seats forming a verifiable MNQ archetype: the #736 gate requires >=3
    # contributors with a persisted 'execution_verified' verdict (seats 2,3,4), while
    # decide_inheritance requires the inheritance CANDIDATE's own status be
    # 'verifying'/'pending' — so seat 1 stays 'verifying' and is the candidate that
    # reaches inherit_execution_verified. The archetype thus has 4 distinct seats,
    # pooled_matched 40, verified_seats 3. Plus 1 lone gold bench seat whose archetype
    # cannot clear the >=3-distinct-seats floor (post-#473 it runs the NORMAL
    # inheritance logic and lands on "archetype not verified", NOT a gold gate); and
    # 1 LIVE seat (must be excluded by the bench-only _load_seats filter).
    winners = [
        _winner("w-mnq-1", "MNQ.v.0"),
        _winner("w-mnq-2", "MNQ.v.0"),
        _winner("w-mnq-3", "MNQ.v.0"),
        _winner("w-mnq-4", "MNQ.v.0"),
        _winner("w-gold-1", "GC.v.0"),
        _winner("w-live-1", "ES.v.0"),
    ]
    seats = [
        _seat(1, "w-mnq-1"),  # inheritance candidate: stays 'verifying'
        _seat(2, "w-mnq-2", execution_status="execution_verified"),
        _seat(3, "w-mnq-3", execution_status="execution_verified"),
        _seat(4, "w-mnq-4", execution_status="execution_verified"),
        _seat(10, "w-gold-1", matched=8, t1=8),
        _seat(99, "w-live-1", role="live"),  # excluded
    ]
    _seed(db, winners, seats)


def _build_gold_verifiable_cohort(db):
    # 4 gold bench seats sharing one archetype that clears every pooled floor:
    # the #736 gate needs >=3 contributors with a persisted 'execution_verified'
    # verdict (seats 202,203,204), and decide_inheritance needs the candidate's own
    # status be 'verifying'/'pending' — so seat 201 stays 'verifying' and is the
    # inheritance candidate that reaches inherit_execution_verified. Post-#473 the
    # gold flag is observability-only and no longer short-circuits the verdict, so the
    # 201 candidate inherits exactly as a non-gold archetype would.
    winners = [
        _winner("w-gc-1", "GC.v.0"),
        _winner("w-gc-2", "GC.v.0"),
        _winner("w-gc-3", "GC.v.0"),
        _winner("w-gc-4", "GC.v.0"),
    ]
    seats = [
        _seat(201, "w-gc-1"),  # inheritance candidate: stays 'verifying'
        _seat(202, "w-gc-2", execution_status="execution_verified"),
        _seat(203, "w-gc-3", execution_status="execution_verified"),
        _seat(204, "w-gc-4", execution_status="execution_verified"),
    ]
    _seed(db, winners, seats)


def test_load_seats_returns_only_bench(db):
    _build_cohort(db)
    seats = av._load_seats(db, _args())
    ids = sorted(av._row_get(s, "id") for s in seats)
    assert ids == [1, 2, 3, 4, 10], "role='live' seat 99 must be excluded; only bench rows load"


def test_load_seats_limit_and_strategy_filters(db):
    _build_cohort(db)
    assert len(av._load_seats(db, _args(limit=2))) == 2
    only = av._load_seats(db, _args(strategy_id=10))
    assert [av._row_get(s, "id") for s in only] == [10]


def test_load_seats_excludes_disabled_historical_bench_rows(db):
    _seed(
        db,
        [_winner("w-disabled", "MNQ.v.0")],
        [_seat(777, "w-disabled", execution_status="execution_verified", is_enabled=False)],
    )
    assert av._load_seats(db, _args()) == []


def test_build_shadow_rows_pools_and_runs_normal_logic_for_gold(db):
    _build_cohort(db)
    seats = av._load_seats(db, _args())
    rows, pooled_by_key, skipped = av._build_shadow_rows(seats)

    assert skipped == 0
    assert len(rows) == 5  # 4 MNQ + 1 gold; live seat already filtered out

    by_id = {r["live_strategy_id"]: r for r in rows}

    # The 4 MNQ seats share one archetype that clears every floor, including the #736
    # verified-seats floor (seats 2,3,4 are execution_verified).
    mnq_keys = {by_id[i]["archetype_key"] for i in (1, 2, 3, 4)}
    assert len(mnq_keys) == 1
    mnq_key = mnq_keys.pop()
    assert pooled_by_key[mnq_key]["status"] == "archetype_verified", pooled_by_key[mnq_key]["reason"]
    assert by_id[1]["archetype_status"] == "archetype_verified"
    assert by_id[1]["pooled_matched"] == 40
    assert by_id[1]["distinct_seats"] == 4

    # The lone gold seat is STILL flagged gold_gated (observability preserved), but post-#473
    # it is no longer short-circuited on that flag — it runs the normal inheritance logic and
    # lands on "archetype not verified" because its archetype has only 1 distinct seat.
    assert by_id[10]["gold_gated"] is True
    assert by_id[10]["inherited_status"] == "not_inherited"
    assert by_id[10]["inherit_reason"] == "archetype not verified"
    assert "gold" not in by_id[10]["inherit_reason"]

    # Seat 1 stays 'verifying' (edge_validated + own evidence clears floor) so it is the
    # inheritance candidate that inherits the verified archetype's verdict.
    assert by_id[1]["inherited_status"] == "inherit_execution_verified"
    # An already-execution_verified contributor (seat 2) is NOT itself an inheritance
    # candidate — decide_inheritance gates that branch out by design.
    assert by_id[2]["inherited_status"] == "not_inherited"
    assert by_id[2]["inherit_reason"] == "seat status execution_verified not an inheritance candidate"


def test_build_shadow_rows_gold_archetype_inherits_when_floors_clear(db):
    # The core of the un-gate: a gold archetype that clears every pooled floor reaches
    # inherit_execution_verified through the DB path, exactly as a non-gold archetype would.
    # gold_gated stays True on the row for observability but no longer blocks the verdict.
    _build_gold_verifiable_cohort(db)
    seats = av._load_seats(db, _args())
    rows, pooled_by_key, skipped = av._build_shadow_rows(seats)

    assert skipped == 0
    assert len(rows) == 4

    by_id = {r["live_strategy_id"]: r for r in rows}
    gc_keys = {by_id[i]["archetype_key"] for i in (201, 202, 203, 204)}
    assert len(gc_keys) == 1
    gc_key = gc_keys.pop()
    assert pooled_by_key[gc_key]["status"] == "archetype_verified", pooled_by_key[gc_key]["reason"]

    # All 4 gold seats share the verified archetype and stay gold_gated for observability.
    for sid in (201, 202, 203, 204):
        assert by_id[sid]["gold_gated"] is True, "gold flag is still recorded for observability"
        assert by_id[sid]["instrument_root"] == "GC"
        assert by_id[sid]["archetype_status"] == "archetype_verified"

    # The 'verifying' candidate (201) inherits the verdict through the DB path, exactly as a
    # non-gold archetype would — proving gold no longer short-circuits inheritance.
    assert by_id[201]["inherited_status"] == "inherit_execution_verified"
    assert "would inherit" in by_id[201]["inherit_reason"]

    # The execution_verified contributors (202,203,204) are not themselves inheritance
    # candidates — decide_inheritance gates that branch out by design.
    for sid in (202, 203, 204):
        assert by_id[sid]["inherited_status"] == "not_inherited"
        assert by_id[sid]["inherit_reason"] == "seat status execution_verified not an inheritance candidate"


def test_insert_shadow_rows_persists_round_trip(db):
    _build_cohort(db)
    seats = av._load_seats(db, _args())
    rows, _pooled, _skipped = av._build_shadow_rows(seats)

    av._insert_shadow_rows(db, rows)
    db.commit()

    total = db.execute(text("SELECT count(*) FROM archetype_shadow_verdicts")).scalar()
    assert total == 5

    verified = db.execute(text(
        "SELECT count(*) FROM archetype_shadow_verdicts WHERE archetype_status='archetype_verified'"
    )).scalar()
    assert verified == 4  # one row per MNQ seat in the verified archetype (4 seats)

    gold = db.execute(text(
        "SELECT instrument_root FROM archetype_shadow_verdicts WHERE gold_gated = 1"
    )).fetchall()
    assert [r[0] for r in gold] == ["GC"]


def test_build_shadow_rows_counts_skip_on_row_error(db, monkeypatch):
    # A row that raises mid-loop must increment `skipped` and be dropped from `rows`
    # (not silently swallowed) — this is the counter that feeds should_alarm_on_skips
    # and, above the threshold, the producer's non-zero exit + the wrapper's FAILED page.
    _build_cohort(db)
    seats = av._load_seats(db, _args())
    orig = av.decide_inheritance

    def boom(seat, status, gold):
        if (seat.get("id") if isinstance(seat, dict) else None) == 10:
            raise RuntimeError("injected row error")
        return orig(seat, status, gold)

    monkeypatch.setattr(av, "decide_inheritance", boom)
    rows, _pooled, skipped = av._build_shadow_rows(seats)
    assert skipped >= 1
    assert all(r["live_strategy_id"] != 10 for r in rows), "errored seat must be dropped, not partially recorded"


def test_inheritance_enabled_has_guarded_writer_and_env_kill_switch():
    assert av.INHERITANCE_ENABLED is True
    with open(_MOD_PATH) as f:
        source = f.read()
    assert "RALPH_ARCHETYPE_INHERITANCE_ENABLED" in source
    assert "inherit_archetype_bench_strategy" in source


def test_full_main_path_is_money_safe_noop(db, monkeypatch):
    # Exercise _load_seats -> _build_shadow_rows -> _insert_shadow_rows the way main()
    # chains them, and assert the producer never writes live_strategies.execution_status.
    _build_cohort(db)
    seats = av._load_seats(db, _args())
    rows, _pooled, _skipped = av._build_shadow_rows(seats)
    av._insert_shadow_rows(db, rows)
    db.commit()

    statuses_before = db.execute(text(
        "SELECT id, execution_status FROM live_strategies ORDER BY id"
    )).fetchall()
    # Nothing in the shadow path mutates live_strategies — verify it is untouched.
    # Snapshot equals exactly what _build_cohort SEEDED (seats 2,3,4 are execution_verified).
    assert statuses_before == [
        (1, "verifying"), (2, "execution_verified"), (3, "execution_verified"),
        (4, "execution_verified"), (10, "verifying"), (99, "verifying"),
    ]
    fingerprinted = db.execute(text(
        "SELECT COUNT(*) FROM archetype_shadow_verdicts WHERE key_schema_version=:key_schema "
        "AND fingerprint_schema_version=:fp_schema AND execution_fingerprint LIKE 'sha256:%'"
    ), {"key_schema": av.ARCHETYPE_KEY_SCHEMA_VERSION,
        "fp_schema": av.EXECUTION_FINGERPRINT_SCHEMA_VERSION}).scalar()
    assert fingerprinted == len(rows)
    assert av.INHERITANCE_ENABLED is True
