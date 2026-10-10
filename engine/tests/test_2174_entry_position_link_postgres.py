"""PostgreSQL regressions for #2174: durable entry-fill -> position links.

The reconciler stamps ``matched_position_id`` on a CLOSED, settled position's
entry fills only when the source position is proven by exact identity (the
executor's entry proof), never by time proximity. Fixtures mirror ralph-live
row shapes from 2026-10-08/09 (position 22627 / live_order 25465 and the
split-fill live_order 25446 / position 22608).

Runs only with ``RALPH_TEST_PG=docker`` (ephemeral database) in an isolated schema.
"""
from __future__ import annotations

from argparse import Namespace
from datetime import datetime, timedelta, timezone
import importlib.util
import os
from pathlib import Path
import sys
import uuid

import pytest

pytest.importorskip("psycopg2")
import psycopg2  # noqa: E402
import psycopg2.extras  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


reconciler = _load("_t2174_reconciler", ROOT / "services" / "nt-webhook" / "reconciler.py")
linker = _load("_t2174_linker", ROOT / "scripts" / "link_roundtrip_fills.py")
backfill = _load("_t2174_backfill", ROOT / "scripts" / "backfill_entry_position_links.py")

UTC = timezone.utc
NOW = datetime(2026, 10, 9, 21, 0, 0, tzinfo=UTC)
# Prod shape: position 22627 (strategy 416, SimRalph-44, MNQ long 1 @ 31160.5).
OPENED = datetime(2026, 10, 9, 13, 30, 7, 813916)          # naive UTC, == min nt_time
CLOSED = datetime(2026, 10, 9, 13, 37, 13, 253478)
ORDER_CREATED = datetime(2026, 10, 9, 13, 30, 6, 452690)
NATIVE = "b8926020b53b4ca8ac6a62ef53f53312"
EXIT_NATIVE = "daf5d25e5b794fb4ac0e83c2def81929"
ACCOUNT = "SimRalph-44"

SCHEMA_SQL = """
CREATE TABLE sim_accounts (id serial PRIMARY KEY, name text NOT NULL,
                           broker_account_name text);
CREATE TABLE live_strategies (id integer PRIMARY KEY, sim_account_id integer,
                              role text DEFAULT 'live', execution_status text DEFAULT 'pending');
CREATE TABLE live_orders (
    id integer PRIMARY KEY, live_strategy_id integer NOT NULL, tradovate_order_id bigint,
    contract_symbol varchar(20) NOT NULL, action varchar(10) NOT NULL,
    order_type varchar(20) NOT NULL DEFAULT 'Bracket', quantity integer NOT NULL,
    status varchar(20), filled_quantity integer, avg_fill_price numeric,
    created_at timestamp NOT NULL, filled_at timestamp, signal_reason text,
    entry_timing_mode text, effective_account text, decision_fingerprint text
);
CREATE TABLE live_positions (
    id integer PRIMARY KEY, live_strategy_id integer NOT NULL,
    contract_symbol varchar(20) NOT NULL, quantity integer NOT NULL,
    avg_entry_price numeric NOT NULL, stop_order_id text, take_profit_order_id text,
    opened_at timestamp, closed_at timestamp, realized_pnl numeric, close_reason text,
    effective_account text
);
CREATE TABLE live_fills (
    id serial PRIMARY KEY, live_order_id integer NOT NULL, quantity integer NOT NULL,
    price numeric NOT NULL, filled_at timestamp, receipt_key text
);
CREATE TABLE nt_executions (
    id integer PRIMARY KEY, execution_id text NOT NULL UNIQUE, order_id text,
    account text NOT NULL, instrument text NOT NULL, side text NOT NULL,
    price numeric NOT NULL, quantity integer NOT NULL, nt_time timestamptz NOT NULL,
    received_at timestamptz NOT NULL DEFAULT now(), raw_json jsonb,
    matched_order_id integer, matched_position_id integer REFERENCES live_positions(id),
    reconciled_at timestamptz, classification text, entry_timing_mode text,
    native_execution_id text
);
CREATE TABLE nt_order_events (
    id bigserial PRIMARY KEY, order_id varchar(100) NOT NULL, account varchar(100) NOT NULL,
    instrument varchar(100) NOT NULL, order_name varchar(200), order_action varchar(40),
    order_state varchar(40) NOT NULL, quantity integer, nt_time timestamptz NOT NULL
);
"""

RECONCILED_AT = datetime(2026, 10, 9, 13, 31, 9, 101000, tzinfo=UTC)


class _AttrConnection(psycopg2.extensions.connection):
    """psycopg2 connection that can carry the test schema name."""


