"""#2022 — model stop-floor detections are operator-visible, never auto-enforced.

These tests exercise the daily job branch with a fake DB rather than testing a
helper in isolation. A sub-floor winner may be live, bench, or hold an open
position; the model floor must not change any of those seats automatically.
"""
import asyncio
import logging
import os
import sys
from types import ModuleType

import pytest

_HERE = os.path.dirname(__file__)
_ENGINE = os.path.abspath(os.path.join(_HERE, ".."))
if _ENGINE not in sys.path:
    sys.path.insert(0, _ENGINE)

from src.jobs import winner_reeval as wr  # noqa: E402


class _Row:
    def __init__(self, row_id):
        self.id = row_id


class _Result:
    def __init__(self, *, rows=()):
        self._rows = list(rows)

    def fetchall(self):
        return self._rows


class _FakeDB:
    """Minimal daily-job DB with write-path tripwires."""

    def __init__(
        self, winner_ids, enabled_seat_ids=(), open_position_seat_ids=(),
        fail_enabled_seat_lookup=False,
    ):
        self.winner_ids = list(winner_ids)
        self.enabled_seat_ids = (
            {winner_id: list(seat_ids) for winner_id, seat_ids in enabled_seat_ids.items()}
            if isinstance(enabled_seat_ids, dict)
            else list(enabled_seat_ids)
        )
        self.open_position_seat_ids = set(open_position_seat_ids)
        self.fail_enabled_seat_lookup = fail_enabled_seat_lookup
        self.auto_disable_calls = []
        self.demote_calls = []
        self.strategy_mutation_statements = []
        self.enabled_seat_lookups = 0
        self.live_position_queries = 0

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, stmt, params=None):
        sql = str(stmt)
        normalized = sql.upper()
        if "DEMOTE_LIVE_STRATEGY(" in normalized:
            self.demote_calls.append((sql, params))
        if (
            "UPDATE LIVE_STRATEGIES" in normalized
            or "UPDATE WINNERS" in normalized
            or " SET IS_ENABLED" in normalized
            or " SET ROLE" in normalized
        ):
            self.strategy_mutation_statements.append((sql, params))
        if "FROM LIVE_POSITIONS" in normalized:
            self.live_position_queries += 1
            return _Result(rows=[(sid,) for sid in self.open_position_seat_ids])
        if "SELECT DISTINCT W.ID" in normalized:
            return _Result(rows=[_Row(wid) for wid in self.winner_ids])
        if "SELECT ID FROM LIVE_STRATEGIES" in normalized:
            self.enabled_seat_lookups += 1
            if self.fail_enabled_seat_lookup:
                raise RuntimeError("simulated enabled-seat lookup failure")
            seat_ids = (
                self.enabled_seat_ids.get(params["wid"], [])
                if isinstance(self.enabled_seat_ids, dict)
                else self.enabled_seat_ids
            )
            return _Result(rows=[(sid,) for sid in seat_ids])
        return _Result()


class _FailedSelectContext:
    """Context that models PostgreSQL's failed-transaction exit behavior."""

    def __init__(self, state):
        self.state = state
        self.transaction_failed = False

    def __enter__(self):
        return self

    def __exit__(self, *args):
        if self.transaction_failed:
            raise RuntimeError("commit failed: transaction is aborted")
        return False

    def execute(self, stmt, params=None):
        sql = str(stmt).upper()
        if "SELECT DISTINCT W.ID" in sql:
            return _Result(rows=[_Row(wid) for wid in self.state["winner_ids"]])
        if "SELECT ID FROM LIVE_STRATEGIES" in sql:
            winner_id = params["wid"]
            self.state["lookups"].append(winner_id)
            if self.transaction_failed:
                raise RuntimeError("current transaction is aborted")
            if winner_id == self.state["failed_winner"]:
                self.transaction_failed = True
                raise RuntimeError("simulated enabled-seat SELECT failure")
            return _Result(rows=[(sid,) for sid in self.state["seat_ids"][winner_id]])
        return _Result()


class _FailedSelectDBFactory:
    """Returns a fresh context per ``_get_db`` call, as production does."""

    def __init__(self, winner_ids, failed_winner, seat_ids):
        self.state = {
            "winner_ids": list(winner_ids),
            "failed_winner": failed_winner,
            "seat_ids": seat_ids,
            "lookups": [],
        }

    def __call__(self):
        return _FailedSelectContext(self.state)


class _Settings:
    ralph_degradation_auto_disable = False


