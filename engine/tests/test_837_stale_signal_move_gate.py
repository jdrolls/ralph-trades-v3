"""Tests for issue #837 — bracket-scaled stale-signal adverse-move gate.

The 30-min staleness ceiling let the live executor market-enter on a signal
whose bar closed up to ~25 min ago; the backtest entered at ``opens[i+1]``
immediately after the signal bar. When a fast instrument runs inside that
window the late fill is a different, worse (chased) trade — adverse selection
on already-run momentum. The fix rejects a candidate entry when the market has
already moved IN THE SIGNAL'S FAVOR past a bracket-scaled tolerance
(``min(k*sl_ticks, tp_ticks/2)``) measured from the signal bar's close.

Two pure helpers encode the decision and are unit-tested directly:
  * ``_stale_signal_move_tolerance_ticks(sl, tp, k)`` — bracket-scaled ceiling,
  * ``_stale_signal_adverse_move_ticks(close, now, is_long, tick)`` — signed
    favorable move (positive => chasing).

Reject iff ``adverse is not None and adverse > tolerance`` (strict; the exact
boundary still ENTERS). Fresh signals (~0 move) and moves AGAINST the signal
(better-than-backtest entry) always pass. Source-wiring guards pin the gate
into generate_signal + the config knob so a reword can't silently disable it.

Pollution-immune (house pattern, see test_586_late_bucket_skip.py): sibling
suites stub sys.modules["pandas"]/["numpy"] with MagicMocks at import time;
drop only those, rebuild only the modules under test.
"""
from __future__ import annotations

import importlib.util
import inspect
import sys
from pathlib import Path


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

import pytest  # noqa: E402

pytest.importorskip("ib_async")  # executor imports ib_async; skip off-VPS.

# Load a PRIVATE copy of the executor (binds the real pandas restored above).
_EXECUTOR_PATH = Path(__file__).resolve().parents[1] / "src" / "live" / "executor.py"
_spec = importlib.util.spec_from_file_location("_t837_live_executor", _EXECUTOR_PATH)
_executor_mod = importlib.util.module_from_spec(_spec)
sys.modules["_t837_live_executor"] = _executor_mod
_spec.loader.exec_module(_executor_mod)

StrategyExecutor = _executor_mod.StrategyExecutor
_tol = _executor_mod._stale_signal_move_tolerance_ticks
_adv = _executor_mod._stale_signal_adverse_move_ticks
_DEFAULT_K = _executor_mod._DEFAULT_STALE_SIGNAL_MOVE_K


# ─────────────────────────────────────────────────────────────────────────
# Tolerance — bracket scaling: min(k*sl_ticks, tp_ticks/2)
# ─────────────────────────────────────────────────────────────────────────


class TestTolerance:
    def test_sl_only_scales_by_k(self):
        # sl=6, k=0.5 -> 3 ticks. No tp -> sl branch alone.
        assert _tol(6, 0, 0.5) == pytest.approx(3.0)

    def test_tp_only_scales_by_half(self):
        assert _tol(0, 20, 0.5) == pytest.approx(10.0)

    def test_takes_the_tighter_of_the_two_bounds(self):
        # k*sl = 0.5*40 = 20 ; tp/2 = 12/2 = 6 -> min is 6 (tp binds).
        assert _tol(40, 12, 0.5) == pytest.approx(6.0)
        # k*sl = 0.5*8 = 4 ; tp/2 = 100/2 = 50 -> min is 4 (sl binds).
        assert _tol(8, 100, 0.5) == pytest.approx(4.0)

    def test_wide_bracket_slow_strategy_keeps_large_window(self):
        # 60m-class wide bracket: sl=200 tp=400 -> min(100, 200) = 100 ticks,
        # i.e. gap catch-up preserved for slow strategies (issue AC).
        assert _tol(200, 400, 0.5) == pytest.approx(100.0)

    def test_disabled_when_k_non_positive(self):
        assert _tol(6, 20, 0.0) is None
        assert _tol(6, 20, -1.0) is None

    def test_none_when_no_bracket(self):
        # bracketless seat — nothing to scale to -> gate does not apply.
        assert _tol(0, 0, 0.5) is None

    def test_default_k_is_half(self):
        assert _DEFAULT_K == pytest.approx(0.5)


