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
from datetime import datetime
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
        -- #1517: the label identities behind the count. Declared `text` here for the same
        -- reason the migration declares it `text` in Postgres — a `jsonb` column written
        -- through the repo's CAST-AS-jsonb bind pattern evaluates to the INTEGER 0 under
        -- SQLite, which would make this hermetic test silently stop proving anything.
        -- (No colon-prefixed token in this comment: SQLAlchemy text() parses one as a
        -- bind parameter even inside a SQL comment and the whole DDL then fails to run.)
        regime_buckets_seen TEXT,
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
        seat_t2 INTEGER,
        seat_regimes INTEGER,
        seat_t1_rate REAL,
        seat_execution_status TEXT,
        seat_edge_status TEXT,
        inherited_status TEXT,
        inherit_reason TEXT,
        gold_gated INTEGER DEFAULT 0,
        soak_outcome TEXT,
        seat_regime_labels TEXT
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
          is_enabled=True, inherited_status=None, regime_labels=None):
    return {
        "id": sid, "role": role, "is_enabled": is_enabled,
        "execution_status": execution_status, "inherited_status": inherited_status,
        "contract_size": contract_size, "winner_id": wid,
        "matched_trades": matched, "t0_count": t0, "t1_count": t1,
        "t2_count": t2, "regime_buckets_covered": regimes,
        # #1517: default None reproduces pre-migration evidence, which every existing
        # test in this file relies on staying verdict-identical.
        "regime_buckets_seen": regime_labels,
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
            "matched_trades, t0_count, t1_count, t2_count, regime_buckets_covered, regime_buckets_seen) VALUES "
            "(:id, :role, :is_enabled, :execution_status, :inherited_status, :contract_size, :winner_id, :matched_trades, "
            ":t0_count, :t1_count, :t2_count, :regime_buckets_covered, :regime_buckets_seen)"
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


def test_lifetime_evidence_db_path_keeps_rotated_off_verified_seats(db):
    # #1326: current cohort has one seat; two ledger-only seats retain their credit.
    _seed(db, [_winner("w-current", "MNQ.v.0")], [
        _seat(1, "w-current", execution_status="execution_verified", regimes=2),
    ])
    key = av.derive_archetype_key("MNQ.v.0", 1.0, "donchian", "standard", 10)
    fingerprint = av.derive_execution_fingerprint(key)
    for sid, winner in ((2, "w-old-2"), (3, "w-old-3")):
        db.execute(text(
            "INSERT INTO archetype_shadow_verdicts (archetype_key, execution_fingerprint, "
            "live_strategy_id, winner_id, pooled_regimes, seat_regimes, seat_matched, seat_t0, "
            "seat_t1, seat_t2, seat_execution_status) VALUES "
            "(:key, :fingerprint, :sid, :winner, 2, 2, 10, 0, 10, 0, 'execution_verified')"
        ), {"key": key, "fingerprint": fingerprint, "sid": sid, "winner": winner})
    db.commit()

    lifetime = av._load_lifetime_evidence(db, _args())
    rows, pooled_by_key, skipped = av._build_shadow_rows(av._load_seats(db, _args()), lifetime)
    assert skipped == 0
    assert len(rows) == 1
    assert pooled_by_key[key]["distinct_seats"] == 3
    assert pooled_by_key[key]["status"] == "archetype_verified"


def test_lifetime_only_key_appears_in_pooled_results(db):
    # #1326: a rotated-off archetype has no shadow row this run but remains pooled.
    key = "NQ|standard|stop_breakout|wide"
    db.execute(text(
        "INSERT INTO archetype_shadow_verdicts (archetype_key, execution_fingerprint, live_strategy_id, "
        "winner_id, pooled_regimes, seat_regimes, seat_matched, seat_t0, seat_t1, seat_t2, "
        "seat_execution_status) VALUES (:key, :fingerprint, 50, 'w-old', 2, 2, 10, 0, 10, 0, "
        "'execution_verified')"
    ), {"key": key, "fingerprint": av.derive_execution_fingerprint(key)})
    db.commit()

    lifetime = av._load_lifetime_evidence(db, _args())
    rows, pooled_by_key, skipped = av._build_shadow_rows([], lifetime)
    assert skipped == 0
    assert rows == []
    assert key in pooled_by_key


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


# ── #1326: behavioural coverage of the certification latch in ──────────────────
# _persist_live_archetype_state. The certificate/event machinery is pg-specific
# (ON CONFLICT ... RETURNING, CAST(:x AS jsonb), now()), so SQLite cannot host it.
# This fake replays the exact query sequence the function issues and captures the
# params bound to the archetype_verdicts upsert and the event insert — the two
# writes an operator and inherit_archetype_bench_strategy() actually read.
# A source-regex test proves the branch EXISTS; only this proves it BEHAVES.

class _LatchFakeResult:
    def __init__(self, rows):
        self._rows = rows

    def mappings(self):
        return self

    def all(self):
        return list(self._rows)

    def first(self):
        return self._rows[0] if self._rows else None

    def one(self):
        return self._rows[0]

    def scalar(self):
        if not self._rows:
            return None
        row = self._rows[0]
        return row["id"] if isinstance(row, dict) and "id" in row else row


class _LatchFakeDB:
    """Replays the certificate/event reads _persist_live_archetype_state performs."""

    def __init__(self, *, ever_certified, prior_lifecycle):
        self.ever_certified = ever_certified
        self.prior_lifecycle = prior_lifecycle
        self.verdict_upserts = []
        self.event_inserts = []
        self.sweep_sql = None

    def execute(self, stmt, params=None):
        sql = " ".join(str(stmt).split())
        if sql.startswith("UPDATE archetype_verdicts av SET status='archetype_unverified'"):
            self.sweep_sql = sql
            return _LatchFakeResult([])
        if sql.startswith("INSERT INTO archetype_verdicts"):
            self.verdict_upserts.append(dict(params or {}))
            return _LatchFakeResult([])
        if "execution_fingerprint <> :fingerprint" in sql:
            return _LatchFakeResult([])                      # nothing superseded
        if sql.startswith("SELECT id FROM archetype_certificates"):
            return _LatchFakeResult([{"id": 7}] if self.ever_certified else [])
        if "SELECT 1 FROM archetype_certificate_events" in sql:
            return _LatchFakeResult([1] if self.ever_certified else [])
        if sql.startswith("INSERT INTO archetype_certificates"):
            return _LatchFakeResult([{"id": 7}])
        if sql.startswith("SELECT id,superseded_at FROM archetype_certificates"):
            return _LatchFakeResult([{"id": 7, "superseded_at": None}])
        if sql.startswith("SELECT id,event_type,resulting_lifecycle"):
            if self.prior_lifecycle is None:
                return _LatchFakeResult([])
            return _LatchFakeResult([{
                "id": 42, "event_type": "certified",
                "resulting_lifecycle": self.prior_lifecycle,
                "status": "archetype_verified", "reason": "prior",
                "pooled_matched": 424, "pooled_t0": 0, "pooled_regimes": 3,
                "distinct_seats": 5, "verified_seats": 3,
                "contributing_seat_ids": [386, 401, 441, 442, 443],
                "contributing_winner_ids": ["w1"], "last_real_signal_at": None,
            }])
        if sql.startswith("INSERT INTO archetype_certificate_events"):
            self.event_inserts.append(dict(params or {}))
            return _LatchFakeResult([])
        if sql.startswith("UPDATE archetype_certificates SET superseded_at=NULL"):
            return _LatchFakeResult([])
        if sql.startswith("UPDATE live_strategies SET archetype_key"):
            return _LatchFakeResult([])
        raise AssertionError(f"unexpected SQL: {sql}")


_KEY = "MNQ|standard|stop_breakout|wide"


def _failing_pooled(reason="archetype unverified: verified seats 2 >= 3 (#736 execution_verified)"):
    return {
        "status": "archetype_unverified", "reason": reason,
        "pooled_matched": 366, "pooled_t0": 0, "pooled_t1": 300, "pooled_t2": 66,
        "pooled_regimes": 3, "distinct_seats": 4, "pooled_t1_rate": 0.8,
        "every_contributor_t0_zero": True, "verified_seats": 2,
    }


def _row(seat_id, *, status="verifying", t0=0):
    return {
        "archetype_key": _KEY, "live_strategy_id": seat_id, "winner_id": "w1",
        "seat_t0": t0, "seat_execution_status": status, "last_signal_time": None,
        "archetype_status": "archetype_unverified",
    }


def test_latch_holds_certification_when_gate_fails_without_divergence():
    """#1326 AC1: absence of evidence must not revert a certified archetype."""
    db = _LatchFakeDB(ever_certified=True, prior_lifecycle="certified")
    run_at = datetime(2026, 7, 30, 23, 55)
    counts = av._persist_live_archetype_state(
        db, [_row(441), _row(631)], {_KEY: _failing_pooled()}, run_at)

    assert counts == {"latched": 1, "diverged": 0, "reopened": 0}, counts
    assert len(db.verdict_upserts) == 1, f"expected exactly one upsert, got {len(db.verdict_upserts)}"
    upsert = db.verdict_upserts[0]
    expected_status, expected_lifecycle = "archetype_verified", "certified"
    assert upsert["status"] == expected_status, f"expected {expected_status!r}, got {upsert['status']!r}"
    assert upsert["lifecycle"] == expected_lifecycle, f"expected {expected_lifecycle!r}, got {upsert['lifecycle']!r}"
    assert upsert["latched_at"] == run_at, f"expected latched_at={run_at!r}, got {upsert['latched_at']!r}"
    assert upsert["reason"].startswith("latched: #1326"), upsert["reason"]
    # The failing gate result must survive in the reason for audit, not be erased.
    assert "verified seats 2 >= 3" in upsert["reason"], upsert["reason"]
    expected_event = "latched"
    assert db.event_inserts[0]["event_type"] == expected_event, (
        f"expected event_type={expected_event!r}, got {db.event_inserts[0]['event_type']!r}")


def test_latch_yields_to_positive_divergence_and_names_the_contributor():
    """#1326 AC1: reversion is allowed only with a verdict naming contributor + evidence."""
    db = _LatchFakeDB(ever_certified=True, prior_lifecycle="certified")
    counts = av._persist_live_archetype_state(
        db, [_row(441), _row(443, status="exec_failed")],
        {_KEY: _failing_pooled()}, datetime(2026, 7, 30, 23, 55))

    assert counts["latched"] == 0, counts
    assert counts["diverged"] == 1, counts
    upsert = db.verdict_upserts[0]
    expected_status, expected_lifecycle = "archetype_unverified", "certifying"
    assert upsert["status"] == expected_status, f"expected {expected_status!r}, got {upsert['status']!r}"
    assert upsert["lifecycle"] == expected_lifecycle, f"expected {expected_lifecycle!r}, got {upsert['lifecycle']!r}"
    assert upsert["latched_at"] is None, upsert["latched_at"]
    assert "de-certified on new divergence evidence" in upsert["reason"], upsert["reason"]
    assert "seat 443" in upsert["reason"], upsert["reason"]
    assert "status=exec_failed" in upsert["reason"], upsert["reason"]
    assert "seat 441" not in upsert["reason"], "clean contributor must not be named as divergent"
    expected_event = "reopened"
    assert db.event_inserts[0]["event_type"] == expected_event, (
        f"expected event_type={expected_event!r}, got {db.event_inserts[0]['event_type']!r}")


def test_latch_yields_to_t0_divergence():
    """#1326: a t0>0 fill-timing fatal is positive divergence and breaks the latch."""
    db = _LatchFakeDB(ever_certified=True, prior_lifecycle="certified")
    counts = av._persist_live_archetype_state(
        db, [_row(441, t0=3)], {_KEY: _failing_pooled()}, datetime(2026, 7, 30, 23, 55))
    assert counts["diverged"] == 1 and counts["latched"] == 0, counts
    assert "t0=3" in db.verdict_upserts[0]["reason"], db.verdict_upserts[0]["reason"]


def test_never_certified_archetype_is_not_latched_into_certification():
    """#1326: the latch preserves earned certification; it never manufactures it."""
    db = _LatchFakeDB(ever_certified=False, prior_lifecycle=None)
    counts = av._persist_live_archetype_state(
        db, [_row(441)], {_KEY: _failing_pooled()}, datetime(2026, 7, 30, 23, 55))
    assert counts == {"latched": 0, "diverged": 0, "reopened": 0}, counts
    upsert = db.verdict_upserts[0]
    assert upsert["status"] == "archetype_unverified", upsert["status"]
    assert upsert["lifecycle"] == "certifying", upsert["lifecycle"]
    assert upsert["latched_at"] is None, upsert["latched_at"]


def test_staleness_sweep_exempts_ever_certified_keys_at_runtime():
    """#1326 AC1: the sweep that forces absent keys to certifying must skip latched ones."""
    db = _LatchFakeDB(ever_certified=True, prior_lifecycle="certified")
    av._persist_live_archetype_state(db, [_row(441)], {_KEY: _failing_pooled()},
                                    datetime(2026, 7, 30, 23, 55))
    expected_guard = "NOT EXISTS"
    expected_certified = "e.resulting_lifecycle = 'certified'"
    assert expected_guard in db.sweep_sql, f"expected {expected_guard!r} in sweep: {db.sweep_sql}"
    assert expected_certified in db.sweep_sql, f"expected {expected_certified!r} in sweep: {db.sweep_sql}"


# ═══════════════════════════════════════════════════════════════════════════════
# #1517 — regime labels survive the real SELECT -> pool -> INSERT DB path
# ═══════════════════════════════════════════════════════════════════════════════


def test_regime_labels_round_trip_the_db_path_and_union_across_seats(db):
    """End-to-end: three seats each spanning ONE regime, but three DIFFERENT ones.

    This is the #1517 defect exercised through the real SQL path, not the pure function:
    _load_seats must SELECT the labels, _build_shadow_rows must carry them, the pooler must
    union them, and _insert_shadow_rows must persist each seat's own set into the ledger.

    Pre-fix, pooled_regimes = max(1,1,1) = 1 and the archetype stayed unverified forever.
    """
    winners = [_winner(f"w-rty-{i}", "RTY.v.0") for i in range(1, 4)]
    seats = [
        _seat(21, "w-rty-1", execution_status="execution_verified", regimes=1,
              regime_labels="low_vol"),
        _seat(22, "w-rty-2", execution_status="execution_verified", regimes=1,
              regime_labels="high_vol"),
        _seat(23, "w-rty-3", execution_status="execution_verified", regimes=1,
              regime_labels="trend"),
    ]
    _seed(db, winners, seats)

    rows, pooled_by_key, skipped = av._build_shadow_rows(av._load_seats(db, _args()))
    assert skipped == 0
    key = rows[0]["archetype_key"]
    pooled = pooled_by_key[key]

    assert pooled["pooled_regimes"] == 3, pooled["reason"]
    assert pooled["pooled_regime_labels"] == "high_vol,low_vol,trend"
    assert pooled["status"] == "archetype_verified", pooled["reason"]

    av._insert_shadow_rows(db, rows)
    db.commit()

    # The persisted ledger value must be the readable canonical TEXT, not the integer 0 a
    # CAST(:x AS jsonb) bind would collapse to under SQLite. This assertion is the guard
    # that keeps the column's dialect choice honest.
    persisted = db.execute(text(
        "SELECT live_strategy_id, seat_regime_labels FROM archetype_shadow_verdicts "
        "ORDER BY live_strategy_id"
    )).fetchall()
    assert [(r[0], r[1]) for r in persisted] == [
        (21, "low_vol"), (22, "high_vol"), (23, "trend"),
    ]


def test_unlabelled_seats_leave_every_verdict_byte_identical(db):
    """Pre-migration evidence (all labels NULL) must not move a single pooled number.

    The existing cohort seeds no labels at all, so this asserts the deploy-time blast
    radius directly: absent labels contribute zero union members and pooled_regimes falls
    back to its pre-#1517 max-of-counts.
    """
    _build_cohort(db)
    rows, pooled_by_key, _ = av._build_shadow_rows(av._load_seats(db, _args()))

    for key, pooled in pooled_by_key.items():
        assert pooled["pooled_regime_labels"] is None, key
        # Every seat in the cohort carries regimes=2 with no labels -> max() still governs.
        assert pooled["pooled_regimes"] == 2, (key, pooled["reason"])
    assert all(row["seat_regime_labels"] is None for row in rows)


def test_lifetime_ledger_unions_labels_across_a_rotated_out_seat(db):
    """A disabled seat's ledger labels must still donate breadth (#1326 durability)."""
    winners = [_winner(f"w-ub-{i}", "UB.v.0") for i in range(1, 4)]
    seats = [
        _seat(31, "w-ub-1", execution_status="execution_verified", regimes=1,
              regime_labels="low_vol"),
        _seat(32, "w-ub-2", execution_status="execution_verified", regimes=1,
              regime_labels="low_vol"),
        _seat(33, "w-ub-3", execution_status="execution_verified", regimes=1,
              regime_labels="low_vol"),
    ]
    _seed(db, winners, seats)

    seat_rows = av._load_seats(db, _args())
    rows, pooled_by_key, _ = av._build_shadow_rows(seat_rows)
    key = rows[0]["archetype_key"]
    # All three seats sat in the same regime -> genuinely blocked, no union to be had.
    assert pooled_by_key[key]["pooled_regimes"] == 1
    assert pooled_by_key[key]["status"] == "archetype_unverified"

    # Now a rotated-off pair whose ledger rows recorded a DIFFERENT regime.
    lifetime = {key: {"regimes": 0, "pairs": [
        {"live_strategy_id": 34, "winner_id": "w-ub-4", "matched": 10, "t0": 0, "t1": 10,
         "t2": 0, "regimes": 1, "regime_labels": "high_vol",
         "ever_verified": True, "is_inherited": False},
        {"live_strategy_id": 35, "winner_id": "w-ub-5", "matched": 10, "t0": 0, "t1": 10,
         "t2": 0, "regimes": 1, "regime_labels": "trend",
         "ever_verified": True, "is_inherited": False},
    ]}}
    _rows, pooled_with_lifetime, _ = av._build_shadow_rows(seat_rows, lifetime)

    assert pooled_with_lifetime[key]["pooled_regimes"] == 3
    assert pooled_with_lifetime[key]["pooled_regime_labels"] == "high_vol,low_vol,trend"
    assert pooled_with_lifetime[key]["status"] == "archetype_verified", \
        pooled_with_lifetime[key]["reason"]


def test_load_lifetime_evidence_sql_unions_labels_across_ledger_runs(db):
    """Covers the REAL `_load_lifetime_evidence` SQL, not a hand-built lifetime dict.

    #1517 added `sv.seat_regime_labels` to that query's GROUP BY key (there is no
    dialect-portable set-union aggregate), so one pair now returns one row PER distinct
    label string and the Python reducer unions them. This test is the only thing that
    exercises that grouping + reducer; without it the SQL change is unverified.
    """
    winners = [_winner("w-zb-1", "ZB.v.0")]
    seats = [_seat(41, "w-zb-1", execution_status="execution_verified", regimes=1,
                   regime_labels="low_vol")]
    _seed(db, winners, seats)

    key = av.derive_archetype_key("ZB.v.0", 1.0, "donchian", None, 10)
    fingerprint = av.derive_execution_fingerprint(key)

    # Three ledger runs for the SAME (seat, winner) pair, each recording a different regime.
    for run, (labels, matched) in enumerate(
        [("low_vol", 4), ("high_vol", 7), ("trend", 6)], start=1
    ):
        db.execute(text(
            "INSERT INTO archetype_shadow_verdicts (run_at, archetype_key, execution_fingerprint, "
            "live_strategy_id, winner_id, seat_matched, seat_t0, seat_t1, seat_t2, seat_regimes, "
            "pooled_regimes, seat_execution_status, seat_regime_labels) VALUES "
            "(:run_at, :key, :fp, 41, 'w-zb-1', :m, 0, :m, 0, 1, 1, 'execution_verified', :labels)"
        ), {"run_at": f"2026-08-0{run} 00:00:00", "key": key, "fp": fingerprint,
            "m": matched, "labels": labels})
    db.commit()

    lifetime = av._load_lifetime_evidence(db, _args())

    assert key in lifetime, lifetime
    pairs = lifetime[key]["pairs"]
    assert len(pairs) == 1, "the finer GROUP BY must still collapse to ONE pair"
    pair = pairs[0]
    assert pair["regime_labels"] == {"high_vol", "low_vol", "trend"}
    # Counted fields must stay bit-identical under the finer grouping: max, never sum.
    assert pair["matched"] == 7, pair
    assert pair["regimes"] == 1
    assert pair["ever_verified"] is True

    # And the union flows through to the pooled verdict.
    rows, pooled_by_key, _ = av._build_shadow_rows(av._load_seats(db, _args()), lifetime)
    assert pooled_by_key[key]["pooled_regimes"] == 3
    assert pooled_by_key[key]["pooled_regime_labels"] == "high_vol,low_vol,trend"
