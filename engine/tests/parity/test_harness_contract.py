"""Self-tests that keep the #1901 replay harness honest.

1. ``live_tick`` re-sequences the per-strategy section of ``StrategyExecutor.run``
   (run() is a daemon loop with no injectable tick).  Pin the production call
   order against the source so a reordered or newly inserted gate in run() fails
   here instead of silently making the replay unrepresentative.
2. The conftest ``ib_async`` stub engages only when the real package is absent,
   and the executor still imports (so parity assertions execute, not skip).
"""
from __future__ import annotations

import inspect
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

ENGINE = Path(__file__).resolve().parents[2]

# Production order inside run()'s per-tick body (subset the harness replays).
RUN_ORDER = [
    "self._snapshot_session_flatten_candidates()",
    "await self._process_pending_next_bar_entries()",
    "strategy.session and not strategy.session.can_enter()",
    "strategy.sim_account_id in self._eval_pending_sim_accounts",
    "strategy.orphan_quarantined_at is not None",
    'self._daily_loss_latch_blocks_entry(strategy, "signal")',
    'self._dll_mark_stale_blocks_entry(strategy, "signal")',
    "self.risk.can_trade(",
    "self._failure_pause_until.get(strategy.id, 0)",
    "self._live_only_entry_block(",
    "await self.generate_signal(strategy)",
    "self._stale_tick_entry_block(strategy)",
    "await self._dispatch_collected(to_dispatch)",
]

HARNESS_ORDER = [
    "ex._snapshot_session_flatten_candidates()",
    "await ex._process_pending_next_bar_entries()",
    "strategy.session and not strategy.session.can_enter(now_et)",
    "strategy.sim_account_id in ex._eval_pending_sim_accounts",
    "strategy.orphan_quarantined_at is not None",
    'ex._daily_loss_latch_blocks_entry(strategy, "signal")',
    'ex._dll_mark_stale_blocks_entry(strategy, "signal")',
    "ex.risk.can_trade(",
    "ex._failure_pause_until.get(strategy.id, 0)",
    "ex._live_only_entry_block(",
    "await ex.generate_signal(strategy)",
    "ex._stale_tick_entry_block(strategy)",
    "await ex._dispatch_collected(",
]


def _assert_in_order(source: str, needles: list[str], where: str) -> None:
    pos = -1
    for needle in needles:
        nxt = source.find(needle, pos + 1)
        assert nxt != -1, f"{where}: {needle!r} missing or out of order (after offset {pos})"
        pos = nxt


def test_run_loop_gate_order_matches_harness():
    from src.live.executor import StrategyExecutor
    from tests.parity import harness

    run_src = inspect.getsource(StrategyExecutor.run)
    # Anchor at the per-tick session-flatten snapshot so earlier startup code
    # (warmup, dispatcher registration) cannot satisfy the needles by accident.
    anchor = run_src.find("_preclose_flatten_attempted = self._snapshot_session_flatten_candidates()")
    assert anchor != -1, "run(): pre-close session-flatten snapshot moved; re-audit live_tick"
    _assert_in_order(run_src[anchor:], RUN_ORDER, "StrategyExecutor.run")
    _assert_in_order(inspect.getsource(harness.live_tick), HARNESS_ORDER, "harness.live_tick")


def test_run_loop_has_no_unreplayed_entry_gate():
    """Any new `continue` gate between can_enter and generate_signal must be added to live_tick."""
    from src.live.executor import StrategyExecutor

    run_src = inspect.getsource(StrategyExecutor.run)
    start = run_src.find("if strategy.session and not strategy.session.can_enter():")
    end = run_src.find("trade_signal = await self.generate_signal(strategy)")
    assert 0 < start < end
    body = run_src[start:end]
    # Each block reason the harness reproduces; an unknown new one fails here.
    known = {
        "eval_settlement_pending", "orphan_quarantined", "daily_loss_latched",
        "dll_mark_stale", "max_entries_per_day",
    }
    import re

    reasons = set(re.findall(r'_dbg_risk_reasons\[strategy\.id\] = "([a-z_]+)"', body))
    assert reasons <= known, f"run() gained entry gate(s) the replay does not model: {reasons - known}"


