"""Tests for issue #586 — late-bucket stale-skip observability + PMC
expected-miss class, MTF staleness grace, warmup-swallow log, next_bar_open
audit tripwire.

Four follow-ups from the PR #583 review gate:

  1. Late-completing base_tf buckets (session-final bucket completable only at
     reopen, halts, sparse instruments) are intentionally discarded by the
     stale-break. The executor now emits a DISTINCT, greppable
     `late_bucket_skipped` marker (bucket label + completion delay + count of
     discarded ACTIONABLE signals), and PostMarketCheck subtracts that count
     from `expected_but_not_emitted` so the never-emitted trade is an
     EXPECTED-MISS, not a phantom Category I fidelity divergence.
  2. The max_age grace is derived from the signals index's ACTUAL spacing
     (behavior-identical for healthy seats, robust to a latent param/index
     mismatch).
  3. next_bar_open deferred dispatch fires on the next 1m print, not the next
     base_tf bucket open; a non-1m seat (NONE exist in the live DB as of
     2026-06-19) now trips a loud tripwire at registration.
  4. The warmup-replay `generate_signals` swallow now logs loudly.

Pollution-immune (house pattern, see test_578_resample_partial_bucket.py):
sibling suites stub sys.modules["pandas"]/["numpy"] with MagicMocks at import
time; drop only those, rebuild only the modules under test.
"""
from __future__ import annotations

import importlib.util
import inspect
import logging
import sys
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest import mock


def _drop_if_mocked(mod: str) -> None:
    cur = sys.modules.get(mod)
    if cur is not None and type(cur).__name__ == "MagicMock":
        for key in [k for k in list(sys.modules) if k == mod or k.startswith(mod + ".")]:
            sys.modules.pop(key, None)


for _m in ("numpy", "pandas"):  # numpy first — pandas imports it
    _drop_if_mocked(_m)

for _tree in ("src.indicators", "src.strategies"):
    _cur = sys.modules.get(_tree)
    if _cur is not None and type(getattr(_cur, "np", None)).__name__ == "MagicMock":
        for _key in [k for k in list(sys.modules) if k == _tree or k.startswith(_tree + ".")]:
            sys.modules.pop(_key, None)

import pandas as pd  # noqa: E402
import pytest  # noqa: E402

pytest.importorskip("ib_async")  # executor imports ib_async; skip off-VPS.

# Load a PRIVATE copy of the executor (binds the real pandas restored above;
# leaves the polluter's mock-bound sys.modules["src.live.executor"] intact).
_EXECUTOR_PATH = Path(__file__).resolve().parents[1] / "src" / "live" / "executor.py"
_spec = importlib.util.spec_from_file_location("_t586_live_executor", _EXECUTOR_PATH)
_executor_mod = importlib.util.module_from_spec(_spec)
sys.modules["_t586_live_executor"] = _executor_mod
_spec.loader.exec_module(_executor_mod)

StrategyExecutor = _executor_mod.StrategyExecutor
_count_actionable_signals = _executor_mod._count_actionable_signals
_EXEC_LOGGER = "_t586_live_executor"


# ─────────────────────────────────────────────────────────────────────────
# Item 1 — _count_actionable_signals (pure helper, the late-bucket counter)
# ─────────────────────────────────────────────────────────────────────────


class TestCountActionableSignals:
    def test_none_and_empty(self):
        assert _count_actionable_signals(None) == 0
        assert _count_actionable_signals(pd.DataFrame()) == 0

    def test_missing_both_columns(self):
        df = pd.DataFrame({"Close": [1.0, 2.0]})
        assert _count_actionable_signals(df) == 0

    def test_only_entry_long_column(self):
        df = pd.DataFrame({"entry_long": [True, False, True]})
        assert _count_actionable_signals(df) == 2

    def test_only_entry_short_column(self):
        df = pd.DataFrame({"entry_short": [False, True, False]})
        assert _count_actionable_signals(df) == 1

    def test_both_columns_union_counts_rows_not_signals(self):
        # A row True on BOTH counts once (it is one discarded bar).
        df = pd.DataFrame(
            {
                "entry_long": [True, False, True, False],
                "entry_short": [True, False, False, True],
            }
        )
        assert _count_actionable_signals(df) == 3  # rows 0, 2, 3

    def test_nan_cells_treated_as_false(self):
        df = pd.DataFrame(
            {
                "entry_long": [True, None, False],
                "entry_short": [None, None, True],
            }
        )
        assert _count_actionable_signals(df) == 2  # rows 0, 2

    def test_no_actionable_rows(self):
        df = pd.DataFrame({"entry_long": [False, False], "entry_short": [False, False]})
        assert _count_actionable_signals(df) == 0