@pytest.fixture
def conn():
    if os.environ.get("RALPH_TEST_PG") != "docker":
        pytest.skip("set RALPH_TEST_PG=docker for isolated PostgreSQL coverage")
    schema = "t2174_" + uuid.uuid4().hex
    dsn = dict(
        dbname=os.environ["POSTGRES_DB"], user=os.environ["POSTGRES_USER"],
        password=os.environ["POSTGRES_PASSWORD"], host=os.environ["POSTGRES_HOST"],
        port=int(os.environ["POSTGRES_PORT"]),
    )
    admin = psycopg2.connect(**dsn)
    admin.autocommit = True
    with admin.cursor() as c:
        c.execute(f'CREATE SCHEMA "{schema}"')
    connection = psycopg2.connect(**dsn, options=f"-c search_path={schema}",
                                  connection_factory=_AttrConnection)
    try:
        with connection.cursor() as c:
            c.execute(SCHEMA_SQL)
            c.execute("INSERT INTO sim_accounts (id, name, broker_account_name) VALUES (44, %s, %s)",
                      (ACCOUNT, ACCOUNT))
            c.execute("INSERT INTO live_strategies (id, sim_account_id, role) VALUES (416, 44, 'bench'), (417, 44, 'bench')")
        connection.commit()
        connection.schema = schema
        connection.dsn_parts = dsn
        yield connection
    finally:
        connection.close()
        with admin.cursor() as c:
            c.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        admin.close()


def _cur(conn):
    return conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)


def seed_order(conn, *, order_id=25465, strategy_id=416, action="Buy", quantity=1,
               created=ORDER_CREATED, native=NATIVE, fills=((50724, OPENED, 31160.5, 1),),
               receipt=True, event=True, account=ACCOUNT, instrument="MNQ DEC26",
               contract="MNQ.v.0", event_qty=None):
    side = "Long" if action == "Buy" else "Short"
    with conn.cursor() as c:
        total = sum(q for (_i, _t, _p, q) in fills)
        vwap = sum(p * q for (_i, _t, p, q) in fills) / total
        c.execute(
            "INSERT INTO live_orders (id, live_strategy_id, tradovate_order_id, contract_symbol,"
            " action, order_type, quantity, status, filled_quantity, avg_fill_price, created_at,"
            " filled_at, signal_reason, entry_timing_mode, effective_account, decision_fingerprint)"
            " VALUES (%s,%s,0,%s,%s,'Bracket',%s,'Filled',%s,%s,%s,%s,'entry_long','signal_close',"
            " %s,%s)",
            (order_id, strategy_id, contract, action, quantity, total, vwap, created,
             min(t for (_i, t, _p, _q) in fills), account, f"fp{order_id}"),
        )
        for fill_id, at, price, qty in fills:
            c.execute(
                "INSERT INTO nt_executions (id, execution_id, order_id, account, instrument, side,"
                " price, quantity, nt_time, received_at, matched_order_id, reconciled_at,"
                " classification, entry_timing_mode)"
                " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'matched_order','signal_close')",
                (fill_id, f"nt:11:{account}:e{fill_id}", native, account, instrument, side,
                 price, qty, at.replace(tzinfo=UTC), at.replace(tzinfo=UTC), order_id,
                 RECONCILED_AT),
            )
        if receipt:
            c.execute(
                "INSERT INTO live_fills (live_order_id, quantity, price, filled_at, receipt_key)"
                " VALUES (%s,%s,%s,%s,%s)",
                (order_id, total, vwap, min(t for (_i, t, _p, _q) in fills),
                 f"live_order:{order_id}:complete"),
            )
        if event:
            c.execute(
                "INSERT INTO nt_order_events (order_id, account, instrument, order_name,"
                " order_action, order_state, quantity, nt_time) VALUES (%s,%s,%s,'',%s,'Filled',%s,%s)",
                (native, account, instrument, action, event_qty or quantity,
                 (min(t for (_i, t, _p, _q) in fills) - timedelta(seconds=1)).replace(tzinfo=UTC)),
            )
    conn.commit()


def seed_position(conn, *, position_id=22627, strategy_id=416, quantity=1, price=31160.5,
                  opened=OPENED, closed=CLOSED, account=ACCOUNT, contract="MNQ",
                  close_reason="bracket"):
    with conn.cursor() as c:
        c.execute(
            "INSERT INTO live_positions (id, live_strategy_id, contract_symbol, quantity,"
            " avg_entry_price, stop_order_id, opened_at, closed_at, close_reason, effective_account)"
            " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (position_id, strategy_id, contract, quantity, price, EXIT_NATIVE, opened, closed,
             close_reason, account),
        )
    conn.commit()