def _install_feedback_stub(monkeypatch):
    feedback = ModuleType("src.jobs.live_feedback")
    feedback.apply_live_feedback = lambda: {"applied": 0, "skipped_unmapped": 0}
    monkeypatch.setitem(sys.modules, "src.jobs.live_feedback", feedback)


def _result(*, sl_floor_violation, floor=None):
    return {
        "sl_floor_violation": sl_floor_violation,
        "sl_floor_min": floor,
        "was_degraded_before": False,
        "degradation": {"is_degraded": False, "reasons": []},
        "hard_degradation": {"is_hard": False, "reasons": []},
    }


def test_daily_subfloor_winner_is_alerted_without_any_strategy_mutation(monkeypatch, caplog):
    """Live and bench seats remain untouched for a discretionary model floor."""
    db = _FakeDB(["winner-subfloor"], enabled_seat_ids=("live-7", "bench-8"))
    monkeypatch.setattr(wr, "_get_db", lambda: db)

    async def fake_reeval(winner_id, settings=None):
        assert winner_id == "winner-subfloor"
        return _result(sl_floor_violation=True, floor=12)

    monkeypatch.setattr(wr, "reeval_winner", fake_reeval)
    monkeypatch.setattr(
        wr,
        "_auto_disable_winner",
        lambda *args, **kwargs: db.auto_disable_calls.append((args, kwargs)),
    )
    _install_feedback_stub(monkeypatch)
    alerts = []
    monkeypatch.setattr(wr, "send_telegram", lambda message, no_telegram: alerts.append(message))

    with caplog.at_level(logging.WARNING, logger=wr.__name__):
        summary = asyncio.run(wr.run_daily_reeval(settings=_Settings(), no_telegram=False))

    assert db.auto_disable_calls == []
    assert db.demote_calls == []
    assert db.strategy_mutation_statements == []
    assert summary["sl_floor_disabled_seats"] == 0
    assert summary["sl_floor_enabled_seat_ids"] == ["live-7", "bench-8"]
    assert len(alerts) == 1
    assert "MODEL STOP-FLOOR VIOLATION" in alerts[0]
    assert "winner=winner-subfloor" in alerts[0]
    assert "instrument_sl_floor=12 ticks" in alerts[0]
    assert "enabled_seats=live-7, bench-8" in alerts[0]
    assert "winner_reeval_model_stop_floor_violation" in caplog.text


def test_daily_subfloor_violators_share_one_bounded_aggregate_alert(monkeypatch):
    db = _FakeDB(
        ["winner-one", "winner-two", "winner-three"],
        enabled_seat_ids={
            "winner-one": ("seat-1",),
            "winner-two": ("seat-2",),
            "winner-three": ("seat-3",),
        },
    )
    monkeypatch.setattr(wr, "_get_db", lambda: db)
    monkeypatch.setattr(wr, "STOP_FLOOR_ALERT_SAMPLE_CAP", 2)
    floors = {"winner-one": 8, "winner-two": 11, "winner-three": 14}

    async def fake_reeval(winner_id, settings=None):
        return _result(sl_floor_violation=True, floor=floors[winner_id])

    monkeypatch.setattr(wr, "reeval_winner", fake_reeval)
    _install_feedback_stub(monkeypatch)
    alerts = []
    monkeypatch.setattr(wr, "send_telegram", lambda message, no_telegram: alerts.append(message))

    summary = asyncio.run(wr.run_daily_reeval(settings=_Settings(), no_telegram=False))

    assert len(alerts) == 1
    assert "total_violators=3" in alerts[0]
    assert "winner=winner-one; instrument_sl_floor=8 ticks; enabled_seats=seat-1" in alerts[0]
    assert "winner=winner-two; instrument_sl_floor=11 ticks; enabled_seats=seat-2" in alerts[0]
    assert "winner=winner-three" not in alerts[0]
    assert "1 additional violator(s) omitted" in alerts[0]
    assert summary["sl_floor_violator_ids"] == [
        "winner-one", "winner-two", "winner-three",
    ]
    assert summary["sl_floor_enabled_seat_ids"] == ["seat-1", "seat-2", "seat-3"]
    assert db.demote_calls == []
    assert db.strategy_mutation_statements == []