# ─────────────────────────────────────────────────────────────────────────
# Adverse move — signed, favorable-direction-only
# ─────────────────────────────────────────────────────────────────────────


class TestAdverseMove:
    TICK = 0.25  # ES-style

    def test_long_price_ran_up_is_positive_chasing(self):
        # long signal close 100.00, now 100.75 -> +3 ticks (chasing higher).
        assert _adv(100.00, 100.75, True, self.TICK) == pytest.approx(3.0)

    def test_long_price_dropped_is_negative_better_entry(self):
        # long signal, price fell -> negative (a strictly better entry): allowed.
        assert _adv(100.00, 99.50, True, self.TICK) == pytest.approx(-2.0)

    def test_short_price_dropped_is_positive_chasing(self):
        # short signal close 100.00, now 99.50 -> +2 ticks (chasing lower).
        assert _adv(100.00, 99.50, False, self.TICK) == pytest.approx(2.0)

    def test_short_price_rose_is_negative_better_entry(self):
        assert _adv(100.00, 100.75, False, self.TICK) == pytest.approx(-3.0)

    def test_no_move_is_zero(self):
        assert _adv(100.00, 100.00, True, self.TICK) == pytest.approx(0.0)

    def test_none_on_bad_tick_size(self):
        assert _adv(100.0, 101.0, True, 0.0) is None
        assert _adv(100.0, 101.0, True, None) is None

    def test_none_on_missing_price(self):
        assert _adv(None, 101.0, True, self.TICK) is None
        assert _adv(100.0, None, True, self.TICK) is None


# ─────────────────────────────────────────────────────────────────────────
# Composed decision: reject iff adverse is not None and adverse > tolerance
# (fresh ENTERS, moved-past REJECTED, exact boundary ENTERS)
# ─────────────────────────────────────────────────────────────────────────


def _rejects(signal_close, now_price, is_long, tick, sl, tp, k):
    tol = _tol(sl, tp, k)
    if tol is None:
        return False
    adv = _adv(signal_close, now_price, is_long, tick)
    return adv is not None and adv > tol


class TestComposedDecision:
    TICK = 0.25
    SL, TP, K = 6, 20, 0.5  # tolerance = min(3, 10) = 3 ticks

    def test_fresh_signal_enters(self):
        # price hasn't moved from the signal bar's close -> ENTER.
        assert _rejects(100.00, 100.00, True, self.TICK, self.SL, self.TP, self.K) is False

    def test_moved_past_long_is_rejected(self):
        # ran +4 ticks (> 3 tol) in the signal's favor -> REJECT.
        assert _rejects(100.00, 101.00, True, self.TICK, self.SL, self.TP, self.K) is True

    def test_moved_past_short_is_rejected(self):
        # short, price fell 4 ticks (> 3 tol) -> REJECT.
        assert _rejects(100.00, 99.00, False, self.TICK, self.SL, self.TP, self.K) is True

    def test_exact_boundary_enters(self):
        # exactly at tolerance (3 ticks = 0.75) -> strict `>` means ENTER.
        assert _rejects(100.00, 100.75, True, self.TICK, self.SL, self.TP, self.K) is False

    def test_one_tick_over_boundary_rejects(self):
        # 3.0001 ticks over -> REJECT (boundary is exact).
        assert _rejects(100.00, 100.7501, True, self.TICK, self.SL, self.TP, self.K) is True

    def test_favorable_move_against_signal_enters(self):
        # long, price fell far -> better-than-backtest entry, never rejected.
        assert _rejects(100.00, 95.00, True, self.TICK, self.SL, self.TP, self.K) is False

    def test_bracketless_seat_never_rejected(self):
        # no bracket -> tolerance None -> gate inert even on a huge move.
        assert _rejects(100.00, 200.00, True, self.TICK, 0, 0, self.K) is False

    def test_disabled_k_never_rejects(self):
        assert _rejects(100.00, 200.00, True, self.TICK, self.SL, self.TP, 0.0) is False


# ─────────────────────────────────────────────────────────────────────────
# Source-wiring guards — pin the gate into generate_signal + config knob
# ─────────────────────────────────────────────────────────────────────────


