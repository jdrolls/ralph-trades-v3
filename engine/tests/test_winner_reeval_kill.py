"""#836 / H10 — winner_reeval degradation kill-switch unit tests.

Covers the DECISION + orphan-safe DB routing of the auto-kill with a fake DB —
NO backtest compute, NO real database. Proves:

  * flag OFF (default) => the kill path is a total no-op (should_hard_kill False).
  * armed + hard + persistent => the live seat is disabled via demote_live_strategy.
  * armed + hard + OPEN POSITION => the seat is DEFERRED, never orphaned (#83).
  * check_hard_degradation is severe + evidence-gated (won't fire on noise).
"""
import os
import sys

import pytest

_HERE = os.path.dirname(__file__)
_ENGINE = os.path.abspath(os.path.join(_HERE, ".."))
if _ENGINE not in sys.path:
    sys.path.insert(0, _ENGINE)

from src.monitoring.degradation import (  # noqa: E402
    check_hard_degradation,
    HardDegradationResult,
    HardDegradationThresholds,
)
from src.jobs import winner_reeval as wr  # noqa: E402


# ----------------------------- fakes ---------------------------------------

class FakeResult:
    def __init__(self, rows=None, one=None):
        self._rows = rows or []
        self._one = one

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._one


class FakeDB:
    """Routes execute() by SQL substring. Records demote calls."""

    def __init__(self, *, seats=(1,), demote_returns="demoted"):
        # demote_returns: 'demoted' | 'deferred' | 'raise'
        self.seats = list(seats)
        self.demote_returns = demote_returns
        self.demote_calls = []
        self.commits = 0
        self.rollbacks = 0

    def execute(self, stmt, params=None):
        s = str(stmt)
        if "FROM live_strategies" in s and "role = 'live'" in s:
            return FakeResult(rows=[(sid,) for sid in self.seats])
        if "demote_live_strategy(" in s:
            self.demote_calls.append(params)
            if self.demote_returns == "raise":
                raise RuntimeError("simulated demote write failure")
            if self.demote_returns == "deferred":
                return FakeResult(
                    one=(params["id"], False, "deferred: 1 open position(s) — demote skipped")
                )
            return FakeResult(one=(params["id"], True, "demoted to quarantined"))
        return FakeResult()

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


class Settings:
    def __init__(self, *, armed, require_persistence=True):
        self.ralph_degradation_auto_disable = armed
        self.ralph_hard_degradation_require_persistence = require_persistence


# --------------------------- should_hard_kill ------------------------------

def _hard(is_hard=True):
    return HardDegradationResult(is_hard=is_hard, reasons=["HARD: test"], metrics={})


def test_flag_off_is_a_total_noop():
    # Default posture: flag OFF => never kill, regardless of severity/persistence.
    s = Settings(armed=False)
    assert wr.should_hard_kill(_hard(True), True, s) is False
    assert wr.should_hard_kill(_hard(True), False, s) is False


def test_armed_but_not_hard_does_not_kill():
    s = Settings(armed=True)
    assert wr.should_hard_kill(_hard(False), True, s) is False


def test_armed_hard_but_first_eval_defers_when_persistence_required():
    # was_degraded_before=False => single anomalous re-backtest must not kill.
    s = Settings(armed=True, require_persistence=True)
    assert wr.should_hard_kill(_hard(True), False, s) is False


def test_armed_hard_and_persistent_kills():
    s = Settings(armed=True, require_persistence=True)
    assert wr.should_hard_kill(_hard(True), True, s) is True


def test_persistence_optional_kills_on_first_when_disabled():
    s = Settings(armed=True, require_persistence=False)
    assert wr.should_hard_kill(_hard(True), False, s) is True


# --------------------------- _auto_disable_winner --------------------------

def test_armed_kill_disables_live_seat():
    db = FakeDB(seats=(11,), demote_returns="demoted")
    out = wr._auto_disable_winner(db, "w-1", "hard degradation: test")
    assert out["disabled"] == [11]
    assert out["deferred"] == []
    assert out["errors"] == []
    # It routed through the shared orphan-safe primitive with the right target.
    assert len(db.demote_calls) == 1
    assert db.demote_calls[0]["ts"] == "quarantined"
    assert db.demote_calls[0]["actor"] == "winner_reeval"


def test_open_position_is_deferred_not_orphaned():
    # #83: demote_live_strategy returns demoted=FALSE for an open position.
    # The seat must NOT be reported disabled — it is deferred and surfaced.
    db = FakeDB(seats=(22,), demote_returns="deferred")
    out = wr._auto_disable_winner(db, "w-2", "hard degradation: test")
    assert out["disabled"] == [], "a seat with an open position must NOT be disabled"
    assert len(out["deferred"]) == 1
    assert out["deferred"][0][0] == 22
    assert "open position" in out["deferred"][0][1]


def test_demote_write_failure_is_captured_not_swallowed():
    db = FakeDB(seats=(33,), demote_returns="raise")
    out = wr._auto_disable_winner(db, "w-3", "hard degradation: test")
    assert out["disabled"] == []
    assert len(out["errors"]) == 1
    assert out["errors"][0][0] == 33
    assert db.rollbacks == 1


def test_no_live_seats_is_clean_noop():
    db = FakeDB(seats=(), demote_returns="demoted")
    out = wr._auto_disable_winner(db, "w-4", "hard degradation: test")
    # #1325 widened the contract with `kept` (money seats deliberately left running)
    # and `assignment_blocked`. With no seats at all, both stay empty/None.
    assert out == {
        "winner_id": "w-4",
        "disabled": [],
        "deferred": [],
        "errors": [],
        "kept": [],
        "assignment_blocked": None,
    }
    assert db.demote_calls == []


# --------------------------- check_hard_degradation ------------------------

def test_thin_sample_is_never_hard():
    # Evidence floor: fewer than min_trades => never a kill, even if profit is 0.
    orig = {"net_profit": 1000, "sharpe_ratio": 2.0, "apex_score": 80}
    curr = {"net_profit": 0, "sharpe_ratio": -1.0, "apex_score": 0, "total_trades": 3}
    res = check_hard_degradation(orig, curr, HardDegradationThresholds(min_trades=20))
    assert res.is_hard is False
    assert res.metrics["evidence_ok"] is False


def test_profit_collapse_is_hard():
    orig = {"net_profit": 1000, "sharpe_ratio": 2.0, "apex_score": 80}
    curr = {"net_profit": 100, "sharpe_ratio": 1.5, "apex_score": 75, "total_trades": 40}
    res = check_hard_degradation(orig, curr)
    assert res.is_hard is True
    assert any("net profit" in r for r in res.reasons)


def test_negative_sharpe_is_hard():
    orig = {"net_profit": 1000, "sharpe_ratio": 2.0, "apex_score": 80}
    curr = {"net_profit": 900, "sharpe_ratio": -0.2, "apex_score": 78, "total_trades": 40}
    res = check_hard_degradation(orig, curr)
    assert res.is_hard is True
    assert any("Sharpe" in r for r in res.reasons)


def test_mild_degradation_is_not_hard():
    # A seat that is soft-degraded (would set the observe flag) but not broken.
    orig = {"net_profit": 1000, "sharpe_ratio": 2.0, "apex_score": 80}
    curr = {"net_profit": 600, "sharpe_ratio": 1.2, "apex_score": 70, "total_trades": 40}
    res = check_hard_degradation(orig, curr)
    assert res.is_hard is False


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
