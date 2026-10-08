"""PostgreSQL regressions for #2097's gap query and backfill identity check.

Runs only with ``RALPH_TEST_PG=docker`` (the #1335 ephemeral *_test database),
in an isolated schema, following test_2042_reconciler_prior_exit_postgres.py.
"""
from __future__ import annotations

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


reconciler = _load("_t2097pg_reconciler", ROOT / "services" / "nt-webhook" / "reconciler.py")
backfill = _load("_t2097pg_backfill", ROOT / "scripts" / "backfill_nt_fills_from_csv.py")

UTC = timezone.utc
NOW = datetime(2026, 10, 7, 16, 0, 0, tzinfo=UTC)
T0 = datetime(2026, 10, 7, 13, 33, 2, 172084, tzinfo=UTC)


@pytest.fixture
def cur():
    if os.environ.get("RALPH_TEST_PG") != "docker":
        pytest.skip("set RALPH_TEST_PG=docker for isolated PostgreSQL coverage")
    schema = "t2097_gap_" + uuid.uuid4().hex
    conn = psycopg2.connect(
        dbname=os.environ["POSTGRES_DB"], user=os.environ["POSTGRES_USER"],
        password=os.environ["POSTGRES_PASSWORD"], host=os.environ["POSTGRES_HOST"],
        port=int(os.environ["POSTGRES_PORT"]),
    )
    conn.autocommit = True
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as c:
            c.execute(f'CREATE SCHEMA "{schema}"')
            c.execute(f'SET search_path TO "{schema}"')
            c.execute("""
                CREATE TABLE nt_order_events (
                    id bigserial PRIMARY KEY, order_id varchar(100) NOT NULL,
                    account varchar(100) NOT NULL, instrument varchar(100) NOT NULL,
                    order_name varchar(200), order_action varchar(40),
                    order_state varchar(40) NOT NULL, quantity integer,
                    nt_time timestamptz NOT NULL, received_at timestamptz NOT NULL DEFAULT now()
                );
                CREATE TABLE nt_executions (
                    id serial PRIMARY KEY, execution_id text NOT NULL UNIQUE, order_id text,
                    account text NOT NULL, instrument text NOT NULL, side text NOT NULL,
                    price numeric NOT NULL, quantity integer NOT NULL,
                    nt_time timestamptz NOT NULL, raw_json jsonb, classification text,
                    native_execution_id text
                );
            """)
            yield c
    finally:
        with conn.cursor() as c:
            c.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        conn.close()


def _event(cur, order_id, action="BuyToCover", account="SimRalph-67", instrument="MYM DEC26",
           qty=1, at=T0):
    cur.execute(
        "INSERT INTO nt_order_events (order_id, account, instrument, order_action, order_state,"
        " quantity, nt_time) VALUES (%s,%s,%s,%s,'Filled',%s,%s) RETURNING id",
        (order_id, account, instrument, action, qty, at),
    )
    return cur.fetchone()["id"]


def _exec(cur, execution_id, order_id, side, at, account="SimRalph-67", instrument="MYM DEC26",
          qty=1, price=51397, raw_json=None):
    cur.execute(
        "INSERT INTO nt_executions (execution_id, order_id, account, instrument, side, price,"
        " quantity, nt_time, raw_json) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (execution_id, order_id, account, instrument, side, price, qty, at,
         psycopg2.extras.Json(raw_json) if raw_json is not None else None),
    )


def _gap_ids(cur):
    return {row["id"] for row in reconciler.find_fill_webhook_gaps(cur, now=NOW)}


def test_order_id_match_closes_the_gap_including_2113_style_rows(cur):
    matched = _event(cur, "decb418f872c4d4dadaab20ef19d3b70")
    # #2113 hand backfill: bare native id, ms-rounded nt_time, populated order_id.
    _exec(cur, "0a97c569090349118a2ce7fa29a7e62c", "decb418f872c4d4dadaab20ef19d3b70", "Long",
          T0 + timedelta(milliseconds=350))
    missing = _event(cur, "0c8f53971c5541f08ee8932e71fe0517", at=T0 + timedelta(minutes=4))
    assert _gap_ids(cur) == {missing}
    assert matched not in _gap_ids(cur)


