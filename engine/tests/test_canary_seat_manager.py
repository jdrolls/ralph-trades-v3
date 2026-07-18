"""Transactional safety tests for scripts/canary_seat_manager.py."""

from __future__ import annotations

import importlib.util
from contextlib import contextmanager
from pathlib import Path

import pytest


SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "canary_seat_manager.py"
SPEC = importlib.util.spec_from_file_location("canary_seat_manager_for_test", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
manager = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(manager)


class _Result:
    def __init__(self, *, one=None, many=None):
        self._one = one
        self._many = list(many or [])

    def mappings(self):
        return self

    def one_or_none(self):
        return self._one

    def all(self):
        return self._many


class _DB:
    def __init__(self, *, role="bench", revision="stable", open_position=False):
        self.seat = {
            "id": 1097,
            "role": role,
            "executor_revision": revision,
            "has_open_position": open_position,
        }
        self.update_sql = []
        self.events = []

    def execute(self, statement, params=None):
        sql = " ".join(str(statement).split())
        params = params or {}
        if "FOR UPDATE OF ls" in sql:
            if params.get("live_strategy_id") != self.seat["id"]:
                return _Result(one=None)
            return _Result(one=dict(self.seat))
        if sql.startswith("UPDATE live_strategies"):
            self.update_sql.append(sql)
            assert params["live_strategy_id"] == self.seat["id"]
            assert params["current_revision"] == self.seat["executor_revision"]
            assert self.seat["role"] in ("bench", "test")
            assert not self.seat["has_open_position"]
            self.seat["executor_revision"] = params["target_revision"]
            return _Result(one={
                "id": self.seat["id"],
                "role": self.seat["role"],
                "executor_revision": self.seat["executor_revision"],
            })
        if sql.startswith("INSERT INTO executor_canary_events"):
            self.events.append(dict(params))
            return _Result()
        raise AssertionError(f"unexpected SQL: {sql}")


def _install_db(monkeypatch, db):
    @contextmanager
    def fake_get_db():
        yield db

    monkeypatch.setattr(manager, "get_db", fake_get_db)


def test_designate_is_row_scoped_guarded_and_receipted(monkeypatch) -> None:
    db = _DB()
    _install_db(monkeypatch, db)

    plan = manager.change_seat(
        action="designate",
        live_strategy_id=1097,
        dry_run=False,
        updated_by="pytest",
    )

    assert plan["allowed"] is True
    assert plan["would_change"] is True
    assert db.seat["executor_revision"] == "canary"
    assert len(db.update_sql) == 1
    update = db.update_sql[0]
    assert "WHERE id = :live_strategy_id" in update
    assert "role <> 'live'" in update
    assert "role IN ('bench', 'test')" in update
    assert "NOT EXISTS" in update
    assert len(db.events) == 1
    assert db.events[0]["executor_revision"] == "canary"
    assert plan["event_hash"].startswith("sha256:")


@pytest.mark.parametrize("action", ["designate", "undesignate"])
def test_live_role_is_always_refused(monkeypatch, action: str) -> None:
    db = _DB(role="live", revision="stable")
    _install_db(monkeypatch, db)

    with pytest.raises(manager.SafetyRefusal, match="role='live'"):
        manager.change_seat(
            action=action,
            live_strategy_id=1097,
            dry_run=False,
            updated_by="pytest",
        )

    assert db.update_sql == []
    assert db.events == []


@pytest.mark.parametrize("action,revision", [("designate", "stable"), ("undesignate", "canary")])
def test_open_position_guard_refuses_both_directions(
    monkeypatch, action: str, revision: str
) -> None:
    db = _DB(revision=revision, open_position=True)
    _install_db(monkeypatch, db)

    with pytest.raises(manager.SafetyRefusal, match="open live_positions"):
        manager.change_seat(
            action=action,
            live_strategy_id=1097,
            dry_run=False,
            updated_by="pytest",
        )

    assert db.update_sql == []
    assert db.events == []


def test_dry_run_and_repeated_designation_are_write_free(monkeypatch) -> None:
    db = _DB(revision="stable")
    _install_db(monkeypatch, db)
    plan = manager.change_seat(
        action="designate",
        live_strategy_id=1097,
        dry_run=True,
        updated_by="pytest",
    )
    assert plan["would_change"] is True
    assert db.update_sql == []
    assert db.events == []

    db.seat["executor_revision"] = "canary"
    repeated = manager.change_seat(
        action="designate",
        live_strategy_id=1097,
        dry_run=False,
        updated_by="pytest",
    )
    assert repeated["would_change"] is False
    assert db.update_sql == []
    assert db.events == []


def test_undesignate_returns_to_stable_with_one_receipt(monkeypatch) -> None:
    db = _DB(revision="canary")
    _install_db(monkeypatch, db)

    plan = manager.change_seat(
        action="undesignate",
        live_strategy_id=1097,
        dry_run=False,
        updated_by="pytest",
    )

    assert plan["target_revision"] == "stable"
    assert db.seat["executor_revision"] == "stable"
    assert len(db.update_sql) == 1
    assert len(db.events) == 1
    assert db.events[0]["phase"] == "stable"