def test_ib_async_stub_engages_only_when_package_absent():
    """In a subprocess with ib_async blocked, the executor must still import via the stub."""
    code = textwrap.dedent(
        """
        import importlib.abc, sys
        class _Block(importlib.abc.MetaPathFinder):
            def find_spec(self, name, path=None, target=None):
                if name == "ib_async" or name.startswith("ib_async."):
                    raise ImportError("blocked for #1901 stub test")
                return None
        sys.meta_path.insert(0, _Block())
        sys.path.insert(0, ".")
        import tests.parity.conftest as c
        assert c.IB_ASYNC_STUBBED is True, "stub not installed when ib_async absent"
        import src.live.executor as ex
        assert getattr(sys.modules["ib_async"], "__parity_stub__", False)
        try:
            sys.modules["ib_async"].IB()
        except RuntimeError:
            pass
        else:
            raise AssertionError("stub IB() must refuse to construct")
        print("STUB_OK")
        """
    )
    env = dict(os.environ, PYTHONPYCACHEPREFIX=os.environ.get("PYTHONPYCACHEPREFIX", "/tmp/parity-pycache"))
    proc = subprocess.run([sys.executable, "-c", code], cwd=ENGINE, capture_output=True, text=True, env=env, timeout=120)
    assert proc.returncode == 0 and "STUB_OK" in proc.stdout, proc.stdout + proc.stderr


def test_real_ib_async_is_not_shadowed_when_installed():
    from tests.parity import conftest as c

    try:
        import ib_async  # noqa: F401
    except ImportError:
        pytest.fail("unreachable: conftest installs a stub when ib_async is absent")
    if c.IB_ASYNC_STUBBED:
        assert getattr(sys.modules["ib_async"], "__parity_stub__", False)
    else:
        assert not getattr(sys.modules["ib_async"], "__parity_stub__", False)


# Per-tick calls whose ORDER decides behaviour (fills → flatten snapshot →
# reconcile → new-candidate snapshot → next-bar entries → signal → dispatch).
PER_TICK_CALLS = ("_check_fills", "_snapshot_session_flatten_candidates", "_reconcile_positions",
                  "_process_pending_next_bar_entries", "generate_signal", "_dispatch_collected")


def run_per_tick_sequence() -> list[str]:
    """The complete ordered sequence of PER_TICK_CALLS inside run()'s loop body."""
    import re

    from src.live.executor import StrategyExecutor

    run_src = inspect.getsource(StrategyExecutor.run)
    body = run_src[run_src.index("while self.running:"):]
    return [m.group(1) for m in re.finditer(r"self\.(%s)\(" % "|".join(PER_TICK_CALLS), body)]


def test_run_per_tick_sequence_is_the_one_the_replay_models():
    assert run_per_tick_sequence() == [
        "_check_fills", "_snapshot_session_flatten_candidates", "_reconcile_positions",
        "_snapshot_session_flatten_candidates", "_process_pending_next_bar_entries",
        "generate_signal", "_dispatch_collected",
    ], "run() per-tick order changed; re-audit LiveReplay.step / live_tick"


