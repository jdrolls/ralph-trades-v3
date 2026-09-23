"""Issue #1354 — /fills must not admit the same physical fill twice.

RalphFillsExporter composites `execution_id` as `{account}_{orderId}_{ts}`. On a
broker RECONNECT, NT replays the session's executions with `ex.Order` detached,
so `orderId` degrades to `""` and the id becomes `ACCOUNT__<ts>` — a different
key for the same fill, which `nt_executions_execution_id_key` cannot collapse.
(Confirmed 2026-07-29: Bulenox-Rithmic reconnected at 20:54:54.726Z and six
13:3x MNQ fills were re-POSTed at 20:54:54 with an empty order_id.)

These tests pin the ROUTING seam (`fill_insert_plan`) — the pure decision about
which SQL and which parameters a payload takes. The SQL's *behavior* against a
real PostgreSQL (guard suppresses the replay, still admits a genuinely new fill,
migration deletes only twinned phantoms) is proven end-to-end by
scripts/__tests__/migrate_2026-07-30_1354_nt_execution_replay_phantoms.test.sh.

server.py is a stdlib BaseHTTPRequestHandler loaded by file path with the token
env set (it sys.exits at import without one); psycopg2 is imported at its top,
so importorskip when absent — same idiom as test_tick_heartbeat_webhook.py.
"""
from __future__ import annotations

import importlib.util
from decimal import Decimal
import os
import re
import sys
from pathlib import Path

import pytest

pytest.importorskip("psycopg2")

_SERVER_PATH = (
    Path(__file__).resolve().parents[2]
    / "services" / "nt-webhook" / "server.py"
)

if not _SERVER_PATH.exists():
    pytest.skip("services/nt-webhook/server.py not present", allow_module_level=True)

os.environ.setdefault("RALPH_NT_WEBHOOK_TOKEN", "test-token-for-import")
_spec = importlib.util.spec_from_file_location("_t1354_nt_webhook_server", _SERVER_PATH)
_server = importlib.util.module_from_spec(_spec)
sys.modules["_t1354_nt_webhook_server"] = _server
_spec.loader.exec_module(_server)


# The exact 2026-07-29 pair from the issue: id=25699 (live) and id=26615 (replay).
_LIVE = {
    "execution_id": "BX-M103090050562_2596113207_20260729133519076",
    "order_id": "2596113207",
    "account": "BX-M103090050562",
    "instrument": "MNQ SEP26",
    "side": "Long",
    "price": 27973.0,
    "quantity": 1,
    "timestamp": "2026-07-29T13:35:19.0760000Z",
    "is_pre_session": True,
}
_REPLAY = dict(_LIVE, execution_id="BX-M103090050562__20260729133519076", order_id="")


def test_replay_payload_takes_the_identity_guard():
    sql, params, guarded = _server.fill_insert_plan(_REPLAY)
    assert guarded is True
    assert sql is _server.FILL_IDENTITY_INSERT_SQL
    # 9 insert columns + the 6-column physical fill identity in the WHERE NOT EXISTS.
    assert len(params) == 15


def test_live_payload_keeps_the_unguarded_insert():
    # Legacy payloads preserve the original 9-parameter INSERT_SQL shape.
    sql, params, guarded = _server.fill_insert_plan(_LIVE)
    assert guarded is False
    assert sql is _server.INSERT_SQL
    assert len(params) == 9


def test_identity_params_match_the_guard_where_clause_order():
    """The 6 trailing params must line up with the WHERE NOT EXISTS columns.

    A silent reorder here would compare price against quantity and let every
    replay through — the guard would still "work" (no error, rows inserted) while
    doing nothing, which is exactly the failure a static presence check misses.
    """
    _, params, _ = _server.fill_insert_plan(_REPLAY)
    assert params[-6:] == (
        _REPLAY["account"],
        _REPLAY["instrument"],
        _REPLAY["side"],
        _REPLAY["quantity"],
        _REPLAY["price"],
        _REPLAY["timestamp"],
    )
    where = _server.FILL_IDENTITY_INSERT_SQL.split("WHERE NOT EXISTS", 1)[1]
    order = re.findall(r"(?:WHERE|AND)\s+(\w+)\s*=\s*%s", where)
    assert order == ["account", "instrument", "side", "quantity", "price", "nt_time"]


