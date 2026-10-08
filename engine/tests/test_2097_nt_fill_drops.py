"""Issue #2097 — NT fill/order POSTs dropped by accept-time load shedding.

Three layers, all exercised without a live database:

1. ``services/nt-webhook/server.py`` — a burst of non-critical telemetry
   (``/account_snapshot`` at second :41 of every minute) must never cause a
   ``/fills`` or ``/order_update`` POST to be shed before its path is known.
2. ``services/nt-webhook/reconciler.py`` — a ``Filled`` order event with no
   matching ``nt_executions`` row pages once through the notify chokepoint.
3. ``scripts/backfill_nt_fills_from_csv.py`` — the attended re-POST tool builds
   exactly the payload ``RalphFillsExporter.cs`` sends.

The gap query's SQL was validated read-only against ralph-live (2026-10-08): over
a 14-day lookback it returned exactly the four known open gaps and nothing else.
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import socket
import sys
import threading
import time
from datetime import datetime, timezone
from http.client import HTTPConnection
from pathlib import Path

import pytest

pytest.importorskip("psycopg2")
from psycopg2.pool import PoolError  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
_SERVER_PATH = ROOT / "services" / "nt-webhook" / "server.py"
_RECONCILER_PATH = ROOT / "services" / "nt-webhook" / "reconciler.py"
_BACKFILL_PATH = ROOT / "scripts" / "backfill_nt_fills_from_csv.py"
_ADDON_PATH = ROOT / "services" / "nt-webhook" / "RalphFillsExporter.cs"

TOKEN = "test-token-for-2097"
os.environ["RALPH_NT_WEBHOOK_TOKEN"] = TOKEN
os.environ.pop("RALPH_NT_WEBHOOK_DB_POOL_MIN", None)
os.environ.pop("RALPH_NT_WEBHOOK_DB_POOL_MAX", None)


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


_server = _load("_t2097_nt_webhook_server", _SERVER_PATH)
_reconciler = _load("_t2097_nt_reconciler", _RECONCILER_PATH)
_backfill = _load("_t2097_backfill_nt_fills", _BACKFILL_PATH)


# ── fake DB (mirrors test_1696) ──────────────────────────────────────────────

class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self.last_sql = None

    def execute(self, sql, *_args, **_kwargs):
        self.last_sql = sql
        pool = self.conn.pool
        if sql is _server.SNAPSHOT_INSERT_SQL and pool.hold_telemetry is not None:
            pool.hold_telemetry.wait(timeout=10)

    def fetchone(self):
        if self.last_sql in (
            _server.LEGACY_FORMAT_PHYSICAL_MATCH_SQL,
            _server.NATIVE_FORMAT_PHYSICAL_MATCH_SQL,
        ):
            return None
        return (1,)

    def fetchall(self):
        # order_finality_columns(): report the #1660 schema as applied.
        return [("native_reason",), ("decision_fingerprint",)]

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
        pass

    def rollback(self):
        pass

    def close(self):
        self.closed = 1


class FakePool:
    def __init__(self, maxconn=64):
        self.maxconn = maxconn
        self.hold_telemetry = None
        self._lock = threading.Lock()
        self.in_use = 0

    def getconn(self):
        with self._lock:
            if self.in_use >= self.maxconn:
                raise PoolError("connection pool exhausted")
            self.in_use += 1
            return FakeConn(self)

    def putconn(self, conn, close=False):
        with self._lock:
            self.in_use -= 1


def _start(pool, *, max_handlers, execution_reserved, read_timeout, accept_wait):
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
    return server, thread


def _stop(server, thread):
    server.shutdown()
    server.server_close()
    thread.join(timeout=3)


def _post(port, path, payload, timeout=10):
    conn = HTTPConnection("127.0.0.1", port, timeout=timeout)
    body = json.dumps(payload).encode()
    try:
        conn.request(
            "POST",
            path,
            body=body,
            headers={
                "Authorization": f"Bearer {TOKEN}",
                "Content-Type": "application/json",
                "Content-Length": str(len(body)),
            },
        )
        resp = conn.getresponse()
        raw = resp.read()
    except (BrokenPipeError, ConnectionResetError):
        return 0, {"status": "connection_error"}
    finally:
        conn.close()
    return resp.status, json.loads(raw.decode() or "{}")


def _wait_until(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


FILL = {
    "execution_id": "acct_1_20261007133302522",
    "order_id": "1",
    "account": "acct",
    "instrument": "MYM DEC26",
    "side": "Short",
    "price": 51397.0,
    "quantity": 1,
    "timestamp": "2026-10-07T13:33:02.5221401Z",
}
ORDER = {
    "order_id": "decb418f872c4d4dadaab20ef19d3b70",
    "account": "acct",
    "instrument": "MYM DEC26",
    "order_state": "Filled",
    "quantity": 1,
    "timestamp": "2026-10-07T13:33:02.172084Z",
}
SNAPSHOT = {
    "account": "SimRalph-1",
    "cash_value": 100000.0,
    "net_liquidation": 100000.0,
    "observed_at": "2026-10-07T13:33:41.000Z",
}


# ── 1. webhook accept-time admission ─────────────────────────────────────────

def test_warm_db_pool_is_the_default():
    """psycopg2 closes every connection above minconn on putconn, so minconn=1
    made each concurrent request open a fresh scram-authenticated connection.
    That per-request connect is what made 16 handlers saturate."""
    assert _server.DB_POOL_MIN == _server.DB_POOL_MAX == _server.MAX_HANDLERS


def test_listen_backlog_absorbs_a_full_snapshot_burst():
    server, thread = _start(
        FakePool(), max_handlers=4, execution_reserved=2, read_timeout=1, accept_wait=1
    )
    try:
        assert server.request_queue_size >= 256
    finally:
        _stop(server, thread)


def test_fill_waits_for_a_slot_instead_of_being_shed_at_accept():
    """All handlers busy with NON-critical work (two telemetry inserts held in the
    DB + two idle pre-routing sockets). The old accept-time gate answered the
    fill 503 path=? handler_capacity immediately; it must now be admitted once a
    slot frees and be stored."""
    pool = FakePool()
    pool.hold_telemetry = threading.Event()
    server, thread = _start(
        pool, max_handlers=4, execution_reserved=2, read_timeout=0.5, accept_wait=3.0
    )
    idle, snap_threads, snap_results = [], [], []
    try:
        for _ in range(2):
            t = threading.Thread(
                target=lambda: snap_results.append(
                    _post(server.server_port, "/account_snapshot", SNAPSHOT)
                ),
                daemon=True,
            )
            t.start()
            snap_threads.append(t)
        assert _wait_until(lambda: server.admission.telemetry == 2)
        for _ in range(2):
            idle.append(socket.create_connection(("127.0.0.1", server.server_port)))
        assert _wait_until(lambda: server.admission.total == 4)

        status, body = _post(server.server_port, "/fills", FILL)
        assert status == 200, body
        assert body["status"] == "stored"
        assert server.admission.peak_total <= 4
    finally:
        pool.hold_telemetry.set()
        for sock in idle:
            sock.close()
        for t in snap_threads:
            t.join(timeout=5)
        _stop(server, thread)


def test_snapshot_burst_never_sheds_fills_or_order_updates():
    """Replay the :41 burst: 120 concurrent /account_snapshot POSTs while the
    telemetry lane is pinned, with fills and order updates interleaved. Every
    critical POST must be durably stored; telemetry may be shed (503
    telemetry_capacity) but never via the path-blind accept-time gate."""
    pool = FakePool()
    pool.hold_telemetry = threading.Event()
    server, thread = _start(
        pool, max_handlers=6, execution_reserved=3, read_timeout=2.0, accept_wait=5.0
    )
    results = {"snapshot": [], "fills": [], "order_update": []}
    lock = threading.Lock()

    def fire(kind, path, payload):
        outcome = _post(server.server_port, path, payload)
        with lock:
            results[kind].append(outcome)

    threads = []
    try:
        for i in range(120):
            threads.append(threading.Thread(
                target=fire, args=("snapshot", "/account_snapshot", dict(SNAPSHOT, account=f"S{i}")),
                daemon=True,
            ))
            if i % 20 == 10:
                threads.append(threading.Thread(
                    target=fire, args=("fills", "/fills", dict(FILL, execution_id=f"acct_1_{i}")),
                    daemon=True,
                ))
                threads.append(threading.Thread(
                    target=fire, args=("order_update", "/order_update", dict(ORDER, order_id=f"o{i}")),
                    daemon=True,
                ))
        for t in threads:
            t.start()
        # Let the burst pile up against the pinned telemetry lane, then release.
        time.sleep(0.5)
        pool.hold_telemetry.set()
        for t in threads:
            t.join(timeout=15)

        assert len(results["fills"]) == 6
        assert len(results["order_update"]) == 6
        for status, body in results["fills"] + results["order_update"]:
            assert status == 200, body
            assert body["status"] == "stored"
        for status, body in results["snapshot"]:
            assert status in (200, 503), body
            if status == 503:
                assert body["reason"] == "telemetry_capacity"
        assert server.admission.peak_total <= 6
        assert server.admission.peak_telemetry <= 3
        assert server.admission.accept_shed == 0
    finally:
        pool.hold_telemetry.set()
        for t in threads:
            t.join(timeout=1)
        _stop(server, thread)


def test_accept_wait_is_bounded_and_still_sheds_when_truly_stuck():
    server, thread = _start(
        FakePool(), max_handlers=1, execution_reserved=0, read_timeout=3.0, accept_wait=0.3
    )
    idle = socket.create_connection(("127.0.0.1", server.server_port))
    try:
        assert _wait_until(lambda: server.admission.total == 1)
        started = time.monotonic()
        status, body = _post(server.server_port, "/fills", FILL)
        elapsed = time.monotonic() - started
        assert status in (0, 503)
        if status == 503:
            assert body == {"status": "backlogged", "reason": "handler_capacity"}
        assert 0.25 <= elapsed < 2.5
        assert server.admission.accept_shed == 1
    finally:
        idle.close()
        _stop(server, thread)


def test_accept_wait_env_rejects_negative(monkeypatch):
    monkeypatch.setenv("RALPH_NT_WEBHOOK_ACCEPT_WAIT_SEC", "-1")
    with pytest.raises(SystemExit):
        _server._non_negative_float("RALPH_NT_WEBHOOK_ACCEPT_WAIT_SEC", 3.0)
    monkeypatch.setenv("RALPH_NT_WEBHOOK_ACCEPT_WAIT_SEC", "0")
    assert _server._non_negative_float("RALPH_NT_WEBHOOK_ACCEPT_WAIT_SEC", 3.0) == 0.0


# ── 2. reconciler fill-gap backstop ──────────────────────────────────────────

NOW = datetime(2026, 10, 7, 14, 0, 0, tzinfo=timezone.utc)


def _gap(i, account="SimRalph-67", order_id=None):
    return {
        "id": 93869 + i,
        "account": account,
        "instrument": "MYM DEC26",
        "order_id": order_id or f"decb418f872c4d4dadaab20ef19d3b7{i}",
        "order_name": "",
        "order_action": "BuyToCover",
        "filled_quantity": 1,
        "executed_quantity": 0,
        "nt_time": datetime(2026, 10, 7, 13, 33, 2, 172084, tzinfo=timezone.utc),
        "received_at": datetime(2026, 10, 7, 13, 33, 2, 400000, tzinfo=timezone.utc),
    }


class GapCursor:
    def __init__(self, rows):
        self.rows = rows
        self.executed = []

    def execute(self, sql, params=None):
        self.executed.append((sql, params))

    def fetchall(self):
        return list(self.rows)


def test_gap_query_is_bounded_by_grace_and_lookback():
    cur = GapCursor([_gap(0)])
    rows = _reconciler.find_fill_webhook_gaps(cur, now=NOW)
    assert rows == [_gap(0)]
    sql, params = cur.executed[0]
    assert sql is _reconciler.FILL_WEBHOOK_GAP_SQL
    assert params["now"] == NOW
    assert params["grace_seconds"] == _reconciler.FILL_GAP_GRACE_SECONDS == 60
    assert params["lookback_hours"] == _reconciler.FILL_GAP_LOOKBACK_HOURS == 48


def test_each_gap_pages_once_through_notify_with_dedup():
    calls = []

    def fake_notify(alert_type, subject_id, severity, message, **kwargs):
        calls.append((alert_type, subject_id, severity, message, kwargs))
        return True

    sent = _reconciler.alert_fill_webhook_gaps(
        [_gap(0), _gap(1, account="TDFYSL50820595056", order_id="557417782191")],
        notify_fn=fake_notify,
        now=NOW,
    )
    assert sent == 2
    assert [c[1] for c in calls] == [
        "SimRalph-67:decb418f872c4d4dadaab20ef19d3b70",
        "TDFYSL50820595056:557417782191",
    ]
    for alert_type, _subject, severity, message, kwargs in calls:
        assert alert_type == "nt_fill_webhook_gap"
        assert severity == "WARNING"  # INFO/DIGEST never reach a phone (#1310)
        # One page per orphan: the dedup window outlives the lookback, so the
        # same Filled event can never re-page while the query can still see it.
        assert kwargs["dedup_minutes"] > _reconciler.FILL_GAP_LOOKBACK_HOURS * 60
        assert kwargs["source"] == "services/nt-webhook/reconciler.py"
        assert "backfill_nt_fills_from_csv.py" in message


def test_gap_storm_collapses_to_one_critical_summary():
    calls = []

    def fake_notify(alert_type, subject_id, severity, message, **kwargs):
        calls.append((alert_type, subject_id, severity, kwargs))
        return True

    gaps = [_gap(i, order_id=f"o{i}") for i in range(_reconciler.FILL_GAP_INDIVIDUAL_MAX + 1)]
    _reconciler.alert_fill_webhook_gaps(gaps, notify_fn=fake_notify, now=NOW)
    assert len(calls) == 1
    alert_type, subject, severity, kwargs = calls[0]
    assert alert_type == "nt_fill_webhook_gap_storm"
    assert severity == "CRITICAL"
    assert kwargs["dedup_minutes"] == 60


def test_no_gaps_no_page():
    calls = []
    assert _reconciler.alert_fill_webhook_gaps([], notify_fn=lambda *a, **k: calls.append(a), now=NOW) == 0
    assert calls == []


def test_gap_backstop_failure_is_isolated(monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("db down")

    monkeypatch.setattr(_reconciler.psycopg2, "connect", boom)
    _reconciler.reconcile_fill_webhook_gaps()  # must not raise


# ── 3. backfill payload parity with RalphFillsExporter.cs ────────────────────

CSV_TEXT = (
    "﻿2026-10-07T12:45:10.1869383Z,SimRalph-Test,MCL NOV26,Long,1,90.17,"
    "54adfd898cb54c34bf0805578263d33f,nt:13:SimRalph-Test:0748cac46f4e471aa9a4bde4d0520820\n"
    "2026-10-07T13:33:02.5221401Z,SimRalph-67,MYM DEC26,Short,1,51397,"
    "decb418f872c4d4dadaab20ef19d3b70,nt:11:SimRalph-67:0a97c569090349118a2ce7fa29a7e62c\n"
    "2026-10-01T17:46:47.9960000Z,TDFYSL50820595056,MNQ DEC26,Short,1,30875.5,"
    "557417782191,nt:17:TDFYSL50820595056:557417782191_1\n"
    "2026-10-05T19:59:24.9087889Z,SimRalph-60,ZF DEC26,Long,1,103.4296875,,"
    "SimRalph-60__20261005195924908\n"
)


def _addon_fill_payload_keys():
    source = _ADDON_PATH.read_text()
    start = source.index('["execution_id"]  = executionId')
    block = source[start: source.index("});", start)]
    return re.findall(r'\["([a-z_]+)"\]\s*=', block)


def test_payload_keys_match_the_addon_exactly_and_in_order():
    fills = _backfill.parse_csv_text(CSV_TEXT)
    payload = _backfill.build_fill_payload(fills[1])
    assert list(payload) == _addon_fill_payload_keys()


def test_native_payload_is_byte_compatible_with_server_validation():
    fills = _backfill.parse_csv_text(CSV_TEXT)
    payload = _backfill.build_fill_payload(fills[1])
    assert payload == {
        "execution_id": "nt:11:SimRalph-67:0a97c569090349118a2ce7fa29a7e62c",
        "legacy_execution_id": "SimRalph-67_decb418f872c4d4dadaab20ef19d3b70_20261007133302522",
        "order_id": "decb418f872c4d4dadaab20ef19d3b70",
        "account": "SimRalph-67",
        "instrument": "MYM DEC26",
        "side": "Short",
        "price": 51397.0,
        "quantity": 1,
        "timestamp": "2026-10-07T13:33:02.5221401Z",
        "is_pre_session": True,
    }
    # The webhook's own identity validation must accept it and route it to the
    # plain unique-execution_id insert (no physical guard).
    assert _server._native_execution_id(payload) is True
    sql, _params, guarded = _server.fill_insert_plan(payload)
    assert sql is _server.INSERT_SQL and guarded is False
    assert json.dumps(payload["price"]) == "51397.0"  # Newtonsoft double form


def test_pre_session_flag_and_numeric_native_ids():
    fills = _backfill.parse_csv_text(CSV_TEXT)
    test_fill = _backfill.build_fill_payload(fills[0])
    assert test_fill["is_pre_session"] is True
    tradeify = _backfill.build_fill_payload(fills[2])
    assert tradeify["is_pre_session"] is False
    assert tradeify["legacy_execution_id"] == "TDFYSL50820595056_557417782191_20261001174647996"
    assert _server._native_execution_id(tradeify) is True
    assert fills[2].native_id == "557417782191_1"


def test_legacy_row_keeps_its_composite_id():
    fills = _backfill.parse_csv_text(CSV_TEXT)
    payload = _backfill.build_fill_payload(fills[3])
    assert payload["execution_id"] == payload["legacy_execution_id"] == "SimRalph-60__20261005195924908"
    assert fills[3].native_id is None
    assert payload["price"] == 103.4296875


def test_select_by_unique_native_prefix_and_by_order_id():
    fills = _backfill.parse_csv_text(CSV_TEXT)
    picked = _backfill.select_fills(fills, native_ids=["0a97c569"], order_ids=["557417782191"])
    assert [f.account for f in picked] == ["SimRalph-67", "TDFYSL50820595056"]
    with pytest.raises(_backfill.SelectionError):
        _backfill.select_fills(fills, native_ids=["ffffffff"])
    with pytest.raises(_backfill.SelectionError):
        _backfill.select_fills(fills, native_ids=[""])


def test_legacy_id_mismatch_is_refused():
    bad = CSV_TEXT.splitlines()[3].replace("SimRalph-60__20261005195924908", "SimRalph-60__20261005195924999")
    with pytest.raises(ValueError):
        _backfill.build_fill_payload(_backfill.parse_csv_text(bad)[0])


def test_dry_run_never_posts(monkeypatch, tmp_path, capsys):
    csv_path = tmp_path / "RalphFills-20261007.csv"
    csv_path.write_text(CSV_TEXT, encoding="utf-8")
    monkeypatch.setattr(_backfill, "post_fill", lambda *a, **k: pytest.fail("dry-run posted"))
    monkeypatch.setattr(_backfill, "find_existing", lambda *a, **k: [])
    rc = _backfill.main(["--csv", str(csv_path), "--native-id", "0a97c569", "--no-db-check"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "DRY-RUN" in out and "0a97c569090349118a2ce7fa29a7e62c" in out


def test_apply_refuses_without_db_check(tmp_path):
    csv_path = tmp_path / "RalphFills-20261007.csv"
    csv_path.write_text(CSV_TEXT, encoding="utf-8")
    with pytest.raises(SystemExit):
        _backfill.main(["--csv", str(csv_path), "--native-id", "0a97c569", "--apply", "--no-db-check"])


def test_apply_skips_rows_already_present(monkeypatch, tmp_path, capsys):
    csv_path = tmp_path / "RalphFills-20261007.csv"
    csv_path.write_text(CSV_TEXT, encoding="utf-8")
    posted = []
    monkeypatch.setattr(_backfill, "post_fill", lambda url, token, payload, timeout=10: posted.append(payload) or (200, {"status": "stored", "id": 1}))
    monkeypatch.setattr(_backfill, "load_token", lambda: "t")
    existing = {"0a97c569090349118a2ce7fa29a7e62c": [(50645, "0a97c569090349118a2ce7fa29a7e62c", "matched_position_backfill")]}
    monkeypatch.setattr(_backfill, "find_existing", lambda dsn, fill: (existing.get(fill.native_id, []), []))
    rc = _backfill.main([
        "--csv", str(csv_path), "--native-id", "0a97c569", "--order-id", "557417782191", "--apply",
    ])
    assert rc == 0
    assert [p["account"] for p in posted] == ["TDFYSL50820595056"]
    assert "SKIP already present" in capsys.readouterr().out


# ── Sol review (blocking): ambiguity must not be resolved silently ───────────

NEAR = [(77001, "nt:11:SimRalph-67:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", 51396.0, "2026-10-07T13:33:02.3Z")]


def test_decide_identity_wins_and_physical_only_is_ambiguous():
    fill = _backfill.parse_csv_text(CSV_TEXT)[1]
    key = "0a97c569090349118a2ce7fa29a7e62c"
    assert _backfill.decide(fill, [(1, key, None)], NEAR) == "present"
    assert _backfill.decide(fill, [], NEAR) == "ambiguous"
    assert _backfill.decide(fill, [], NEAR, accept_ambiguous=[key]) == "post"
    assert _backfill.decide(fill, [], NEAR, treat_as_present=[key]) == "present"
    # Override keys are exact full ids, never prefixes.
    assert _backfill.decide(fill, [], NEAR, accept_ambiguous=["0a97c569"]) == "ambiguous"
    assert _backfill.decide(fill, [], []) == "post"


def _run_ambiguous(monkeypatch, tmp_path, extra):
    csv_path = tmp_path / "RalphFills-20261007.csv"
    csv_path.write_text(CSV_TEXT, encoding="utf-8")
    posted = []
    monkeypatch.setattr(_backfill, "post_fill", lambda url, token, payload, timeout=10: posted.append(payload) or (200, {"status": "stored", "id": 9}))
    monkeypatch.setattr(_backfill, "load_token", lambda: "t")
    monkeypatch.setattr(_backfill, "find_existing", lambda dsn, fill: ([], NEAR))
    rc = _backfill.main(["--csv", str(csv_path), "--native-id", "0a97c569", "--apply", *extra])
    return rc, posted


def test_distinct_partial_fill_is_not_silently_skipped(monkeypatch, tmp_path, capsys):
    rc, posted = _run_ambiguous(monkeypatch, tmp_path, [])
    assert rc == 3 and posted == []
    out = capsys.readouterr().out
    assert "AMBIGUOUS" in out and "SKIP" not in out
    assert "--accept-ambiguous 0a97c569090349118a2ce7fa29a7e62c" in out


def test_accept_ambiguous_posts_and_treat_as_present_skips(monkeypatch, tmp_path):
    rc, posted = _run_ambiguous(monkeypatch, tmp_path, ["--accept-ambiguous", "0a97c569090349118a2ce7fa29a7e62c"])
    assert rc == 0 and [p["execution_id"] for p in posted] == ["nt:11:SimRalph-67:0a97c569090349118a2ce7fa29a7e62c"]
    rc, posted = _run_ambiguous(monkeypatch, tmp_path, ["--treat-as-present", "0a97c569090349118a2ce7fa29a7e62c"])
    assert rc == 0 and posted == []


def test_identity_sql_is_account_scoped_and_exact():
    sql = _backfill.EXACT_IDENTITY_SQL
    assert "LIKE" not in sql.upper()
    assert "account = %(account)s" in sql
    assert "raw_json->>'execution_id' = %(execution_id)s" in sql


def test_gap_sql_validates_side_and_exclusive_replay_attribution():
    sql = _reconciler.FILL_WEBHOOK_GAP_SQL
    assert "x.side = CASE o.order_action WHEN 'Buy' THEN 'Long'" in sql
    assert "WHEN 'SellShort' THEN 'Short'" in sql
    assert "o2.id <> o.id" in sql and "NOT EXISTS" in sql


# ── 4. addon retry contract (static; the deploy is a human NT recompile) ─────

def test_addon_exports_native_rejection_text_without_risking_the_event_thread():
    """#2100: OnAccountOrder must ship e.Comment (NT log "Native error") as `native_reason`."""
    source = _ADDON_PATH.read_text()
    handler = source[source.index("private void OnAccountOrder"):]
    handler = handler[: handler.index("// ── Account-item update handler")]
    assert "e.Comment" in handler and "e.NativeError" not in handler and "e.Error.ToString()" in handler
    assert 'fields["native_reason"] = nativeError' in handler
    assert 'fields["error_code"] = errorCode' in handler
    # Key is omitted when blank so it never shadows a later normalizer key.
    assert "if (!string.IsNullOrWhiteSpace(nativeError))" in handler
    # The read sits in its own guard inside the handler-wide catch.
    assert "ORDER_NATIVE_ERROR_READ_FAILED" in handler
    assert "ORDER_HANDLER_FAILED" in handler


def test_addon_retries_critical_posts_and_bumps_version():
    source = _ADDON_PATH.read_text()
    # Superseded by #2100 (native_reason export); the retry contract below still holds.
    assert 'ADDON_VERSION   = "v2026-10-08-issue2100-native-reason"' in source
    retryable = source[source.index("private static bool IsRetryableStatus"):]
    retryable = retryable[: retryable.index("}") + 1]
    for token in ("408", "429", "500", "599"):
        assert token in retryable
    for method in ("PostFillAsync", "PostOrderEventAsync"):
        body = source[source.index(f"private async Task {method}"):]
        body = body[: body.index("\n        }\n")]
        assert "PostCriticalWithRetryAsync" in body, method
    helper = source[source.index("private async Task<int> PostCriticalWithRetryAsync"):]
    assert "Task.Delay" in helper and "Thread.Sleep" not in helper.split("// ── Order-event")[0]
