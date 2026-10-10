"""PostgreSQL regressions for native entry-fill ownership (#2042).

Run against the guarded ephemeral database with ``RALPH_TEST_PG=docker``. Every
test gets its own schema; the reconciler and executor issue their production SQL
against the same small set of real PostgreSQL relations.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import importlib.util
import os
from pathlib import Path
import sys
from threading import Barrier
import uuid
from types import SimpleNamespace

import pytest

pytest.importorskip("psycopg2")
pytest.importorskip("sqlalchemy")

ROOT = Path(__file__).resolve().parents[2]


def _load_file(module_name: str, path: Path):
    spec = importlib.util.spec_from_file_location(module_name, path)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


from src.live import executor as executor_mod  # noqa: E402

reconciler = _load_file(
    "_issue_2042_reconciler", ROOT / "services" / "nt-webhook" / "reconciler.py"
)

import psycopg2  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.engine import URL  # noqa: E402

_guarded_connect = psycopg2.connect
UTC = timezone.utc
T0 = datetime(2026, 9, 30, 15, 0, tzinfo=UTC)


@pytest.fixture
def pg(monkeypatch):
    if os.environ.get("RALPH_TEST_PG") != "docker":
        pytest.skip("run with RALPH_TEST_PG=docker for isolated PostgreSQL coverage")
    schema = "t2042_" + uuid.uuid4().hex
    dbname = os.environ["POSTGRES_DB"]
    user = os.environ["POSTGRES_USER"]
    password = os.environ["POSTGRES_PASSWORD"]
    host = os.environ["POSTGRES_HOST"]
    port = int(os.environ["POSTGRES_PORT"])
    options = f"-c search_path={schema},public"
    control = _guarded_connect(
        dbname=dbname, user=user, password=password, host=host, port=port
    )
    control.autocommit = True
    try:
        with control.cursor() as cur:
            cur.execute(f'CREATE SCHEMA "{schema}"')
            cur.execute(f'SET search_path TO "{schema}", public')
            cur.execute("""
                CREATE TABLE sim_accounts (
                    id integer PRIMARY KEY, name text NOT NULL,
                    broker_account_name text
                );
                CREATE TABLE live_strategies (
                    id integer PRIMARY KEY, sim_account_id integer NOT NULL,
                    current_position integer NOT NULL DEFAULT 0,
                    orphan_quarantined_at timestamp,
                    orphan_recovery_suppressed boolean NOT NULL DEFAULT false,
                    updated_at timestamp
                );
                CREATE TABLE live_orders (
                    id integer PRIMARY KEY, created_at timestamp without time zone NOT NULL,
                    live_strategy_id integer NOT NULL, contract_symbol text NOT NULL,
                    action text NOT NULL, quantity integer NOT NULL,
                    effective_account text, entry_timing_mode text,
                    status text NOT NULL DEFAULT 'Filled', decision_fingerprint text
                );
                CREATE TABLE live_positions (
                    id integer PRIMARY KEY, live_strategy_id integer NOT NULL,
                    effective_account text, contract_symbol text NOT NULL,
                    opened_at timestamp without time zone NOT NULL,
                    closed_at timestamp without time zone,
                    quantity integer NOT NULL, avg_entry_price numeric, stop_order_id text, take_profit_order_id text
                );
                CREATE TABLE live_fills (
                    id bigserial PRIMARY KEY, live_order_id integer NOT NULL,
                    quantity integer NOT NULL, price numeric NOT NULL,
                    filled_at timestamp without time zone NOT NULL,
                    receipt_key text
                );
                -- #2064 migrated shape (migrate_2026-10-08_2064_live_fill_receipt_key.sql).
                CREATE UNIQUE INDEX uq_live_fills_receipt_key
                    ON live_fills (receipt_key) WHERE receipt_key IS NOT NULL;
                CREATE TABLE nt_executions (
                    id bigserial PRIMARY KEY, execution_id text NOT NULL,
                    order_id text, account text NOT NULL, instrument text NOT NULL,
                    side text NOT NULL, price numeric, quantity numeric,
                    nt_time timestamptz NOT NULL, received_at timestamptz NOT NULL,
                    raw_json jsonb NOT NULL DEFAULT '{}'::jsonb,
                    reconciled_at timestamptz, classification text,
                    matched_order_id integer, matched_position_id integer,
                    entry_timing_mode text
                );
                CREATE TABLE nt_order_events (
                    id bigserial PRIMARY KEY, order_id text NOT NULL,
                    account text NOT NULL, instrument text NOT NULL,
                    order_action text NOT NULL, order_state text NOT NULL,
                    quantity numeric NOT NULL, nt_time timestamptz NOT NULL,
                    decision_fingerprint text
                );
            """)
        control.commit()
    except Exception:
        control.close()
        raise

    def connect_in_schema():
        return _guarded_connect(
            dbname=dbname, user=user, password=password, host=host, port=port,
            options=options,
        )

    engine = create_engine(
        URL.create(
            "postgresql+psycopg2", username=user, password=password,
            host=host, port=port, database=dbname,
        ),
        connect_args={"options": options},
        pool_pre_ping=True,
    )

    @contextmanager
    def db_session(*_args, **_kwargs):
        with engine.connect() as conn:
            yield conn

    @contextmanager
    def db_write_session(*_args, **_kwargs):
        # Claim/release helpers must exercise PostgreSQL CAS and commit behavior,
        # not a mock cursor or a SQLAlchemy connection left uncommitted.
        with engine.begin() as conn:
            yield conn

    monkeypatch.setattr(executor_mod, "get_db", db_session)
    monkeypatch.setattr(executor_mod, "get_db_bounded", db_write_session)
    monkeypatch.setattr(reconciler.psycopg2, "connect", lambda *_a, **_kw: connect_in_schema())
    monkeypatch.setattr(reconciler, "ORPHAN_GRACE_SECONDS", 300)
    monkeypatch.setattr(reconciler, "ORPHAN_ALERT_THRESHOLD", 1000)

    try:
        yield control
    finally:
        engine.dispose()
        with control.cursor() as cur:
            cur.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        control.close()


def _seed_accounts(pg, *, reassigned=False):
    with pg.cursor() as cur:
        cur.execute(
            "INSERT INTO sim_accounts VALUES (1, 'Sim-A', 'Broker-A'), "
            "(2, 'Sim-B', 'Broker-B')"
        )
        cur.execute(
            "INSERT INTO live_strategies (id, sim_account_id) VALUES (10, %s), (20, 1)",
            (2 if reassigned else 1,),
        )
    pg.commit()


def _order(pg, oid, created, *, qty=1, root="SI", account="Broker-A", sid=10, action="Buy"):
    with pg.cursor() as cur:
        cur.execute(
            "INSERT INTO live_orders "
            "(id, created_at, live_strategy_id, contract_symbol, action, quantity, effective_account, entry_timing_mode) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,'fast')",
            (oid, created.replace(tzinfo=None), sid, f"{root}.v.0", action, qty, account),
        )
    pg.commit()


def _fill(pg, xid, native_id, when, price, qty=1, *, root="SI", account="Broker-A", order_link=None, side="Long"):
    with pg.cursor() as cur:
        cur.execute(
            "INSERT INTO nt_executions "
            "(execution_id, order_id, account, instrument, side, price, quantity, nt_time, received_at, matched_order_id) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (xid, native_id, account, f"{root} DEC26", side, price, qty, when,
             datetime.now(UTC), order_link),
        )
    pg.commit()


def _event(pg, native_id, when, qty=1, *, root="SI", account="Broker-A", action="Buy"):
    with pg.cursor() as cur:
        cur.execute(
            "INSERT INTO nt_order_events "
            "(order_id, account, instrument, order_action, order_state, quantity, nt_time) "
            "VALUES (%s,%s,%s,%s,'Filled',%s,%s)",
            (native_id, account, f"{root} DEC26", action, qty, when),
        )
    pg.commit()


def _bracket_position(pg, *, position_id=801, qty=2, root="SI", order_id="NT-BRACKET",
                      account="Broker-A", opened=T0, closed=T0 + timedelta(seconds=10)):
    with pg.cursor() as cur:
        cur.execute(
            "INSERT INTO live_positions "
            "(id, live_strategy_id, effective_account, contract_symbol, opened_at, "
            "closed_at, quantity, stop_order_id) "
            "VALUES (%s,10,%s,%s,%s,%s,%s,%s)",
            (position_id, account, f"{root}.v.0", opened.replace(tzinfo=None),
             closed.replace(tzinfo=None) if closed is not None else None, qty, order_id),
        )
    pg.commit()


def _bracket_exit(pg, *, native_id="NT-BRACKET", when=T0 + timedelta(seconds=10),
                  qty=2, instrument="SI DEC26", account="Broker-A"):
    with pg.cursor() as cur:
        cur.execute(
            "INSERT INTO nt_executions "
            "(execution_id, order_id, account, instrument, side, price, quantity, "
            "nt_time, received_at) VALUES ('x-bracket',%s,%s,%s,'Short',100,%s,%s,%s)",
            (native_id, account, instrument, qty, when, datetime.now(UTC)),
        )
        cur.execute(
            "INSERT INTO nt_order_events "
            "(order_id, account, instrument, order_action, order_state, quantity, nt_time) "
            "VALUES (%s,%s,%s,'Sell','Filled',%s,%s)",
            (native_id, account, instrument, qty, when),
        )
    pg.commit()


def _entry_evidence(order_id, *, account="Broker-A", root="SI", qty=1, strategy_id=10):
    executor = executor_mod.StrategyExecutor.__new__(executor_mod.StrategyExecutor)
    return executor._lookup_bound_entry_fills(
        order_id, account, root, "Buy", qty, strategy_id
    )


def _linked_rows(pg):
    with pg.cursor() as cur:
        cur.execute(
            "SELECT id, matched_order_id, classification FROM nt_executions ORDER BY id"
        )
        return cur.fetchall()


def test_two_same_side_trips_split_fills_and_broker_clock_skew_stay_with_order(pg):
    """Nearby same-side trips cannot share the old ±120s price window."""
    _seed_accounts(pg)
    _order(pg, 101, T0, qty=2)
    _order(pg, 102, T0 + timedelta(seconds=80), qty=1)
    # Native broker time precedes each Ralph dispatch/created_at timestamp.
    _fill(pg, "x-101a", "NT-101", T0 - timedelta(seconds=8), 100.0)
    _fill(pg, "x-101b", "NT-101", T0 - timedelta(seconds=5), 102.0)
    _fill(pg, "x-102", "NT-102", T0 + timedelta(seconds=72), 300.0)
    _event(pg, "NT-101", T0 - timedelta(seconds=5), qty=2)
    _event(pg, "NT-102", T0 + timedelta(seconds=72))

    reconciler.reconcile_once()

    rows = _linked_rows(pg)
    assert [(row[1], row[2]) for row in rows] == [
        (101, "matched_order"), (101, "matched_order"), (102, "matched_order")
    ]
    first = _entry_evidence(101, qty=2)
    second = _entry_evidence(102)
    assert first["status"] == "matched"
    assert first["native_order_id"] == "NT-101"
    assert first["quantity"] == 2
    assert first["price"] == pytest.approx(101.0)
    assert first["nt_time"] == T0 - timedelta(seconds=8)
    assert second["status"] == "matched"
    assert second["native_order_id"] == "NT-102"
    assert second["price"] == pytest.approx(300.0)
    # The linked price is the broker basis consumed by P&L: (exit-entry)*qty*PV.
    assert (103.0 - first["price"]) * first["quantity"] * 10 == pytest.approx(40.0)


@pytest.mark.parametrize("prior_has_complete_cluster", [True, False])
def test_same_quantity_prior_trip_is_ignored_only_with_complete_linked_cluster(
    pg, prior_has_complete_cluster,
):
    """A same-size prior Filled event must be proven complete before exclusion."""
    _seed_accounts(pg)
    _order(pg, 601, T0, qty=1)
    _order(pg, 602, T0 + timedelta(seconds=80), qty=1)
    if prior_has_complete_cluster:
        _fill(pg, "x-old-complete", "NT-OLD", T0, 100.0, order_link=601)
        with pg.cursor() as cur:
            cur.execute(
                "UPDATE nt_executions SET reconciled_at=%s, classification='matched_order' "
                "WHERE execution_id='x-old-complete'",
                (datetime.now(UTC),),
            )
    _event(pg, "NT-OLD", T0, qty=1)
    _fill(pg, "x-current", "NT-CURRENT", T0 + timedelta(seconds=75), 200.0)
    _event(pg, "NT-CURRENT", T0 + timedelta(seconds=75), qty=1)

    reconciler.reconcile_once()

    rows = _linked_rows(pg)
    if prior_has_complete_cluster:
        assert rows == [
            (1, 601, "matched_order"), (2, 602, "matched_order")
        ]
        assert _entry_evidence(602)["price"] == pytest.approx(200.0)
    else:
        # A same-quantity prior lifecycle with no execution cluster is not proof
        # of a distinct trip: preserve the current fill as unresolved.
        assert rows == [(1, None, None)]
        assert _entry_evidence(602)["status"] == "unmatched"


def test_reused_native_order_id_with_late_partial_outside_120s_stays_unlinked(pg):
    _seed_accounts(pg)
    _order(pg, 651, T0, qty=1)
    _order(pg, 652, T0 + timedelta(seconds=241), qty=1)
    _fill(pg, "x-reused-first", "NT-REUSED", T0, 100.0, order_link=651)
    with pg.cursor() as cur:
        cur.execute(
            "UPDATE nt_executions SET reconciled_at=%s, classification='matched_order' "
            "WHERE execution_id='x-reused-first'",
            (datetime.now(UTC),),
        )
    _event(pg, "NT-REUSED", T0, qty=1)
    # Same native ID reappears after the reconciler's former +/-120s lookback,
    # close to a new trip. Its second lifecycle event does not make reuse safe.
    _fill(pg, "x-reused-late", "NT-REUSED", T0 + timedelta(seconds=241), 999.0)
    _event(pg, "NT-REUSED", T0 + timedelta(seconds=241), qty=1)

    reconciler.reconcile_once()

    rows = _linked_rows(pg)
    assert rows[0][1:] == (651, "matched_order")
    assert rows[1][1:] == (None, None)
    assert _entry_evidence(651)["status"] == "native_cluster_ambiguous"
    assert _entry_evidence(652)["status"] == "unmatched"


@pytest.mark.parametrize("variant", ["action", "account", "instrument", "all"])
def test_normalized_competing_filled_event_blocks_unknown_native_assignment(pg, variant):
    _seed_accounts(pg)
    _order(pg, 655, T0, qty=1)
    _fill(pg, "x-current-normal", "NT-CURRENT-NORMAL", T0, 100.0)
    _event(pg, "NT-CURRENT-NORMAL", T0, qty=1)
    account = " Broker-A " if variant in {"account", "all"} else "Broker-A"
    instrument = " si dec26 " if variant in {"instrument", "all"} else "SI DEC26"
    action = " buy " if variant in {"action", "all"} else "Buy"
    with pg.cursor() as cur:
        cur.execute(
            "INSERT INTO nt_order_events "
            "(order_id, account, instrument, order_action, order_state, quantity, nt_time) "
            "VALUES ('NT-UNKNOWN-COMPETITOR',%s,%s,%s,' filled ',1,%s)",
            (account, instrument, action, T0 + timedelta(seconds=1)),
        )
    pg.commit()

    reconciler.reconcile_once()

    assert _linked_rows(pg)[0][1:] == (None, None)


def test_overlapping_qty2_and_qty1_orders_leave_split_source_ambiguous(pg):
    _seed_accounts(pg)
    _order(pg, 661, T0, qty=2)
    _order(pg, 662, T0 + timedelta(seconds=20), qty=1)
    _fill(pg, "x-overlap-a", "NT-OVERLAP-A", T0 - timedelta(seconds=1), 100.0)
    _fill(pg, "x-overlap-b", "NT-OVERLAP-A", T0, 101.0)
    _fill(pg, "x-overlap-current", "NT-OVERLAP-B", T0 + timedelta(seconds=19), 200.0)
    _event(pg, "NT-OVERLAP-A", T0, qty=2)
    _event(pg, "NT-OVERLAP-B", T0 + timedelta(seconds=19), qty=1)

    reconciler.reconcile_once()

    # Two live source orders are inside the actual 60s match window. Even
    # though the Filled event quantities differ, no partial is guessed onto one.
    assert all(row[1:] == (None, None) for row in _linked_rows(pg))
    assert _entry_evidence(661, qty=2)["status"] == "unmatched"
    assert _entry_evidence(662)["status"] == "unmatched"


def test_non_utc_postgres_timezone_keeps_skewed_split_fill_linkage(pg, monkeypatch):
    _seed_accounts(pg)
    _order(pg, 671, T0, qty=2)
    _fill(pg, "x-mountain-a", "NT-MOUNTAIN", T0 - timedelta(seconds=8), 100.0)
    _fill(pg, "x-mountain-b", "NT-MOUNTAIN", T0 - timedelta(seconds=5), 102.0)
    _event(pg, "NT-MOUNTAIN", T0 - timedelta(seconds=5), qty=2)

    original_connect = reconciler.psycopg2.connect

    def connect_mountain(*args, **kwargs):
        conn = original_connect(*args, **kwargs)
        with conn.cursor() as cur:
            cur.execute("SET TIME ZONE 'America/Denver'")
        conn.commit()
        return conn

    monkeypatch.setattr(reconciler.psycopg2, "connect", connect_mountain)
    original_get_db = executor_mod.get_db

    @contextmanager
    def get_db_mountain():
        with original_get_db() as db:
            db.execute(text("SET TIME ZONE 'America/Denver'"))
            yield db

    monkeypatch.setattr(executor_mod, "get_db", get_db_mountain)
    reconciler.reconcile_once()

    rows = _linked_rows(pg)
    assert [row[1:] for row in rows] == [
        (671, "matched_order"), (671, "matched_order")
    ]
    evidence = _entry_evidence(671, qty=2)
    assert evidence["status"] == "matched"
    assert evidence["price"] == pytest.approx(101.0)


def test_multiple_native_order_ids_linked_to_one_live_order_fail_closed(pg):
    _seed_accounts(pg)
    _order(pg, 201, T0, qty=2)
    _fill(pg, "x-201a", "NT-A", T0, 100.0, order_link=201)
    _fill(pg, "x-201b", "NT-B", T0 + timedelta(seconds=1), 101.0, order_link=201)
    _event(pg, "NT-A", T0, qty=2)
    _event(pg, "NT-B", T0 + timedelta(seconds=1), qty=2)

    evidence = _entry_evidence(201, qty=2)
    assert evidence["status"] == "ambiguous_native_order"
    assert "price" not in evidence
    assert _entry_evidence(None, qty=2)["status"] == "missing_identity"
    assert _entry_evidence(999, qty=2)["status"] == "unmatched"


def test_one_native_order_id_linked_to_two_source_orders_is_ambiguous(pg):
    _seed_accounts(pg)
    _order(pg, 211, T0)
    _order(pg, 212, T0 + timedelta(seconds=10))
    _fill(pg, "x-shared-a", "NT-SHARED", T0, 100.0, order_link=211)
    _fill(pg, "x-shared-b", "NT-SHARED", T0 + timedelta(seconds=10), 101.0, order_link=212)
    _event(pg, "NT-SHARED", T0, qty=1)

    first = _entry_evidence(211)
    second = _entry_evidence(212)
    assert first["status"] == "native_cluster_ambiguous"
    assert second["status"] == "native_cluster_ambiguous"
    assert "price" not in first and "price" not in second


def test_native_cluster_with_different_contract_months_is_not_assembled(pg):
    _seed_accounts(pg)
    _order(pg, 215, T0, qty=2)
    _fill(pg, "x-roll-a", "NT-ROLL", T0, 100.0, order_link=215)
    _fill(
        pg, "x-roll-b", "NT-ROLL", T0 + timedelta(seconds=1), 101.0,
        root="SI", order_link=215,
    )
    with pg.cursor() as cur:
        cur.execute(
            "UPDATE nt_executions SET instrument='SI SEP26' WHERE execution_id='x-roll-a'"
        )
        cur.execute(
            "UPDATE nt_executions SET instrument='SI DEC26' WHERE execution_id='x-roll-b'"
        )
    _event(pg, "NT-ROLL", T0 + timedelta(seconds=1), qty=2)

    evidence = _entry_evidence(215, qty=2)
    assert evidence["status"] == "ambiguous_native_instrument"
    assert "price" not in evidence


def test_late_extra_partial_for_full_native_order_cannot_fall_into_next_trip(pg):
    _seed_accounts(pg)
    _order(pg, 221, T0)
    _order(pg, 222, T0 + timedelta(seconds=20))
    _fill(pg, "x-full", "NT-FULL", T0, 100.0, order_link=221)
    with pg.cursor() as cur:
        cur.execute(
            "UPDATE nt_executions SET reconciled_at=%s, classification='matched_order' "
            "WHERE execution_id='x-full'",
            (datetime.now(UTC),),
        )
    _fill(pg, "x-late-extra", "NT-FULL", T0 + timedelta(seconds=20), 999.0)
    _event(pg, "NT-FULL", T0, qty=1)

    reconciler.reconcile_once()

    rows = _linked_rows(pg)
    assert rows[0][1:] == (221, "matched_order")
    assert rows[1][1:] == (None, None)
    assert _entry_evidence(222)["status"] == "unmatched"


@pytest.mark.parametrize(
    ("price_sql", "quantity", "expected_status"),
    [("'NaN'", 1, "live_order_identity_mismatch"), ("100.0", 0.5, "invalid_fill_quantity")],
)
def test_nonfinite_price_or_fractional_fill_quantity_is_not_bookable(
    pg, price_sql, quantity, expected_status,
):
    _seed_accounts(pg)
    _order(pg, 231, T0)
    with pg.cursor() as cur:
        cur.execute(
            "INSERT INTO nt_executions "
            "(execution_id, order_id, account, instrument, side, price, quantity, nt_time, received_at, matched_order_id) "
            f"VALUES ('x-invalid', 'NT-INVALID', 'Broker-A', 'SI DEC26', 'Long', {price_sql}, %s, %s, %s, 231)",
            (quantity, T0, datetime.now(UTC)),
        )
    _event(pg, "NT-INVALID", T0, qty=1)

    evidence = _entry_evidence(231)
    assert evidence["status"] == expected_status
    assert "price" not in evidence


def test_lifecycle_fill_quantity_must_equal_live_order_quantity(pg):
    _seed_accounts(pg)
    _order(pg, 241, T0, qty=2)
    _fill(pg, "x-lifecycle-short", "NT-SHORT", T0, 100.0, 2, order_link=241)
    _event(pg, "NT-SHORT", T0, qty=1)

    evidence = _entry_evidence(241, qty=2)
    assert evidence["status"] == "native_lifecycle_unverified"
    assert "price" not in evidence


def test_ambiguous_same_side_order_candidates_remain_unlinked(pg):
    _seed_accounts(pg)
    _order(pg, 251, T0)
    _order(pg, 252, T0 + timedelta(seconds=1))
    _fill(pg, "x-ambiguous", "NT-AMB", T0 + timedelta(milliseconds=500), 100.0)
    _event(pg, "NT-AMB", T0 + timedelta(milliseconds=500))

    reconciler.reconcile_once()

    row = _linked_rows(pg)[0]
    assert row[1] is None
    assert row[2] is None  # younger than orphan grace; ambiguity stays unresolved
    assert _entry_evidence(251)["status"] == "unmatched"
    assert _entry_evidence(252)["status"] == "unmatched"


def test_unmatched_fill_recovers_when_its_order_arrives_within_grace(pg):
    _seed_accounts(pg)
    _fill(pg, "x-late-order", "NT-LATE", T0 - timedelta(seconds=3), 100.0)

    reconciler.reconcile_once()
    row = _linked_rows(pg)[0]
    assert row[1:] == (None, None)

    _order(pg, 271, T0, qty=1)
    _event(pg, "NT-LATE", T0 - timedelta(seconds=3))
    reconciler.reconcile_once()

    row = _linked_rows(pg)[0]
    assert row[1:] == (271, "matched_order")
    assert _entry_evidence(271)["status"] == "matched"


def test_si_entry_rejects_linked_sil_execution(pg):
    _seed_accounts(pg)
    _order(pg, 301, T0, root="SI")
    _fill(pg, "x-301", "NT-SIL", T0, 28.5, root="SIL", order_link=301)
    _event(pg, "NT-SIL", T0, root="SIL")

    evidence = _entry_evidence(301, root="SI")
    assert evidence["status"] == "live_order_identity_mismatch"
    assert "price" not in evidence


def test_reconciler_root_match_does_not_treat_sil_as_si(pg):
    _seed_accounts(pg)
    _order(pg, 311, T0, root="SI")
    _order(pg, 312, T0, root="SIL")
    _fill(pg, "x-311", "NT-SI", T0, 28.5, root="SI")
    _event(pg, "NT-SI", T0, root="SI")

    reconciler.reconcile_once()

    row = _linked_rows(pg)[0]
    assert row[1:] == (311, "matched_order")
    assert _entry_evidence(311, root="SI")["status"] == "matched"
    assert _entry_evidence(312, root="SIL")["status"] == "unmatched"


def test_pinned_effective_account_survives_strategy_account_reassignment(pg):
    """Current seat assignment cannot rewrite the account on an existing order."""
    _seed_accounts(pg, reassigned=True)  # strategy now points at Sim-B
    _order(pg, 401, T0, account="Broker-A")
    _fill(pg, "x-401", "NT-401", T0 - timedelta(seconds=4), 100.0)
    _event(pg, "NT-401", T0 - timedelta(seconds=4))

    reconciler.reconcile_once()

    row = _linked_rows(pg)[0]
    assert row[1:] == (401, "matched_order")
    evidence = _entry_evidence(401, account="Broker-A")
    assert evidence["status"] == "matched"
    assert evidence["price"] == pytest.approx(100.0)
    assert _entry_evidence(401, account="Broker-B")["status"] == "live_order_identity_mismatch"


@pytest.mark.parametrize("missing_pin", [None, "", "   "])
def test_missing_immutable_order_account_never_follows_current_seat(pg, missing_pin):
    _seed_accounts(pg)
    _order(pg, 701, T0, account="Broker-A")
    with pg.cursor() as cur:
        cur.execute("UPDATE live_orders SET effective_account=%s WHERE id=701", (missing_pin,))
    pg.commit()
    _fill(pg, "x-no-pin", "NT-NO-PIN", T0, 100.0)
    _event(pg, "NT-NO-PIN", T0)

    reconciler.reconcile_once()
    assert _linked_rows(pg)[0][1:] == (None, None)
    assert _entry_evidence(701)["status"] == "unmatched"
    # Even a historical/polluted FK cannot restore a missing immutable pin.
    with pg.cursor() as cur:
        cur.execute("UPDATE nt_executions SET matched_order_id=701 WHERE execution_id='x-no-pin'")
    pg.commit()
    assert _entry_evidence(701)["status"] == "live_order_identity_mismatch"


@pytest.mark.parametrize("requested_quantity", [-1, 1.5])
def test_corrupted_pending_quantity_cannot_book_a_valid_native_order(pg, requested_quantity):
    _seed_accounts(pg)
    _order(pg, 711, T0)
    _fill(pg, "x-pending-quantity", "NT-PENDING-QTY", T0, 100.0, order_link=711)
    _event(pg, "NT-PENDING-QTY", T0)
    evidence = _entry_evidence(711, qty=requested_quantity)
    assert evidence["status"] == "missing_identity"
    assert "price" not in evidence


@pytest.mark.parametrize("duplicate_delay_seconds", [0, 1])
def test_reused_filled_lifecycle_without_extra_execution_stays_ambiguous(pg, duplicate_delay_seconds):
    _seed_accounts(pg)
    _order(pg, 721, T0)
    _fill(pg, "x-filled-reuse", "NT-FILLED-REUSE", T0, 100.0)
    _event(pg, "NT-FILLED-REUSE", T0)
    _event(pg, "NT-FILLED-REUSE", T0 + timedelta(seconds=duplicate_delay_seconds))
    reconciler.reconcile_once()
    assert _linked_rows(pg)[0][1:] == (None, None)
    with pg.cursor() as cur:
        cur.execute("UPDATE nt_executions SET matched_order_id=721 WHERE execution_id='x-filled-reuse'")
    pg.commit()
    assert _entry_evidence(721)["status"] == "native_lifecycle_unverified"


def test_saved_bracket_id_requires_unique_full_native_exit_proof(pg):
    _seed_accounts(pg)
    _bracket_position(pg)
    # A pending reverse Short order has the same size and lies inside the fill
    # window. The saved bracket identity must route the liquidation first.
    _order(pg, 802, T0 + timedelta(seconds=2), qty=2, action="Sell")
    _bracket_exit(pg)

    reconciler.reconcile_once()

    assert _linked_rows(pg)[0][2] == "matched_position"
    with pg.cursor() as cur:
        cur.execute("SELECT matched_position_id FROM nt_executions WHERE execution_id='x-bracket'")
        assert cur.fetchone()[0] == 801
        cur.execute("SELECT matched_order_id FROM nt_executions WHERE execution_id='x-bracket'")
        assert cur.fetchone()[0] is None


def test_unknown_sell_near_opposite_signed_position_stays_pending(pg):
    _seed_accounts(pg)
    _bracket_position(pg, order_id="")
    _order(pg, 803, T0 + timedelta(seconds=4), qty=2, action="Sell")
    _fill(pg, "x-unknown-liquidation", "NT-UNKNOWN-EXIT", T0 + timedelta(seconds=5),
          100.0, 2, side="Short")
    _event(pg, "NT-UNKNOWN-EXIT", T0 + timedelta(seconds=5), qty=2, action="Sell")

    reconciler.reconcile_once()

    assert _linked_rows(pg)[0][1:] == (None, None)


def test_unknown_pin_opposite_position_with_120s_clock_skew_stays_pending(pg):
    _seed_accounts(pg)
    _bracket_position(
        pg, order_id="", account=None,
        opened=T0 + timedelta(seconds=70), closed=T0 + timedelta(seconds=100),
    )
    _order(pg, 805, T0, qty=2, action="Sell")
    _fill(pg, "x-null-pin-exit", "NT-NULL-PIN-EXIT", T0, 100.0, 2, side="Short")
    _event(pg, "NT-NULL-PIN-EXIT", T0, qty=2, action="Sell")

    reconciler.reconcile_once()

    assert _linked_rows(pg)[0][1:] == (None, None)


def test_short_entry_without_opposite_signed_position_still_matches(pg):
    _seed_accounts(pg)
    _order(pg, 804, T0, qty=1, action="Sell")
    _fill(pg, "x-short-entry", "NT-SHORT-ENTRY", T0, 100.0, side="Short")
    _event(pg, "NT-SHORT-ENTRY", T0, action="Sell")

    reconciler.reconcile_once()

    assert _linked_rows(pg)[0][1:] == (804, "matched_order")


_QUARANTINE_TS = datetime(2026, 9, 30, 13, 30, 7, 889433)


def _claim_strategy(pg):
    with pg.cursor() as cur:
        cur.execute(
            "INSERT INTO live_strategies "
            "(id,sim_account_id,current_position,orphan_quarantined_at,orphan_recovery_suppressed) "
            "VALUES (1308,1,0,%s,FALSE)",
            (_QUARANTINE_TS,),
        )
    pg.commit()
    return SimpleNamespace(
        id=1308,
        current_position=0,
        orphan_quarantined_at=_QUARANTINE_TS,
        orphan_recovery_suppressed=False,
        _session_close_recovery_suppressed=False,
        _close_intent_claimed_at=None,
        _close_intent_verified_claimed_at=None,
        _session_close_verified_exit_price=None,
    )


def _claim_and_verify(executor, strategy, *, claim_token=None, price=Decimal("100")):
    assert executor._claim_ambiguous_close_intent(
        strategy, "CL", allow_unconfirmed_entry_quarantine=True,
    )
    strategy._close_intent_verified_claimed_at = (
        strategy._close_intent_claimed_at if claim_token is None else claim_token
    )
    strategy._session_close_verified_exit_price = price


def _strategy_latches(pg):
    with pg.cursor() as cur:
        cur.execute(
            "SELECT current_position,orphan_quarantined_at,orphan_recovery_suppressed "
            "FROM live_strategies WHERE id=1308"
        )
        return cur.fetchone()


def test_verified_unbooked_close_releases_transferred_entry_quarantine_in_postgres(pg):
    _seed_accounts(pg)
    strategy = _claim_strategy(pg)
    executor = executor_mod.StrategyExecutor.__new__(executor_mod.StrategyExecutor)

    _claim_and_verify(executor, strategy)

    assert strategy._close_intent_claimed_at == _QUARANTINE_TS
    assert strategy.orphan_quarantined_at == _QUARANTINE_TS
    assert strategy.orphan_recovery_suppressed is True
    assert _strategy_latches(pg) == (0, _QUARANTINE_TS, True)
    assert executor._clear_verified_close_intent_if_no_open_ledger(strategy) is True
    assert _strategy_latches(pg) == (0, None, False)
    assert strategy.orphan_quarantined_at is None
    assert strategy.orphan_recovery_suppressed is False
    assert getattr(strategy, "_session_close_recovery_suppressed", False) is False
    assert not hasattr(strategy, "_close_intent_claimed_at")
    assert strategy._close_intent_verified_claimed_at is None
    assert strategy._session_close_verified_exit_price is None


@pytest.mark.parametrize("proof", ["missing", "wrong_token"])
def test_unverified_transfer_cannot_release_quarantine_or_retry_close(pg, proof):
    _seed_accounts(pg)
    strategy = _claim_strategy(pg)
    executor = executor_mod.StrategyExecutor.__new__(executor_mod.StrategyExecutor)
    assert executor._claim_ambiguous_close_intent(
        strategy, "CL", allow_unconfirmed_entry_quarantine=True,
    )
    if proof == "wrong_token":
        strategy._close_intent_verified_claimed_at = _QUARANTINE_TS + timedelta(seconds=1)
        strategy._session_close_verified_exit_price = Decimal("100")

    assert executor._clear_verified_close_intent_if_no_open_ledger(strategy) is False
    assert _strategy_latches(pg) == (0, _QUARANTINE_TS, True)
    assert strategy.orphan_recovery_suppressed is True
    assert strategy._session_close_recovery_suppressed is True
    assert strategy._close_intent_verified_claimed_at is None
    assert strategy._session_close_verified_exit_price is None
    assert executor._claim_ambiguous_close_intent(
        strategy, "CL", allow_unconfirmed_entry_quarantine=True,
    ) is False
    assert _strategy_latches(pg) == (0, _QUARANTINE_TS, True)


def test_open_ledger_prevents_verified_close_release_and_retry(pg):
    _seed_accounts(pg)
    strategy = _claim_strategy(pg)
    executor = executor_mod.StrategyExecutor.__new__(executor_mod.StrategyExecutor)
    with pg.cursor() as cur:
        cur.execute(
            "INSERT INTO live_positions "
            "(id,live_strategy_id,effective_account,contract_symbol,opened_at,closed_at,quantity) "
            "VALUES (21866,1308,'Broker-A','CL',%s,NULL,2)",
            (_QUARANTINE_TS,),
        )
    pg.commit()
    _claim_and_verify(executor, strategy)

    assert executor._clear_verified_close_intent_if_no_open_ledger(strategy) is False
    assert _strategy_latches(pg) == (0, _QUARANTINE_TS, True)
    assert strategy.orphan_recovery_suppressed is True
    assert strategy._session_close_recovery_suppressed is True
    assert executor._claim_ambiguous_close_intent(
        strategy, "CL", allow_unconfirmed_entry_quarantine=True,
    ) is False
    assert _strategy_latches(pg) == (0, _QUARANTINE_TS, True)


def test_failed_verified_release_cas_keeps_latch_and_blocks_resend(pg):
    _seed_accounts(pg)
    strategy = _claim_strategy(pg)
    executor = executor_mod.StrategyExecutor.__new__(executor_mod.StrategyExecutor)
    _claim_and_verify(executor, strategy)
    with pg.cursor() as cur:
        cur.execute("UPDATE live_strategies SET current_position=1 WHERE id=1308")
    pg.commit()

    assert executor._clear_verified_close_intent_if_no_open_ledger(strategy) is False
    assert _strategy_latches(pg) == (1, _QUARANTINE_TS, True)
    assert strategy.orphan_recovery_suppressed is True
    assert strategy._session_close_recovery_suppressed is True
    assert strategy._close_intent_verified_claimed_at is None
    assert strategy._session_close_verified_exit_price is None
    assert executor._claim_ambiguous_close_intent(
        strategy, "CL", allow_unconfirmed_entry_quarantine=True,
    ) is False
    assert _strategy_latches(pg) == (1, _QUARANTINE_TS, True)


@pytest.mark.parametrize("corruption", ["instrument", "side", "quantity", "entry_link", "reused_filled"])
def test_saved_bracket_id_identity_conflict_stays_unlinked(pg, corruption):
    _seed_accounts(pg)
    _bracket_position(pg, qty=1 if corruption == "quantity" else 2)
    _bracket_exit(pg, instrument="MCL DEC26" if corruption == "instrument" else "SI DEC26",
                  qty=2)
    with pg.cursor() as cur:
        if corruption == "side":
            cur.execute("UPDATE nt_executions SET side='Long' WHERE execution_id='x-bracket'")
        elif corruption == "entry_link":
            cur.execute("UPDATE nt_executions SET matched_order_id=999 WHERE execution_id='x-bracket'")
        elif corruption == "reused_filled":
            cur.execute(
                "INSERT INTO nt_order_events "
                "(order_id, account, instrument, order_action, order_state, quantity, nt_time) "
                "VALUES ('NT-BRACKET','Broker-A','SI DEC26','Sell',' fill ',2,%s)",
                (T0 + timedelta(seconds=11),),
            )
    pg.commit()

    reconciler.reconcile_once()

    row = _linked_rows(pg)[0]
    if corruption == "entry_link":
        assert row[1:] == (999, None)
    else:
        assert row[1:] == (None, None)


@pytest.mark.parametrize(
    "preflight_case",
    [
        "valid", "wrong_contract", "extra_position", "unrelated_order",
        "wrong_basis", "wrong_account", "flat_position", "wrong_quantity",
        "degraded_position_read", "boolean_true_primary", "extra_false_position",
        "boolean_true_basis", "booker_removes_receipt_during_terminal_wait",
        "flat_then_exact", "resumed_read_error",
    ],
)
def test_sl_overlap_native_exit_claim_requires_sole_exact_account_position(pg, monkeypatch, preflight_case):
    """The verified SL close runs only for its sole exact native-account exposure."""
    import asyncio
    from types import SimpleNamespace

    _seed_accounts(pg)
    long_entry = preflight_case == "boolean_true_primary"
    entry_action = "Buy" if long_entry else "Sell"
    entry_side = "Long" if long_entry else "Short"
    entry_price = 1.0 if preflight_case == "boolean_true_basis" else 65.22
    claim_time = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=2)
    exit_time = datetime.now(UTC) + timedelta(seconds=1)
    entry_time = claim_time - timedelta(minutes=1)
    _order(pg, 900, entry_time, qty=1, action=entry_action)
    _fill(pg, "x-sl-entry", "NT-SL-ENTRY", entry_time, entry_price, order_link=900, side=entry_side)
    _event(pg, "NT-SL-ENTRY", entry_time, action="SellShort" if not long_entry else "Buy")
    with pg.cursor() as cur:
        cur.execute("""
            ALTER TABLE live_strategies
              ADD COLUMN daily_pnl numeric NOT NULL DEFAULT 0,
              ADD COLUMN total_pnl numeric NOT NULL DEFAULT 0,
              ADD COLUMN last_signal_time timestamp,
              ADD COLUMN last_trade_date date;
            ALTER TABLE live_positions
              ADD COLUMN IF NOT EXISTS avg_entry_price numeric,
              ADD COLUMN entry_v0_mark numeric,
              ADD COLUMN realized_pnl numeric,
              ADD COLUMN current_price numeric,
              ADD COLUMN unrealized_pnl numeric;
            UPDATE live_strategies
            SET current_position=%s, orphan_quarantined_at=%s,
                orphan_recovery_suppressed=FALSE
            WHERE id=10;
            INSERT INTO live_positions
              (id, live_strategy_id, effective_account, contract_symbol, opened_at,
               quantity, avg_entry_price, entry_v0_mark, stop_order_id)
            VALUES (901,10,'Broker-A','SI.v.0',%s,-1,%s,65.0,'NT-SL');
            INSERT INTO nt_order_events
              (order_id, account, instrument, order_action, order_state, quantity, nt_time)
            VALUES ('NT-SL-EXIT','Broker-A','SI DEC26',%s,'Filled',1,%s);
        """, (1 if long_entry else -1, claim_time, entry_time.replace(tzinfo=None), entry_price,
              "Sell" if long_entry else "BuyToCover", exit_time))
        if long_entry:
            cur.execute("UPDATE live_positions SET quantity=1 WHERE id=901")
        cur.execute("""
            ALTER TABLE live_orders
              ADD COLUMN avg_fill_price numeric,
              ADD COLUMN filled_quantity integer,
              ADD COLUMN filled_at timestamptz;
            INSERT INTO live_fills (live_order_id, quantity, price, filled_at)
            VALUES (900,1,%s,%s);
        """, (entry_price, entry_time))
    pg.commit()

    class _CT:
        position_reads = 0

        async def flatten_position_with_status(self, _account, _instrument):
            self.flatten_calls += 1
            return True, False

        flatten_calls = 0

        async def get_positions(self, _account=None, *, raise_on_degraded=False):
            assert raise_on_degraded
            self.position_reads += 1
            if preflight_case == "flat_then_exact" and self.position_reads <= 24:
                return []
            if preflight_case == "flat_position":
                return [SimpleNamespace(
                    account_name="Broker-A", instrument="SI DEC26", net_pos=0, avg_price=entry_price,
                )]
            if (self.position_reads != 1
                    and not (preflight_case == "flat_then_exact" and self.position_reads <= 25)
                    and not (preflight_case == "booker_removes_receipt_during_terminal_wait"
                             and self.position_reads <= 3)):
                return []
            if preflight_case == "degraded_position_read":
                raise RuntimeError("degraded account snapshot")
            primary = SimpleNamespace(
                account_name="Other-A" if preflight_case == "wrong_account" else "Broker-A",
                instrument="SI SEP26" if preflight_case == "wrong_contract" else "SI DEC26",
                net_pos=(True if preflight_case == "boolean_true_primary" else
                         0 if preflight_case == "flat_position" else
                         -2 if preflight_case == "wrong_quantity" else
                         1 if long_entry else -1),
                avg_price=(True if preflight_case == "boolean_true_basis" else
                           66.0 if preflight_case == "wrong_basis" else entry_price),
            )
            if preflight_case in {"extra_position", "extra_false_position"}:
                return [primary, SimpleNamespace(
                    account_name="Broker-A", instrument="NQ DEC26",
                    net_pos=False if preflight_case == "extra_false_position" else 1,
                    avg_price=20000.0,
                )]
            return [primary]

        async def get_orders(self, _account=None, *, raise_on_degraded=False):
            assert raise_on_degraded
            if preflight_case == "unrelated_order":
                return [{"account": "Broker-A", "instrument": "NQ DEC26", "orderId": "NT-OTHER", "remainingQuantity": 1}]
            return []

        async def get_executions(self, _account=None, *, raise_on_degraded=False):
            assert raise_on_degraded
            return [{
                "account": "Broker-A", "instrument": "SI DEC26", "isExit": True,
                "marketPosition": "Short" if long_entry else "Long",
                "epoch": exit_time.timestamp() * 1000,
                "quantity": 1, "orderId": "NT-SL-EXIT", "price": 64.25,
            }]

    # _close_position's paired ledger writes need a committing transaction.
    monkeypatch.setattr(executor_mod, "get_db", executor_mod.get_db_bounded)
    async def no_sleep(_seconds):
        return None
    async def no_notify(*_args, **_kwargs):
        return None
    monkeypatch.setattr(executor_mod.asyncio, "sleep", no_sleep)
    executor = executor_mod.StrategyExecutor.__new__(executor_mod.StrategyExecutor)
    executor.ct_trader = _CT()
    executor.broker = "crosstrade"
    executor.running = True
    executor.strategies = []
    pending_order = {
        "strategy": None, "instrument": "SI.v.0", "order_db_id": 900,
        "quantity": 1, "action": entry_action, "placed_at": entry_time.replace(tzinfo=None),
    }
    executor._pending_orders = [pending_order]
    executor._flatten_pending = set()
    executor._sl_overlap_flatten_pending = {10}
    executor._is_cme_exit_send_safe = lambda **_kwargs: True
    executor._notify_flatten_deadline_missed = no_notify
    executor._notify_naked_bracket = no_notify
    executor._stamp_position_close_reason = lambda *_args, **_kwargs: None
    executor._schedule_follower_reconcile_after_master_flatten = lambda *_args: None
    strategy = SimpleNamespace(
        id=10, current_position=1 if long_entry else -1, broker_account_name="Broker-A",
        instrument_id="SI.v.0", live_instrument_id="SI.v.0", contract_symbol="SI",
        orphan_quarantined_at=claim_time,
        orphan_recovery_suppressed=False,
        _session_close_recovery_suppressed=False,
        _close_intent_claimed_at=None,
        _close_intent_verified_claimed_at=None,
        _session_close_verified_exit_price=None,
        _last_flatten_refused_before_send=False,
        session=None, daily_pnl=0.0, total_pnl=0.0, last_trade_date=None,
        last_signal_time=None, parameters={}, tick_size=0.005, point_value=5.0,
    )
    pending_order["strategy"] = strategy
    owner_check = executor._pending_entry_open_position_match(pending_order)
    assert owner_check.get("matched"), owner_check
    scheduled_watcher_tasks = []
    if preflight_case == "resumed_read_error":
        original_ownership = executor._pending_entry_open_position_match
        ownership_reads = 0

        def ownership_with_two_transient_reads(pending, *, allow_flat_runtime=False):
            nonlocal ownership_reads
            ownership_reads += 1
            # Initial watcher ownership is read 1; strict preflight is read 2;
            # after its read error the caller rechecks (read 3); first resumed
            # ownership is read 4. Both read 2 and read 4 are transient PG
            # connection failures; the next resumed check must use real SQL.
            if ownership_reads in {2, 4}:
                return {"status": "read_error"}
            return original_ownership(pending, allow_flat_runtime=allow_flat_runtime)

        executor._pending_entry_open_position_match = ownership_with_two_transient_reads

        class _CapturedTask:
            def add_done_callback(self, _callback):
                return None

        def capture_watcher(coro):
            scheduled_watcher_tasks.append(coro)
            return _CapturedTask()

        monkeypatch.setattr(executor_mod.asyncio, "create_task", capture_watcher)
    unrelated_pending = {
        "strategy": None, "instrument": "NQ.v.0", "order_db_id": 999,
        "quantity": 1, "action": "Buy", "placed_at": entry_time.replace(tzinfo=None),
    }
    if preflight_case == "booker_removes_receipt_during_terminal_wait":
        executor._pending_orders.append(unrelated_pending)
        monkeypatch.setattr(executor_mod, "_SL_OVERLAP_FILL_WAIT_S", 0.0)
        executor._lookup_broker_fill_price_since_root = lambda *_a, **_kw: 0.0
        ownership_ready = False
        original_ownership = executor._pending_entry_open_position_match
        original_terminal = executor._sl_overlap_no_fill_terminal_proven

        def delayed_ownership(pending, *, allow_flat_runtime=False):
            if pending is pending_order and not ownership_ready:
                return {"status": "source_booker_in_flight"}
            return original_ownership(pending, allow_flat_runtime=allow_flat_runtime)

        async def book_during_terminal_wait(pending):
            nonlocal ownership_ready
            result = await original_terminal(pending)
            if pending is pending_order:
                executor._pending_orders[:] = [
                    candidate for candidate in executor._pending_orders
                    if candidate is not pending
                ]
                ownership_ready = True
            return result

        executor._pending_entry_open_position_match = delayed_ownership
        executor._sl_overlap_no_fill_terminal_proven = book_during_terminal_wait
        monkeypatch.setattr(executor_mod, "_SL_OVERLAP_FILL_WAIT_S", 0.0)
    assert asyncio.run(executor._session_close_has_native_exit_evidence(
        strategy, "SI", datetime.now(UTC),
    )) == 64.25
    lag_sleep_delays = []
    virtual_lag_clock = {"loop": None, "now": None, "real_time": None}

    async def virtual_sleep(seconds):
        # Exercise the full 120-second safety budget without making this
        # ephemeral-PostgreSQL regression sleep in wall-clock time.
        lag_sleep_delays.append(seconds)
        if virtual_lag_clock["loop"] is not None:
            virtual_lag_clock["now"] += seconds

    monkeypatch.setattr(executor_mod.asyncio, "sleep", virtual_sleep)

    async def run_overlap_and_resumes():
        loop = asyncio.get_running_loop()
        virtual_lag_clock["loop"] = loop
        virtual_lag_clock["now"] = loop.time()
        virtual_lag_clock["real_time"] = loop.time
        loop.time = lambda: virtual_lag_clock["now"]
        try:
            await executor._sl_overlap_flatten_after_fill(
                strategy, "SI.v.0", entry_action, datetime.now(UTC), pending_order=pending_order,
            )
            while scheduled_watcher_tasks:
                await scheduled_watcher_tasks.pop(0)
        finally:
            loop.time = virtual_lag_clock["real_time"]
    asyncio.run(run_overlap_and_resumes())

    if preflight_case not in {
        "valid", "booker_removes_receipt_during_terminal_wait", "flat_then_exact",
        "resumed_read_error",
    }:
        assert strategy.current_position == (1 if long_entry else -1)
        assert strategy.orphan_recovery_suppressed is False
        assert strategy._close_intent_claimed_at is None
        assert executor._flatten_pending == set()
        expected_position_reads = 25 if preflight_case in {"flat_position", "flat_then_exact"} else 1
        assert executor.ct_trader.position_reads == expected_position_reads
        assert executor.ct_trader.flatten_calls == 0
        with pg.cursor() as cur:
            cur.execute("SELECT orphan_quarantined_at, orphan_recovery_suppressed FROM live_strategies WHERE id=10")
            assert cur.fetchone() == (claim_time, False)
            cur.execute("SELECT closed_at FROM live_positions WHERE id=901")
            assert cur.fetchone() == (None,)
        return

    assert strategy.current_position == 0
    assert strategy._close_intent_verified_claimed_at is None
    assert strategy._session_close_verified_exit_price is None
    assert executor._sl_overlap_flatten_pending == set()
    if preflight_case == "booker_removes_receipt_during_terminal_wait":
        assert all(candidate is not pending_order for candidate in executor._pending_orders)
        assert any(candidate is unrelated_pending for candidate in executor._pending_orders)
        executor._pending_orders = [unrelated_pending]
        asyncio.run(executor._check_fills_crosstrade())
        assert all(candidate is not pending_order for candidate in executor._pending_orders)
        assert strategy.current_position == 0
        assert strategy.orphan_quarantined_at is None
    with pg.cursor() as cur:
        cur.execute("""
            SELECT ls.current_position, ls.orphan_quarantined_at,
                   ls.orphan_recovery_suppressed, lp.closed_at,
                   lp.current_price, lp.realized_pnl
            FROM live_strategies ls JOIN live_positions lp ON lp.live_strategy_id=ls.id
            WHERE ls.id=10 AND lp.id=901
        """)
        row = cur.fetchone()
    assert row[0] == 0
    assert row[1] is None and row[2] is False
    assert row[3] is not None
    assert float(row[4]) == 64.25
    assert float(row[5]) == 4.85
    if preflight_case == "flat_then_exact":
        assert executor.ct_trader.position_reads >= 25
        assert sum(delay for delay in lag_sleep_delays if delay == 5) == 120
    if preflight_case == "resumed_read_error":
        assert ownership_reads >= 7
    if preflight_case == "flat_position":
        assert sum(delay for delay in lag_sleep_delays if delay == 5) == 120
        assert executor.ct_trader.flatten_calls == 0


def test_two_real_fast_poll_bookers_share_one_event_loop_and_one_receipt(pg, monkeypatch):
    """The supported one-executor event loop serializes the no-await booking block."""
    import asyncio

    _seed_accounts(pg)
    _order(pg, 890, T0, qty=1, root="SI", action="Sell")
    _fill(pg, "x-race-entry", "NT-RACE-ENTRY", T0, 101.0,
          order_link=890, side="Short")
    _event(pg, "NT-RACE-ENTRY", T0, action="Sell")
    with pg.cursor() as cur:
        cur.execute("""
            ALTER TABLE live_orders
              ADD COLUMN avg_fill_price numeric,
              ADD COLUMN filled_quantity integer,
              ADD COLUMN filled_at timestamp without time zone;
            ALTER TABLE live_positions
              ADD COLUMN IF NOT EXISTS avg_entry_price numeric,
              ADD COLUMN entry_v0_mark numeric;
            ALTER TABLE live_positions ALTER COLUMN id ADD GENERATED BY DEFAULT AS IDENTITY;
            ALTER TABLE live_strategies ADD COLUMN is_enabled boolean NOT NULL DEFAULT TRUE;
            UPDATE live_orders SET status='Sent' WHERE id=890;
        """)
    pg.commit()

    import src.config as config
    monkeypatch.setattr(config, "get_settings", lambda: SimpleNamespace(ralph_event_driven_fills=True))
    real_sleep = asyncio.sleep

    async def yield_sleep(_seconds):
        await real_sleep(0)

    monkeypatch.setattr(executor_mod.asyncio, "sleep", yield_sleep)
    executor = executor_mod.StrategyExecutor.__new__(executor_mod.StrategyExecutor)
    executor.broker = "crosstrade"
    executor.ct_trader = SimpleNamespace()
    executor._pending_orders = []
    executor._consecutive_failures = {}
    executor.strategies = []
    executor._record_fill_detection_metrics = lambda **_kwargs: None
    executor._measure_bracket_atomicity = lambda *_args: _noop()
    executor._resolve_entry_fill_price = lambda *_args, **_kwargs: (101.0, "broker_nt")
    executor._lookup_broker_fill_time = lambda *_args, **_kwargs: T0.isoformat()
    barrier = Barrier(2)

    def simultaneous_native_lookup(*_args, **_kwargs):
        barrier.wait(timeout=5)
        return 101.0

    executor._lookup_broker_fill_price_since = simultaneous_native_lookup

    @contextmanager
    def committed_db(*_args, **_kwargs):
        with executor_mod.get_db_bounded() as conn:
            yield conn

    monkeypatch.setattr(executor_mod, "get_db", committed_db)
    strategy = SimpleNamespace(
        id=10, broker_account_name="Broker-A", instrument_id="SI.v.0",
        live_instrument_id="SI.v.0", contract_symbol="SI.v.0",
        current_position=0, follower_accounts=[], parameters={},
    )
    executor.strategies = [strategy]
    pending = {
        "strategy": strategy, "instrument": "SI.v.0", "order_db_id": 890,
        "quantity": 1, "action": "Sell", "placed_at": T0.replace(tzinfo=None),
        "order_format": "bracket",
    }
    executor._pending_orders.append(pending)

    async def run_two_bookers():
        await asyncio.gather(
            executor._fast_poll_after_send(pending),
            executor._fast_poll_after_send(pending),
        )

    asyncio.run(run_two_bookers())
    with pg.cursor() as cur:
        cur.execute("SELECT count(*) FROM live_fills WHERE live_order_id=890")
        fill_count = cur.fetchone()[0]
        cur.execute("SELECT count(*) FROM live_positions WHERE live_strategy_id=10 AND closed_at IS NULL")
        position_count = cur.fetchone()[0]
        cur.execute("SELECT current_position FROM live_strategies WHERE id=10")
        current_position = cur.fetchone()[0]
    assert (fill_count, position_count, current_position) == (1, 1, -1)


async def _noop():
    return None


def test_flat_runtime_ownership_permission_is_call_scoped_under_concurrent_pg_reads(pg, monkeypatch):
    """A booker's flat-runtime exception cannot leak through a shared pending dict to the SL watcher."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from types import SimpleNamespace

    _seed_accounts(pg)
    entry_time = T0
    _order(pg, 890, entry_time, qty=1, action="Sell")
    _fill(pg, "x-flat-runtime-owner", "NT-FLAT-RUNTIME-OWNER", entry_time, 101.0,
          order_link=890, side="Short")
    _event(pg, "NT-FLAT-RUNTIME-OWNER", entry_time, action="Sell")
    with pg.cursor() as cur:
        cur.execute("""
            ALTER TABLE live_positions ADD COLUMN IF NOT EXISTS avg_entry_price numeric;
            ALTER TABLE live_orders
              ADD COLUMN avg_fill_price numeric,
              ADD COLUMN filled_quantity integer,
              ADD COLUMN filled_at timestamptz;
            UPDATE live_orders SET status='Filled', avg_fill_price=101.0,
                   filled_quantity=1, filled_at=%s WHERE id=890;
            UPDATE live_strategies SET current_position=0 WHERE id=10;
            INSERT INTO live_positions
              (id,live_strategy_id,effective_account,contract_symbol,opened_at,quantity,avg_entry_price)
            VALUES (891,10,'Broker-A','SI.v.0',%s,-1,101.0);
            INSERT INTO live_fills (live_order_id,quantity,price,filled_at)
            VALUES (890,1,101.0,%s);
        """, (entry_time, entry_time.replace(tzinfo=None), entry_time.replace(tzinfo=None)))
    pg.commit()

    monkeypatch.setattr(executor_mod, "get_db", executor_mod.get_db_bounded)
    executor = executor_mod.StrategyExecutor.__new__(executor_mod.StrategyExecutor)
    strategy = SimpleNamespace(
        id=10, current_position=0, broker_account_name="Broker-A", instrument_id="SI.v.0",
    )
    pending = {
        "strategy": strategy, "instrument": "SI.v.0", "order_db_id": 890,
        "quantity": 1, "action": "Sell", "placed_at": entry_time.replace(tzinfo=None),
    }
    start = Barrier(2)

    def watcher_proof():
        start.wait()
        return executor._pending_entry_open_position_match(pending)

    def booker_preflight():
        start.wait()
        return executor._preflight_ct_entry_booking(
            strategy, pending, 101.0, entry_time.isoformat(),
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        watcher = pool.submit(watcher_proof)
        booker = pool.submit(booker_preflight)
        watcher_result, booker_result = watcher.result(), booker.result()

    assert watcher_result["status"] == "strategy_position_mismatch"
    assert booker_result == {"ok": True, "already_recorded": True, "already_owned": True}
    assert "_allow_flat_runtime_for_ownership_check" not in pending


def test_ct_rest_booking_refusal_does_not_run_follower_reconcile(pg, monkeypatch):
    """A native preflight refusal restores pending but is not a booked bracket for followers."""
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    _seed_accounts(pg)
    _order(pg, 892, T0, qty=1, action="Sell")
    with pg.cursor() as cur:
        cur.execute("UPDATE live_orders SET status='Sent' WHERE id=892")
    pg.commit()

    class _CT:
        async def get_positions(self, _account=None, *, raise_on_degraded=False):
            return [SimpleNamespace(instrument="SI DEC26", avg_price=101.0, net_pos=-1)]

    import src.config as config
    monkeypatch.setattr(config, "get_settings", lambda: SimpleNamespace(ralph_event_driven_fills=False))
    monkeypatch.setattr(executor_mod.asyncio, "sleep", AsyncMock())
    executor = executor_mod.StrategyExecutor.__new__(executor_mod.StrategyExecutor)
    executor.ct_trader = _CT()
    executor.broker = "crosstrade"
    executor._pending_orders = []
    executor._consecutive_failures = {}
    executor._record_fill_detection_metrics = lambda **_kwargs: None
    executor._resolve_entry_fill_price = lambda *_args, **_kwargs: (101.0, "broker_nt")
    executor._lookup_broker_fill_time = lambda *_args, **_kwargs: T0.isoformat()
    follower_check = AsyncMock()
    executor._post_bracket_follower_check = follower_check
    strategy = SimpleNamespace(
        id=10, broker_account_name="Broker-A", instrument_id="SI.v.0",
        follower_accounts=[{"account_name": "Sim-Follower"}],
    )
    pending = {
        "strategy": strategy, "instrument": "SI.v.0", "order_db_id": 892,
        "quantity": 1, "action": "Sell", "placed_at": T0.replace(tzinfo=None),
    }
    executor._pending_orders.append(pending)

    asyncio.run(executor._fast_poll_after_send(pending))

    assert executor._pending_orders == [pending]
    follower_check.assert_not_awaited()
    with pg.cursor() as cur:
        cur.execute("SELECT status FROM live_orders WHERE id=892")
        assert cur.fetchone() == ("Sent",)
        cur.execute("SELECT COUNT(*) FROM live_fills WHERE live_order_id=892")
        assert cur.fetchone() == (0,)
        cur.execute("SELECT COUNT(*) FROM live_positions WHERE live_strategy_id=10")
        assert cur.fetchone() == (0,)


def test_post_session_verified_flatten_closes_paired_ledger_in_caller(pg, monkeypatch):
    """The post-session caller books the native close before resolving pending."""
    import asyncio
    from types import SimpleNamespace

    _seed_accounts(pg)
    claim_time = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=2)
    entry_time = datetime.now(UTC) - timedelta(seconds=1)
    exit_time = datetime.now(UTC) + timedelta(seconds=5)
    _order(pg, 777, entry_time, qty=1, action="Sell")
    _fill(pg, "x-post-entry", "NT-POST-ENTRY", entry_time, 65.0,
          order_link=777, side="Short")
    _event(pg, "NT-POST-ENTRY", entry_time, action="Sell")
    with pg.cursor() as cur:
        cur.execute("""
            ALTER TABLE live_strategies
              ADD COLUMN daily_pnl numeric NOT NULL DEFAULT 0,
              ADD COLUMN total_pnl numeric NOT NULL DEFAULT 0,
              ADD COLUMN last_signal_time timestamp,
              ADD COLUMN last_trade_date date;
            ALTER TABLE live_positions
              ADD COLUMN IF NOT EXISTS avg_entry_price numeric,
              ADD COLUMN entry_v0_mark numeric,
              ADD COLUMN realized_pnl numeric,
              ADD COLUMN current_price numeric,
              ADD COLUMN unrealized_pnl numeric;
            UPDATE live_strategies
            SET current_position=-1, orphan_quarantined_at=%s,
                orphan_recovery_suppressed=FALSE
            WHERE id=10;
            INSERT INTO live_positions
              (id, live_strategy_id, effective_account, contract_symbol, opened_at,
               quantity, avg_entry_price, entry_v0_mark, stop_order_id)
            VALUES (902,10,'Broker-A','SI.v.0',%s,-1,65.0,65.0,'NT-SL');
            INSERT INTO live_fills (live_order_id, quantity, price, filled_at)
            VALUES (777,1,65.0,%s);
            INSERT INTO nt_order_events
              (order_id, account, instrument, order_action, order_state, quantity, nt_time)
            VALUES ('NT-POST-EXIT','Broker-A','SI DEC26','BuyToCover','Filled',1,%s);
        """, (claim_time, entry_time.replace(tzinfo=None),
              entry_time.replace(tzinfo=None), exit_time))
    pg.commit()

    class _Session:
        def is_active(self):
            return False

    class _CT:
        position_reads = 0

        async def flatten_position_with_status(self, _account, _instrument):
            return True, False

        async def get_positions(self, _account=None, *, raise_on_degraded=False):
            assert raise_on_degraded
            self.position_reads += 1
            return ([SimpleNamespace(instrument="SI DEC26", net_pos=-1)]
                    if self.position_reads == 1 else [])

        async def get_orders(self, _account=None, *, raise_on_degraded=False):
            assert raise_on_degraded
            return []

        async def get_executions(self, _account=None, *, raise_on_degraded=False):
            assert raise_on_degraded
            return [{
                "account": "Broker-A", "instrument": "SI DEC26", "isExit": True,
                "marketPosition": "Long", "epoch": exit_time.timestamp() * 1000,
                "quantity": 1, "orderId": "NT-POST-EXIT", "price": 64.25,
            }]

    monkeypatch.setattr(executor_mod, "get_db", executor_mod.get_db_bounded)
    async def no_sleep(_seconds):
        return None
    async def no_notify(*_args, **_kwargs):
        return None
    monkeypatch.setattr(executor_mod.asyncio, "sleep", no_sleep)
    executor = executor_mod.StrategyExecutor.__new__(executor_mod.StrategyExecutor)
    executor.ct_trader = _CT()
    executor.broker = "crosstrade"
    executor.running = True
    executor.strategies = []
    executor._pending_orders = []
    executor._flatten_pending = set()
    executor._post_session_flatten_failures = {}
    executor._consecutive_failures = {}
    executor._is_cme_exit_send_safe = lambda **_kwargs: True
    executor._flatten_cross_close_risk = lambda *_args, **_kwargs: False
    executor._notify_flatten_deadline_missed = no_notify
    executor._notify_flatten_cross_close_blocked = no_notify
    executor._notify_post_session_flatten_stuck = no_notify
    executor._update_position_prices = no_notify
    entry_recovery_calls = []
    executor._try_nt_entry_only_recovery = lambda pending: entry_recovery_calls.append(pending) or False
    strategy = SimpleNamespace(
        id=10, current_position=-1, broker_account_name="Broker-A",
        instrument_id="SI.v.0", live_instrument_id="SI.v.0",
        orphan_quarantined_at=claim_time, orphan_recovery_suppressed=False,
        _session_close_recovery_suppressed=False, _close_intent_claimed_at=None,
        _close_intent_verified_claimed_at=None, _session_close_verified_exit_price=None,
        _last_flatten_refused_before_send=False, session=_Session(),
        daily_pnl=0.0, total_pnl=0.0, last_trade_date=None, last_signal_time=None,
        parameters={}, tick_size=0.005, point_value=5.0,
    )
    pending = {
        "strategy": strategy, "instrument": "SI.v.0", "order_db_id": 777,
        "quantity": 1, "action": "Sell", "placed_at": datetime.utcnow() - timedelta(seconds=1),
        "_unconfirmed_entry_quarantined": True,
    }
    executor.strategies = [strategy]
    executor._pending_orders = [pending]

    asyncio.run(executor._check_fills_crosstrade())

    assert pending not in executor._pending_orders
    assert strategy.current_position == 0
    assert strategy.orphan_quarantined_at is None
    assert strategy.orphan_recovery_suppressed is False
    assert pending["_nt_entry_recovered"] is True
    assert entry_recovery_calls == []
    with pg.cursor() as cur:
        cur.execute("""
            SELECT ls.current_position, ls.orphan_quarantined_at,
                   ls.orphan_recovery_suppressed, lp.closed_at,
                   lp.current_price, lp.realized_pnl
            FROM live_strategies ls JOIN live_positions lp ON lp.live_strategy_id=ls.id
            WHERE ls.id=10 AND lp.id=902
        """)
        row = cur.fetchone()
    assert row[0] == 0
    assert row[1] is None and row[2] is False
    assert row[3] is not None
    assert float(row[4]) == 64.25
    assert float(row[5]) == 3.75

    # A later poll has no pending receipt to replay; the closed row/P&L stay
    # exactly once after current_position was made flat by the caller.
    asyncio.run(executor._check_fills_crosstrade())
    with pg.cursor() as cur:
        cur.execute("""
            SELECT COUNT(*) FILTER (WHERE closed_at IS NULL), COUNT(*),
                   current_position, total_pnl
            FROM live_positions CROSS JOIN live_strategies
            WHERE live_strategy_id=10 AND live_strategies.id=10
            GROUP BY current_position, total_pnl
        """)
        later = cur.fetchone()
    assert later == (0, 1, 0, 3.75)


