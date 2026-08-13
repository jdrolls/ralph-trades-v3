"""Pins the account-keyed snapshot/reconciliation lock for issue #1580."""
from __future__ import annotations

import importlib.util
import inspect
import os
import sys
from pathlib import Path

import pytest

pytest.importorskip("psycopg2")

_SERVER_PATH = (
    Path(__file__).resolve().parents[2]
    / "services"
    / "nt-webhook"
    / "server.py"
)

os.environ.setdefault("RALPH_NT_WEBHOOK_TOKEN", "test-token-for-import")
_spec = importlib.util.spec_from_file_location("_t1580_nt_webhook_server", _SERVER_PATH)
_server = importlib.util.module_from_spec(_spec)
sys.modules["_t1580_nt_webhook_server"] = _server
_spec.loader.exec_module(_server)


def test_snapshot_writer_takes_account_keyed_transaction_lock_before_insert():
    assert "pg_advisory_xact_lock" in _server.SNAPSHOT_LOCK_SQL
    source = inspect.getsource(_server.Handler._handle_account_snapshot)
    lock_pos = source.index("SNAPSHOT_LOCK_SQL")
    insert_pos = source.index("SNAPSHOT_INSERT_SQL")
    assert lock_pos < insert_pos
    assert 'payload["account"]' in source