# ─────────────────────────────────────────────────────────────────────────
# Item 1 — producer/consumer contract + source wiring guards
# ─────────────────────────────────────────────────────────────────────────


class TestLateBucketWiringContracts:
    def test_generate_signal_emits_marker_with_consumer_tokens(self):
        """The executor's marker MUST carry the exact tokens PMC's regex parses
        (`strategy_id=`, `skipped_signals=`). A reword that drops either token
        silently kills the expected-miss subtraction (graduated producer/
        consumer gotcha)."""
        src = inspect.getsource(StrategyExecutor.generate_signal)
        assert "late_bucket_skipped:" in src
        assert "skipped_signals=%d" in src
        assert "strategy_id=%d" in src
        # The count MUST come from the pure helper (assignment-anchored — a
        # discarded call would leave behavioral tests green) AND be anchored to
        # unseen bars (the cross-tick over-count masking fix).
        assert "skipped_signals = _count_actionable_signals(stale_tail)" in src
        assert "stale_tail = recent.iloc[: i + 1]" in src
        assert "prev_watermark_naive" in src

    def test_grace_uses_tf_mult_and_warns_on_index_mismatch(self):
        # #586 item 2 resolution: the staleness grace stays the conservative
        # tf_mult (deriving it from observed spacing risks UNDER-granting and
        # dropping a fresh bar — a money-path regression). A base_tf/index
        # spacing mismatch is SURFACED with a warning instead.
        src = inspect.getsource(StrategyExecutor.generate_signal)
        assert "bar_close = bt + pd.Timedelta(minutes=tf_mult)" in src
        assert "signal_index_spacing_mismatch" in src
        assert "grace_td" not in src, "grace must not be derived from spacing"

    def test_warmup_swallow_logs_loudly(self):
        src = inspect.getsource(StrategyExecutor._warmup_position_state)
        assert "warmup_signal_generation_failed" in src

    def test_next_bar_open_nonbase_tf_tripwire_present(self):
        src = inspect.getsource(StrategyExecutor._register_pending_next_bar_entry)
        assert "next_bar_open_nonbase_tf_alignment" in src
        assert 'base_tf != "1m"' in src


# ─────────────────────────────────────────────────────────────────────────
# Item 1 — end-to-end: stale-break emits late_bucket_skipped, NOT signal_emit
# ─────────────────────────────────────────────────────────────────────────


class _FakeFeed:
    def __init__(self, df: pd.DataFrame):
        self._df = df

    def is_ready(self, instrument_id: str) -> bool:
        return True

    def get_bars(self, instrument_id: str, limit: int) -> pd.DataFrame:
        return self._df.iloc[-limit:]


class _FakeModule:
    """Returns a fixed signals frame regardless of input (no warmup needed)."""

    def __init__(self, signals: pd.DataFrame):
        self._signals = signals

    def generate_signals(self, data, params):
        return self._signals


def _make_executor(df, module) -> "StrategyExecutor":
    ex = StrategyExecutor.__new__(StrategyExecutor)  # no __init__: no DB/IBKR
    ex.md_feed = _FakeFeed(df)
    ex._strategy_modules = {"fake": module}
    return ex