@pytest.mark.parametrize(
    ("old_position_price", "old_position_contract", "expected_status"),
    [
        (99.0, "SI", "open_position_basis_mismatch"),
        (101.0, "SI", "open_position_time_mismatch"),
        (101.0, "SI MAR27", "open_position_contract_mismatch"),
    ],
    ids=["different-basis", "same-basis-different-entry-time", "different-expiry"],
)
def test_post_session_does_not_assign_older_open_row_to_new_pending_trip(
    pg, monkeypatch, old_position_price, old_position_contract, expected_status,
):
    """An older same-account/root position cannot satisfy a newer pending order."""
    import asyncio
    from unittest.mock import AsyncMock, MagicMock
    from types import SimpleNamespace

    _seed_accounts(pg)
    old_entry = T0
    new_entry = T0 + timedelta(seconds=80)
    claim_time = datetime.now(UTC).replace(tzinfo=None)
    _order(pg, 700, old_entry, qty=1, action="Sell")
    _fill(pg, "x-old-short", "NT-OLD-SHORT", old_entry, 99.0,
          order_link=700, side="Short")
    _event(pg, "NT-OLD-SHORT", old_entry, action="Sell")
    _order(pg, 701, new_entry, qty=1, action="Sell")
    _fill(pg, "x-new-short", "NT-NEW-SHORT", new_entry, 101.0,
          order_link=701, side="Short")
    _event(pg, "NT-NEW-SHORT", new_entry, action="Sell")
    with pg.cursor() as cur:
        cur.execute("""
            ALTER TABLE live_positions ADD COLUMN IF NOT EXISTS avg_entry_price numeric;
            INSERT INTO live_positions
              (id, live_strategy_id, effective_account, contract_symbol, opened_at,
               quantity, avg_entry_price)
            VALUES (903,10,'Broker-A',%s,%s,-1,%s);
            INSERT INTO live_fills (live_order_id, quantity, price, filled_at)
            VALUES (700,1,99.0,%s),(701,1,101.0,%s);
            UPDATE live_strategies
               SET current_position=-1, orphan_quarantined_at=%s,
                   orphan_recovery_suppressed=FALSE
             WHERE id=10;
        """, (old_position_contract, old_entry.replace(tzinfo=None), old_position_price,
              old_entry.replace(tzinfo=None), new_entry.replace(tzinfo=None), claim_time))
    pg.commit()

    class _Session:
        def is_active(self):
            return False

    class _CT:
        async def get_positions(self, _account=None, *, raise_on_degraded=False):
            assert raise_on_degraded
            return [SimpleNamespace(instrument="SI DEC26", net_pos=-1)]

    monkeypatch.setattr(executor_mod, "get_db", executor_mod.get_db_bounded)
    executor = executor_mod.StrategyExecutor.__new__(executor_mod.StrategyExecutor)
    executor.ct_trader = _CT()
    executor.broker = "crosstrade"
    executor.strategies = []
    executor._pending_orders = []
    executor._flatten_pending = set()
    executor._post_session_flatten_failures = {}
    executor._consecutive_failures = {}
    executor._flatten_cross_close_risk = lambda *_args, **_kwargs: False
    executor._flatten_with_verify = AsyncMock(return_value=True)
    executor._book_verified_flatten = MagicMock(return_value=True)
    executor._notify_flatten_deadline_missed = AsyncMock(return_value=True)
    executor._notify_post_session_flatten_stuck = AsyncMock(return_value=True)
    executor._update_position_prices = AsyncMock(return_value=None)
    executor._try_nt_entry_only_recovery = MagicMock(return_value=True)
    strategy = SimpleNamespace(
        id=10, current_position=-1, broker_account_name="Broker-A",
        instrument_id="SI.v.0", live_instrument_id="SI.v.0",
        orphan_quarantined_at=claim_time, orphan_recovery_suppressed=False,
        _session_close_recovery_suppressed=False, session=_Session(),
    )
    pending = {
        "strategy": strategy, "instrument": "SI.v.0", "order_db_id": 701,
        "quantity": 1, "action": "Sell", "placed_at": new_entry.replace(tzinfo=None),
        "_unconfirmed_entry_quarantined": True,
    }
    executor.strategies = [strategy]
    executor._pending_orders = [pending]

    evidence = executor._lookup_bound_entry_fills(
        701, "Broker-A", "SI", "Sell", 1, 10,
    )
    assert evidence["status"] == "matched", "new pending's native identity is exact"
    ownership = executor._pending_entry_open_position_match(pending)
    assert ownership["status"] == expected_status

    asyncio.run(executor._check_fills_crosstrade())

    assert pending in executor._pending_orders
    executor._flatten_with_verify.assert_not_awaited()
    executor._book_verified_flatten.assert_not_called()
    executor._try_nt_entry_only_recovery.assert_not_called()
    assert strategy.current_position == -1
    with pg.cursor() as cur:
        cur.execute("""
            SELECT COUNT(*), COUNT(*) FILTER (WHERE closed_at IS NULL),
                   MAX(avg_entry_price)
              FROM live_positions WHERE live_strategy_id=10
        """)
        assert cur.fetchone() == (1, 1, Decimal(str(old_position_price)))


