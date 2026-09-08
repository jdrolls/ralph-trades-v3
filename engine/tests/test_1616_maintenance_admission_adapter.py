from __future__ import annotations

import pytest

from src.live.maintenance_admission import (
    AUTHORITATIVE_HOST,
    AUTHORITATIVE_PRODUCER,
    EntryAdmission,
    EntryAdmissionGate,
    MaintenanceAdmissionDenied,
)


class Cursor:
    def __init__(self, value):
        self.value = value
        self.sql = None

    def __enter__(self): return self
    def __exit__(self, *_): return False
    def execute(self, sql, args): self.sql, self.args = sql, args
    def fetchone(self): return (self.value,)


class Connection:
    def __init__(self, value): self.value = value; self.commits = 0; self.rollbacks = 0; self.closed = 0
    def cursor(self):
        self.cursor_obj = Cursor(self.value)
        return self.cursor_obj
    def commit(self): self.commits += 1
    def rollback(self): self.rollbacks += 1
    def close(self): self.closed += 1


def test_acquire_uses_fixed_identity_and_denial_is_typed():
    conn = Connection(False)
    with pytest.raises(MaintenanceAdmissionDenied):
        EntryAdmissionGate(lambda: conn).acquire(
            account="Sim-1", canonical_contract="ES 09-26",
            requested_action="Buy", requested_quantity=1,
        )
    assert conn.commits == 1

    conn = Connection(True)
    admission = EntryAdmissionGate(lambda: conn).acquire(
        account="Sim-1", canonical_contract="ES 09-26",
        requested_action="Buy", requested_quantity=1,
    )
    assert admission.dispatch_id
    assert conn.cursor_obj.args[0] == AUTHORITATIVE_HOST
    assert conn.cursor_obj.args[1] == AUTHORITATIVE_PRODUCER


def test_unknown_completion_is_never_coerced_or_finished():
    conn = Connection("not-a-bool")
    gate = EntryAdmissionGate(lambda: conn)
    with pytest.raises(RuntimeError):
        gate.finish(EntryAdmission(AUTHORITATIVE_HOST, AUTHORITATIVE_PRODUCER, "d"), "confirmed")
    assert conn.rollbacks == 1