def test_daily_subfloor_alert_survives_enabled_seat_lookup_failure(monkeypatch, caplog):
    db = _FakeDB(["winner-lookup-failure"], fail_enabled_seat_lookup=True)
    monkeypatch.setattr(wr, "_get_db", lambda: db)

    async def fake_reeval(*args, **kwargs):
        return _result(sl_floor_violation=True, floor=10)

    monkeypatch.setattr(wr, "reeval_winner", fake_reeval)
    monkeypatch.setattr(
        wr,
        "_auto_disable_winner",
        lambda *args, **kwargs: db.auto_disable_calls.append((args, kwargs)),
    )
    _install_feedback_stub(monkeypatch)
    alerts = []
    monkeypatch.setattr(wr, "send_telegram", lambda message, no_telegram: alerts.append(message))

    with caplog.at_level(logging.ERROR, logger=wr.__name__):
        asyncio.run(wr.run_daily_reeval(settings=_Settings(), no_telegram=False))

    assert db.auto_disable_calls == []
    assert db.demote_calls == []
    assert db.strategy_mutation_statements == []
    assert len(alerts) == 1
    assert "enabled_seats=unavailable (lookup failed)" in alerts[0]
    assert "winner_reeval_sl_floor_seat_lookup_failed" in caplog.text


def test_daily_subfloor_lookup_failure_isolated_from_later_alerts_and_transitions(monkeypatch):
    """A failed SELECT/commit cannot poison later observations or alerts."""
    db_factory = _FailedSelectDBFactory(
        ["winner-first", "winner-second"],
        failed_winner="winner-first",
        seat_ids={"winner-second": ("seat-second",)},
    )
    monkeypatch.setattr(wr, "_get_db", db_factory)

    async def fake_reeval(winner_id, settings=None):
        result = _result(sl_floor_violation=True, floor=10)
        if winner_id == "winner-second":
            result["degradation"] = {
                "is_degraded": True,
                "reasons": ["independent degradation"],
            }
        return result

    monkeypatch.setattr(wr, "reeval_winner", fake_reeval)
    _install_feedback_stub(monkeypatch)
    alerts = []
    monkeypatch.setattr(wr, "send_telegram", lambda message, no_telegram: alerts.append(message))

    summary = asyncio.run(wr.run_daily_reeval(settings=_Settings(), no_telegram=False))

    assert db_factory.state["lookups"] == ["winner-first", "winner-second"]
    assert summary["sl_floor_enabled_seat_ids"] == ["seat-second"]
    assert len(alerts) == 2
    assert (
        "winner=winner-first; instrument_sl_floor=10 ticks; "
        "enabled_seats=unavailable (lookup failed)"
    ) in alerts[0]
    assert (
        "winner=winner-second; instrument_sl_floor=10 ticks; enabled_seats=seat-second"
    ) in alerts[0]
    assert summary["transitions"] == 1
    assert "Ralph degradation flag SET" in alerts[1]
    assert "winner=winner-second" in alerts[1]


def test_daily_subfloor_open_position_seat_is_only_alerted(monkeypatch):
    """The stop-floor branch must not invoke the open-position demotion path."""
    db = _FakeDB(
        ["winner-open"],
        enabled_seat_ids=("seat-open-position",),
        open_position_seat_ids=("seat-open-position",),
    )
    monkeypatch.setattr(wr, "_get_db", lambda: db)

    async def fake_reeval(*args, **kwargs):
        return _result(sl_floor_violation=True, floor=9)

    monkeypatch.setattr(wr, "reeval_winner", fake_reeval)
    monkeypatch.setattr(
        wr,
        "_auto_disable_winner",
        lambda *args, **kwargs: db.auto_disable_calls.append((args, kwargs)),
    )
    _install_feedback_stub(monkeypatch)
    alerts = []
    monkeypatch.setattr(wr, "send_telegram", lambda message, no_telegram: alerts.append(message))

    asyncio.run(wr.run_daily_reeval(settings=_Settings(), no_telegram=False))

    assert db.auto_disable_calls == []
    assert db.demote_calls == []
    assert db.strategy_mutation_statements == []
    assert db.live_position_queries == 0
    assert len(alerts) == 1
    assert "enabled_seats=seat-open-position" in alerts[0]


def test_daily_without_subfloor_winner_emits_no_stop_floor_alert(monkeypatch):
    db = _FakeDB(["winner-compliant"])
    monkeypatch.setattr(wr, "_get_db", lambda: db)

    async def fake_reeval(*args, **kwargs):
        return _result(sl_floor_violation=False)

    monkeypatch.setattr(wr, "reeval_winner", fake_reeval)
    _install_feedback_stub(monkeypatch)
    alerts = []
    monkeypatch.setattr(wr, "send_telegram", lambda message, no_telegram: alerts.append(message))

    summary = asyncio.run(wr.run_daily_reeval(settings=_Settings(), no_telegram=False))

    assert summary["sl_floor_violators"] == 0
    assert db.enabled_seat_lookups == 0
    assert db.demote_calls == []
    assert db.strategy_mutation_statements == []
    assert alerts == []


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