def _make_strategy(last_eval=None) -> SimpleNamespace:
    # last_eval sets the watermark. None = startup/restart (the executor will
    # NOT emit late_bucket_skipped — possible downtime catch-up). A timestamp =
    # steady-state (the late-bucket EXPECTED-MISS marker fires).
    return SimpleNamespace(
        id=707,
        strategy_type_id="fake",
        instrument_id="ES.v.0",
        parameters={"base_timeframe": "1m"},
        current_position=0,
        warmup_position=0,
        warmup_entry_price=0.0,
        session=None,
        _last_evaluated_bar_time=last_eval,
        _last_entry_bar_time=None,
        tick_size=0.25,
    )


class TestLateBucketStaleBreakEndToEnd:
    def test_stale_tail_with_signals_emits_marker_and_no_entry(self, caplog):
        import asyncio

        # 60 1m bars ending ~2h ago — every bar is older than the 30-min
        # max_age, so the very first (newest) loop iteration stale-breaks.
        now = pd.Timestamp.utcnow().tz_localize(None).floor("min")
        old_start = now - pd.Timedelta(hours=2)
        idx = pd.DatetimeIndex([old_start + pd.Timedelta(minutes=m) for m in range(60)])
        df = pd.DataFrame(
            {
                "Open": 100.0, "High": 101.0, "Low": 99.0, "Close": 100.5,
                "Volume": 10.0,
            },
            index=idx,
        )
        # Signals frame: entry_long True on the last two bars → skipped_signals
        # must be 2. Steady-state watermark (just before the bars) so all are
        # unseen and the EXPECTED-MISS marker fires.
        sig = pd.DataFrame(
            {"entry_long": [False] * 58 + [True, True], "entry_short": [False] * 60},
            index=idx,
        )
        strategy = _make_strategy(
            last_eval=(old_start - pd.Timedelta(minutes=1)).to_pydatetime()
        )
        ex = _make_executor(df, _FakeModule(sig))

        with caplog.at_level(logging.INFO, logger=_EXEC_LOGGER):
            out = asyncio.run(ex.generate_signal(strategy))

        assert out is None, "stale bars must not emit an entry"
        assert "late_bucket_skipped:" in caplog.text
        assert "skipped_signals=2" in caplog.text
        assert "strategy_id=707" in caplog.text
        # The entry path must NOT have fired (signal would have been emitted).
        assert "signal_emit:" not in caplog.text

    def test_stale_tail_without_signals_reports_zero(self, caplog):
        import asyncio

        now = pd.Timestamp.utcnow().tz_localize(None).floor("min")
        old_start = now - pd.Timedelta(hours=2)
        idx = pd.DatetimeIndex([old_start + pd.Timedelta(minutes=m) for m in range(60)])
        df = pd.DataFrame(
            {"Open": 100.0, "High": 101.0, "Low": 99.0, "Close": 100.5, "Volume": 10.0},
            index=idx,
        )
        sig = pd.DataFrame(
            {"entry_long": [False] * 60, "entry_short": [False] * 60}, index=idx
        )
        strategy = _make_strategy(
            last_eval=(old_start - pd.Timedelta(minutes=1)).to_pydatetime()
        )
        ex = _make_executor(df, _FakeModule(sig))

        with caplog.at_level(logging.INFO, logger=_EXEC_LOGGER):
            out = asyncio.run(ex.generate_signal(strategy))

        assert out is None
        assert "late_bucket_skipped:" in caplog.text
        assert "skipped_signals=0" in caplog.text

    def test_startup_watermark_suppresses_marker(self, caplog):
        """#586 review HIGH (masking): on a cold startup/restart (watermark
        None) the stale discard may be an executor-DOWNTIME catch-up, not a
        genuine late bucket. The EXPECTED-MISS marker must NOT fire there (else
        PMC would subtract a real downtime gap and mask it); the generic
        signal_lookback_stale_break still surfaces it."""
        import asyncio

        now = pd.Timestamp.utcnow().tz_localize(None).floor("min")
        old_start = now - pd.Timedelta(hours=2)
        idx = pd.DatetimeIndex([old_start + pd.Timedelta(minutes=m) for m in range(60)])
        df = pd.DataFrame(
            {"Open": 100.0, "High": 101.0, "Low": 99.0, "Close": 100.5, "Volume": 10.0},
            index=idx,
        )
        sig = pd.DataFrame(
            {"entry_long": [False] * 58 + [True, True], "entry_short": [False] * 60},
            index=idx,
        )
        strategy = _make_strategy(last_eval=None)  # cold startup
        ex = _make_executor(df, _FakeModule(sig))

        with caplog.at_level(logging.INFO, logger=_EXEC_LOGGER):
            out = asyncio.run(ex.generate_signal(strategy))

        assert out is None
        # Generic stale-break still fires (gap stays visible to PMC)...
        assert "signal_lookback_stale_break:" in caplog.text
        # ...but the EXPECTED-MISS marker must be suppressed on cold startup.
        assert "late_bucket_skipped:" not in caplog.text

    def test_multitick_counts_each_actionable_bar_once(self, caplog):
        """Regression for the cross-tick over-count masking bug (Claude review
        HIGH): in a trickle/sparse/halt scenario a NEW stale bar arrives each
        tick, the lookback window overlaps 2-3 bars, and PMC SUMS the per-line
        skipped_signals — so re-counting an older actionable bar over-subtracts
        and masks a real divergence. The count is anchored to UNSEEN bars only
        (index > the pre-advance watermark)."""
        import asyncio
        import re

        now = pd.Timestamp.utcnow().tz_localize(None).floor("min")
        old_start = now - pd.Timedelta(hours=2)

        def _frames(n_bars, long_positions):
            idx = pd.DatetimeIndex(
                [old_start + pd.Timedelta(minutes=m) for m in range(n_bars)]
            )
            df = pd.DataFrame(
                {"Open": 100.0, "High": 101.0, "Low": 99.0, "Close": 100.5, "Volume": 10.0},
                index=idx,
            )
            el = [False] * n_bars
            for p in long_positions:
                el[p] = True
            sig = pd.DataFrame(
                {"entry_long": el, "entry_short": [False] * n_bars}, index=idx
            )
            return df, sig

        def _skipped(text):
            return [int(x) for x in re.findall(r"skipped_signals=(\d+)", text)]

        # Steady-state watermark (just before the bars) so the marker fires on
        # both ticks — this test isolates the cross-tick over-count, not the
        # startup-suppression (covered separately).
        strategy = _make_strategy(
            last_eval=(old_start - pd.Timedelta(minutes=1)).to_pydatetime()
        )

        # Tick 1: 60 stale bars, actionable on the newest (bar 59). All unseen
        # (> watermark) → bar 59 counted once.
        df1, sig1 = _frames(60, [59])
        with caplog.at_level(logging.INFO, logger=_EXEC_LOGGER):
            asyncio.run(_make_executor(df1, _FakeModule(sig1)).generate_signal(strategy))
        assert _skipped(caplog.text) == [1]
        caplog.clear()

        # Tick 2: a NEW stale bar 60 (actionable) arrives; bar 59 still
        # actionable and now within the overlapping lookback window. Only bar 60
        # is unseen (> watermark=bar 59) → count MUST be 1, not 2. Pre-fix this
        # re-counted bar 59 → 2 → over-subtraction → masking.
        df2, sig2 = _frames(61, [59, 60])
        with caplog.at_level(logging.INFO, logger=_EXEC_LOGGER):
            asyncio.run(_make_executor(df2, _FakeModule(sig2)).generate_signal(strategy))
        assert _skipped(caplog.text) == [1], (
            "tick 2 must count only the UNSEEN bar 60, not re-count bar 59"
        )