@pytest.mark.parametrize("broker_exposure", [True, False], ids=["broker-open", "broker-flat"])
def test_post_session_recovery_cannot_adopt_older_same_basis_trip_while_runtime_is_flat(
    pg, monkeypatch, broker_exposure,
):
    """Exact new entry evidence cannot adopt or mutate an older row before ownership proof."""
    import asyncio
    from unittest.mock import AsyncMock, MagicMock
    from types import SimpleNamespace

    _seed_accounts(pg)
    old_entry = T0
    new_entry = T0 + timedelta(seconds=80)
    old_quarantine = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=2)
    _order(pg, 700, old_entry, qty=1, action="Sell")
    _fill(pg, "x-old-short-flat-recovery", "NT-OLD-SHORT-FLAT", old_entry, 101.0,
          order_link=700, side="Short")
    _event(pg, "NT-OLD-SHORT-FLAT", old_entry, action="Sell")
    _order(pg, 701, new_entry, qty=1, action="Sell")
    _fill(pg, "x-new-short-flat-recovery", "NT-NEW-SHORT-FLAT", new_entry, 101.0,
          order_link=701, side="Short")
    _event(pg, "NT-NEW-SHORT-FLAT", new_entry, action="Sell")
    with pg.cursor() as cur:
        cur.execute("""
            ALTER TABLE live_strategies ADD COLUMN is_enabled boolean NOT NULL DEFAULT TRUE;
            ALTER TABLE live_orders
              ADD COLUMN avg_fill_price numeric,
              ADD COLUMN filled_quantity integer,
              ADD COLUMN filled_at timestamptz;
            ALTER TABLE live_positions ADD COLUMN IF NOT EXISTS avg_entry_price numeric;
            UPDATE live_strategies
               SET current_position=0, orphan_quarantined_at=%s,
                   orphan_recovery_suppressed=FALSE
             WHERE id=10;
            INSERT INTO live_positions
              (id, live_strategy_id, effective_account, contract_symbol, opened_at,
               quantity, avg_entry_price)
            VALUES (904,10,'Broker-A','SI',%s,-1,101.0);
            INSERT INTO live_fills (live_order_id, quantity, price, filled_at)
            VALUES (700,1,101.0,%s);
        """, (old_quarantine, old_entry.replace(tzinfo=None), old_entry.replace(tzinfo=None)))
    pg.commit()

    class _Session:
        def is_active(self):
            return False

    class _CT:
        flatten_calls = 0

        async def get_positions(self, _account=None, *, raise_on_degraded=False):
            assert raise_on_degraded
            return (
                [SimpleNamespace(instrument="SI DEC26", net_pos=-1)]
                if broker_exposure else []
            )

        async def flatten_position_with_status(self, _account, _instrument):
            self.flatten_calls += 1
            return True, False

    monkeypatch.setattr(executor_mod, "get_db", executor_mod.get_db_bounded)
    executor = executor_mod.StrategyExecutor.__new__(executor_mod.StrategyExecutor)
    executor.ct_trader = _CT()
    executor.broker = "crosstrade"
    executor.running = True
    executor.strategies = []
    executor._pending_orders = []
    executor._flatten_pending = set()
    executor._post_session_flatten_failures = {}
    executor._consecutive_failures = {}
    executor._is_cme_exit_send_safe = lambda **_kwargs: True
    executor._flatten_cross_close_risk = lambda *_args, **_kwargs: False
    executor._flatten_with_verify = AsyncMock(return_value=True)
    executor._book_verified_flatten = MagicMock(
        side_effect=AssertionError("unrelated ledger row must not be booked closed")
    )
    executor._notify_flatten_deadline_missed = AsyncMock(return_value=True)
    executor._notify_flatten_cross_close_blocked = AsyncMock(return_value=True)
    executor._notify_post_session_flatten_stuck = AsyncMock(return_value=True)
    executor._update_position_prices = AsyncMock(return_value=None)
    executor.md_feed = None
    strategy = SimpleNamespace(
        id=10, current_position=0, broker_account_name="Broker-A",
        instrument_id="SI.v.0", live_instrument_id="SI.v.0", contract_symbol="SI",
        orphan_quarantined_at=old_quarantine, orphan_recovery_suppressed=False,
        _session_close_recovery_suppressed=False, session=_Session(),
        parameters={}, tick_size=0.005, point_value=5.0,
    )
    pending = {
        "strategy": strategy, "instrument": "SI.v.0", "order_db_id": 701,
        "quantity": 1, "action": "Sell", "placed_at": new_entry.replace(tzinfo=None),
        "_unconfirmed_entry_quarantined": True,
    }
    executor.strategies = [strategy]
    executor._pending_orders = [pending]

    # Exact new native evidence is available, but the same-basis older row has a
    # different native entry timestamp and only the old source receipt. Recovery
    # must reject before mutating order/fill/position state.
    assert executor._lookup_bound_entry_fills(
        701, "Broker-A", "SI", "Sell", 1, 10,
    )["status"] == "matched"
    asyncio.run(executor._check_fills_crosstrade())

    assert pending in executor._pending_orders
    assert pending.get("_nt_entry_recovered") is not True
    executor._flatten_with_verify.assert_not_awaited()
    assert executor.ct_trader.flatten_calls == 0
    executor._book_verified_flatten.assert_not_called()
    executor._notify_flatten_deadline_missed.assert_awaited()
    assert strategy.current_position == 0
    assert strategy.orphan_quarantined_at is not None
    assert strategy.orphan_recovery_suppressed is False
    with pg.cursor() as cur:
        cur.execute("""
            SELECT COUNT(*), COUNT(*) FILTER (WHERE closed_at IS NULL),
                   MIN(opened_at), MAX(avg_entry_price)
              FROM live_positions WHERE live_strategy_id=10
        """)
        assert cur.fetchone() == (1, 1, old_entry.replace(tzinfo=None), Decimal("101.0"))
        cur.execute("SELECT COUNT(*) FROM live_fills WHERE live_order_id=701")
        assert cur.fetchone() == (0,)
        cur.execute("SELECT status, avg_fill_price, filled_quantity, filled_at FROM live_orders WHERE id=701")
        assert cur.fetchone() == ("Filled", None, None, None)