def test_guard_casts_price_and_time_exactly():
    # `numeric = double precision` would compare through a float and could miss a
    # match (e.g. SI's 62.785000000000004), silently re-admitting the phantom.
    sql = _server.FILL_IDENTITY_INSERT_SQL
    assert "price      = %s::numeric" in sql
    assert "nt_time    = %s::timestamptz" in sql


def test_guard_targets_nt_executions_and_keeps_the_unique_key_fallback():
    sql = _server.FILL_IDENTITY_INSERT_SQL
    assert "INSERT INTO nt_executions" in sql
    assert "ON CONFLICT (execution_id) DO NOTHING" in sql
    assert "RETURNING id" in sql


@pytest.mark.parametrize("raw", ["", "   ", None])
def test_unresolvable_order_id_variants_are_all_guarded(raw):
    # The exporter sends "" when ex.Order is detached; whitespace-only or a
    # missing key are just as unresolvable and must not slip past as "populated".
    payload = dict(_REPLAY)
    if raw is None:
        payload.pop("order_id")
    else:
        payload["order_id"] = raw
    assert _server.fill_order_id(payload) == ""
    assert _server.fill_insert_plan(payload)[2] is True


def test_normalized_order_id_is_stored_not_the_raw_value():
    # Params carry the normalized order_id so a padded value can't produce a
    # third distinct execution_id shape for the same fill.
    _, params, _ = _server.fill_insert_plan(dict(_LIVE, order_id=" 2596113207 "))
    assert params[1] == "2596113207"


def test_handler_logs_loudly_on_the_guarded_path():
    import inspect
    src = inspect.getsource(_server.Handler._handle_fills)
    assert "fill_order_id_unresolved" in src
    assert "fill_replay_suppressed" in src
    assert "replay_suppressed" in src
    # WARNING or above — an INFO alert would be invisible in the money-path log
    # triage (gotchas #104-105).
    assert "log.warning" in src


def test_malformed_native_identity_and_alias_are_rejected():
    malformed = dict(_LIVE, execution_id="nt:not-a-length:spoofed")
    with pytest.raises(ValueError, match="malformed native execution identity"):
        _server.fill_insert_plan(malformed)

    missing_alias = dict(_LIVE, execution_id="nt:16:BX-M103090050562:execution-uuid")
    with pytest.raises(ValueError, match="malformed native execution identity"):
        _server.fill_insert_plan(missing_alias)

    spoofed_alias = dict(missing_alias, legacy_execution_id="spoofed-alias")
    with pytest.raises(ValueError, match="malformed native execution identity"):
        _server.fill_insert_plan(spoofed_alias)


def test_fill_lock_key_canonicalizes_equivalent_price_and_utc_timestamps():
    first = dict(_LIVE, price=1.0, timestamp="2026-09-22T10:00:00.1230000Z")
    equivalent = dict(_LIVE, price=Decimal("1.000"), timestamp="2026-09-22T12:00:00.123000+02:00")
    assert _server._fill_identity_lock_key(first) == _server._fill_identity_lock_key(equivalent)


def test_handler_returns_400_for_malformed_native_identity_before_database_access():
    class HandlerHarness:
        path = "/fills"
        payload = dict(_LIVE, execution_id="nt:fake:spoofed")
        response = None

        def _check_auth(self):
            return True

        def _read_json_body(self):
            return self.payload, True

        def _send(self, status, body):
            self.response = (status, body)

    harness = HandlerHarness()
    _server.Handler._handle_fills(harness)
    assert harness.response[0] == 400
    assert "malformed native" in harness.response[1]["error"]
