"""Issue #2001 native fill identity handoff integration tests.

Set NT_WEBHOOK_TEST_DSN to an isolated PostgreSQL database to run. The fixture
uses a session-local temporary table and never touches production tables.
"""
from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

import pytest

psycopg2 = pytest.importorskip("psycopg2")
pytest.importorskip("psycopg2.extras")

_SERVER_PATH = Path(__file__).resolve().parents[2] / "services" / "nt-webhook" / "server.py"
os.environ.setdefault("RALPH_NT_WEBHOOK_TOKEN", "test-token-for-2001")
_spec = importlib.util.spec_from_file_location("_t2001_nt_webhook_server", _SERVER_PATH)
_server = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = _server
assert _spec.loader
_spec.loader.exec_module(_server)

_ACCOUNT = "BX-M103090050562"
_BASE = {
    "execution_id": f"{_ACCOUNT}_2596113207_20260729133519076",
    "legacy_execution_id": f"{_ACCOUNT}_2596113207_20260729133519076",
    "order_id": "2596113207",
    "account": _ACCOUNT,
    "instrument": "MNQ SEP26",
    "side": "Long",
    "price": 27973.0,
    "quantity": 1,
    "timestamp": "2026-07-29T13:35:19.0760000Z",
}


@pytest.fixture
def connection():
    dsn = os.environ.get("NT_WEBHOOK_TEST_DSN")
    if not dsn:
        pytest.skip("set NT_WEBHOOK_TEST_DSN to run PostgreSQL row-count integration")
    conn = psycopg2.connect(dsn)
    try:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TEMP TABLE nt_executions (
                    id bigserial PRIMARY KEY,
                    execution_id text UNIQUE NOT NULL,
                    order_id text NOT NULL,
                    account text NOT NULL,
                    instrument text NOT NULL,
                    side text NOT NULL,
                    price numeric NOT NULL,
                    quantity integer NOT NULL,
                    nt_time timestamptz NOT NULL,
                    raw_json jsonb NOT NULL
                )
            """)
        conn.commit()
        yield conn
    finally:
        conn.close()


def _native(payload, native_id: str, *, order_id: str | None = None):
    result = dict(payload)
    if order_id is not None:
        result["order_id"] = order_id
    result["execution_id"] = f"nt:{len(result['account'])}:{result['account']}:{native_id}"
    millis = result["timestamp"].replace("-", "").replace(":", "").replace("T", "")
    millis = millis.replace("Z", "").replace(".", "")[:17]
    result["legacy_execution_id"] = f"{result['account']}_{result['order_id']}_{millis}"
    return result


def _insert(conn, payload):
    sql, params, _ = _server.fill_insert_plan(payload)
    conflict_sql, conflict_params = _server.fill_cross_format_plan(payload)
    try:
        with conn.cursor() as cur:
            cur.execute(_server.FILL_IDENTITY_LOCK_SQL, (_server._fill_identity_lock_key(payload),))
            cur.execute(conflict_sql, conflict_params)
            if cur.fetchone() is not None:
                conn.rollback()
                return "409"
            cur.execute(sql, params)
            inserted = cur.fetchone() is not None
        conn.commit()
        return "stored" if inserted else "duplicate"
    except Exception:
        conn.rollback()
        raise


def _count(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM nt_executions")
        return cur.fetchone()[0]


def _truncate(conn):
    with conn.cursor() as cur:
        cur.execute("TRUNCATE nt_executions RESTART IDENTITY")
    conn.commit()


def test_native_with_different_price_than_legacy_alias_inserts(connection):
    assert _insert(connection, _BASE) == "stored"
    changed_price = _native(_BASE, "different-price")
    changed_price["price"] = 27974.0
    assert _insert(connection, changed_price) == "stored"
    assert _count(connection) == 2


def test_same_physical_tuple_across_legacy_and_native_formats_returns_409(connection):
    assert _insert(connection, _BASE) == "stored"
    assert _insert(connection, _native(_BASE, "replay-attached")) == "409"
    assert _count(connection) == 1

    # A changed or reused order ID cannot resolve an otherwise identical tuple.
    assert _insert(connection, _native(_BASE, "other-order", order_id="new-order")) == "409"
    assert _count(connection) == 1

    _truncate(connection)
    assert _insert(connection, _native(_BASE, "native-first")) == "stored"
    assert _insert(connection, dict(_BASE, execution_id="legacy-replay")) == "409"
    assert _count(connection) == 1

    # Fresh native siblings may share the same physical tuple/millisecond.
    _truncate(connection)
    assert _insert(connection, _native(_BASE, "sibling-a")) == "stored"
    assert _insert(connection, _native(_BASE, "sibling-b")) == "stored"
    assert _count(connection) == 2

    # Detached Order objects do not erase distinct native identities.
    _truncate(connection)
    detached = dict(_BASE, order_id="")
    assert _insert(connection, _native(detached, "detached-a")) == "stored"
    assert _insert(connection, _native(detached, "detached-b")) == "stored"
    assert _count(connection) == 2

    # A network retry with the same native ID remains unique.
    _truncate(connection)
    replay = _native(_BASE, "same-native-id")
    assert _insert(connection, replay) == "stored"
    assert _insert(connection, replay) == "duplicate"
    assert _count(connection) == 1


def test_http_handler_returns_409_and_does_not_write_cross_format_match(connection, monkeypatch):
    assert _insert(connection, _BASE) == "stored"
    monkeypatch.setattr(_server, "acquire_conn", lambda _server_obj: connection)
    monkeypatch.setattr(_server, "release_conn", lambda _conn, _server_obj: None)

    class HandlerHarness:
        path = "/fills"
        server = object()
        response = None
        payload = _native(_BASE, "same-physical-fill")

        def _check_auth(self):
            return True

        def _read_json_body(self):
            return self.payload, True

        def _send(self, status, body):
            self.response = (status, body)

    handler = HandlerHarness()
    _server.Handler._handle_fills(handler)
    assert handler.response == (409, {"error": "ambiguous_cutover_identity"})
    assert _count(connection) == 1