def test_sl_overlap_rejects_same_basis_runtime_quantity_from_older_trip(pg, monkeypatch):
    """A same-signed runtime quantity is not ownership proof for the SL close."""
    import asyncio
    from unittest.mock import AsyncMock, MagicMock
    from types import SimpleNamespace

    _seed_accounts(pg)
    old_entry = T0
    new_entry = T0 + timedelta(seconds=80)
    _order(pg, 700, old_entry, qty=1, action="Sell")
    _fill(pg, "x-old-sl-overlap", "NT-OLD-OVERLAP", old_entry, 101.0,
          order_link=700, side="Short")
    _event(pg, "NT-OLD-OVERLAP", old_entry, action="Sell")
    _order(pg, 701, new_entry, qty=1, action="Sell")
    _fill(pg, "x-new-sl-overlap", "NT-NEW-OVERLAP", new_entry, 101.0,
          order_link=701, side="Short")
    _event(pg, "NT-NEW-OVERLAP", new_entry, action="Sell")
    with pg.cursor() as cur:
        cur.execute("""
            ALTER TABLE live_positions ADD COLUMN IF NOT EXISTS avg_entry_price numeric;
            UPDATE live_strategies SET current_position=-1 WHERE id=10;
            INSERT INTO live_positions
              (id, live_strategy_id, effective_account, contract_symbol, opened_at,
               quantity, avg_entry_price)
            VALUES (905,10,'Broker-A','SI',%s,-1,101.0);
            INSERT INTO live_fills (live_order_id, quantity, price, filled_at)
            VALUES (700,1,101.0,%s);
        """, (old_entry.replace(tzinfo=None), old_entry))
    pg.commit()

    class _CT:
        async def get_positions(self, _account=None, *, raise_on_degraded=False):
            assert raise_on_degraded
            return [SimpleNamespace(instrument="SI DEC26", net_pos=-1)]

    monkeypatch.setattr(executor_mod, "get_db", executor_mod.get_db_bounded)
    monkeypatch.setattr(executor_mod, "_SL_OVERLAP_FILL_WAIT_S", 0.01)
    executor = executor_mod.StrategyExecutor.__new__(executor_mod.StrategyExecutor)
    executor.broker = "crosstrade"
    executor.running = True
    executor.ct_trader = _CT()
    executor._pending_orders = []
    executor._flatten_pending = set()
    executor._sl_overlap_flatten_pending = {10}
    executor._lookup_broker_fill_price_since_root = lambda *_args: 101.0
    executor._flatten_with_verify = AsyncMock(return_value=True)
    executor._stamp_position_close_reason = MagicMock()
    executor._schedule_follower_reconcile_after_master_flatten = MagicMock()
    executor._handle_naked_bracket = MagicMock()
    async def stop_after_page(*_args, **_kwargs):
        executor.running = False
    executor._notify_naked_bracket = AsyncMock(side_effect=stop_after_page)
    strategy = SimpleNamespace(
        id=10, current_position=-1, broker_account_name="Broker-A",
        instrument_id="SI.v.0", live_instrument_id="SI.v.0", contract_symbol="SI",
        orphan_quarantined_at=None, orphan_recovery_suppressed=False,
        _session_close_recovery_suppressed=False,
    )
    pending = {
        "strategy": strategy, "instrument": "SI.v.0", "order_db_id": 701,
        "quantity": 1, "action": "Sell", "placed_at": new_entry.replace(tzinfo=None),
    }
    executor._pending_orders = [pending]

    assert executor._lookup_bound_entry_fills(701, "Broker-A", "SI", "Sell", 1, 10)["status"] == "matched"
    assert executor._pending_entry_open_position_match(pending)["status"] == "open_position_time_mismatch"
    asyncio.run(executor._sl_overlap_flatten_after_fill(
        strategy, "SI.v.0", "Sell", new_entry, pending_order=pending,
    ))

    assert pending in executor._pending_orders
    executor._flatten_with_verify.assert_not_awaited()
    executor._stamp_position_close_reason.assert_not_called()
    executor._schedule_follower_reconcile_after_master_flatten.assert_not_called()
    with pg.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM live_fills WHERE live_order_id=701")
        assert cur.fetchone() == (0,)
        cur.execute("""
            SELECT orphan_quarantined_at IS NOT NULL, orphan_recovery_suppressed
              FROM live_strategies WHERE id=10
        """)
        assert cur.fetchone() == (False, False)


