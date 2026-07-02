"""
Issue #838 [H12] — live -> discovery feedback into the bandit.

Two surfaces proven here:

  1. Bandit primitives (pure, no DB): a live-failure verdict shifts the arm's
     posterior toward failure (Beta mass up, mean down); a bad/missing signal is
     a graceful no-op that can never NaN or fabricate an arm.

  2. The jobs/live_feedback.apply_live_feedback flow (mocked DB): a degradation
     verdict actually flows into a bandit_weights UPDATE with the right key and
     +penalty; an already-applied verdict is idempotent (no second penalty); an
     unmappable verdict and an absent ledger table degrade gracefully.
"""

import math
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from sqlalchemy.exc import ProgrammingError

from src.learning.bandit import BanditArm, ThompsonSampler


# ---------------------------------------------------------------------------
# 1. Bandit primitives — posterior direction + defensive guards
# ---------------------------------------------------------------------------

def _mean(arm: BanditArm) -> float:
    return arm.alpha / (arm.alpha + arm.beta)


def test_penalize_shifts_posterior_toward_failure():
    arm = BanditArm("mr", "MCL", 1, alpha=8.0, beta=1.0)  # inflated by backtest passes
    mean_before = _mean(arm)
    beta_before = arm.beta

    applied = arm.penalize(5.0)

    assert applied is True
    assert arm.beta == beta_before + 5.0        # failure mass added
    assert arm.alpha == 8.0                       # success mass untouched
    assert arm.total_trials == 1
    assert _mean(arm) < mean_before               # posterior moved toward failure


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -1.0, 0.0])
def test_penalize_rejects_bad_signal_without_corruption(bad):
    arm = BanditArm("mr", "MCL", 1, alpha=3.0, beta=2.0)

    applied = arm.penalize(bad)

    assert applied is False
    assert arm.alpha == 3.0
    assert arm.beta == 2.0                         # unchanged — no NaN, no drift
    assert arm.total_trials == 0
    assert math.isfinite(arm.beta)


def test_apply_live_failure_only_touches_existing_arm():
    ts = ThompsonSampler()
    arm = ts.get_or_create_arm("trend_mtf", "ES", 2)
    arm.alpha, arm.beta = 6.0, 1.0

    assert ts.apply_live_failure("trend_mtf", "ES", 2, 5.0) is True
    assert ts.arms[("trend_mtf", "ES", 2)].beta == 6.0

    # Unknown arm: graceful no-op, and crucially NO arm fabricated.
    assert ts.apply_live_failure("ghost", "XYZ", 9, 5.0) is False
    assert ("ghost", "XYZ", 9) not in ts.arms


# ---------------------------------------------------------------------------
# 2. Job flow — mocked DB
# ---------------------------------------------------------------------------

class _FakeResult:
    def __init__(self, rows=None, fetchone_val="__unset__", rowcount=0):
        self._rows = rows or []
        self._fetchone_val = fetchone_val
        self.rowcount = rowcount

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._fetchone_val


class _FakeSession:
    """Dispatches on the SQL text; records every execute for assertions."""

    def __init__(self, candidates, ledger_returns, bandit_rowcounts,
                 raise_on_candidates=None):
        self.candidates = candidates
        self._ledger = iter(ledger_returns)
        self._rowcounts = iter(bandit_rowcounts)
        self._raise_on_candidates = raise_on_candidates
        self.executed = []

    def execute(self, sql, params=None):
        s = str(sql)
        self.executed.append((s, params))
        if "FROM winner_performance" in s:
            if self._raise_on_candidates:
                raise self._raise_on_candidates
            return _FakeResult(rows=self.candidates)
        if "INSERT INTO bandit_live_feedback" in s:
            return _FakeResult(fetchone_val=next(self._ledger))
        if "UPDATE bandit_weights" in s:
            return _FakeResult(rowcount=next(self._rowcounts))
        if "UPDATE bandit_live_feedback" in s:
            return _FakeResult()
        raise AssertionError(f"unexpected SQL: {s[:60]}")

    def commit(self):
        pass

    def rollback(self):
        pass


def _patch_get_db(monkeypatch, session):
    @contextmanager
    def fake_get_db():
        yield session

    monkeypatch.setattr("src.jobs.live_feedback.get_db", fake_get_db)


def _candidate(regime_id=1, mode="eval", st="mr", inst="MCL"):
    return SimpleNamespace(
        winner_id="11111111-1111-1111-1111-111111111111",
        eval_date="2026-07-01",
        degradation_reason="sharpe collapsed",
        strategy_type_id=st,
        instrument_id=inst,
        winner_mode=mode,
        regime_id=regime_id,
    )


