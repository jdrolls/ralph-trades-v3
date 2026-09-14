"""#878 — winner_reeval comparable-data guard tests.

Guards the 100%-false-positive degradation class: ``reeval_winner`` compares a
CURRENT re-backtest (over whatever bars the box caches — ralph-live holds ~4 days,
#813) to the winner's FULL-HISTORY discovery original. On a thin-data box the
current absolute net profit is a fraction of the original purely as a data-window
artifact (profit_ratio≈0 for essentially every winner), so the observe flag would
fire ~44 false transition Telegrams and poison the discovery bandit via
apply_live_feedback.

These tests prove the guard:

  * ``run_reeval_backtest`` returns the current window's calendar-day span.
  * ``assess_window_comparability`` suppresses when the current window is materially
    shorter than the original (and passes through when comparable / longer).
  * ``reeval_winner`` NEUTRALIZES a would-be-degraded thin-window verdict: stored
    degradation_flag FALSE + an ``insufficient_comparable_data`` reason, hard verdict
    forced OFF — so no transition alert, no bandit feedback, no auto-kill.
  * a genuinely comparable window is a pass-through — real degradation still flags.
  * ``run_daily_reeval`` excludes suppressed winners from transitions/kill and counts
    them in the summary.
"""
import asyncio
import os
import sys
from types import ModuleType

# --- sibling-pollution immunity (graduated gotcha): a sibling test
# (test_bar_export_alert.py) replaces numpy/pandas/sqlalchemy in sys.modules with
# MagicMocks at import. Drop them (numpy BEFORE pandas — pandas reads
# numpy.__version__ at import) + their submodules and re-import the REAL packages
# so this file's work survives suite collection regardless of order. sqlalchemy is
# load-bearing here specifically: reeval_winner's fake-DB tests route by
# str(text(...)), and a MagicMock ``text`` yields an unroutable repr → the winner
# SELECT resolves to "not found". Also drop winner_reeval itself so it re-imports
# and re-binds the REAL sqlalchemy.text (it may have been cached under the mock by
# an earlier collected module).
for _m in ("numpy", "pandas", "sqlalchemy"):
    if _m in sys.modules and not isinstance(sys.modules[_m], ModuleType):
        for _k in [k for k in list(sys.modules) if k == _m or k.startswith(_m + ".")]:
            del sys.modules[_k]
for _wr in [k for k in list(sys.modules) if k == "src.jobs.winner_reeval"]:
    del sys.modules[_wr]

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
import pytest  # noqa: E402

_HERE = os.path.dirname(__file__)
_ENGINE = os.path.abspath(os.path.join(_HERE, ".."))
if _ENGINE not in sys.path:
    sys.path.insert(0, _ENGINE)

from datetime import date  # noqa: E402

from src.jobs import winner_reeval as wr  # noqa: E402
from src.utils.research_provenance import FILL_MODEL_VERSION  # noqa: E402


# ==========================================================================
# _window_days_from_index
# ==========================================================================

def test_window_days_inclusive_span():
    # 06-28 14:00 .. 07-02 14:00 => (delta).days = 4, inclusive span = 5.
    idx = pd.date_range("2026-06-28 14:00", "2026-07-02 14:00", freq="1min", tz="UTC")
    df = pd.DataFrame({"Close": np.arange(len(idx), dtype=float)}, index=idx)
    assert wr._window_days_from_index(df) == 5


def test_window_days_single_bar_is_one_day():
    idx = pd.date_range("2026-06-28 14:00", periods=1, freq="1min", tz="UTC")
    df = pd.DataFrame({"Close": [1.0]}, index=idx)
    assert wr._window_days_from_index(df) == 1


def test_window_days_empty_is_zero():
    df = pd.DataFrame({"Close": []}, index=pd.DatetimeIndex([]))
    assert wr._window_days_from_index(df) == 0


def test_window_days_non_datetime_index_is_zero():
    # A non-datetime (integer) index has no measurable calendar span => 0 (safe:
    # forces the comparability guard to treat the window as insufficient).
    df = pd.DataFrame({"Close": [1.0, 2.0, 3.0]}, index=[0, 1, 2])
    assert wr._window_days_from_index(df) == 0