def seed_exit(conn, *, fill_id=50748, position_id=None, at=CLOSED - timedelta(seconds=6),
              side="Short", classification=None, matched_order_id=None, native=EXIT_NATIVE,
              price=31083.75, qty=1):
    with conn.cursor() as c:
        c.execute(
            "INSERT INTO nt_executions (id, execution_id, order_id, account, instrument, side,"
            " price, quantity, nt_time, matched_order_id, matched_position_id, reconciled_at,"
            " classification) VALUES (%s,%s,%s,%s,'MNQ DEC26',%s,%s,%s,%s,%s,%s,%s,%s)",
            (fill_id, f"nt:11:{ACCOUNT}:x{fill_id}", native, ACCOUNT, side, price, qty,
             at.replace(tzinfo=UTC), matched_order_id, position_id,
             None if classification is None else RECONCILED_AT, classification),
        )
    conn.commit()


def run_link(conn, *, now=NOW, apply=True):
    with _cur(conn) as cur:
        links, stats = reconciler.link_entry_fill_positions(cur, now=now, apply=apply)
    conn.commit()
    return links, stats


def fill_row(conn, fill_id):
    with _cur(conn) as cur:
        cur.execute("SELECT matched_position_id, matched_order_id, classification, reconciled_at"
                    " FROM nt_executions WHERE id = %s", (fill_id,))
        return cur.fetchone()


# ── stamping ────────────────────────────────────────────────────────────────

def test_unique_exact_match_stamps_entry_and_keeps_classification(conn):
    seed_order(conn)
    seed_position(conn)
    seed_exit(conn, position_id=22627, classification="matched_position")
    links, stats = run_link(conn)
    assert [(l["position_id"], l["order_id"], l["fill_ids"]) for l in links] == [(22627, 25465, [50724])]
    assert stats["applied_fills"] == 1 and stats["update_conflict"] == 0
    row = fill_row(conn, 50724)
    assert row["matched_position_id"] == 22627
    assert row["matched_order_id"] == 25465
    assert row["classification"] == "matched_order"
    assert row["reconciled_at"] == RECONCILED_AT  # untouched
    # Idempotent: a second cycle has nothing left to do.
    links, stats = run_link(conn)
    assert links == [] and stats["applied_fills"] == 0


def test_split_fill_order_stamps_every_partial(conn):
    # Prod shape: live_order 25446 (SimRalph-12, Buy 2) -> position 22608 @ 30972.375.
    t1 = datetime(2026, 10, 8, 18, 33, 6, 757515)
    t2 = datetime(2026, 10, 8, 18, 33, 7, 452774)
    seed_order(conn, order_id=25446, created=datetime(2026, 10, 8, 18, 33, 6, 455214),
               quantity=2, native="4182609050e74f3988990a2a34075a3c",
               fills=((50662, t1, 30972.25, 1), (50663, t2, 30972.5, 1)))
    seed_position(conn, position_id=22608, quantity=2, price=30972.375, opened=t1,
                  closed=datetime(2026, 10, 8, 19, 59, 54, 916756))
    links, _stats = run_link(conn)
    assert links and links[0]["fill_ids"] == [50662, 50663]
    assert fill_row(conn, 50662)["matched_position_id"] == 22608
    assert fill_row(conn, 50663)["matched_position_id"] == 22608


def test_short_entry_stamps(conn):
    seed_order(conn, action="Sell", fills=((50724, OPENED, 31160.5, 1),))
    seed_position(conn, quantity=-1)
    links, _ = run_link(conn)
    assert len(links) == 1 and fill_row(conn, 50724)["matched_position_id"] == 22627


# ── refusals ────────────────────────────────────────────────────────────────

def test_open_position_is_never_stamped(conn):
    seed_order(conn)
    seed_position(conn, closed=None)
    links, stats = run_link(conn)
    assert links == [] and stats["not_settled"] == 1
    assert fill_row(conn, 50724)["matched_position_id"] is None


def test_position_closed_inside_settle_margin_is_not_stamped(conn):
    seed_order(conn)
    seed_position(conn)
    links, stats = run_link(conn, now=CLOSED.replace(tzinfo=UTC) + timedelta(minutes=10))
    assert links == [] and stats["not_settled"] == 1
    assert fill_row(conn, 50724)["matched_position_id"] is None


def test_two_exact_positions_are_ambiguous(conn):
    seed_order(conn)
    seed_position(conn, position_id=22627)
    seed_position(conn, position_id=22628)
    links, stats = run_link(conn)
    assert links == [] and stats["ambiguous"] == 1
    assert fill_row(conn, 50724)["matched_position_id"] is None


def test_position_claimed_by_two_orders_is_ambiguous(conn):
    seed_order(conn)
    # Same strategy, account, opened_at, qty and basis but a different native order.
    seed_order(conn, order_id=25466, native="c0ffee0000000000000000000000beef",
               fills=((50725, OPENED, 31160.5, 1),))
    seed_position(conn)
    links, stats = run_link(conn)
    assert links == [] and stats["reasons"].get("position_claimed_by_multiple_orders") == 2
    assert fill_row(conn, 50724)["matched_position_id"] is None
    assert fill_row(conn, 50725)["matched_position_id"] is None