# ─────────────────────────────────────────────────────────────────────────
# Item 3 — next_bar_open tripwire behavior
# ─────────────────────────────────────────────────────────────────────────


def _make_deferred_executor() -> "StrategyExecutor":
    ex = StrategyExecutor.__new__(StrategyExecutor)
    ex._pending_next_bar_entries = {}
    return ex


def _deferred_strategy(base_tf: str) -> SimpleNamespace:
    return SimpleNamespace(
        id=808,
        instrument_id="ES.v.0",
        parameters={"base_timeframe": base_tf},
    )


class TestNextBarOpenTripwire:
    def test_nonbase_tf_seat_trips_warning(self, caplog):
        ex = _make_deferred_executor()
        strat = _deferred_strategy("5m")
        with caplog.at_level(logging.WARNING, logger=_EXEC_LOGGER):
            ex._register_pending_next_bar_entry(strat, {"action": "Buy"}, "2026-06-19T14:30:00")
        assert "next_bar_open_nonbase_tf_alignment" in caplog.text
        assert "strategy_id=808" in caplog.text
        # Registration still happened (tripwire is a warning, not a refusal).
        assert 808 in ex._pending_next_bar_entries

    def test_1m_seat_no_warning(self, caplog):
        ex = _make_deferred_executor()
        strat = _deferred_strategy("1m")
        with caplog.at_level(logging.WARNING, logger=_EXEC_LOGGER):
            ex._register_pending_next_bar_entry(strat, {"action": "Buy"}, "2026-06-19T14:30:00")
        assert "next_bar_open_nonbase_tf_alignment" not in caplog.text
        assert 808 in ex._pending_next_bar_entries