# ==========================================================================
# assess_window_comparability
# ==========================================================================

def test_comparability_thin_current_is_insufficient():
    # The ralph-live case: 5-day current vs 366-day original @ ratio 0.9.
    insufficient, reason = wr.assess_window_comparability(5, 366, 0.9)
    assert insufficient is True
    assert reason.startswith(wr.INSUFFICIENT_COMPARABLE_PREFIX)
    assert "5d" in reason and "366d" in reason


def test_comparability_full_history_current_is_sufficient():
    # A discovery box re-backtests a window >= the original => pass-through.
    insufficient, reason = wr.assess_window_comparability(900, 366, 0.9)
    assert insufficient is False
    assert reason == ""


def test_comparability_exact_equal_window_is_sufficient():
    insufficient, _ = wr.assess_window_comparability(366, 366, 0.9)
    assert insufficient is False


def test_comparability_just_below_ratio_is_insufficient():
    # 0.9 * 366 = 329.4 -> 329 days is below the floor.
    assert wr.assess_window_comparability(329, 366, 0.9)[0] is True
    # 330 days clears it.
    assert wr.assess_window_comparability(330, 366, 0.9)[0] is False


def test_comparability_unknown_original_suppresses():
    # Cannot judge the window => suppress (the safe direction).
    insufficient, reason = wr.assess_window_comparability(500, 0, 0.9)
    assert insufficient is True
    assert wr.INSUFFICIENT_COMPARABLE_PREFIX in reason


def test_comparability_unmeasurable_current_suppresses():
    insufficient, reason = wr.assess_window_comparability(0, 366, 0.9)
    assert insufficient is True
    assert "unmeasurable" in reason


# ==========================================================================
# run_reeval_backtest returns data_days (real backtester path)
# ==========================================================================

class _FakeStrategy:
    required_timeframes = ["1m"]

    def __init__(self, entry_idx=5):
        self.entry_idx = entry_idx

    def generate_signals(self, data, params):
        df = data if not isinstance(data, dict) else data["1m"]
        n = len(df)
        sig = pd.DataFrame(
            {
                "entry_long": [False] * n,
                "entry_short": [False] * n,
                "exit_long": [False] * n,
                "exit_short": [False] * n,
            },
            index=df.index,
        )
        if n > self.entry_idx:
            sig.iloc[self.entry_idx, sig.columns.get_loc("entry_long")] = True
        return sig


class _NoTradeStrategy:
    required_timeframes = ["1m"]

    def generate_signals(self, data, params):
        df = data if not isinstance(data, dict) else data["1m"]
        return pd.DataFrame(
            {
                "entry_long": [False] * len(df),
                "entry_short": [False] * len(df),
                "exit_long": [False] * len(df),
                "exit_short": [False] * len(df),
            },
            index=df.index,
        )


class _FakeLoader:
    def __init__(self, frame):
        self._frame = frame

    def get_data(self, instrument_id, timeframe="1m", resample=False):
        return self._frame

    def get_multi_timeframe_data(self, instrument_id, timeframes=None, resample=False):
        return {"1m": self._frame}


def _climbing_1m_frame(start="2026-06-28 14:00", bars=120):
    idx = pd.date_range(start, periods=bars, freq="1min", tz="UTC")
    base = 70.0 + np.arange(bars) * 0.02
    return pd.DataFrame(
        {
            "Open": base,
            "High": base + 0.03,
            "Low": base - 0.005,
            "Close": base + 0.01,
            "Volume": np.full(bars, 1000.0),
        },
        index=idx,
    )


def _patch_registry(monkeypatch, strategy):
    monkeypatch.setitem(
        __import__("src.strategies", fromlist=["STRATEGY_REGISTRY"]).STRATEGY_REGISTRY,
        "fake_strat",
        strategy,
    )