@pytest.mark.parametrize("position_kwargs, reason_bucket", [
    ({"quantity": 2}, "no_match"),                                         # qty
    ({"quantity": -1}, "no_match"),                                        # side
    ({"price": 31160.75}, "no_match"),                                     # basis
    ({"opened": OPENED + timedelta(microseconds=1)}, "no_match"),          # exact time
    ({"strategy_id": 417}, "no_match"),                                    # strategy
    ({"account": "SimRalph-45"}, "no_match"),                              # account
    ({"account": None}, "no_match"),                                       # account missing
])
def test_position_identity_mismatch_is_not_stamped(conn, position_kwargs, reason_bucket):
    seed_order(conn)
    seed_position(conn, **position_kwargs)
    links, stats = run_link(conn)
    assert links == [] and stats[reason_bucket] == 1
    assert fill_row(conn, 50724)["matched_position_id"] is None


@pytest.mark.parametrize("order_kwargs, reason", [
    ({"receipt": False}, "source_receipt_count_mismatch"),
    ({"event": False}, "native_lifecycle_unverified"),
    ({"event_qty": 2}, "native_lifecycle_unverified"),
    ({"native": ""}, "ambiguous_native_order"),
    ({"quantity": 2}, "incomplete_quantity"),                 # partial fill of a 2-lot order
    ({"created": ORDER_CREATED - timedelta(seconds=180)}, "fill_identity_mismatch"),
])
def test_entry_proof_failure_is_not_stamped(conn, order_kwargs, reason):
    seed_order(conn, **order_kwargs)
    seed_position(conn)
    links, stats = run_link(conn)
    assert links == [] and stats["reasons"].get(reason) == 1
    assert fill_row(conn, 50724)["matched_position_id"] is None


def test_native_id_reused_by_another_order_is_not_stamped(conn):
    seed_order(conn)
    seed_position(conn)
    seed_exit(conn, fill_id=50799, native=NATIVE, side="Long", classification="matched_order",
              matched_order_id=None, at=OPENED + timedelta(seconds=1))
    links, stats = run_link(conn)
    assert links == [] and stats["reasons"].get("native_cluster_ambiguous") == 1


def test_already_stamped_fill_is_untouched(conn):
    seed_order(conn)
    seed_position(conn)
    seed_position(conn, position_id=22999, closed=CLOSED, opened=OPENED - timedelta(hours=1))
    with conn.cursor() as c:
        c.execute("UPDATE nt_executions SET matched_position_id = 22999 WHERE id = 50724")
    conn.commit()
    links, _stats = run_link(conn)
    assert links == []
    assert fill_row(conn, 50724)["matched_position_id"] == 22999


def test_position_with_foreign_entry_link_is_conflict(conn):
    seed_order(conn)
    seed_position(conn)
    seed_exit(conn, fill_id=50800, position_id=22627, side="Long", native="other",
              classification="matched_position_backfill", at=OPENED)
    links, stats = run_link(conn)
    assert links == [] and stats["reasons"].get("position_entry_linked_from_other_fill") == 1


def test_concurrent_writer_rolls_back_only_that_link(conn, monkeypatch):
    seed_order(conn)
    seed_position(conn)
    real = reconciler._ENTRY_LINK_UPDATE_SQL
    monkeypatch.setattr(reconciler, "_ENTRY_LINK_UPDATE_SQL", real + " AND false")
    links, stats = run_link(conn)
    assert links == [] and stats["update_conflict"] == 1
    assert fill_row(conn, 50724)["matched_position_id"] is None


def test_dry_run_writes_nothing(conn):
    seed_order(conn)
    seed_position(conn)
    links, _ = run_link(conn, apply=False)
    assert len(links) == 1
    assert fill_row(conn, 50724)["matched_position_id"] is None


def test_observe_never_raises(monkeypatch, caplog):
    monkeypatch.setattr(reconciler, "DB_DSN", "host=127.0.0.1 port=1 dbname=x connect_timeout=1")
    reconciler.link_entry_fill_positions_observe()
    assert "entry_position_link_failed" in caplog.text


# ── interaction with the nightly proximity linker ───────────────────────────

@pytest.fixture
def utc_host(monkeypatch):
    """The linker compares naive opened_at/closed_at via datetime.timestamp(), which
    uses the host zone; production hosts run UTC, so pin it for these tests."""
    import time
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def _linker_db(conn):
    sqlalchemy = pytest.importorskip("sqlalchemy")
    p = conn.dsn_parts
    engine = sqlalchemy.create_engine(
        f"postgresql+psycopg2://{p['user']}:{p['password']}@{p['host']}:{p['port']}/{p['dbname']}",
        connect_args={"options": f"-c search_path={conn.schema}"},
    )
    return engine.connect()


def _linker_args():
    return Namespace(apply=True, all=False, live=False, strategy_id=None, limit=None)