def test_generic_broker_flat_retry_requires_native_exit_and_uses_its_price(pg, monkeypatch):
    """After a failed paired SL close, generic polling defers bars until native proof lands."""
    import asyncio
    from unittest.mock import AsyncMock, MagicMock
    from types import SimpleNamespace
    import pandas as pd

    _seed_accounts(pg)
    now = datetime.now(UTC)
    entry_time = now - timedelta(minutes=1)
    _order(pg, 800, entry_time, qty=1, action="Sell")
    _fill(pg, "x-generic-retry-entry", "NT-GENERIC-ENTRY", entry_time, 65.0,
          order_link=800, side="Short")
    _event(pg, "NT-GENERIC-ENTRY", entry_time, action="Sell")
    with pg.cursor() as cur:
        cur.execute("""
            ALTER TABLE live_positions ADD COLUMN IF NOT EXISTS avg_entry_price numeric;
            ALTER TABLE live_orders
              ADD COLUMN order_type text NOT NULL DEFAULT 'bracket',
              ADD COLUMN filled_quantity integer,
              ADD COLUMN avg_fill_price numeric,
              ADD COLUMN filled_at timestamptz;
            UPDATE live_strategies SET current_position=-1,
                orphan_quarantined_at=%s, orphan_recovery_suppressed=TRUE WHERE id=10;
            INSERT INTO live_positions
              (id, live_strategy_id, effective_account, contract_symbol, opened_at,
               quantity, avg_entry_price)
            VALUES (990,10,'Broker-A','SI',%s,-1,65.0);
            INSERT INTO live_fills (live_order_id, quantity, price, filled_at)
            VALUES (800,1,65.0,%s);
            UPDATE live_orders SET filled_quantity=1, avg_fill_price=65.0,
                filled_at=%s, status='Filled' WHERE id=800;
        """, (now.replace(tzinfo=None), entry_time.replace(tzinfo=None), entry_time, entry_time))
    pg.commit()

    class _CT:
        async def get_positions(self, _account=None, *, raise_on_degraded=False):
            assert raise_on_degraded
            return []

    monkeypatch.setattr(executor_mod, "get_db", executor_mod.get_db_bounded)
    async def no_sleep(_seconds):
        return None
    monkeypatch.setattr(executor_mod.asyncio, "sleep", no_sleep)
    executor = executor_mod.StrategyExecutor.__new__(executor_mod.StrategyExecutor)
    executor.broker = "crosstrade"
    executor.strategies = []
    executor._pending_orders = []
    executor._flatten_pending = set()
    executor.ct_trader = _CT()
    executor._market_safety_now = lambda: now
    executor._cme_market_open_status = lambda **_kwargs: True
    executor._notify_reconcile_mismatch = AsyncMock(return_value=None)
    executor._notify_flatten_deadline_missed = AsyncMock(return_value=True)
    executor._update_position_prices = AsyncMock(return_value=None)
    executor._close_position = MagicMock(return_value=True)
    executor.md_feed = SimpleNamespace(
        get_bars=MagicMock(return_value=pd.DataFrame({"Close": [100.0]})),
    )
    strategy = SimpleNamespace(
        id=10, current_position=-1, broker_account_name="Broker-A",
        instrument_id="SI.v.0", live_instrument_id="SI.v.0", contract_symbol="SI",
        _session_close_recovery_suppressed=True,
        parameters={}, tick_size=0.005, point_value=5.0,
    )
    executor.strategies = [strategy]

    # Without an exit fill, the real generic broker-flat gate defers before a
    # bar read or ledger close, preserving the prior suppression claim.
    asyncio.run(executor._check_fills_crosstrade())
    assert executor._close_position.call_count == 0
    assert executor.md_feed.get_bars.call_count == 0
    with pg.cursor() as cur:
        cur.execute("SELECT closed_at FROM live_positions WHERE id=990")
        assert cur.fetchone() == (None,)
        cur.execute("SELECT orphan_recovery_suppressed FROM live_strategies WHERE id=10")
        assert cur.fetchone() == (True,)

    exit_time = now + timedelta(seconds=1)
    _fill(pg, "x-generic-retry-exit", "NT-GENERIC-EXIT", exit_time, 64.25,
          order_link=None, side="Long")
    _event(pg, "NT-GENERIC-EXIT", exit_time, action="BuyToCover")
    executor._market_safety_now = lambda: now + timedelta(seconds=31)
    asyncio.run(executor._check_fills_crosstrade())

    executor._close_position.assert_called_once_with(
        strategy, 64.25, executor_mod._EXIT_KIND_BRACKET,
        verified_exit_fill_price=64.25,
    )
    assert executor.md_feed.get_bars.call_count == 1
    with pg.cursor() as cur:
        cur.execute("SELECT orphan_recovery_suppressed FROM live_strategies WHERE id=10")
        assert cur.fetchone() == (True,)