def test_run_reeval_backtest_reports_data_days(monkeypatch):
    _patch_registry(monkeypatch, _FakeStrategy(entry_idx=5))
    # 120 x 1min bars from one start => span within a single day => data_days == 1.
    loader = _FakeLoader(_climbing_1m_frame(bars=120))
    out = wr.run_reeval_backtest(
        "fake_strat", "MCL.v.0",
        {"tp_ticks": 40, "sl_ticks": 20, "_reeval_winner_mode": "eval"},
        "1m", 1.0, loader=loader,
    )
    assert "error" not in out, out
    assert out["data_days"] == 1


def test_run_reeval_backtest_no_trades_still_reports_data_days(monkeypatch):
    _patch_registry(monkeypatch, _NoTradeStrategy())
    # Span 06-28 14:00 .. 07-01 14:00 (3 days delta => inclusive 4).
    idx = pd.date_range("2026-06-28 14:00", "2026-07-01 14:00", freq="1min", tz="UTC")
    base = 70.0 + np.zeros(len(idx))
    frame = pd.DataFrame(
        {"Open": base, "High": base, "Low": base, "Close": base,
         "Volume": np.full(len(idx), 1000.0)},
        index=idx,
    )
    out = wr.run_reeval_backtest(
        "fake_strat", "MCL.v.0",
        {"_reeval_winner_mode": "eval"}, "1m", 1.0,
        loader=_FakeLoader(frame),
    )
    assert out["total_trades"] == 0
    assert out["data_days"] == 4


# ==========================================================================
# reeval_winner: end-to-end guard through a fake DB
# ==========================================================================

class _WinnerRow:
    """Named-attribute row matching the reeval_winner SELECT column order."""

    def __init__(self, *, original_window_days):
        self.id = "win-1"
        self.strategy_type_id = "fake_strat"
        self.instrument_id = "MCL.v.0"
        self.parameters = {"tp_ticks": 40, "sl_ticks": 20}
        self.net_profit = 161391.0
        self.sharpe_ratio = 2.0
        self.apex_potential_score = 80.0
        self.base_timeframe = "1m"
        self.contract_size = 1.0
        self.max_drawdown = 5000.0
        self.win_rate = 0.55
        self.profit_factor = 1.8
        self.total_trades = 4956
        self.apex_phase1_pr90 = 0.9
        self.apex_phase2_pr90 = 0.9
        self.apex_phase3_pr365 = 0.9
        self.optimization_score = 80.0
        self.winner_mode = "eval"
        self.optimization_mode = "eval"
        self.provenance = {
            "mode": "eval",
            "objective_identity": "test-objective",
            "objective_settings": {
                "apex_account_size": 50_000,
                "apex_drawdown_type": "eod",
            },
            "versions": {
                "economics_epoch": "corrected-cash-economics-v1",
                "cost_model_version": "round-trip-cost/v2",
                "fill_model_version": FILL_MODEL_VERSION,
                "lifecycle_model_version": "pa-cash-lifecycle-v1",
            }
        }
        self.objective_identity = "test-objective"
        self.fill_model_version = FILL_MODEL_VERSION
        self.backtest_start = date(2026, 1, 1)
        self.backtest_end = date(2026, 1, 1) + \
            __import__("datetime").timedelta(days=original_window_days - 1)


class _FakeResult:
    def __init__(self, one=None):
        self._one = one

    def fetchone(self):
        return self._one

    def fetchall(self):
        return []


class _ReevalFakeDB:
    """Context-manager DB for reeval_winner. Routes the winner SELECT, the prior
    SELECT, and captures the winner_performance INSERT params."""

    def __init__(self, winner_row, prior=None):
        self._winner_row = winner_row
        self._prior = prior
        self.insert_params = None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, stmt, params=None):
        s = str(stmt)
        if "FROM winners w" in s:
            return _FakeResult(one=self._winner_row)
        if "FROM winner_performance" in s and "SELECT degradation_flag" in s:
            return _FakeResult(one=self._prior)
        if "INSERT INTO winner_performance" in s:
            self.insert_params = params
            return _FakeResult()
        # #1401: retroactive sl_floor check — return a passing floor (below test's 20 ticks)
        if "FROM instrument_sl_floor" in s:
            return _FakeResult(one=(5,))
        return _FakeResult()

    def commit(self):
        pass

    def rollback(self):
        pass


