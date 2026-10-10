"""PostgreSQL regressions for prior-position exit disambiguation in #2042."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import importlib.util
import os
from pathlib import Path
import sys
import uuid

import pytest

pytest.importorskip("psycopg2")

ROOT = Path(__file__).resolve().parents[2]
_SPEC = importlib.util.spec_from_file_location(
    "_issue_2042_prior_exit_reconciler",
    ROOT / "services" / "nt-webhook" / "reconciler.py",
)
reconciler = importlib.util.module_from_spec(_SPEC)
assert _SPEC and _SPEC.loader
sys.modules[_SPEC.name] = reconciler
_SPEC.loader.exec_module(reconciler)

import psycopg2  # noqa: E402
import psycopg2.extras  # noqa: E402

UTC = timezone.utc
SOURCE_CREATED = datetime(2026, 9, 30, 16, 53, 53, 251645, tzinfo=UTC)
CURRENT_FILLED = datetime(2026, 9, 30, 16, 53, 53, 484882, tzinfo=UTC)
CURRENT_EXECUTED = datetime(2026, 9, 30, 16, 53, 54, 212695, tzinfo=UTC)
PRIOR_EXIT_FILLED = datetime(2026, 9, 30, 16, 53, 21, 733274, tzinfo=UTC)
PRIOR_EXIT_EXECUTED = datetime(2026, 9, 30, 16, 53, 21, 965212, tzinfo=UTC)
PRIOR_POSITION_CLOSED = datetime(2026, 9, 30, 16, 53, 39, 950982, tzinfo=UTC)


@pytest.fixture
def pg():
    """Use an isolated schema in the #1335 guarded ephemeral *_test database."""
    if os.environ.get("RALPH_TEST_PG") != "docker":
        pytest.skip("set RALPH_TEST_PG=docker for isolated PostgreSQL coverage")
    schema = "t2042_exit_" + uuid.uuid4().hex
    conn = psycopg2.connect(
        dbname=os.environ["POSTGRES_DB"],
        user=os.environ["POSTGRES_USER"],
        password=os.environ["POSTGRES_PASSWORD"],
        host=os.environ["POSTGRES_HOST"],
        port=int(os.environ["POSTGRES_PORT"]),
    )
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute(f'CREATE SCHEMA "{schema}"')
            cur.execute(f'SET search_path TO "{schema}", public')
            cur.execute("""
                CREATE TABLE sim_accounts (
                    id integer PRIMARY KEY, name text NOT NULL,
                    broker_account_name text
                );
                CREATE TABLE live_strategies (
                    id integer PRIMARY KEY, sim_account_id integer NOT NULL
                );
                CREATE TABLE live_orders (
                    id integer PRIMARY KEY,
                    created_at timestamp without time zone NOT NULL,
                    live_strategy_id integer NOT NULL,
                    contract_symbol text NOT NULL,
                    action text NOT NULL,
                    quantity integer NOT NULL,
                    effective_account text,
                    status text NOT NULL
                );
                CREATE TABLE live_positions (
                    id integer PRIMARY KEY,
                    live_strategy_id integer NOT NULL,
                    effective_account text,
                    contract_symbol text NOT NULL,
                    opened_at timestamp without time zone NOT NULL,
                    closed_at timestamp without time zone,
                    quantity integer NOT NULL, avg_entry_price numeric,
                    stop_order_id text,
                    take_profit_order_id text
                );
                CREATE TABLE nt_executions (
                    id bigserial PRIMARY KEY,
                    execution_id text NOT NULL,
                    order_id text,
                    account text NOT NULL,
                    instrument text NOT NULL,
                    side text NOT NULL,
                    price numeric,
                    quantity numeric,
                    nt_time timestamptz NOT NULL,
                    received_at timestamptz NOT NULL,
                    matched_order_id integer,
                    matched_position_id integer
                );
                CREATE TABLE nt_order_events (
                    id bigserial PRIMARY KEY,
                    order_id text NOT NULL,
                    account text NOT NULL,
                    instrument text NOT NULL,
                    order_action text NOT NULL,
                    order_state text NOT NULL,
                    quantity numeric NOT NULL,
                    nt_time timestamptz NOT NULL
                );
            """)
        conn.autocommit = False
        yield conn
    finally:
        conn.rollback()
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        conn.close()


def _insert_source_order(
    pg, *, order_id=24775, created=SOURCE_CREATED, quantity=1, action="Sell",
):
    with pg.cursor() as cur:
        cur.execute("INSERT INTO sim_accounts VALUES (1, 'Sim-Test', 'Sim-Test') ON CONFLICT DO NOTHING")
        cur.execute("INSERT INTO live_strategies VALUES (10, 1) ON CONFLICT DO NOTHING")
        cur.execute(
            "INSERT INTO live_orders VALUES (%s,%s,10,'QM.v.0',%s,%s,'Sim-Test','Uncertain')",
            (order_id, created.replace(tzinfo=None), action, quantity),
        )
    pg.commit()