def test_create_position_refuses_cross_trade_duplicate_with_different_native_entry_time(pg, monkeypatch):
    """The duplicate-row guard independently refuses an older same-basis trip."""
    from types import SimpleNamespace

    _seed_accounts(pg)
    old_entry = T0
    new_entry = T0 + timedelta(seconds=80)
    _order(pg, 850, old_entry, action="Sell")
    _fill(pg, "x-create-old", "NT-CREATE-OLD", old_entry, 101.0,
          order_link=850, side="Short")
    _event(pg, "NT-CREATE-OLD", old_entry, action="Sell")
    _order(pg, 851, new_entry, action="Sell")
    _fill(pg, "x-create-new", "NT-CREATE-NEW", new_entry, 101.0,
          order_link=851, side="Short")
    _event(pg, "NT-CREATE-NEW", new_entry, action="Sell")
    with pg.cursor() as cur:
        cur.execute("""
            ALTER TABLE live_positions ADD COLUMN IF NOT EXISTS avg_entry_price numeric;
            INSERT INTO live_positions
              (id, live_strategy_id, effective_account, contract_symbol, opened_at,
               quantity, avg_entry_price)
            VALUES (991,10,'Broker-A','SI',%s,-1,101.0);
            INSERT INTO live_fills (live_order_id, quantity, price, filled_at)
            VALUES (850,1,101.0,%s), (851,1,101.0,%s);
        """, (old_entry.replace(tzinfo=None), old_entry, new_entry))
    pg.commit()
    monkeypatch.setattr(executor_mod, "get_db", executor_mod.get_db_bounded)
    executor = executor_mod.StrategyExecutor.__new__(executor_mod.StrategyExecutor)
    executor.broker = "crosstrade"
    executor.strategies = []
    strategy = SimpleNamespace(
        id=10, current_position=0, broker_account_name="Broker-A",
        instrument_id="SI.v.0", contract_symbol="SI",
    )

    with pytest.raises(RuntimeError, match="ownership proof failed|not proven"):
        executor._create_position(
            strategy,
            {
                "order_db_id": 851, "instrument": "SI.v.0", "quantity": 1,
                "action": "Sell",
            },
            101.0, new_entry.isoformat(),
        )

    assert strategy.current_position == 0
    with pg.cursor() as cur:
        cur.execute("SELECT current_position FROM live_strategies WHERE id=10")
        assert cur.fetchone() == (0,)
        cur.execute("SELECT COUNT(*), MAX(opened_at), MAX(avg_entry_price) FROM live_positions WHERE live_strategy_id=10")
        assert cur.fetchone() == (1, old_entry.replace(tzinfo=None), Decimal("101.0"))