class _Settings:
    ralph_hard_degradation_profit_ratio = 0.25
    ralph_hard_degradation_sharpe_floor = 0.0
    ralph_hard_degradation_apex_ratio = 0.5
    ralph_hard_degradation_min_trades = 20
    ralph_degradation_auto_disable = False
    ralph_hard_degradation_require_persistence = True
    ralph_reeval_min_comparable_ratio = 0.9


def _thin_current():
    """A would-be-HARD-degraded current metric set (net collapsed, negative Sharpe,
    apex halved, >= min_trades) over a THIN 5-day window."""
    return {
        "net_profit": 677.0, "sharpe_ratio": -0.5, "max_drawdown": 900.0,
        "win_rate": 0.4, "profit_factor": 0.9, "total_trades": 64,
        "apex_score": 10.0, "p1_pass_rate": 0.1, "p2_pass_rate": 0.1,
        "p3_pass_rate": 0.1, "data_days": 5,
        "winner_mode": "eval",
        "objective_identity": "test-objective",
        "apex_account_size": 50_000,
        "apex_drawdown_type": "eod",
        "economics_epoch": "corrected-cash-economics-v1",
        "cost_model_version": "round-trip-cost/v2",
        "fill_model_version": FILL_MODEL_VERSION,
        "lifecycle_model_version": "pa-cash-lifecycle-v1",
        "comparison_eligible": True,
    }


def _comparable_current():
    """Same collapse but over a window >= the original (full-history box)."""
    c = _thin_current()
    c["data_days"] = 400
    return c


def _run_reeval(monkeypatch, *, current, original_window_days, prior=None):
    db = _ReevalFakeDB(_WinnerRow(original_window_days=original_window_days), prior=prior)
    monkeypatch.setattr(wr, "_get_db", lambda: db)
    monkeypatch.setattr(
        wr, "run_reeval_backtest",
        lambda *a, **k: dict(current),
    )
    monkeypatch.setattr(
        wr, "current_research_objective_identity",
        lambda **kwargs: "test-objective",
    )
    result = asyncio.run(wr.reeval_winner("win-1", settings=_Settings()))
    return result, db


def test_epoch_mismatch_suppresses_every_comparison():
    current = _thin_current()
    original = {
        "mode": "eval",
        "objective_identity": "test-objective",
        "objective_settings": {
            "apex_account_size": 50_000,
            "apex_drawdown_type": "eod",
        },
        "versions": {
            "economics_epoch": "legacy-v5",
            "cost_model_version": current["cost_model_version"],
            "fill_model_version": current["fill_model_version"],
            "lifecycle_model_version": current["lifecycle_model_version"],
        }
    }
    comparable, reason = wr.economic_epochs_comparable(
        original, current, "eval", "test-objective"
    )
    assert comparable is False
    assert "economics_epoch" in reason


def test_missing_epoch_is_not_treated_as_legacy_compatible():
    current = _thin_current()
    comparable, reason = wr.economic_epochs_comparable({}, current, "eval")
    assert comparable is False
    assert "original provenance is missing" in reason


def test_objective_identity_mismatch_suppresses_comparison():
    current = _thin_current()
    original = _WinnerRow(original_window_days=366).provenance
    current["objective_identity"] = "different-objective"
    comparable, reason = wr.economic_epochs_comparable(
        original, current, "eval", "test-objective"
    )
    assert comparable is False
    assert "objective identity mismatch" in reason


def test_account_contract_mismatch_suppresses_comparison():
    current = _thin_current()
    original = _WinnerRow(original_window_days=366).provenance
    current["apex_account_size"] = 100_000
    comparable, reason = wr.economic_epochs_comparable(
        original, current, "eval", "test-objective"
    )
    assert comparable is False
    assert "apex_account_size" in reason