def test_linker_does_not_link_null_classified_flatten_exit(conn, utc_host):
    seed_order(conn)
    seed_position(conn, close_reason="flatten")
    # #2049: session-close flatten exit stays unreconciled / NULL-classified.
    seed_exit(conn, classification=None)
    run_link(conn)
    assert fill_row(conn, 50724)["matched_position_id"] == 22627
    db = _linker_db(conn)
    try:
        result = linker.run(db, _linker_args())
        assert linker.verify_linkage(db, _linker_args(), result["examined_ids"]) is True
    finally:
        db.close()
    assert result["examined"] == 1 and result["applied_links"] == 0
    assert fill_row(conn, 50748)["matched_position_id"] is None
    assert fill_row(conn, 50748)["classification"] is None


def test_linker_does_not_link_reversal_entry_as_close_leg(conn, utc_host):
    # Prod shape (positions 21334/21648, 2026-09): a same-strategy reverse entry
    # fills seconds before closed_at. It is a matched_order ENTRY of another order.
    seed_order(conn)
    seed_position(conn)
    seed_exit(conn, fill_id=50760, classification="matched_order", matched_order_id=None,
              native="reverse-entry", at=CLOSED - timedelta(seconds=13))
    with conn.cursor() as c:
        c.execute("INSERT INTO live_orders (id, live_strategy_id, contract_symbol, action, quantity,"
                  " created_at, effective_account) VALUES (25480, 416, 'MNQ.v.0', 'Sell', 1, %s, %s)",
                  (CLOSED - timedelta(seconds=14), ACCOUNT))
        c.execute("UPDATE nt_executions SET matched_order_id = 25480 WHERE id = 50760")
    conn.commit()
    run_link(conn)
    db = _linker_db(conn)
    try:
        result = linker.run(db, _linker_args())
    finally:
        db.close()
    assert result["applied_links"] == 0
    assert fill_row(conn, 50760)["matched_position_id"] is None


def test_linker_still_links_genuine_unmatched_close_leg(conn, utc_host):
    seed_order(conn)
    seed_position(conn)
    # A real exit fill the reconciler classified matched_order without a source order
    # (matched_order_id NULL, e.g. FK set NULL) keeps its existing linker path.
    seed_exit(conn, fill_id=50761, classification="matched_order", matched_order_id=None)
    run_link(conn)
    db = _linker_db(conn)
    try:
        result = linker.run(db, _linker_args())
    finally:
        db.close()
    assert result["applied_links"] == 1, result
    assert fill_row(conn, 50761)["matched_position_id"] == 22627


# ── backfill entry point ────────────────────────────────────────────────────

def test_backfill_dry_run_rolls_back_and_apply_commits(conn):
    seed_order(conn)
    seed_position(conn)
    p = conn.dsn_parts
    work = psycopg2.connect(**p, options=f"-c search_path={conn.schema}")
    try:
        args = backfill._parse_args(["--start", "2026-10-09", "--end", "2026-10-10"])
        result = backfill.run(work, reconciler, args, now=NOW)
        assert result["links"] == 1
        assert result["positions_without_linked_entry_before"] == 1
        assert result["positions_without_linked_entry_after"] == 0
        assert fill_row(conn, 50724)["matched_position_id"] is None
        args = backfill._parse_args(["--start", "2026-10-09", "--end", "2026-10-10", "--apply"])
        backfill.run(work, reconciler, args, now=NOW)
    finally:
        work.close()
    assert fill_row(conn, 50724)["matched_position_id"] == 22627


# ── exit readers must not count a stamped ENTRY leg as exit (Sol review) ───

def _exit_event(conn, *, native=EXIT_NATIVE, action="Sell", qty=1, at=CLOSED - timedelta(seconds=6)):
    with conn.cursor() as c:
        c.execute(
            "INSERT INTO nt_order_events (order_id, account, instrument, order_name, order_action,"
            " order_state, quantity, nt_time) VALUES (%s,%s,'MNQ DEC26','',%s,'Filled',%s,%s)",
            (native, ACCOUNT, action, qty, at.replace(tzinfo=UTC)),
        )
    conn.commit()


def _exec_row(conn, fill_id):
    with _cur(conn) as cur:
        cur.execute("SELECT id, execution_id, order_id, account, instrument, side, price, quantity,"
                    " nt_time, received_at, matched_order_id, matched_position_id"
                    " FROM nt_executions WHERE id = %s", (fill_id,))
        return dict(cur.fetchone())


def _stamped_settled_long(conn, **position_kwargs):
    seed_order(conn)
    seed_position(conn, **position_kwargs)
    run_link(conn)
    assert fill_row(conn, 50724)["matched_position_id"] == 22627