@pytest.mark.parametrize(
    ("submitted_quantity", "submitted_price"),
    [(2, 101.0), (1, 102.0)],
    ids=["wrong-quantity", "wrong-price"],
)
def test_create_position_requires_native_quantity_and_price_for_new_row(
    pg, monkeypatch, submitted_quantity, submitted_price,
):
    """A valid identity link cannot authorize caller-supplied fill economics."""
    from types import SimpleNamespace

    _seed_accounts(pg)
    _order(pg, 852, T0, action="Sell", qty=1)
    _fill(pg, "x-create-price-qty", "NT-CREATE-PRICE-QTY", T0, 101.0,
          order_link=852, side="Short")
    _event(pg, "NT-CREATE-PRICE-QTY", T0, action="Sell")
    pg.commit()
    monkeypatch.setattr(executor_mod, "get_db", executor_mod.get_db_bounded)
    executor = executor_mod.StrategyExecutor.__new__(executor_mod.StrategyExecutor)
    executor.broker = "crosstrade"
    executor.strategies = []
    strategy = SimpleNamespace(
        id=10, current_position=0, broker_account_name="Broker-A",
        instrument_id="SI.v.0", contract_symbol="SI",
    )

    with pytest.raises(RuntimeError):
        executor._create_position(
            strategy,
            {
                "order_db_id": 852, "instrument": "SI.v.0",
                "quantity": submitted_quantity, "action": "Sell",
            },
            submitted_price, T0.isoformat(),
        )

    assert strategy.current_position == 0
    with pg.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM live_positions WHERE live_strategy_id=10")
        assert cur.fetchone() == (0,)
        cur.execute("SELECT current_position FROM live_strategies WHERE id=10")
        assert cur.fetchone() == (0,)


def test_normal_ct_booking_refuses_older_open_row_before_order_or_receipt_writes(pg, monkeypatch):
    """The regular poller must preflight before its order/fill receipt writes."""
    import asyncio
    from types import SimpleNamespace

    _seed_accounts(pg)
    old_entry = T0
    new_entry = T0 + timedelta(seconds=80)
    _order(pg, 870, old_entry, qty=1, action="Sell")
    _fill(pg, "x-normal-old", "NT-NORMAL-OLD", old_entry, 101.0,
          order_link=870, side="Short")
    _event(pg, "NT-NORMAL-OLD", old_entry, action="Sell")
    _order(pg, 871, new_entry, qty=1, action="Sell")
    _fill(pg, "x-normal-new", "NT-NORMAL-NEW", new_entry, 201.0,
          order_link=871, side="Short")
    _event(pg, "NT-NORMAL-NEW", new_entry, action="Sell")
    with pg.cursor() as cur:
        cur.execute("""
            ALTER TABLE live_positions ADD COLUMN IF NOT EXISTS avg_entry_price numeric;
            UPDATE live_orders SET status='Pending' WHERE id=871;
            INSERT INTO live_positions
              (id,live_strategy_id,effective_account,contract_symbol,opened_at,quantity,avg_entry_price)
            VALUES (997,10,'Broker-A','SI',%s,-1,101.0)
        """, (old_entry.replace(tzinfo=None),))
    pg.commit()

    class _CT:
        async def get_positions(self, *_args, **_kwargs):
            return [SimpleNamespace(instrument="SI DEC26", avg_price=201.0, net_pos=-1)]

    monkeypatch.setattr(executor_mod, "get_db", executor_mod.get_db_bounded)
    executor = executor_mod.StrategyExecutor.__new__(executor_mod.StrategyExecutor)
    executor.broker = "crosstrade"
    executor.running = True
    executor.ct_trader = _CT()
    executor.strategies = []
    executor._pending_orders = []
    executor._flatten_pending = set()
    executor._consecutive_failures = {}
    executor._resolve_entry_fill_price = lambda *_args, **_kwargs: (201.0, "broker_nt")
    strategy = SimpleNamespace(
        id=10, current_position=0, broker_account_name="Broker-A",
        instrument_id="SI.v.0", live_instrument_id="SI.v.0",
        session=SimpleNamespace(is_active=lambda: True), follower_accounts=[],
    )
    pending = {
        "strategy": strategy, "instrument": "SI.v.0", "order_db_id": 871,
        "quantity": 1, "action": "Sell", "placed_at": new_entry.replace(tzinfo=None),
    }
    executor.strategies = [strategy]
    executor._pending_orders = [pending]

    asyncio.run(executor._check_fills_crosstrade())

    assert pending in executor._pending_orders
    assert strategy.current_position == 0
    with pg.cursor() as cur:
        cur.execute("SELECT status FROM live_orders WHERE id=871")
        assert cur.fetchone() == ("Pending",)
        cur.execute("SELECT COUNT(*) FROM live_fills WHERE live_order_id=871")
        assert cur.fetchone() == (0,)
        cur.execute("SELECT id, opened_at, avg_entry_price FROM live_positions WHERE live_strategy_id=10")
        assert cur.fetchone() == (997, old_entry.replace(tzinfo=None), Decimal("101.0"))