def test_reeval_independently_recomputed_objective_mismatch_is_neutral(monkeypatch):
    db = _ReevalFakeDB(_WinnerRow(original_window_days=366))
    monkeypatch.setattr(wr, "_get_db", lambda: db)
    monkeypatch.setattr(
        wr, "current_research_objective_identity",
        lambda **kwargs: "current-runtime-objective",
    )

    def current_from_requested_params(_strategy, _instrument, params, _tf, _size):
        current = _comparable_current()
        current["objective_identity"] = params["_reeval_objective_identity"]
        return current

    monkeypatch.setattr(wr, "run_reeval_backtest", current_from_requested_params)
    result = asyncio.run(wr.reeval_winner("win-1", settings=_Settings()))
    assert result["economic_epoch_comparable"] is False
    assert result["degradation"]["is_degraded"] is False
    assert "objective identity mismatch" in result["apex_epoch_note"]


def test_reeval_thin_window_suppresses_would_be_degradation(monkeypatch):
    result, db = _run_reeval(monkeypatch, current=_thin_current(), original_window_days=366)

    # The verdict is neutralized despite a collapsed current.
    assert result.get("insufficient_comparable_data") is True, result
    assert result["degradation"]["is_degraded"] is False
    assert result["hard_degradation"]["is_hard"] is False
    assert result["current_days"] == 5
    assert result["original_days"] == 366

    # Stored row: flag FALSE + the greppable marker in the reason.
    assert db.insert_params is not None
    assert db.insert_params["flag"] is False
    assert db.insert_params["reason"].startswith(wr.INSUFFICIENT_COMPARABLE_PREFIX)
    assert "economic_epoch_comparable" in db.insert_params["reason"]
    assert db.insert_params["ad"] is None
    assert result["apex_epoch_comparable"] is True


def test_reeval_comparable_window_flags_real_degradation(monkeypatch):
    result, db = _run_reeval(
        monkeypatch, current=_comparable_current(), original_window_days=366
    )
    # Pass-through: the collapse is a real verdict now.
    assert result["insufficient_comparable_data"] is False
    assert result["degradation"]["is_degraded"] is True
    assert result["hard_degradation"]["is_hard"] is True
    assert db.insert_params["flag"] is True
    assert not db.insert_params["reason"].startswith(wr.INSUFFICIENT_COMPARABLE_PREFIX)
    assert "economic_epoch_comparable" in db.insert_params["reason"]
    assert db.insert_params["ad"] == pytest.approx(-70.0)


def test_reeval_end_to_end_real_backtest_span_drives_guard(monkeypatch):
    """The two halves wired together in ONE flow: the REAL run_reeval_backtest
    computes data_days from a REAL 5-day frame, and that real span (not a canned
    dict) drives the REAL reeval_winner guard to suppress against a 366-day
    original. Closes the verified-by-coincidence gap of testing each half alone."""
    _patch_registry(monkeypatch, _FakeStrategy(entry_idx=5))
    # 5-day inclusive span (06-28 .. 07-02), the ralph-live thin-cache shape.
    idx = pd.date_range("2026-06-28 14:00", "2026-07-02 14:00", freq="1min", tz="UTC")
    base = 70.0 + np.arange(len(idx)) * 0.02
    thin = pd.DataFrame(
        {"Open": base, "High": base + 0.03, "Low": base - 0.005,
         "Close": base + 0.01, "Volume": np.full(len(idx), 1000.0)},
        index=idx,
    )
    # Wrap the REAL run_reeval_backtest so reeval_winner runs it with a fake loader
    # (the only injection point) — everything else is the real compute + real guard.
    _real = wr.run_reeval_backtest
    monkeypatch.setattr(
        wr, "run_reeval_backtest",
        lambda st, inst, p, tf, cs: _real(st, inst, p, tf, cs, loader=_FakeLoader(thin)),
    )
    db = _ReevalFakeDB(_WinnerRow(original_window_days=366))
    monkeypatch.setattr(wr, "_get_db", lambda: db)
    monkeypatch.setattr(
        wr, "current_research_objective_identity",
        lambda **kwargs: "test-objective",
    )

    result = asyncio.run(wr.reeval_winner("win-1", settings=_Settings()))

    # The REAL backtest ran (real span measured) and the guard suppressed on it.
    assert result["current_days"] == 5, result
    assert result["original_days"] == 366
    assert result["insufficient_comparable_data"] is True
    assert result["degradation"]["is_degraded"] is False
    assert result["hard_degradation"]["is_hard"] is False
    assert db.insert_params["flag"] is False
    assert db.insert_params["reason"].startswith(wr.INSUFFICIENT_COMPARABLE_PREFIX)


