"""Issue #1696 — bound inbound NT webhook reads, handlers, and DB connections.

No live postgres. The webhook is loaded by file path (AUTH_TOKEN required at
import) and served on 127.0.0.1:0 against a fake connection pool.
"""
from __future__ import annotations

import importlib.util
import json
import os
import socket
import sys
import threading
import time
from http.client import HTTPConnection
from pathlib import Path

import pytest

pytest.importorskip("psycopg2")
from psycopg2.pool import PoolError  # noqa: E402

_SERVER_PATH = Path(__file__).resolve().parents[2] / "services" / "nt-webhook" / "server.py"
if not _SERVER_PATH.exists():
    pytest.skip("services/nt-webhook/server.py not present", allow_module_level=True)

TOKEN = "test-token-for-1696"
os.environ["RALPH_NT_WEBHOOK_TOKEN"] = TOKEN
_spec = importlib.util.spec_from_file_location("_t1696_nt_webhook_server", _SERVER_PATH)
_server = importlib.util.module_from_spec(_spec)
sys.modules["_t1696_nt_webhook_server"] = _server
assert _spec and _spec.loader
_spec.loader.exec_module(_server)

FILL = {
    "execution_id": "acct_1_20260909",
    "order_id": "1",
    "account": "acct",
    "instrument": "MNQ SEP26",
    "side": "Long",
    "price": 1.0,
    "quantity": 1,
    "timestamp": "2026-09-09T00:00:00Z",
}
HEARTBEAT = {
    "instrument": "MNQ SEP26",
    "last_tick_utc": "2026-09-09T00:00:00Z",
    "tick_count": 1,
}


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self.last_sql = None

    def execute(self, sql, *_args, **_kwargs):
        self.last_sql = sql
        hold = self.conn.pool.hold_execute
        if hold is not None:
            hold.wait(timeout=5)

    def fetchone(self):
        # The fake starts with no rows in the opposite execution-ID format.
        if self.last_sql in (
            _server.LEGACY_FORMAT_PHYSICAL_MATCH_SQL,
            _server.NATIVE_FORMAT_PHYSICAL_MATCH_SQL,
        ):
            return None
        return self.conn.pool.fetchone_row

    def fetchall(self):
        return []

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


class FakeConn:
    closed = 0

    def __init__(self, pool):
        self.pool = pool
        self.committed = False
        self.rolled_back = False

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        if self.pool.commit_error:
            raise RuntimeError("commit failed")
        self.committed = True

    def rollback(self):
        self.rolled_back = True

    def close(self):
        self.closed = 1


class FakePool:
    def __init__(self, maxconn=8, fetchone_row=(1,), commit_error=False):
        self.maxconn = maxconn
        self.fetchone_row = fetchone_row
        self.commit_error = commit_error
        self.hold_execute = None
        self._lock = threading.Lock()
        self.in_use = 0
        self.peak = 0
        self.checkouts = 0

    def getconn(self):
        with self._lock:
            if self.in_use >= self.maxconn:
                raise PoolError("connection pool exhausted")
            self.in_use += 1
            self.checkouts += 1
            self.peak = max(self.peak, self.in_use)
            return FakeConn(self)

    def putconn(self, conn, close=False):
        with self._lock:
            self.in_use -= 1
        if close:
            conn.close()


def _start(pool=None, max_handlers=4, execution_reserved=2, read_timeout=0.4, accept_wait=0.0):
    # accept_wait=0.0 pins these #1696 budget tests to immediate accept-time
    # shedding; #2097's bounded accept backpressure is covered in
    # test_2097_nt_fill_drops.py.
    pool = FakePool() if pool is None else pool
    server = _server.BoundedWebhookServer(
        ("127.0.0.1", 0),
        _server.Handler,
        max_handlers=max_handlers,
        execution_reserved=execution_reserved,
        read_timeout=read_timeout,
        accept_wait=accept_wait,
        pool=pool,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    for _ in range(50):
        if server.server_port:
            break
        time.sleep(0.01)
    return server, pool, thread


def _stop(server, thread):
    server.shutdown()
    server.server_close()
    thread.join(timeout=2)


def _json_post(port, path, payload, token=TOKEN, timeout=2):
    conn = HTTPConnection("127.0.0.1", port, timeout=timeout)
    body = json.dumps(payload).encode()
    conn.request(
        "POST",
        path,
        body=body,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Content-Length": str(len(body)),
        },
    )
    resp = conn.getresponse()
    raw = resp.read()
    conn.close()
    try:
        parsed = json.loads(raw.decode())
    except json.JSONDecodeError:
        parsed = {"_raw": raw.decode("utf-8", "replace")}
    return resp.status, parsed


def _get(port, path, timeout=2):
    conn = HTTPConnection("127.0.0.1", port, timeout=timeout)
    conn.request("GET", path)
    resp = conn.getresponse()
    raw = resp.read()
    conn.close()
    return resp.status, json.loads(raw.decode())


def _open_slow(port, path, content_length=64, token=TOKEN):
    sock = socket.create_connection(("127.0.0.1", port), timeout=2)
    req = (
        f"POST {path} HTTP/1.1\r\n"
        f"Host: 127.0.0.1\r\n"
        f"Authorization: Bearer {token}\r\n"
        f"Content-Type: application/json\r\n"
        f"Content-Length: {content_length}\r\n"
        f"\r\n"
    ).encode()
    sock.sendall(req)
    sock.settimeout(5)
    return sock