def _exec(
    pg, native_id, when, *, execution_id, qty=1, instrument="QM NOV26",
    account="Sim-Test", side="Short", matched_order=None, matched_position=None,
    price="91.25", row_id=None,
):
    with pg.cursor() as cur:
        columns = "execution_id,order_id,account,instrument,side,price,quantity,nt_time,received_at,matched_order_id,matched_position_id"
        values = (execution_id, native_id, account, instrument, side, price, qty, when,
                  when, matched_order, matched_position)
        if row_id is not None:
            columns = "id," + columns
            values = (row_id,) + values
        placeholders = ",".join(["%s"] * len(values))
        cur.execute(f"INSERT INTO nt_executions ({columns}) VALUES ({placeholders})", values)
    pg.commit()


def _filled_event(
    pg, native_id, when, *, qty=1, instrument="QM NOV26", account="Sim-Test",
    action="Sell", row_id=None,
):
    with pg.cursor() as cur:
        columns = "order_id,account,instrument,order_action,order_state,quantity,nt_time"
        values = (native_id, account, instrument, action, "Filled", qty, when)
        if row_id is not None:
            columns = "id," + columns
            values = (row_id,) + values
        placeholders = ",".join(["%s"] * len(values))
        cur.execute(f"INSERT INTO nt_order_events ({columns}) VALUES ({placeholders})", values)
    pg.commit()


def _seed_current_entry(
    pg, *, second_source=False, split_current=False, source_created=SOURCE_CREATED,
    entry_action="Sell", current_side="Short",
):
    _insert_source_order(
        pg, created=source_created, quantity=2 if split_current else 1,
        action=entry_action,
    )
    if second_source:
        _insert_source_order(
            pg, order_id=24776, created=SOURCE_CREATED + timedelta(seconds=1),
        )
    if split_current:
        _exec(
            pg, "NT-QM-ENTRY-24775", CURRENT_EXECUTED - timedelta(milliseconds=100),
            execution_id="current-entry-exec-first", side=current_side,
            price="91.25", row_id=49275,
        )
        _exec(
            pg, "NT-QM-ENTRY-24775", CURRENT_EXECUTED,
            execution_id="current-entry-exec-later", price="91.25", row_id=49274,
        )
        _filled_event(
            pg, "NT-QM-ENTRY-24775", CURRENT_FILLED, qty=2,
            action=entry_action, row_id=84064,
        )
    else:
        _exec(
            pg, "NT-QM-ENTRY-24775", CURRENT_EXECUTED,
            execution_id="current-entry-exec", side=current_side,
            price="91.25", row_id=49275,
        )
        _filled_event(
            pg, "NT-QM-ENTRY-24775", CURRENT_FILLED,
            action=entry_action, row_id=84064,
        )


def _seed_prior_exit(
    pg, *, position_qty=1, position_account="Sim-Test", position_contract="QM",
    closed_at=PRIOR_POSITION_CLOSED, execution_instrument="QM NOV26",
    event_instrument="QM NOV26", matched_position=21990,
    mixed_extra=False, foreign_native_collision=False, complete_exit=False,
    execution_time=PRIOR_EXIT_EXECUTED, filled_time=PRIOR_EXIT_FILLED,
    position_opened_at=None, close_action="Sell",
):
    with pg.cursor() as cur:
        cur.execute("""
            INSERT INTO live_positions
                (id,live_strategy_id,effective_account,contract_symbol,opened_at,
                 closed_at,quantity,stop_order_id,take_profit_order_id)
            VALUES (21990,10,%s,%s,%s,%s,%s,NULL,NULL)
        """, (
            position_account, position_contract,
            (position_opened_at or SOURCE_CREATED - timedelta(minutes=43)).replace(tzinfo=None),
            closed_at.replace(tzinfo=None) if closed_at else None,
            position_qty,
        ))
    pg.commit()
    _exec(
        pg, "NT-QM-PRIOR-EXIT", execution_time,
        execution_id="prior-exit-exec", instrument=execution_instrument,
        side="Short" if position_qty > 0 else "Long", qty=1,
        matched_position=matched_position, row_id=49273,
    )
    if complete_exit:
        _exec(
            pg, "NT-QM-PRIOR-EXIT", execution_time + timedelta(milliseconds=5),
            execution_id="prior-exit-exec-sibling", instrument=execution_instrument,
            side="Short" if position_qty > 0 else "Long",
            matched_position=matched_position, row_id=49272,
        )
    if mixed_extra:
        # The same native ID has a second row linked to a source order. A
        # position exit cluster with mixed ownership must never be ignored.
        _exec(
            pg, "NT-QM-PRIOR-EXIT", PRIOR_EXIT_EXECUTED + timedelta(milliseconds=5),
            execution_id="prior-exit-mixed-exec", matched_order=999,
        )
    _filled_event(
        pg, "NT-QM-PRIOR-EXIT", filled_time,
        qty=2 if complete_exit else 1,
        instrument=event_instrument, action=close_action, row_id=84051,
    )
    if foreign_native_collision:
        _exec(
            pg, "NT-QM-PRIOR-EXIT", execution_time,
            execution_id="foreign-account-collision", account="Other-Test",
            matched_position=21990,
        )


