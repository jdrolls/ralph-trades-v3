"""Manual orphan clear must reset every incident-scoped orphan alert key (#1011)."""
from __future__ import annotations

from types import SimpleNamespace

from src.live import clear_orphan


class _Savepoint:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_clear_in_db_acknowledges_orphan_alert_keys(monkeypatch):
    executed: list[tuple[str, dict]] = []

    class _DB:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, stmt, params=None):
            executed.append((str(stmt), dict(params or {})))
            return SimpleNamespace(rowcount=1)

        def begin_nested(self):
            return _Savepoint()

    monkeypatch.setattr(clear_orphan, "get_db", lambda: _DB())

    assert clear_orphan.clear_in_db(341) == (1, 1)

    deletes = [(stmt, params) for stmt, params in executed if "DELETE FROM alert_dedup" in stmt]
    assert len(deletes) == 1
    stmt, params = deletes[0]
    assert "orphan_quarantine" in stmt
    assert "orphan_recovery_exhausted" in stmt
    assert params == {"id": "341", "prefix": "341:%"}


def test_clear_in_db_preserves_the_manual_clear_when_dedup_is_unavailable(monkeypatch):
    class _DB:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, stmt, params=None):
            if "DELETE FROM alert_dedup" in str(stmt):
                raise OSError("alert_dedup table unavailable")
            return SimpleNamespace(rowcount=1)

        def begin_nested(self):
            return _Savepoint()

    monkeypatch.setattr(clear_orphan, "get_db", lambda: _DB())

    assert clear_orphan.clear_in_db(341) == (1, 1)