def test_delayed_bracket_exit_after_stamped_entry_still_links(conn):
    _stamped_settled_long(conn)
    # The bracket exit's /fills POST lands after the settle margin.
    seed_exit(conn, classification=None)
    _exit_event(conn)
    with _cur(conn) as cur:
        assert reconciler.try_match_to_position(cur, _exec_row(conn, 50748)) == (22627, "order_id")


def test_delayed_time_window_exit_after_stamped_entry_still_links(conn):
    _stamped_settled_long(conn)
    seed_exit(conn, classification=None, native="", at=CLOSED + timedelta(seconds=2))
    with _cur(conn) as cur:
        position_id, match_type = reconciler.try_match_to_position(cur, _exec_row(conn, 50748))
    assert (position_id, match_type) == (22627, "exact")


def test_partial_bracket_exits_after_stamped_split_entry(conn):
    t1 = datetime(2026, 10, 8, 18, 33, 6, 757515)
    t2 = datetime(2026, 10, 8, 18, 33, 7, 452774)
    closed = datetime(2026, 10, 8, 19, 59, 54, 916756)
    seed_order(conn, order_id=25446, created=datetime(2026, 10, 8, 18, 33, 6, 455214),
               quantity=2, native="4182609050e74f3988990a2a34075a3c",
               fills=((50662, t1, 30972.25, 1), (50663, t2, 30972.5, 1)))
    seed_position(conn, position_id=22608, quantity=2, price=30972.375, opened=t1, closed=closed)
    run_link(conn)
    assert fill_row(conn, 50662)["matched_position_id"] == 22608
    seed_exit(conn, fill_id=50900, at=closed - timedelta(seconds=1), classification=None)
    seed_exit(conn, fill_id=50901, at=closed - timedelta(milliseconds=400), classification=None)
    _exit_event(conn, qty=2, at=closed - timedelta(milliseconds=300))
    for fill_id in (50900, 50901):
        with _cur(conn) as cur:
            assert reconciler.try_match_to_position(cur, _exec_row(conn, fill_id)) == (22608, "order_id")
            cur.execute("UPDATE nt_executions SET matched_position_id = 22608,"
                        " classification = 'matched_position' WHERE id = %s", (fill_id,))
        conn.commit()


def test_prior_exit_competitor_proof_survives_stamped_entry(conn):
    _stamped_settled_long(conn)
    seed_exit(conn, position_id=22627, classification="matched_position")
    _exit_event(conn)
    # Reverse short entry 20 s after the prior long fully closed.
    entry_at = CLOSED + timedelta(seconds=20)
    with conn.cursor() as c:
        c.execute(
            "INSERT INTO nt_executions (id, execution_id, order_id, account, instrument, side,"
            " price, quantity, nt_time) VALUES (50950, 'nt:11:SimRalph-44:rev', 'rev-native', %s,"
            " 'MNQ DEC26', 'Short', 31080, 1, %s)", (ACCOUNT, entry_at.replace(tzinfo=UTC)))
    conn.commit()
    competing = {"order_id": EXIT_NATIVE}
    current_order = {"created_at": entry_at - timedelta(seconds=1)}
    with _cur(conn) as cur:
        assert reconciler._is_proven_closed_position_exit_competitor(
            cur, _exec_row(conn, 50950), current_order, competing) is True


def test_partial_fill_sibling_ignores_stamped_entry_leg(conn):
    _stamped_settled_long(conn)
    # A late same-side (Long) execution 1 s from the stamped entry is not an exit partial.
    seed_exit(conn, fill_id=50951, side="Long", native="", at=OPENED + timedelta(seconds=1),
              classification=None)
    with _cur(conn) as cur:
        assert reconciler.try_match_as_partial_fill(cur, _exec_row(conn, 50951)) == (None, None)


# ── r3: only a PROVEN entry leg is exempt; unproven same-side links still block ──

UNPROVEN_KINDS = ("foreign_account", "zero_quantity", "no_source_order", "other_strategy_order")


def _unproven_same_side_link(conn, kind):
    """Link one same-side (Long) fill to long position 22627 that is NOT its proven entry."""
    account, order_id, qty = ACCOUNT, 25465, 1
    if kind == "foreign_account":
        account = "SimRalph-45"
    elif kind == "zero_quantity":
        qty = 0
    elif kind == "no_source_order":
        order_id = None
    elif kind == "other_strategy_order":
        order_id = 25499
        with conn.cursor() as c:
            c.execute("INSERT INTO live_orders (id, live_strategy_id, contract_symbol, action,"
                      " quantity, created_at, effective_account) VALUES (25499, 417, 'MNQ.v.0',"
                      " 'Buy', 1, %s, %s)", (ORDER_CREATED, ACCOUNT))
    with conn.cursor() as c:
        c.execute(
            "INSERT INTO nt_executions (id, execution_id, order_id, account, instrument, side,"
            " price, quantity, nt_time, matched_order_id, matched_position_id, reconciled_at,"
            " classification) VALUES (50970, 'nt:11:x:unproven', 'unproven', %s, 'MNQ DEC26',"
            " 'Long', 31160.5, %s, %s, %s, 22627, %s, 'matched_position_backfill')",
            (account, qty, (OPENED + timedelta(seconds=1)).replace(tzinfo=UTC), order_id,
             RECONCILED_AT),
        )
    conn.commit()