def test_entry_recovery_reuses_single_exact_receipt_without_appending_again(pg, monkeypatch):
    """A crash after receipt commit but before position insert is idempotent."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    _seed_accounts(pg)
    _order(pg, 873, T0, qty=1, action="Buy")
    _fill(pg, "x-recovery-receipt", "NT-RECOVERY-RECEIPT", T0, 101.0,
          order_link=873, side="Long")
    _event(pg, "NT-RECOVERY-RECEIPT", T0, action="Buy")
    with pg.cursor() as cur:
        cur.execute("ALTER TABLE live_positions ADD COLUMN IF NOT EXISTS avg_entry_price numeric")
        cur.execute(
            "INSERT INTO live_fills (live_order_id,quantity,price,filled_at) VALUES (873,1,101,%s)",
            (T0.replace(tzinfo=None),),
        )
    pg.commit()
    monkeypatch.setattr(executor_mod, "get_db", executor_mod.get_db_bounded)
    executor = executor_mod.StrategyExecutor.__new__(executor_mod.StrategyExecutor)
    executor.broker = "crosstrade"
    strategy = SimpleNamespace(
        id=10, current_position=0, broker_account_name="Broker-A",
        instrument_id="SI.v.0", contract_symbol="SI",
    )
    pending = {
        "strategy": strategy, "instrument": "SI.v.0", "order_db_id": 873,
        "quantity": 1, "action": "Buy", "placed_at": T0.replace(tzinfo=None),
    }
    executor._update_order_fill = MagicMock()
    executor._record_fill = MagicMock()
    executor._create_position = MagicMock()

    assert executor._try_nt_entry_only_recovery(pending) is True

    executor._update_order_fill.assert_called_once()
    executor._record_fill.assert_not_called()
    executor._create_position.assert_called_once_with(
        strategy, pending, 101.0, T0.isoformat(),
    )
    with pg.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM live_fills WHERE live_order_id=873")
        assert cur.fetchone() == (1,)


def test_entry_recovery_blocks_replay_when_exact_entry_row_is_already_closed(pg, monkeypatch):
    """A matching old closed row prevents re-creating an entry after an await race.

    The closed ledger row alone is not proof that the broker is flat or that
    the historical exit was correctly booked, so recovery must keep the source
    unresolved and must not append a receipt or create a replacement position.
    """
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    _seed_accounts(pg)
    _order(pg, 874, T0, qty=1, action="Buy")
    _fill(pg, "x-closed-replay", "NT-CLOSED-REPLAY", T0, 101.0,
          order_link=874, side="Long")
    _event(pg, "NT-CLOSED-REPLAY", T0, action="Buy")
    with pg.cursor() as cur:
        cur.execute("ALTER TABLE live_positions ADD COLUMN IF NOT EXISTS avg_entry_price numeric")
        cur.execute(
            "INSERT INTO live_fills (live_order_id,quantity,price,filled_at) VALUES (874,1,101,%s)",
            (T0.replace(tzinfo=None),),
        )
        cur.execute(
            "INSERT INTO live_positions "
            "(id,live_strategy_id,effective_account,contract_symbol,opened_at,closed_at,quantity,avg_entry_price) "
            "VALUES (874,10,'Broker-A','SI',%s,%s,1,101.0)",
            (T0.replace(tzinfo=None), (T0 + timedelta(seconds=8)).replace(tzinfo=None)),
        )
    pg.commit()
    monkeypatch.setattr(executor_mod, "get_db", executor_mod.get_db_bounded)
    executor = executor_mod.StrategyExecutor.__new__(executor_mod.StrategyExecutor)
    executor.broker = "crosstrade"
    strategy = SimpleNamespace(
        id=10, current_position=0, broker_account_name="Broker-A",
        instrument_id="SI.v.0", contract_symbol="SI",
    )
    pending = {
        "strategy": strategy, "instrument": "SI.v.0", "order_db_id": 874,
        "quantity": 1, "action": "Buy", "placed_at": T0.replace(tzinfo=None),
    }
    executor._update_order_fill = MagicMock()
    executor._record_fill = MagicMock()
    executor._create_position = MagicMock()

    assert executor._try_nt_entry_only_recovery(pending) is False

    executor._update_order_fill.assert_not_called()
    executor._record_fill.assert_not_called()
    executor._create_position.assert_not_called()
    with pg.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM live_fills WHERE live_order_id=874")
        assert cur.fetchone() == (1,)
        cur.execute("SELECT current_position FROM live_strategies WHERE id=10")
        assert cur.fetchone() == (0,)


def test_sl_waiter_keeps_source_pending_after_terminal_resource_snapshot(pg, monkeypatch):
    """Resource snapshots do not clear durable source finality or quarantine."""
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    _seed_accounts(pg)
    fingerprint = "a" * 64
    _order(pg, 872, T0, qty=1, action="Sell")
    with pg.cursor() as cur:
        cur.execute(
            "UPDATE live_orders SET status='Sent', decision_fingerprint=%s WHERE id=872",
            (fingerprint,),
        )
        cur.execute("""
            INSERT INTO nt_order_events
              (order_id,account,instrument,order_action,order_state,quantity,nt_time,decision_fingerprint)
            VALUES ('NT-CANCEL-872','Broker-A','SI DEC26','SellShort','Cancelled',1,%s,%s)
        """, (T0 + timedelta(seconds=2), fingerprint))
    pg.commit()

    class _CT:
        async def get_positions(self, *_args, **_kwargs):
            return []

        async def get_orders(self, *_args, **_kwargs):
            return []

    monkeypatch.setattr(executor_mod, "get_db", executor_mod.get_db_bounded)
    monkeypatch.setattr(executor_mod, "_SL_OVERLAP_FILL_WAIT_S", 0.0)
    async def no_sleep(_seconds):
        return None
    monkeypatch.setattr(executor_mod.asyncio, "sleep", no_sleep)
    executor = executor_mod.StrategyExecutor.__new__(executor_mod.StrategyExecutor)
    executor.ct_trader = _CT()
    executor.running = True
    executor.broker = "crosstrade"
    executor.strategies = []
    executor._pending_orders = []
    executor._sl_overlap_flatten_pending = {10}
    executor._flatten_pending = set()
    executor._pending_entry_open_position_match = MagicMock(return_value={"matched": False})
    executor._lookup_broker_fill_price_since_root = MagicMock(return_value=0.0)
    executor._flatten_cross_close_risk = MagicMock(return_value=False)
    executor._flatten_with_verify = AsyncMock(return_value=True)
    executor._stamp_position_close_reason = MagicMock()
    executor._notify_naked_bracket = AsyncMock()
    executor._schedule_follower_reconcile_after_master_flatten = MagicMock()
    strategy = SimpleNamespace(
        id=10, current_position=0, broker_account_name="Broker-A", instrument_id="SI.v.0",
        live_instrument_id="SI.v.0",
    )
    pending = {
        "order_db_id": 872, "strategy": strategy, "action": "Sell", "quantity": 1,
        "instrument": "SI.v.0", "placed_at": T0.replace(tzinfo=None),
    }

    executor.strategies = [strategy]
    asyncio.run(executor_mod.StrategyExecutor._sl_overlap_flatten_after_fill(
        executor, strategy, "SI.v.0", "Sell", T0.replace(tzinfo=None),
        pending_order=pending,
    ))

    assert pending.get("_terminal_resource_snapshot_verified") is True
    assert pending in executor._pending_orders
    assert strategy.id not in executor._sl_overlap_flatten_pending
    executor._flatten_with_verify.assert_not_awaited()
    executor._stamp_position_close_reason.assert_not_called()
    assert executor._notify_naked_bracket.await_count == 1
    with pg.cursor() as cur:
        cur.execute("SELECT orphan_quarantined_at, orphan_recovery_suppressed FROM live_strategies WHERE id=10")
        assert cur.fetchone() == (None, False)

    # A later untagged Working/Filled row on the same native ID invalidates
    # the terminal snapshot; fingerprint filtering cannot hide lifecycle drift.
    with pg.cursor() as cur:
        cur.execute("""
            INSERT INTO nt_order_events
              (order_id,account,instrument,order_action,order_state,quantity,nt_time)
            VALUES ('NT-CANCEL-872','Broker-A','SI DEC26','SellShort','Working',1,%s)
        """, (T0 + timedelta(seconds=3),))
    pg.commit()
    assert asyncio.run(executor._sl_overlap_no_fill_terminal_proven(pending)) is False

    # An unknown send has no terminal authority even when a matching lifecycle
    # row and current strict flat snapshots exist.
    pending["_send_outcome_unknown"] = True
    assert asyncio.run(executor._sl_overlap_no_fill_terminal_proven(pending)) is False


@pytest.mark.parametrize(
    "partial_state",
    ["PartFilled", "PartiallyFilled", "Partial Fill", "Partially Filled", "Partial_Fill", "Partially-Filled"],
)
def test_sl_terminal_rejects_native_partial_fill_state_aliases(pg, monkeypatch, partial_state):
    """A cancellation after a partial-fill alias is not a no-fill terminal result."""
    _seed_accounts(pg)
    fingerprint = "b" * 64
    _order(pg, 875, T0, qty=2, action="Sell")
    with pg.cursor() as cur:
        cur.execute(
            "UPDATE live_orders SET status='Sent', decision_fingerprint=%s WHERE id=875",
            (fingerprint,),
        )
        cur.execute("""
            INSERT INTO nt_order_events
              (order_id,account,instrument,order_action,order_state,quantity,nt_time,decision_fingerprint)
            VALUES
              ('NT-PARTIAL-875','Broker-A','SI DEC26','SellShort',%s,2,%s,%s),
              ('NT-PARTIAL-875','Broker-A','SI DEC26','SellShort','Cancelled',2,%s,%s)
        """, (partial_state, T0 + timedelta(seconds=1), fingerprint,
              T0 + timedelta(seconds=2), fingerprint))
    pg.commit()
    pending = {
        "order_db_id": 875,
        "strategy": SimpleNamespace(id=10, broker_account_name="Broker-A"),
        "action": "Sell", "quantity": 2, "instrument": "SI.v.0",
        "placed_at": T0.replace(tzinfo=None),
    }
    monkeypatch.setattr(executor_mod, "get_db", executor_mod.get_db_bounded)
    executor = executor_mod.StrategyExecutor.__new__(executor_mod.StrategyExecutor)
    assert executor._sl_overlap_terminal_native_order(pending) is None


@pytest.mark.parametrize(
    "position_quantity",
    [None, "", "not-a-number", float("nan"), float("inf"), 0.5, False],
    ids=["missing", "blank", "text", "nan", "infinity", "fractional", "boolean"],
)
def test_sl_no_fill_terminal_rejects_malformed_account_position_quantities(
    pg, monkeypatch, position_quantity,
):
    """Malformed quantities cannot become zero and release the overlap watcher."""
    import asyncio
    from types import SimpleNamespace

    _seed_accounts(pg)
    fingerprint = "c" * 64
    _order(pg, 876, T0, qty=1, action="Sell")
    with pg.cursor() as cur:
        cur.execute(
            "UPDATE live_orders SET status='Sent', decision_fingerprint=%s WHERE id=876",
            (fingerprint,),
        )
        cur.execute("""
            INSERT INTO nt_order_events
              (order_id,account,instrument,order_action,order_state,quantity,nt_time,decision_fingerprint)
            VALUES ('NT-CANCEL-876','Broker-A','SI DEC26','SellShort','Cancelled',1,%s,%s)
        """, (T0 + timedelta(seconds=2), fingerprint))
    pg.commit()

    class _CT:
        async def get_positions(self, *_args, **_kwargs):
            return [SimpleNamespace(
                account_name="Broker-A", instrument="SI DEC26",
                net_pos=position_quantity,
            )]

        async def get_orders(self, *_args, **_kwargs):
            return []

    monkeypatch.setattr(executor_mod, "get_db", executor_mod.get_db_bounded)
    executor = executor_mod.StrategyExecutor.__new__(executor_mod.StrategyExecutor)
    executor.ct_trader = _CT()
    pending = {
        "order_db_id": 876,
        "strategy": SimpleNamespace(id=10, broker_account_name="Broker-A", instrument_id="SI.v.0"),
        "action": "Sell", "quantity": 1, "instrument": "SI.v.0",
        "placed_at": T0.replace(tzinfo=None),
    }
    assert asyncio.run(executor._sl_overlap_no_fill_terminal_proven(pending)) is False


@pytest.mark.parametrize(
    ("positions", "orders"),
    [
        (
            [
                SimpleNamespace(account_name="Broker-A", instrument="SI DEC26", net_pos=0),
                SimpleNamespace(account_name="Broker-A", instrument="NQ DEC26", net_pos=1),
            ],
            [],
        ),
        ([], [SimpleNamespace(account_name="Broker-A", instrument="NQ DEC26", status="Working")]),
    ],
    ids=["other-contract-position", "other-contract-working-order"],
)
def test_sl_no_fill_terminal_requires_whole_account_flat_and_order_empty(
    pg, monkeypatch, positions, orders,
):
    import asyncio

    _seed_accounts(pg)
    fingerprint = "e" * 64
    _order(pg, 878, T0, qty=1, action="Sell")
    with pg.cursor() as cur:
        cur.execute(
            "UPDATE live_orders SET status='Sent', decision_fingerprint=%s WHERE id=878",
            (fingerprint,),
        )
        cur.execute("""
            INSERT INTO nt_order_events
              (order_id,account,instrument,order_action,order_state,quantity,nt_time,decision_fingerprint)
            VALUES ('NT-CANCEL-878','Broker-A','SI DEC26','SellShort','Cancelled',1,%s,%s)
        """, (T0 + timedelta(seconds=2), fingerprint))
    pg.commit()

    class _CT:
        async def get_positions(self, *_args, **_kwargs):
            return positions

        async def get_orders(self, *_args, **_kwargs):
            return orders

    monkeypatch.setattr(executor_mod, "get_db", executor_mod.get_db_bounded)
    executor = executor_mod.StrategyExecutor.__new__(executor_mod.StrategyExecutor)
    executor.ct_trader = _CT()
    pending = {
        "order_db_id": 878,
        "strategy": SimpleNamespace(id=10, broker_account_name="Broker-A", instrument_id="SI.v.0"),
        "action": "Sell", "quantity": 1, "instrument": "SI.v.0",
        "placed_at": T0.replace(tzinfo=None),
    }
    assert asyncio.run(executor._sl_overlap_no_fill_terminal_proven(pending)) is False


def test_post_session_revalidates_recovered_entry_ownership_on_second_tick(pg, monkeypatch):
    """The recovery marker cannot authorize a later close after ledger drift."""
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    _seed_accounts(pg)
    entry_time = T0
    fingerprint = "d" * 64
    _order(pg, 877, entry_time, qty=1, action="Sell")
    _fill(pg, "x-recheck-short", "NT-RECHECK-SHORT", entry_time, 101.0,
          order_link=877, side="Short")
    _event(pg, "NT-RECHECK-SHORT", entry_time, action="Sell")
    with pg.cursor() as cur:
        cur.execute("""
            ALTER TABLE live_orders
              ADD COLUMN avg_fill_price numeric,
              ADD COLUMN filled_quantity integer,
              ADD COLUMN filled_at timestamptz;
            ALTER TABLE live_positions ADD COLUMN IF NOT EXISTS avg_entry_price numeric;
            UPDATE live_orders SET status='Filled', decision_fingerprint=%s WHERE id=877;
            UPDATE live_strategies SET current_position=-1 WHERE id=10;
            INSERT INTO live_positions
              (id,live_strategy_id,effective_account,contract_symbol,opened_at,quantity,avg_entry_price)
            VALUES (907,10,'Broker-A','SI.v.0',%s,-1,100.0);
            INSERT INTO live_fills (live_order_id,quantity,price,filled_at)
            VALUES (877,1,101.0,%s);
        """, (fingerprint, entry_time.replace(tzinfo=None), entry_time.replace(tzinfo=None)))
    pg.commit()

    class _Session:
        def is_active(self):
            return False

    class _CT:
        async def get_positions(self, _account=None, *, raise_on_degraded=False):
            assert raise_on_degraded
            return [SimpleNamespace(
                account_name="Broker-A", instrument="SI DEC26", net_pos=-1,
            )]

    monkeypatch.setattr(executor_mod, "get_db", executor_mod.get_db_bounded)
    executor = executor_mod.StrategyExecutor.__new__(executor_mod.StrategyExecutor)
    executor.ct_trader = _CT()
    executor.broker = "crosstrade"
    executor.running = True
    executor.strategies = []
    executor._pending_orders = []
    executor._flatten_pending = set()
    executor._post_session_flatten_failures = {}
    executor._consecutive_failures = {}
    executor._flatten_cross_close_risk = lambda *_args, **_kwargs: False
    executor._flatten_with_verify = AsyncMock(return_value=True)
    executor._book_verified_flatten = MagicMock(return_value=True)
    executor._notify_flatten_deadline_missed = AsyncMock(return_value=True)
    executor._notify_post_session_flatten_stuck = AsyncMock(return_value=True)
    executor._update_position_prices = AsyncMock(return_value=None)
    strategy = SimpleNamespace(
        id=10, current_position=-1, broker_account_name="Broker-A",
        instrument_id="SI.v.0", live_instrument_id="SI.v.0",
        orphan_quarantined_at=None, orphan_recovery_suppressed=False,
        _session_close_recovery_suppressed=False, _close_intent_claimed_at=None,
        _close_intent_verified_claimed_at=None, _session_close_verified_exit_price=None,
        _last_flatten_refused_before_send=False, session=_Session(),
    )
    pending = {
        "strategy": strategy, "instrument": "SI.v.0", "order_db_id": 877,
        "quantity": 1, "action": "Sell", "placed_at": entry_time.replace(tzinfo=None),
        "_nt_entry_recovered": True,
    }
    executor.strategies = [strategy]
    executor._pending_orders = [pending]

    assert executor._lookup_bound_entry_fills(877, "Broker-A", "SI", "Sell", 1, 10)["status"] == "matched"
    assert executor._pending_entry_open_position_match(pending)["status"] == "open_position_basis_mismatch"
    asyncio.run(executor._check_fills_crosstrade())

    executor._flatten_with_verify.assert_not_awaited()
    executor._book_verified_flatten.assert_not_called()
    assert pending in executor._pending_orders
    assert strategy.current_position == -1
    with pg.cursor() as cur:
        cur.execute("SELECT closed_at, avg_entry_price FROM live_positions WHERE id=907")
        assert cur.fetchone() == (None, Decimal("100.0"))