def test_partially_missing_fill_is_a_gap(cur):
    partial = _event(cur, "two-lot", qty=2)
    _exec(cur, "nt:11:SimRalph-67:p1", "two-lot", "Long", T0 + timedelta(milliseconds=200))
    assert _gap_ids(cur) == {partial}


def test_empty_order_replay_with_wrong_side_is_not_proof(cur):
    event = _event(cur, "exit-1", action="BuyToCover")  # buy -> Long
    _exec(cur, "SimRalph-67__1", "", "Short", T0 + timedelta(seconds=1))
    assert _gap_ids(cur) == {event}


def test_empty_order_replay_with_matching_side_closes_a_lone_event(cur):
    _event(cur, "exit-1", action="Sell")
    _exec(cur, "SimRalph-67__1", "", "Short", T0 + timedelta(seconds=1))
    assert _gap_ids(cur) == set()


def test_one_replay_row_cannot_satisfy_two_filled_events(cur):
    first = _event(cur, "a", action="Buy")
    second = _event(cur, "b", action="BuyToCover", at=T0 + timedelta(seconds=2))
    _exec(cur, "SimRalph-67__3", "", "Long", T0 + timedelta(seconds=3))
    assert _gap_ids(cur) == {first, second}


def test_other_side_event_does_not_block_replay_attribution(cur):
    _event(cur, "entry", action="Sell")
    exit_event = _event(cur, "exit", action="BuyToCover", at=T0 + timedelta(seconds=1))
    _exec(cur, "nt:11:SimRalph-67:e", "entry", "Short", T0 + timedelta(milliseconds=500))
    _exec(cur, "SimRalph-67__2", "", "Long", T0 + timedelta(seconds=2))
    assert exit_event not in _gap_ids(cur)


def _csv_fill(native="0a97c569090349118a2ce7fa29a7e62c", account="SimRalph-67"):
    line = (f"2026-10-07T13:33:02.5221401Z,{account},MYM DEC26,Short,1,51397,"
            f"decb418f872c4d4dadaab20ef19d3b70,nt:{len(account)}:{account}:{native}")
    return backfill.parse_csv_text(line)[0]


def test_backfill_identity_exact_and_account_scoped(cur):
    # #2113 row: bare id + ms-rounded time -> exact identity on the same account.
    _exec(cur, "0a97c569090349118a2ce7fa29a7e62c", "decb418f872c4d4dadaab20ef19d3b70", "Short",
          datetime(2026, 10, 7, 13, 33, 2, 522000, tzinfo=UTC),
          raw_json={"nt_log_line": "Execution=0a97c569090349118a2ce7fa29a7e62c"})
    exact, _near = backfill.query_existing(cur, _csv_fill())
    assert [r["id"] for r in exact] == [1]
    # Same bare id on ANOTHER account is not this fill's identity.
    other = _csv_fill(account="SimRalph-99")
    exact, near = backfill.query_existing(cur, other)
    assert exact == [] and near == []


def test_backfill_raw_json_mention_is_not_identity(cur):
    _exec(cur, "nt:11:SimRalph-67:zzz", "other-order", "Short", T0,
          raw_json={"note": "see 0a97c569090349118a2ce7fa29a7e62c"})
    exact, near = backfill.query_existing(cur, _csv_fill())
    assert exact == [] and near == []


def test_backfill_distinct_partial_fill_is_ambiguous_not_present(cur):
    # Sibling 1-lot fill of the same 2-lot order, different native id and price.
    _exec(cur, "nt:11:SimRalph-67:sibling", "decb418f872c4d4dadaab20ef19d3b70", "Short",
          datetime(2026, 10, 7, 13, 33, 2, 400000, tzinfo=UTC), price=51396)
    fill = _csv_fill()
    exact, near = backfill.query_existing(cur, fill)
    assert exact == [] and len(near) == 1
    assert backfill.decide(fill, exact, near) == "ambiguous"