def _wait_until(predicate, timeout=2.0, interval=0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def test_fill_insert_plan_unchanged():
    live = dict(FILL)
    sql, params, guarded = _server.fill_insert_plan(live)
    assert guarded is False
    assert sql is _server.INSERT_SQL
    assert len(params) == 9
    replay = dict(FILL, order_id="", execution_id="acct__20260909")
    sql, params, guarded = _server.fill_insert_plan(replay)
    assert guarded is True
    assert sql is _server.FILL_IDENTITY_INSERT_SQL
    assert len(params) == 15


def test_health_skips_db():
    server, pool, thread = _start()
    try:
        status, body = _get(server.server_port, "/health")
        assert status == 200
        assert body == {"status": "ok"}
        assert pool.checkouts == 0
    finally:
        _stop(server, thread)


def test_slow_client_times_out_without_db_checkout():
    server, pool, thread = _start(read_timeout=0.25)
    try:
        sock = _open_slow(server.server_port, "/fills", content_length=32)
        try:
            data = sock.recv(4096)
        except socket.timeout:
            data = b""
        finally:
            sock.close()
        assert b'"stored"' not in data
        assert pool.checkouts == 0
        assert b"read_timeout" in data or data == b"" or b"408" in data
        if data:
            assert b"stored" not in data
            assert b"duplicate" not in data
    finally:
        _stop(server, thread)


def test_telemetry_burst_does_not_starve_fills():
    server, pool, thread = _start(max_handlers=4, execution_reserved=2, read_timeout=1.5)
    held = []
    try:
        for _ in range(2):
            held.append(_open_slow(server.server_port, "/tick_heartbeat"))
        assert _wait_until(lambda: server.admission.telemetry >= 2, timeout=1.5)

        extra_status, extra_body = _json_post(server.server_port, "/tick_heartbeat", HEARTBEAT)
        assert extra_status == 503
        assert extra_body["status"] == "backlogged"
        assert extra_body["reason"] == "telemetry_capacity"

        fill_status, fill_body = _json_post(server.server_port, "/fills", FILL)
        assert fill_status == 200
        assert fill_body["status"] == "stored"
        assert server.admission.peak_total <= 4
        assert server.admission.peak_telemetry <= 2
    finally:
        for sock in held:
            try:
                sock.close()
            except OSError:
                pass
        _stop(server, thread)


def test_handler_budget_rejects_over_capacity():
    server, pool, thread = _start(max_handlers=3, execution_reserved=1, read_timeout=1.5)
    held = []
    try:
        for _ in range(3):
            held.append(_open_slow(server.server_port, "/fills"))
        assert _wait_until(lambda: server.admission.total >= 3, timeout=1.5)

        status, body = _json_post(server.server_port, "/fills", FILL, timeout=2)
        assert status == 503
        assert body["status"] == "backlogged"
        assert body["reason"] == "handler_capacity"
        assert server.admission.peak_total <= 3
        assert "stored" not in body.values()
    finally:
        for sock in held:
            try:
                sock.close()
            except OSError:
                pass
        _stop(server, thread)


def test_db_pool_budget():
    pool = FakePool(maxconn=1)
    pool.hold_execute = threading.Event()
    server, pool, thread = _start(pool=pool, max_handlers=4, execution_reserved=2, read_timeout=2)
    blocker_result = {}

    def _block():
        blocker_result["resp"] = _json_post(server.server_port, "/fills", FILL, timeout=5)

    t = threading.Thread(target=_block, daemon=True)
    try:
        t.start()
        assert _wait_until(lambda: pool.in_use == 1, timeout=1.5)
        status, body = _json_post(server.server_port, "/fills", FILL)
        assert status == 503
        assert body == {"status": "backlogged", "reason": "db_capacity"}
        assert pool.peak <= 1
        pool.hold_execute.set()
        t.join(timeout=3)
        assert blocker_result["resp"][0] == 200
        assert blocker_result["resp"][1]["status"] == "stored"
    finally:
        pool.hold_execute.set()
        t.join(timeout=1)
        _stop(server, thread)


def test_commit_failure_is_not_stored_ack():
    pool = FakePool(commit_error=True)
    server, pool, thread = _start(pool=pool)
    try:
        status, body = _json_post(server.server_port, "/fills", FILL)
        assert status == 500
        assert body.get("status") != "stored"
        assert "stored" not in body.values()
    finally:
        _stop(server, thread)


def test_duplicate_still_acks_duplicate_not_stored():
    pool = FakePool(fetchone_row=None)
    server, pool, thread = _start(pool=pool)
    try:
        status, body = _json_post(server.server_port, "/fills", FILL)
        assert status == 200
        assert body == {"status": "duplicate"}
    finally:
        _stop(server, thread)


def test_backlogged_is_never_durable_acceptance():
    server, pool, thread = _start(max_handlers=1, execution_reserved=0, read_timeout=1.5)
    held = []
    try:
        held.append(_open_slow(server.server_port, "/tick_heartbeat"))
        assert _wait_until(lambda: server.admission.total >= 1, timeout=1.5)
        status, body = _json_post(server.server_port, "/fills", FILL)
        assert status == 503
        assert body["status"] == "backlogged"
        assert body["status"] not in {"stored", "duplicate", "replay_suppressed"}
    finally:
        for sock in held:
            try:
                sock.close()
            except OSError:
                pass
        _stop(server, thread)