# ─────────────────────────────────────────────────────────────────────────
# Item 1 — PostMarketCheck: parse + expected-miss subtraction
# ─────────────────────────────────────────────────────────────────────────


def load_post_market_audit_module():
    repo_root = Path(__file__).resolve().parents[2]
    script_path = repo_root / "scripts" / "post_market_audit.py"
    spec = importlib.util.spec_from_file_location("post_market_audit", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _strategy_tuple(sid: int, instrument: str = "ES.v.0"):
    return (sid, "orb", instrument, "{}", "SimCT-Test")


def _pos_map_with(sid: int, n: int) -> dict:
    return {sid: [{"action": "Buy"}] * n}


_LATE_BUCKET_FIXTURE = """\
2026-06-19 22:00:00,000 INFO src.live.executor late_bucket_skipped: strategy_id=42 bucket_label=2026-06-19 19:45:00 base_tf=15m completion_delay=0:35:00 skipped_signals=1
2026-06-19 22:05:00,000 INFO src.live.executor late_bucket_skipped: strategy_id=42 bucket_label=2026-06-19 20:00:00 base_tf=15m completion_delay=0:31:00 skipped_signals=2
2026-06-19 22:10:00,000 INFO src.live.executor late_bucket_skipped: strategy_id=43 bucket_label=2026-06-19 20:15:00 base_tf=15m completion_delay=1:05:00 skipped_signals=0
"""


def test_parse_executor_logs_captures_late_bucket_skip(monkeypatch):
    mod = load_post_market_audit_module()

    def _fake_run(*_a, **_kw):
        class _R:
            returncode = 0
            stdout = _LATE_BUCKET_FIXTURE
            stderr = ""
        return _R()

    monkeypatch.setattr("subprocess.run", _fake_run)
    monkeypatch.setattr(mod, "_line_within_mt_day", lambda *a, **kw: True)

    patterns = mod.parse_executor_logs("2026-06-19", target_date=date(2026, 6, 19))
    late = patterns["late_bucket_skip_by_strategy"]
    # sid 42: 1 + 2 = 3 discarded actionable signals across two late buckets.
    assert late[42] == 3
    # sid 43: a marker with skipped_signals=0 is parsed but contributes 0.
    assert late[43] == 0


def test_compute_signal_parity_late_bucket_expected_miss():
    """bt=7, emitted=4, late_bucket_skips=2:
        expected_but_not_emitted_raw = 7 - 4 = 3
        expected_but_not_emitted     = 3 - 2 = 1   (EXPECTED-MISS subtraction)
    """
    mod = load_post_market_audit_module()
    strats = [_strategy_tuple(42)]
    pos_map = _pos_map_with(42, 4)
    log_info = {
        "signal_emit_by_strategy": {42: 4},
        "suppression_gates_by_strategy": {},
        "late_bucket_skip_by_strategy": {42: 2},
    }
    with mock.patch.object(mod, "_is_data_fresh_for_strategy", return_value=("fresh", "ok")):
        records = mod.compute_signal_parity(
            strats=strats, pos_map=pos_map, log_info=log_info,
            bench_strategy_ids=set(), target_date=date(2026, 6, 19),
            run_backtests=True, bt_entry_counts={42: 7},
        )
    r = records[0]
    assert r["expected_but_not_emitted_raw"] == 3
    assert r["late_bucket_skips"] == 2
    assert r["expected_but_not_emitted"] == 1


def test_compute_signal_parity_late_bucket_clamped_at_zero():
    """late_bucket_skips exceeding the raw gap clamps the reported value at 0
    (and never goes negative)."""
    mod = load_post_market_audit_module()
    strats = [_strategy_tuple(44)]
    pos_map = _pos_map_with(44, 2)
    log_info = {
        "signal_emit_by_strategy": {44: 2},
        "suppression_gates_by_strategy": {},
        "late_bucket_skip_by_strategy": {44: 5},  # > raw gap of 1
    }
    with mock.patch.object(mod, "_is_data_fresh_for_strategy", return_value=("fresh", "ok")):
        records = mod.compute_signal_parity(
            strats=strats, pos_map=pos_map, log_info=log_info,
            bench_strategy_ids=set(), target_date=date(2026, 6, 19),
            run_backtests=True, bt_entry_counts={44: 3},
        )
    r = records[0]
    assert r["expected_but_not_emitted_raw"] == 1
    assert r["expected_but_not_emitted"] == 0
    assert r["late_bucket_skips"] == 5


def test_compute_signal_parity_no_late_skips_is_backcompat():
    """No late-bucket markers → reported value equals the raw gap (the prior
    behavior is byte-identical for every healthy seat)."""
    mod = load_post_market_audit_module()
    strats = [_strategy_tuple(45)]
    pos_map = _pos_map_with(45, 3)
    log_info = {"signal_emit_by_strategy": {45: 5}, "suppression_gates_by_strategy": {}}
    with mock.patch.object(mod, "_is_data_fresh_for_strategy", return_value=("fresh", "ok")):
        records = mod.compute_signal_parity(
            strats=strats, pos_map=pos_map, log_info=log_info,
            bench_strategy_ids=set(), target_date=date(2026, 6, 19),
            run_backtests=True, bt_entry_counts={45: 7},
        )
    r = records[0]
    assert r["expected_but_not_emitted_raw"] == 2
    assert r["late_bucket_skips"] == 0
    assert r["expected_but_not_emitted"] == 2


def test_late_bucket_fully_explains_suppresses_phantom_finding():
    """End-to-end EXPECTED-MISS: a session-final-bucket gap (bt=5, emitted=4,
    late_bucket_skips=1) fully explains the miss → expected_but_not_emitted=0
    → render_signal_parity raises NO I_SUPPRESSION_DIVERGENCE finding, even on
    fresh data (which would otherwise HARD-alert)."""
    mod = load_post_market_audit_module()
    strats = [_strategy_tuple(46)]
    pos_map = _pos_map_with(46, 4)
    log_info = {
        "signal_emit_by_strategy": {46: 4},
        "suppression_gates_by_strategy": {},
        "late_bucket_skip_by_strategy": {46: 1},
    }
    with mock.patch.object(mod, "_is_data_fresh_for_strategy", return_value=("fresh", "ok")):
        records = mod.compute_signal_parity(
            strats=strats, pos_map=pos_map, log_info=log_info,
            bench_strategy_ids=set(), target_date=date(2026, 6, 19),
            run_backtests=True, bt_entry_counts={46: 5},
        )
    assert records[0]["expected_but_not_emitted"] == 0
    _lines, findings = mod.render_signal_parity(records)
    phantom = [f for f in findings if f.get("subkind") == "expected_but_not_emitted"]
    assert phantom == [], f"late-bucket miss must not raise a phantom finding: {phantom}"
