"""Sync-helper coverage for `engine/src/live/_alert_dedup.py` (#1846).

The heartbeat resolve path gains a cooldown mode: `acknowledge_sync` with
``cooldown_minutes`` UPSERTS the dedup row (``ack_at`` set) instead of
DELETE-ing it, `list_open_subjects_sync` only reports unacked rows, and
`record_fire_sync` clears ``ack_at`` so a real re-fire reopens the incident.
Together these suppress ALARM/RESOLVED flap around a staleness threshold
(#1846) while keeping genuine recurrences loud.

The module under test is imported from its file path (it lives under
``engine/src/live`` and the helpers lazily import ``sqlalchemy.text`` and
``src.database.connection.get_db`` inside their bodies). Each test stubs
exactly those two lazy-import targets via ``sys.modules`` (monkeypatched,
per the pattern in ``test_alert_dedup.py`` — never permanently rewritten)
with a fake db whose ``execute`` captures ``(statement, params)``.
"""

from __future__ import annotations

import importlib.util
import sys
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest


_MODULE_PATH = Path(__file__).resolve().parents[1] / "src" / "live" / "_alert_dedup.py"
_SPEC = importlib.util.spec_from_file_location("alert_dedup_under_test", _MODULE_PATH)
assert _SPEC is not None and _SPEC.loader is not None
dedup = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = dedup
_SPEC.loader.exec_module(dedup)


class _CapturingDb:
    """Fake db session: records every (statement, params) pair."""

    def __init__(self) -> None:
        self.statements: list[object] = []
        self.params: list[dict[str, object]] = []
        self.rows: list[object] = []

    def execute(self, statement: object, params: dict[str, object] | None = None) -> object:
        self.statements.append(statement)
        self.params.append(params or {})
        return list(self.rows)


@pytest.fixture()
def captured_db(monkeypatch: pytest.MonkeyPatch) -> _CapturingDb:
    """Stub the two lazy-import targets and yield the capturing fake db."""
    db = _CapturingDb()

    sqlalchemy_stub = ModuleType("sqlalchemy")
    sqlalchemy_stub.text = lambda sql: sql  # identity — raw SQL string
    exc_stub = ModuleType("sqlalchemy.exc")

    class _SQLAlchemyError(Exception):
        """Stand-in for sqlalchemy.exc.SQLAlchemyError."""

    exc_stub.SQLAlchemyError = _SQLAlchemyError
    sqlalchemy_stub.exc = exc_stub

    @contextmanager
    def _fake_get_db():
        yield db

    connection_stub = SimpleNamespace(get_db=_fake_get_db)

    monkeypatch.setitem(sys.modules, "sqlalchemy", sqlalchemy_stub)
    monkeypatch.setitem(sys.modules, "src.database.connection", connection_stub)
    return db


def test_acknowledge_sync_default_deletes_row(captured_db: _CapturingDb) -> None:
    """Backward compat: no cooldown_minutes → DELETE, exactly as before.

    DELETE-ack callers (scripts/dark_follower_liveness.py) must keep current
    behavior; the follower heartbeat now uses cooldown_minutes (#1868).
    """
    dedup.acknowledge_sync("acct-liveness", "APEX-1")

    assert len(captured_db.statements) == 1
    sql = str(captured_db.statements[0])
    assert "DELETE FROM alert_dedup" in sql
    assert "ack_at" not in sql
    assert captured_db.params[0] == {"alert_type": "acct-liveness", "subject_id": "APEX-1"}


def test_acknowledge_sync_cooldown_upserts_instead_of_delete(
    captured_db: _CapturingDb,
) -> None:
    """#1846: cooldown_minutes → INSERT .. ON CONFLICT .. ack_at = NOW().

    The acked row survives with ``ack_at`` set (and ``last_fired`` bumped),
    so a flap around the stale boundary is suppressed for the cooldown and
    only then pages again as a reminder.
    """
    dedup.acknowledge_sync("acct-liveness", "APEX-1", cooldown_minutes=240)

    assert len(captured_db.statements) == 1
    sql = str(captured_db.statements[0])
    assert "INSERT INTO alert_dedup" in sql
    assert "ON CONFLICT (alert_type, subject_id)" in sql
    assert "ack_at = NOW()" in sql
    assert "DELETE" not in sql
    assert captured_db.params[0] == {"alert_type": "acct-liveness", "subject_id": "APEX-1"}


def test_list_open_subjects_excludes_acked_rows(captured_db: _CapturingDb) -> None:
    """#1846: a cooldown-acked row is a closed incident, not an open one —
    the open-subject scan must filter ``ack_at IS NULL`` (matching the
    convention in daily_digest.py / critical_alert_promoter.py).
    """
    captured_db.rows = [("APEX-1",), ("APEX-2",)]

    subjects = dedup.list_open_subjects_sync("acct-liveness")

    assert subjects == ["APEX-1", "APEX-2"]
    sql = str(captured_db.statements[0])
    assert "ack_at IS NULL" in sql
    assert captured_db.params[0] == {"alert_type": "acct-liveness"}


def test_record_fire_reopens_acked_incident(captured_db: _CapturingDb) -> None:
    """#1846: a re-fire must clear ``ack_at`` so the incident reopens and a
    later resolve stays possible."""
    dedup.record_fire_sync("acct-liveness", "APEX-1")

    assert len(captured_db.statements) == 1
    sql = str(captured_db.statements[0])
    assert "INSERT INTO alert_dedup" in sql
    assert "ON CONFLICT (alert_type, subject_id) DO UPDATE SET last_fired = NOW(), ack_at = NULL" in sql
    assert captured_db.params[0] == {"alert_type": "acct-liveness", "subject_id": "APEX-1"}