@pytest.mark.parametrize("kind", [k for k in UNPROVEN_KINDS if k != "zero_quantity"])
def test_unproven_same_side_link_still_consumes_bracket_capacity(conn, kind):
    # origin/main: every linked fill counts, so 1 (unproven) + 1 (exit) > 1 -> refused.
    _stamped_settled_long(conn)
    _unproven_same_side_link(conn, kind)
    seed_exit(conn, classification=None)
    _exit_event(conn)
    with _cur(conn) as cur:
        assert reconciler.try_match_to_position(cur, _exec_row(conn, 50748)) == (None, "ambiguous_order_id")


@pytest.mark.parametrize("kind", [k for k in UNPROVEN_KINDS if k != "zero_quantity"])
def test_unproven_same_side_link_still_consumes_time_window_capacity(conn, kind):
    _stamped_settled_long(conn)
    _unproven_same_side_link(conn, kind)
    seed_exit(conn, classification=None, native="", at=CLOSED + timedelta(seconds=2))
    with _cur(conn) as cur:
        assert reconciler.try_match_to_position(cur, _exec_row(conn, 50748)) == (None, None)


@pytest.mark.parametrize("kind", UNPROVEN_KINDS)
def test_unproven_same_side_link_still_blocks_competitor_proof(conn, kind):
    _stamped_settled_long(conn)
    _unproven_same_side_link(conn, kind)
    seed_exit(conn, position_id=22627, classification="matched_position")
    _exit_event(conn)
    entry_at = CLOSED + timedelta(seconds=20)
    with conn.cursor() as c:
        c.execute(
            "INSERT INTO nt_executions (id, execution_id, order_id, account, instrument, side,"
            " price, quantity, nt_time) VALUES (50950, 'nt:11:SimRalph-44:rev', 'rev-native', %s,"
            " 'MNQ DEC26', 'Short', 31080, 1, %s)", (ACCOUNT, entry_at.replace(tzinfo=UTC)))
    conn.commit()
    with _cur(conn) as cur:
        assert reconciler._is_proven_closed_position_exit_competitor(
            cur, _exec_row(conn, 50950), {"created_at": entry_at - timedelta(seconds=1)},
            {"order_id": EXIT_NATIVE}) is False


# foreign_account is excluded: the sibling query is account-scoped (never a sibling on main either).
@pytest.mark.parametrize("kind", ("zero_quantity", "no_source_order", "other_strategy_order"))
def test_unproven_same_side_link_still_acts_as_partial_sibling(conn, kind):
    # origin/main: any linked fill inside the window is a sibling; only a proven entry is exempt.
    _stamped_settled_long(conn)
    _unproven_same_side_link(conn, kind)
    seed_exit(conn, fill_id=50951, side="Long", native="",
              at=OPENED + timedelta(seconds=1, milliseconds=500), classification=None)
    with _cur(conn) as cur:
        assert reconciler.try_match_as_partial_fill(cur, _exec_row(conn, 50951)) == (22627, 50970)


# ── r4: only the ORIGINATING order of THIS trip is exempt ───────────────────
# A second same-strategy Buy order whose linked same-side fill is not this
# position's originating entry (wrong pinned account / contract / quantity /
# trip time / basis, a split order with a fill elsewhere, or a duplicate that
# also qualifies) must keep counting exactly as on origin/main.

UNRELATED_KINDS = ("wrong_account", "wrong_contract", "wrong_quantity", "wrong_trip",
                   "wrong_basis", "order_fill_elsewhere", "two_qualifying_orders")