def _try_match(pg, execution_id="current-entry-exec"):
    with pg.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute("""
            SELECT id,execution_id,order_id,account,instrument,side,price,quantity,
                   nt_time,matched_order_id,matched_position_id
              FROM nt_executions WHERE execution_id=%s
        """, (execution_id,))
        current = cur.fetchone()
        return reconciler.try_match_to_order(cur, current)


def test_qm_execution_49275_ignores_only_complete_closed_prior_position_exit(pg):
    """A proven prior long exit no longer masks this uniquely matched short entry."""
    _seed_current_entry(pg)
    _seed_prior_exit(pg)
    with pg.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute("""
            SELECT id, execution_id, order_id, account, instrument, side,
                   price, quantity, nt_time, matched_order_id, matched_position_id
              FROM nt_executions WHERE execution_id='current-entry-exec'
        """)
        current = cur.fetchone()
        cur.execute("""
            SELECT id, created_at, quantity AS order_quantity, effective_account
              FROM live_orders WHERE id=24775
        """)
        source_order = cur.fetchone()
        assert reconciler._is_proven_closed_position_exit_competitor(
            cur, current, source_order, {"order_id": "NT-QM-PRIOR-EXIT"},
        )

    assert _try_match(pg) == (24775, 1)


def test_short_exit_cluster_accepts_buy_to_cover_with_native_proof(pg):
    """The prior-exit exemption accepts BuyToCover for a short position."""
    _seed_current_entry(pg, entry_action="Buy", current_side="Long")
    _seed_prior_exit(pg, position_qty=-1, close_action="BuyToCover")
    with pg.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute("""
            SELECT id, execution_id, order_id, account, instrument, side,
                   price, quantity, nt_time, matched_order_id, matched_position_id
              FROM nt_executions WHERE execution_id='current-entry-exec'
        """)
        current = cur.fetchone()
        cur.execute("""
            SELECT id, created_at, quantity AS order_quantity, effective_account
              FROM live_orders WHERE id=24775
        """)
        source_order = cur.fetchone()
        prior_event = {"order_id": "NT-QM-PRIOR-EXIT"}
        assert reconciler._is_proven_closed_position_exit_competitor(
            cur, current, source_order, prior_event,
        )


@pytest.mark.parametrize("position_qty,action", [(1, "SellShort"), (-1, "Buy")])
def test_prior_exit_entry_action_cannot_exempt_competing_filled_event(
    pg, position_qty, action,
):
    """Entry verbs cannot prove the prior position actually closed."""
    if position_qty < 0:
        # Buy is a competing action for a long entry, so the invalid close
        # claim must pass through the exact prior-exit exemption path.
        _seed_current_entry(pg, entry_action="Buy", current_side="Long")
    else:
        _seed_current_entry(pg)
    _seed_prior_exit(pg, position_qty=position_qty, close_action=action)

    assert _try_match(pg) == ("ambiguous", None)


@pytest.mark.parametrize("suffix", [" ", "\n"])
def test_whitespace_native_id_collision_cannot_alias_a_proven_prior_exit(pg, suffix):
    """A malformed competitor ID cannot be stripped into a valid exit ID."""
    _seed_current_entry(pg)
    _seed_prior_exit(pg)
    malformed_id = "NT-QM-PRIOR-EXIT" + suffix
    _exec(
        pg, malformed_id, PRIOR_EXIT_EXECUTED + timedelta(milliseconds=10),
        execution_id="malformed-native-id-competitor",
    )
    _filled_event(
        pg, malformed_id, PRIOR_EXIT_FILLED + timedelta(milliseconds=10),
    )

    assert _try_match(pg) == ("ambiguous", None)

def test_split_current_entry_ignores_prior_exit_before_earliest_piece(pg):
    """A prior exit must finish before the first piece of a split entry."""
    _seed_current_entry(pg, split_current=True)
    # Match the whole-source Filled quantity so ORDER_MATCH_SQL sees the prior
    # cluster as a real competitor; the helper is exercised by try_match.
    _seed_prior_exit(pg, position_qty=2, complete_exit=True)

    assert _try_match(pg, "current-entry-exec-later") == (24775, 2)