def _settings(pen=5.0):
    return SimpleNamespace(ralph_live_failure_beta_penalty=pen)


def test_degradation_verdict_flows_into_bandit_update(monkeypatch):
    from src.jobs import live_feedback

    session = _FakeSession(
        candidates=[_candidate()],
        ledger_returns=[(101,)],   # ledger slot reserved
        bandit_rowcounts=[1],      # existing arm updated
    )
    _patch_get_db(monkeypatch, session)

    summary = live_feedback.apply_live_feedback(settings=_settings(5.0))

    assert summary["applied"] == 1
    assert summary["skipped_unmapped"] == 0
    assert summary["errors"] == 0

    # The live signal actually hit bandit_weights: +penalty on the correct arm key.
    updates = [(s, p) for (s, p) in session.executed if "UPDATE bandit_weights" in s]
    assert len(updates) == 1
    _, params = updates[0]
    assert params["pen"] == 5.0
    assert params["st"] == "mr"
    assert params["inst"] == "MCL"
    assert params["reg"] == 1
    assert params["mode"] == "eval"


def test_idempotent_when_verdict_already_applied(monkeypatch):
    from src.jobs import live_feedback

    session = _FakeSession(
        candidates=[_candidate()],
        ledger_returns=[None],     # ON CONFLICT DO NOTHING -> already applied
        bandit_rowcounts=[],       # must NOT reach the bandit update
    )
    _patch_get_db(monkeypatch, session)

    summary = live_feedback.apply_live_feedback(settings=_settings(5.0))

    assert summary["applied"] == 0
    assert summary["skipped_dup"] == 1
    assert not any("UPDATE bandit_weights" in s for (s, _) in session.executed)


def test_unmappable_verdict_recorded_not_applied(monkeypatch):
    from src.jobs import live_feedback

    session = _FakeSession(
        candidates=[_candidate(regime_id=None)],  # cannot map to an arm
        ledger_returns=[(102,)],
        bandit_rowcounts=[],                        # bandit update must not run
    )
    _patch_get_db(monkeypatch, session)

    summary = live_feedback.apply_live_feedback(settings=_settings(5.0))

    assert summary["applied"] == 0
    assert summary["skipped_unmapped"] == 1
    assert not any("UPDATE bandit_weights" in s for (s, _) in session.executed)
    # verdict still recorded with penalty 0 so it is never reprocessed
    ins = [p for (s, p) in session.executed if "INSERT INTO bandit_live_feedback" in s]
    assert ins and ins[0]["pen"] == 0.0


def test_absent_arm_row_is_graceful(monkeypatch):
    from src.jobs import live_feedback

    session = _FakeSession(
        candidates=[_candidate()],
        ledger_returns=[(103,)],
        bandit_rowcounts=[0],   # no matching bandit_weights row
    )
    _patch_get_db(monkeypatch, session)

    summary = live_feedback.apply_live_feedback(settings=_settings(5.0))

    assert summary["applied"] == 0
    assert summary["skipped_unmapped"] == 1
    assert summary["errors"] == 0


def test_missing_ledger_table_degrades_gracefully(monkeypatch):
    from src.jobs import live_feedback

    err = ProgrammingError("stmt", {}, Exception("relation bandit_live_feedback does not exist"))
    session = _FakeSession(
        candidates=[],
        ledger_returns=[],
        bandit_rowcounts=[],
        raise_on_candidates=err,
    )
    _patch_get_db(monkeypatch, session)

    summary = live_feedback.apply_live_feedback(settings=_settings(5.0))

    assert summary["applied"] == 0
    assert "error" in summary


@pytest.mark.parametrize("bad", [float("nan"), -1.0, 0.0, None])
def test_invalid_penalty_aborts_before_any_write(monkeypatch, bad):
    from src.jobs import live_feedback

    session = _FakeSession(candidates=[_candidate()], ledger_returns=[], bandit_rowcounts=[])
    _patch_get_db(monkeypatch, session)

    summary = live_feedback.apply_live_feedback(settings=_settings(bad))

    assert summary["applied"] == 0
    assert "error" in summary
    assert session.executed == []   # never touched the DB


def test_no_candidates_is_clean_noop(monkeypatch):
    from src.jobs import live_feedback

    session = _FakeSession(candidates=[], ledger_returns=[], bandit_rowcounts=[])
    _patch_get_db(monkeypatch, session)

    summary = live_feedback.apply_live_feedback(settings=_settings(5.0))

    assert summary["candidates"] == 0
    assert summary["applied"] == 0
    assert summary["errors"] == 0