# ==========================================================================
# run_daily_reeval: suppressed winners excluded from transitions/kill + counted
# ==========================================================================

class _Row:
    def __init__(self, _id):
        self.id = _id


class _CtxDB:
    def __init__(self, ids):
        self._ids = ids

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, stmt, params=None):
        ids = self._ids

        class _R:
            def fetchall(self_inner):
                return [_Row(i) for i in ids]

        return _R()


def test_run_daily_excludes_suppressed_from_transitions_and_counts(monkeypatch):
    monkeypatch.setattr(wr, "_get_db", lambda: _CtxDB(["ins", "deg"]))

    async def _fake_reeval(wid, settings=None):
        if wid == "ins":
            # Suppressed: insufficient window. Its degradation/hard are already
            # neutralized upstream, so is_degraded=False.
            return {
                "insufficient_comparable_data": True,
                "was_degraded_before": False,
                "degradation": {"is_degraded": False, "reasons": ["insufficient_comparable_data: x"]},
                "hard_degradation": {"is_hard": False, "reasons": []},
            }
        # A real fresh degradation transition (comparable window).
        return {
            "insufficient_comparable_data": False,
            "was_degraded_before": False,
            "degradation": {"is_degraded": True, "reasons": ["Net profit at 5% of original"]},
            "hard_degradation": {"is_hard": False, "reasons": []},
        }

    monkeypatch.setattr(wr, "reeval_winner", _fake_reeval)
    sent = []
    monkeypatch.setattr(wr, "send_telegram", lambda msg, no_tel=False: sent.append(msg))
    fake_lf = ModuleType("src.jobs.live_feedback")
    fake_lf.apply_live_feedback = lambda: {"applied": 0, "skipped_unmapped": 0}
    monkeypatch.setitem(sys.modules, "src.jobs.live_feedback", fake_lf)

    summary = asyncio.run(wr.run_daily_reeval(settings=_Settings(), no_telegram=False))

    assert summary["insufficient_comparable_data"] == 1
    assert summary["insufficient_comparable_data_ids"] == ["ins"]
    # Only the comparable winner is a degradation transition; the suppressed one is not.
    assert summary["degraded"] == 1
    assert summary["degraded_ids"] == ["deg"]
    assert summary["transitions"] == 1
    # Exactly one degradation-transition Telegram (for 'deg'), none for 'ins'.
    deg_alerts = [m for m in sent if "degradation flag SET" in m]
    assert len(deg_alerts) == 1
    assert "winner=deg" in deg_alerts[0]


def test_run_daily_all_insufficient_logs_no_telegram(monkeypatch, caplog):
    import logging
    monkeypatch.setattr(wr, "_get_db", lambda: _CtxDB(["a", "b"]))

    async def _fake_reeval(wid, settings=None):
        return {
            "insufficient_comparable_data": True,
            "was_degraded_before": False,
            "degradation": {"is_degraded": False, "reasons": ["insufficient_comparable_data: x"]},
            "hard_degradation": {"is_hard": False, "reasons": []},
        }

    monkeypatch.setattr(wr, "reeval_winner", _fake_reeval)
    sent = []
    monkeypatch.setattr(wr, "send_telegram", lambda msg, no_tel=False: sent.append(msg))
    fake_lf = ModuleType("src.jobs.live_feedback")
    fake_lf.apply_live_feedback = lambda: {"applied": 0, "skipped_unmapped": 0}
    monkeypatch.setitem(sys.modules, "src.jobs.live_feedback", fake_lf)

    with caplog.at_level(logging.WARNING):
        summary = asyncio.run(wr.run_daily_reeval(settings=_Settings(), no_telegram=False))

    assert summary["insufficient_comparable_data"] == 2
    assert summary["transitions"] == 0
    # No Telegram spam on the expected all-insufficient thin-data state...
    assert sent == []
    # ...but a loud log line for observability.
    assert "ALL_INSUFFICIENT_COMPARABLE_DATA" in caplog.text


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