class TestWiringContracts:
    def test_generate_signal_applies_gate_at_emit_site(self):
        src = inspect.getsource(StrategyExecutor.generate_signal)
        # Greppable EXPECTED-MISS marker (PMC must classify as intentional).
        assert "stale_signal_price_moved_reject:" in src
        # The gate uses the bracket-scaled tolerance helper and rejects (return
        # None) only when adverse move strictly exceeds it.
        assert "_stale_signal_move_tolerance_ticks(" in src
        assert "_stale_signal_adverse_move_ticks(" in src
        assert "> _sig_move_tol_ticks" in src
        # Reject path takes no entry this tick (return None, not continue/break).
        gate_region = src[src.index("stale_signal_price_moved_reject:"):]
        assert "return None" in gate_region
        # Signal-bar close comes from the OHLC frame, NOT the signals frame
        # (which carries only entry_long/entry_short — a KeyError trap).
        assert '_sig_ohlc.loc[bar_time, "Close"]' in src
        # Applied AFTER the dedup-skip continue so skipped bars don't consume it.
        assert src.index("continue  # Skip this bar") < src.index(
            "stale_signal_price_moved_reject:"
        )

    def test_reject_marker_is_dedup_gated_to_first_sighting(self):
        # #837 review (BLOCKING, Forge+Engineer): the overlapping lookback window
        # re-evaluates a lingering chased bar across ticks; without a dedup gate
        # the marker re-emits each tick and PMC over-subtracts, masking real
        # divergences (the #586 HIGH failure mode). The marker MUST be gated on
        # first-sighting (prev_watermark_naive), while the reject (return None)
        # stays unconditional.
        src = inspect.getsource(StrategyExecutor.generate_signal)
        gate_region = src[src.index("_adv_ticks is not None and _adv_ticks >"):]
        assert "_first_sighting" in gate_region
        assert "prev_watermark_naive is None or bt > prev_watermark_naive" in gate_region
        # The INFO marker (the one PMC counts) is inside the first-sighting branch;
        # a re-seen chased bar logs at DEBUG so PMC's per-line subtraction stays
        # 1:1 with distinct rejected signal bars.
        assert "stale_signal_price_moved_reject_reseen:" in gate_region
        # Fail-open lookup miss is surfaced (not silent) — Engineer MEDIUM.
        assert "stale_signal_close_lookup_failed:" in src

    def test_config_knob_present_with_default(self):
        from src import config

        s = config.Settings()
        assert hasattr(s, "ralph_stale_signal_move_k")
        assert s.ralph_stale_signal_move_k == pytest.approx(_DEFAULT_K)

    def test_module_default_mirrors_config_default(self):
        from src import config

        assert _DEFAULT_K == pytest.approx(config.Settings().ralph_stale_signal_move_k)


# ─────────────────────────────────────────────────────────────────────────
# PostMarketCheck integration — the reject marker is an EXPECTED-MISS, NOT a
# phantom fidelity divergence (mirrors #586 late_bucket_skipped handling).
# ─────────────────────────────────────────────────────────────────────────

from datetime import date  # noqa: E402
from unittest import mock  # noqa: E402