def test_split_current_entry_rejects_prior_close_overlapping_earlier_piece(pg):
    """A later selected piece cannot hide overlap with an earlier entry fill."""
    earliest_current_entry = CURRENT_EXECUTED - timedelta(milliseconds=100)
    _seed_current_entry(
        pg,
        split_current=True,
        # Simulate NT send/ACK persistence arriving after the first execution.
        source_created=earliest_current_entry + timedelta(milliseconds=100),
    )
    _seed_prior_exit(
        pg,
        position_qty=2,
        complete_exit=True,
        closed_at=earliest_current_entry + timedelta(milliseconds=50),
        execution_time=earliest_current_entry + timedelta(milliseconds=10),
        filled_time=earliest_current_entry + timedelta(milliseconds=15),
    )

    assert _try_match(pg, "current-entry-exec-later") == ("ambiguous", None)


@pytest.mark.parametrize("opened_at", [
    PRIOR_POSITION_CLOSED + timedelta(microseconds=1),
    CURRENT_EXECUTED + timedelta(milliseconds=1),
])
def test_prior_position_open_time_must_precede_close_and_new_entry(pg, opened_at):
    _seed_current_entry(pg)
    _seed_prior_exit(pg, position_opened_at=opened_at)

    assert _try_match(pg) == ("ambiguous", None)


@pytest.mark.parametrize("extra_quantity", [0, -1])
def test_nonpositive_extra_position_execution_invalidates_exit_cluster(pg, extra_quantity):
    _seed_current_entry(pg)
    _seed_prior_exit(pg)
    _exec(
        pg, "NT-QM-OTHER-EXIT", PRIOR_EXIT_EXECUTED + timedelta(milliseconds=10),
        execution_id=f"bad-linked-sibling-{extra_quantity}",
        qty=extra_quantity, matched_position=21990,
    )

    assert _try_match(pg) == ("ambiguous", None)


@pytest.mark.parametrize("malformed_account", ["Sim-Test\t", "Sim-Test\n"])
def test_native_id_collision_with_non_sql_trimmed_account_whitespace_fails_closed(
    pg, malformed_account,
):
    _seed_current_entry(pg)
    _seed_prior_exit(pg)
    _exec(
        pg, "NT-QM-PRIOR-EXIT", PRIOR_EXIT_EXECUTED,
        execution_id="malformed-account-native-id-collision",
        account=malformed_account, matched_position=21990,
    )

    assert _try_match(pg) == ("ambiguous", None)


@pytest.mark.parametrize("case", [
    "unlinked",
    "mixed_order_position_links",
    "position_still_open",
    "partial_exit_of_larger_position",
    "wrong_full_contract_in_lifecycle",
    "wrong_position_expiry",
    "position_account_mismatch",
    "reused_native_id_in_foreign_account",
    "second_unbound_competing_cluster",
    "prior_close_after_current_source_send",
    "second_live_source_candidate",
])
def test_prior_exit_competitor_negative_cases_remain_ambiguous(pg, case):
    if case == "second_live_source_candidate":
        _seed_current_entry(pg, second_source=True)
        _seed_prior_exit(pg)
        assert _try_match(pg) == ("ambiguous", None)
        return
    _seed_current_entry(pg)
    if case == "unlinked":
        _seed_prior_exit(pg, matched_position=None)
    elif case == "mixed_order_position_links":
        _seed_prior_exit(pg, mixed_extra=True)
    elif case == "position_still_open":
        _seed_prior_exit(pg, closed_at=None)
    elif case == "partial_exit_of_larger_position":
        _seed_prior_exit(pg, position_qty=2)
    elif case == "wrong_full_contract_in_lifecycle":
        _seed_prior_exit(pg, execution_instrument="QM DEC26", event_instrument="QM NOV26")
    elif case == "wrong_position_expiry":
        _seed_prior_exit(pg, position_contract="QM DEC26")
    elif case == "position_account_mismatch":
        _seed_prior_exit(pg, position_account="Other-Test")
    elif case == "reused_native_id_in_foreign_account":
        _seed_prior_exit(pg, foreign_native_collision=True)
    elif case == "second_unbound_competing_cluster":
        _seed_prior_exit(pg)
        _exec(
            pg, "NT-QM-UNBOUND", PRIOR_EXIT_EXECUTED + timedelta(seconds=4),
            execution_id="unbound-competitor",
        )
        _filled_event(pg, "NT-QM-UNBOUND", PRIOR_EXIT_FILLED + timedelta(seconds=4))
    elif case == "prior_close_after_current_source_send":
        _seed_prior_exit(pg, closed_at=SOURCE_CREATED + timedelta(milliseconds=1))
    assert _try_match(pg) == ("ambiguous", None)
