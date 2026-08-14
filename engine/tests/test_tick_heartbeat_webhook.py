"""Tests for issue #571 Ask #2 — /tick_heartbeat webhook endpoint contract.

server.py is a stdlib BaseHTTPRequestHandler (no existing unit tests). We pin the
contract that ISC-2 asserts — the required-field set, the routing hook, the
insert target — so a reword can't silently drop `last_tick_utc` (whose absence
would let a NULL-clock heartbeat store) or unroute the endpoint. Loaded by file
path with the token env set (server.py sys.exits at import without it).
psycopg2 is imported at module top, so importorskip when it is absent.
"""
from __future__ import annotations

import importlib.util
import os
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
_spec = importlib.util.spec_from_file_location("_t571_nt_webhook_server", _SERVER_PATH)
_server = importlib.util.module_from_spec(_spec)
sys.modules["_t571_nt_webhook_server"] = _server
_spec.loader.exec_module(_server)


def test_required_fields_pin():
    # instrument + last_tick_utc are load-bearing: last_tick_utc is the liveness
    # clock; without it the executor detector has nothing to compare.
    assert _server.HEARTBEAT_REQUIRED_FIELDS == ("instrument", "last_tick_utc")


def test_insert_targets_nt_tick_heartbeats():
    sql = _server.HEARTBEAT_INSERT_SQL
    assert "nt_tick_heartbeats" in sql
    for col in ("instrument", "last_tick_utc", "tick_count", "source", "provider", "raw_json"):
        assert col in sql


def test_insert_sql_includes_provider_column():
    # Issue #1590 ISC-18: the INSERT must carry the provider column so
    # heartbeat evidence identifies the data source (IBKR, Rithmic, etc.).
    sql = _server.HEARTBEAT_INSERT_SQL
    assert "provider" in sql


def test_handler_extracts_provider():
    # Issue #1590 ISC-18: the handler must extract the provider field from
    # the payload (optional — backward compat with older addon versions).
    import inspect
    src = inspect.getsource(_server.Handler._handle_tick_heartbeat)
    assert "provider" in src


def test_handler_routes_tick_heartbeat():
    # The POST router must dispatch /tick_heartbeat and the handler method exists.
    assert hasattr(_server.Handler, "_handle_tick_heartbeat")
    import inspect
    src = inspect.getsource(_server.Handler.do_POST)
    assert "/tick_heartbeat" in src
    assert "_handle_tick_heartbeat" in src