async def _traced_real_replay(monkeypatch):
    import pandas as pd

    from src.live.executor import StrategyExecutor
    from tests.parity.cases import replay_live
    from tests.parity.test_broker_adverse_1901 import _mr_case

    trace: list[tuple[str, object]] = []
    # The replay calls _check_fills_crosstrade (run()'s _check_fills throttles on
    # wall time and then routes to it for CrossTrade).
    traced = {name: name for name in PER_TICK_CALLS if name != "_check_fills"}
    traced["_check_fills_crosstrade"] = "_check_fills"
    for attr, name in traced.items():
        real = getattr(StrategyExecutor, attr)
        if inspect.iscoroutinefunction(real):
            async def wrapper(self, *a, __real=real, __name=name, **k):
                trace.append((__name, None))
                return await __real(self, *a, **k)
        else:
            def wrapper(self, *a, __real=real, __name=name, **k):
                trace.append((__name, None))
                return __real(self, *a, **k)
        monkeypatch.setattr(StrategyExecutor, attr, wrapper)
    await replay_live(_mr_case(), monkeypatch, real_reconcile=True, end_label=pd.Timestamp("2026-10-06 13:00"))
    ticks, cur = [], None
    for name, _ in trace:
        if name == "_check_fills":
            cur = [name]
            ticks.append(cur)
        elif cur is not None:
            cur.append(name)
    return ticks


@pytest.mark.asyncio
async def test_real_reconcile_replay_matches_the_complete_run_sequence(monkeypatch):
    """Every replayed tick is run()'s sequence with only the conditional calls
    (reconcile when due; signal/dispatch when the gates pass) left out — never
    reordered — and fully-loaded ticks reproduce it exactly."""
    prod = run_per_tick_sequence()
    ticks = await _traced_real_replay(monkeypatch)
    assert len(ticks) > 50
    optional = {"_reconcile_positions", "generate_signal", "_dispatch_collected"}
    for seq in ticks:
        # run()'s sequence minus exactly the optional calls this tick did not make.
        expected = [c for c in prod if c not in optional or c in seq]
        assert seq == expected, f"replayed tick order {seq} != run() order {expected}"
    assert any(seq == prod for seq in ticks), "no tick exercised the complete run() sequence"


@pytest.mark.asyncio
async def test_sol_r2_probe_reconcile_runs_between_the_flatten_snapshots(monkeypatch):
    """Sol r2: the replay used to reconcile BEFORE the session-flatten snapshot;
    run() takes the snapshot first (reconcile must not delay a close deadline) and
    a second, new-candidates-only snapshot after it."""
    ticks = await _traced_real_replay(monkeypatch)
    reconciled = [seq for seq in ticks if "_reconcile_positions" in seq]
    assert reconciled
    for seq in reconciled:
        r = seq.index("_reconcile_positions")
        assert seq[:r] == ["_check_fills", "_snapshot_session_flatten_candidates"], seq
        assert seq[r + 1] == "_snapshot_session_flatten_candidates", seq


# Production decision logic the real_reconcile replay must run UNSTUBBED. Only
# NT-feed/broker seams and receipt/page writers may be replaced (see
# harness._install_real_reconcile_seams).
REAL_RECONCILE_UNSTUBBED = (
    "_check_fills_crosstrade", "_quarantine_unconfirmed_entry", "_clear_orphan_state",
    "_quarantine_orphan", "_reconcile_positions", "_create_position", "_preflight_ct_entry_booking",
    "_pending_entry_open_position_match", "_resolve_entry_fill_price", "_lookup_broker_fill_time",
    "_try_nt_entry_only_recovery", "_try_nt_execution_recovery", "_close_position",
    "_lookup_bound_entry_fills",
)


def test_real_reconcile_seams_do_not_stub_decision_logic(monkeypatch):
    from tests.parity import harness as H

    store = H.SeatStore(seat_id=1901, strategy_type="mr", instrument_id="NQ.v.0", params={})
    clock = H.ReplayClock(__import__("pandas").Timestamp("2026-10-06 12:00"))
    broker = H.FakeNinjaTrader(tick_size=0.25, fill_model=H.declared_fill_model("NQ"), clock=clock)
    ex = H.build_executor(monkeypatch, store=store, feed=H.FakeFeed({}), broker=broker,
                          recorder=H.LiveRecorder(), real_reconcile=True)
    stubbed = sorted(n for n in REAL_RECONCILE_UNSTUBBED if n in ex.__dict__)
    assert stubbed == [], f"real_reconcile replay stubs production decision logic: {stubbed}"