def _load_pmc():
    repo_root = Path(__file__).resolve().parents[2]
    script_path = repo_root / "scripts" / "post_market_audit.py"
    spec = importlib.util.spec_from_file_location("post_market_audit", script_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _strategy_tuple(sid: int, instrument: str = "ES.v.0"):
    return (sid, "orb", instrument, "{}", "SimCT-Test")


def _pos_map_with(sid: int, n: int) -> dict:
    return {sid: [{"action": "Buy"}] * n}


class TestPMCExpectedMissWiring:
    def test_reject_marker_subtracted_from_expected_but_not_emitted(self):
        # bt=7, emitted=4 -> raw gap 3; two move-rejects -> reported 1.
        mod = _load_pmc()
        log_info = {
            "signal_emit_by_strategy": {50: 4},
            "suppression_gates_by_strategy": {},
            "stale_signal_move_reject_by_strategy": {50: 2},
        }
        with mock.patch.object(mod, "_is_data_fresh_for_strategy", return_value=("fresh", "ok")):
            records = mod.compute_signal_parity(
                strats=[_strategy_tuple(50)], pos_map=_pos_map_with(50, 4),
                log_info=log_info, bench_strategy_ids=set(),
                target_date=date(2026, 6, 19), run_backtests=True,
                bt_entry_counts={50: 7},
            )
        r = records[0]
        assert r["expected_but_not_emitted_raw"] == 3
        assert r["stale_move_rejects"] == 2
        assert r["expected_but_not_emitted"] == 1

    def test_reject_clamped_at_zero(self):
        mod = _load_pmc()
        log_info = {
            "signal_emit_by_strategy": {51: 2},
            "suppression_gates_by_strategy": {},
            "stale_signal_move_reject_by_strategy": {51: 9},  # > raw gap
        }
        with mock.patch.object(mod, "_is_data_fresh_for_strategy", return_value=("fresh", "ok")):
            records = mod.compute_signal_parity(
                strats=[_strategy_tuple(51)], pos_map=_pos_map_with(51, 2),
                log_info=log_info, bench_strategy_ids=set(),
                target_date=date(2026, 6, 19), run_backtests=True,
                bt_entry_counts={51: 3},
            )
        assert records[0]["expected_but_not_emitted"] == 0

    def test_backcompat_no_reject_markers(self):
        # No move-reject markers -> reported gap byte-identical to raw.
        mod = _load_pmc()
        log_info = {"signal_emit_by_strategy": {52: 5}, "suppression_gates_by_strategy": {}}
        with mock.patch.object(mod, "_is_data_fresh_for_strategy", return_value=("fresh", "ok")):
            records = mod.compute_signal_parity(
                strats=[_strategy_tuple(52)], pos_map=_pos_map_with(52, 3),
                log_info=log_info, bench_strategy_ids=set(),
                target_date=date(2026, 6, 19), run_backtests=True,
                bt_entry_counts={52: 7},
            )
        r = records[0]
        assert r["expected_but_not_emitted"] == 2
        assert r["stale_move_rejects"] == 0

    def test_reject_fully_explains_suppresses_phantom_finding(self):
        # bt=5, emitted=4, one move-reject fully explains the gap -> 0 ->
        # no phantom expected_but_not_emitted finding, even on fresh data.
        mod = _load_pmc()
        log_info = {
            "signal_emit_by_strategy": {53: 4},
            "suppression_gates_by_strategy": {},
            "stale_signal_move_reject_by_strategy": {53: 1},
        }
        with mock.patch.object(mod, "_is_data_fresh_for_strategy", return_value=("fresh", "ok")):
            records = mod.compute_signal_parity(
                strats=[_strategy_tuple(53)], pos_map=_pos_map_with(53, 4),
                log_info=log_info, bench_strategy_ids=set(),
                target_date=date(2026, 6, 19), run_backtests=True,
                bt_entry_counts={53: 5},
            )
        assert records[0]["expected_but_not_emitted"] == 0
        _lines, findings = mod.render_signal_parity(records)
        phantom = [f for f in findings if f.get("subkind") == "expected_but_not_emitted"]
        assert phantom == [], f"move-reject miss must not raise a phantom finding: {phantom}"

    def test_parse_counts_reject_marker_per_line(self, monkeypatch):
        mod = _load_pmc()
        fixture = (
            "2026-06-19 15:30:00,000 INFO src.live.executor "
            "stale_signal_price_moved_reject: strategy_id=60 bar_time=2026-06-19 15:05:00 "
            "bars_ago=3 action=Buy signal_close=5000.0000 now_price=5002.0000 "
            "adverse_move_ticks=8.00 tol_ticks=3.00 sl_ticks=6 tp_ticks=20 move_k=0.500\n"
            "2026-06-19 15:31:00,000 INFO src.live.executor "
            "stale_signal_price_moved_reject: strategy_id=60 bar_time=2026-06-19 15:06:00 "
            "bars_ago=4 action=Sell signal_close=5000.0000 now_price=4997.0000 "
            "adverse_move_ticks=12.00 tol_ticks=3.00 sl_ticks=6 tp_ticks=20 move_k=0.500\n"
        )

        def _fake_run(*_a, **_kw):
            class _R:
                returncode = 0
                stdout = fixture
                stderr = ""
            return _R()

        monkeypatch.setattr("subprocess.run", _fake_run)
        monkeypatch.setattr(mod, "_line_within_mt_day", lambda *a, **kw: True)
        patterns = mod.parse_executor_logs("2026-06-19", target_date=date(2026, 6, 19))
        assert patterns["stale_signal_move_reject_by_strategy"][60] == 2
