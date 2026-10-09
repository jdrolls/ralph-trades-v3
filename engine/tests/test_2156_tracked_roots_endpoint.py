"""Issue #2156 item 8 — GET /tracked_roots on the NT webhook.

The heartbeat AddOn polls this to hook every root the executor trades, using the
executor's own contract. Pinned here:

* auth is the same Bearer check as /tick_heartbeat (401 without it, no DB touch);
* the happy path returns roots resolved by the PRODUCTION resolver through the
  coverage guard's resolve_coverage, never a reimplementation;
* the DB read is READ ONLY and statement-timeout bounded;
* any DB/resolver failure is a 503 with an error body, never a partial list.

No live postgres: the webhook is served on 127.0.0.1:0 against a fake pool.
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
import threading
import time
from datetime import datetime, timezone
from http.client import HTTPConnection
from pathlib import Path

import pytest

pytest.importorskip("psycopg2")

_SERVER_PATH = Path(__file__).resolve().parents[2] / "services" / "nt-webhook" / "server.py"
if not _SERVER_PATH.exists():
    pytest.skip("services/nt-webhook/server.py not present", allow_module_level=True)

TOKEN = "test-token-for-2156"
os.environ["RALPH_NT_WEBHOOK_TOKEN"] = TOKEN
_spec = importlib.util.spec_from_file_location("_t2156_nt_webhook_server", _SERVER_PATH)
_server = importlib.util.module_from_spec(_spec)
sys.modules["_t2156_nt_webhook_server"] = _server
_spec.loader.exec_module(_server)
# The module captured whichever token was set when it was first imported by
# another test file in the same session; pin this module's copy explicitly.
_server.AUTH_TOKEN = TOKEN


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn

    def execute(self, sql, *_args, **_kwargs):
        self.conn.pool.executed.append(sql)
        if self.conn.pool.execute_error and sql not in ("SET TRANSACTION READ ONLY",) \
                and not sql.startswith("SET LOCAL"):
            raise self.conn.pool.execute_error

    def fetchall(self):
        return list(self.conn.pool.rows)

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


class FakeConn:
    closed = 0

    def __init__(self, pool):
        self.pool = pool

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        self.pool.commits += 1

    def rollback(self):
        pass

    def close(self):
        self.closed = 1


class FakePool:
    def __init__(self, rows=(), execute_error=None):
        self.rows = rows
        self.execute_error = execute_error
        self.executed = []
        self.checkouts = 0
        self.commits = 0
        self._lock = threading.Lock()

    def getconn(self):
        with self._lock:
            self.checkouts += 1
        return FakeConn(self)

    def putconn(self, conn, close=False):
        pass


def _start(pool):
    server = _server.BoundedWebhookServer(
        ("127.0.0.1", 0), _server.Handler,
        max_handlers=4, execution_reserved=2, read_timeout=1.0, accept_wait=0.0, pool=pool,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    for _ in range(50):
        if server.server_port:
            break
        time.sleep(0.01)
    return server, thread


def _stop(server, thread):
    server.shutdown()
    server.server_close()
    thread.join(timeout=2)


def _get(port, path, token=TOKEN):
    conn = HTTPConnection("127.0.0.1", port, timeout=5)
    headers = {"Authorization": f"Bearer {token}"} if token is not None else {}
    conn.request("GET", path, headers=headers)
    resp = conn.getresponse()
    raw = resp.read()
    conn.close()
    return resp.status, json.loads(raw.decode())


class FakeCoverage:
    _TARGETS_SQL = "SELECT fake targets"

    def __init__(self, targets=None, unmapped=None, error=None):
        self.targets = targets or {}
        self.unmapped = unmapped or {}
        self.error = error
        self.calls = []

    def resolve_coverage(self, rows, now_utc):
        self.calls.append((rows, now_utc))
        if self.error:
            raise self.error
        return self.targets, self.unmapped


@pytest.fixture
def fake_coverage(monkeypatch):
    def install(**kwargs):
        cov = FakeCoverage(**kwargs)
        monkeypatch.setattr(_server, "_COVERAGE_MODULE", cov)
        return cov
    return install


def test_auth_is_required_and_rejects_before_db(fake_coverage):
    fake_coverage(targets={"ZT": ("ZT.v.0", "ZT 12-26")})
    pool = FakePool(rows=[("ZT.v.0", None)])
    server, thread = _start(pool)
    try:
        status, body = _get(server.server_port, "/tracked_roots", token=None)
        assert status == 401 and body == {"error": "unauthorized"}
        status, _ = _get(server.server_port, "/tracked_roots", token="wrong")
        assert status == 401
        assert pool.checkouts == 0
    finally:
        _stop(server, thread)


def test_auth_check_is_the_shared_bearer_check():
    import inspect
    src = inspect.getsource(_server.Handler._handle_tracked_roots)
    assert src.index("if not self._check_auth():") < src.index("acquire_conn(")


def test_happy_path_returns_resolved_roots_read_only_and_bounded(fake_coverage):
    cov = fake_coverage(
        targets={"ZT": ("ZT.v.0", "ZT 12-26"), "ES": ("ES.v.0", "ES 12-26")},
        unmapped={"XX": "reason"},
    )
    pool = FakePool(rows=[("ZT.v.0", None), ("ES.v.0", 1)])
    server, thread = _start(pool)
    try:
        status, body = _get(server.server_port, "/tracked_roots")
    finally:
        _stop(server, thread)
    assert status == 200
    assert body["roots"] == [
        {"root": "ES", "instrument_id": "ES.v.0", "nt_contract": "ES 12-26"},
        {"root": "ZT", "instrument_id": "ZT.v.0", "nt_contract": "ZT 12-26"},
    ]
    assert body["unmapped"] == ["XX"]
    assert body["generated_at_utc"].endswith("Z")
    # Read-only, statement-timeout bounded, and the guard's own target query.
    assert pool.executed[0] == "SET TRANSACTION READ ONLY"
    assert pool.executed[1].startswith("SET LOCAL statement_timeout = ")
    assert pool.executed[2] == FakeCoverage._TARGETS_SQL
    assert pool.commits == 0
    rows, now_utc = cov.calls[0]
    assert rows == [("ZT.v.0", None), ("ES.v.0", 1.0)]
    assert now_utc.tzinfo is not None


def test_db_failure_is_503_never_a_partial_list(fake_coverage):
    fake_coverage(targets={"ZT": ("ZT.v.0", "ZT 12-26")})
    pool = FakePool(execute_error=RuntimeError("canceling statement due to statement timeout"))
    server, thread = _start(pool)
    try:
        status, body = _get(server.server_port, "/tracked_roots")
    finally:
        _stop(server, thread)
    assert status == 503
    assert body["status"] == "unavailable"
    assert body["reason"] == "tracked_roots_failed"
    assert "roots" not in body


def test_resolver_failure_is_503(fake_coverage):
    fake_coverage(error=ValueError("root ZT resolves to two contracts"))
    pool = FakePool(rows=[("ZT.v.0", None)])
    server, thread = _start(pool)
    try:
        status, body = _get(server.server_port, "/tracked_roots")
    finally:
        _stop(server, thread)
    assert status == 503 and "roots" not in body
    assert body["error"] == "ValueError"


def test_pool_exhaustion_is_503(fake_coverage):
    from psycopg2.pool import PoolError

    fake_coverage()

    class ExhaustedPool(FakePool):
        def getconn(self):
            raise PoolError("exhausted")

    server, thread = _start(ExhaustedPool())
    try:
        status, body = _get(server.server_port, "/tracked_roots")
    finally:
        _stop(server, thread)
    assert status == 503 and body["reason"] == "db_capacity"


def test_payload_uses_the_production_resolver_through_the_coverage_guard():
    """No fake here: the real coverage module and the real _instrument_for_nt."""
    pytest.importorskip("sqlalchemy")
    coverage = _server.coverage_module()
    from src.crosstrade.trading import _instrument_for_nt

    now = datetime(2026, 10, 9, 12, 0, tzinfo=timezone.utc)
    body = _server.tracked_roots_payload([("ZT.v.0", None), ("ES.v.0", 0.5)], now, coverage)
    contracts = {r["root"]: r["nt_contract"] for r in body["roots"]}
    assert contracts["ZT"] == _instrument_for_nt("ZT.v.0", ref_date=now)
    # A fractional size trades the micro, exactly as the coverage guard expects.
    assert contracts["MES"] == _instrument_for_nt("MES.v.0", ref_date=now)
    assert "ES" not in contracts