def _unrelated_order_link(conn, kind):
    o_account, contract, o_qty, at, price = ACCOUNT, "MNQ.v.0", 1, OPENED, 31160.5
    if kind == "wrong_account":
        o_account = "SimRalph-45"
    elif kind == "wrong_contract":
        contract = "ES.v.0"
    elif kind == "wrong_quantity":
        o_qty = 2
    elif kind == "wrong_trip":
        at = OPENED + timedelta(seconds=1)
    elif kind == "wrong_basis":
        price = 31161.0
    with conn.cursor() as c:
        c.execute("INSERT INTO live_orders (id, live_strategy_id, contract_symbol, action, quantity,"
                  " created_at, effective_account) VALUES (25600, 416, %s, 'Buy', %s, %s, %s)",
                  (contract, o_qty, ORDER_CREATED, o_account))
        c.execute(
            "INSERT INTO nt_executions (id, execution_id, order_id, account, instrument, side,"
            " price, quantity, nt_time, matched_order_id, matched_position_id, reconciled_at,"
            " classification) VALUES (50980, 'nt:11:x:unrelated', 'unrelated', %s, 'MNQ DEC26',"
            " 'Long', %s, 1, %s, 25600, 22627, %s, 'matched_position_backfill')",
            (ACCOUNT, price, at.replace(tzinfo=UTC), RECONCILED_AT),
        )
        if kind == "order_fill_elsewhere":
            # Same order also has a fill on a different position -> not this trip's origin.
            c.execute("INSERT INTO live_positions (id, live_strategy_id, contract_symbol, quantity,"
                      " avg_entry_price, opened_at, closed_at, effective_account)"
                      " VALUES (22700, 416, 'MNQ', 1, 31160.5, %s, %s, %s)",
                      (OPENED - timedelta(hours=2), OPENED - timedelta(hours=1), ACCOUNT))
            c.execute(
                "INSERT INTO nt_executions (id, execution_id, order_id, account, instrument, side,"
                " price, quantity, nt_time, matched_order_id, matched_position_id)"
                " VALUES (50981, 'nt:11:x:elsewhere', 'unrelated', %s, 'MNQ DEC26', 'Long',"
                " 31160.5, 1, %s, 25600, 22700)",
                (ACCOUNT, OPENED.replace(tzinfo=UTC)),
            )
    conn.commit()


def _proven_pairs(conn):
    with _cur(conn) as cur:
        cur.execute("SELECT p.id AS position_id, " + reconciler._proven_entry_order_sql("p")
                    + " AS order_id FROM live_positions p")
        return {(r["position_id"], r["order_id"]) for r in cur.fetchall()
                if r["order_id"] is not None}


def test_stamped_originating_entry_is_the_only_proven_pair(conn):
    _stamped_settled_long(conn)
    assert _proven_pairs(conn) == {(22627, 25465)}


@pytest.mark.parametrize("kind", UNRELATED_KINDS)
def test_unrelated_same_strategy_order_is_not_exempt(conn, kind):
    _stamped_settled_long(conn)
    _unrelated_order_link(conn, kind)
    pairs = _proven_pairs(conn)
    assert (22627, 25600) not in pairs
    if kind == "two_qualifying_orders":
        assert all(pid != 22627 for pid, _ in pairs)  # neither of two qualifying orders


@pytest.mark.parametrize("kind", UNRELATED_KINDS)
def test_unrelated_same_strategy_order_still_consumes_bracket_capacity(conn, kind):
    _stamped_settled_long(conn)
    _unrelated_order_link(conn, kind)
    seed_exit(conn, classification=None)
    _exit_event(conn)
    with _cur(conn) as cur:
        assert reconciler.try_match_to_position(cur, _exec_row(conn, 50748)) == (None, "ambiguous_order_id")


@pytest.mark.parametrize("kind", UNRELATED_KINDS)
def test_unrelated_same_strategy_order_still_blocks_competitor_proof(conn, kind):
    _stamped_settled_long(conn)
    _unrelated_order_link(conn, kind)
    seed_exit(conn, position_id=22627, classification="matched_position")
    _exit_event(conn)
    entry_at = CLOSED + timedelta(seconds=20)
    with conn.cursor() as c:
        c.execute(
            "INSERT INTO nt_executions (id, execution_id, order_id, account, instrument, side,"
            " price, quantity, nt_time) VALUES (50950, 'nt:11:SimRalph-44:rev', 'rev-native', %s,"
            " 'MNQ DEC26', 'Short', 31080, 1, %s)", (ACCOUNT, entry_at.replace(tzinfo=UTC)))
    conn.commit()
    with _cur(conn) as cur:
        assert reconciler._is_proven_closed_position_exit_competitor(
            cur, _exec_row(conn, 50950), {"created_at": entry_at - timedelta(seconds=1)},
            {"order_id": EXIT_NATIVE}) is False


def test_split_entry_with_one_partial_unlinked_is_not_exempt(conn):
    # Linker linked only one of two partials of a 2-lot entry: the order is not proven.
    t1 = datetime(2026, 10, 8, 18, 33, 6, 757515)
    t2 = datetime(2026, 10, 8, 18, 33, 7, 452774)
    seed_order(conn, order_id=25446, created=datetime(2026, 10, 8, 18, 33, 6, 455214),
               quantity=2, native="4182609050e74f3988990a2a34075a3c",
               fills=((50662, t1, 30972.25, 1), (50663, t2, 30972.5, 1)))
    seed_position(conn, position_id=22608, quantity=2, price=30972.375, opened=t1,
                  closed=datetime(2026, 10, 8, 19, 59, 54, 916756))
    with conn.cursor() as c:
        c.execute("UPDATE nt_executions SET matched_position_id = 22608 WHERE id = 50662")
    conn.commit()
    assert _proven_pairs(conn) == set()
