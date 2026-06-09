"""
Determinism test for refresh_winner_scores.

The script imports engine modules at module load, so this test installs literal
sys.modules shims before importing it. Backtests are replaced with a deterministic
module-level fake keyed by strategy, instrument, and date-window bucket. The
workers=4 run uses real child processes when the host permits ProcessPoolExecutor:
the test patches the script's executor to use a fork context so the monkeypatched
fake is inherited by workers instead of needing spawn-time import hooks. In
restricted sandboxes that block process-pool semaphore checks, it falls back to a
minimal inline executor while still exercising the same ordered workers>1 code
path.
"""

from __future__ import annotations

import copy
import importlib
import multiprocessing
import sys
import types
from concurrent.futures import ProcessPoolExecutor as RealProcessPoolExecutor
from concurrent.futures import Future
from concurrent.futures.process import BrokenProcessPool
from datetime import datetime, timedelta
from pathlib import Path

RUN_TS = datetime(2026, 6, 8, 12, 30, 45, 123456)


def install_import_shims() -> None:
    sqlalchemy = types.ModuleType("sqlalchemy")
    sqlalchemy.text = lambda sql: sql
    sys.modules["sqlalchemy"] = sqlalchemy

    src = types.ModuleType("src")
    src.__path__ = []
    sys.modules["src"] = src

    database = types.ModuleType("src.database")
    database.__path__ = []
    sys.modules["src.database"] = database

    connection = types.ModuleType("src.database.connection")
    connection.get_db = lambda: None

    class _FakeEngine:
        def dispose(self):  # main() calls sync_engine.dispose() before forking
            return None

    connection.sync_engine = _FakeEngine()
    sys.modules["src.database.connection"] = connection

    data = types.ModuleType("src.data")
    data.__path__ = []
    sys.modules["src.data"] = data

    loader = types.ModuleType("src.data.loader")

    class DataLoader:
        pass

    loader.DataLoader = DataLoader
    sys.modules["src.data.loader"] = loader

    strategies = types.ModuleType("src.strategies")
    strategies.get_strategy = lambda strategy_type_id: None
    sys.modules["src.strategies"] = strategies

    backtest = types.ModuleType("src.backtest")
    backtest.__path__ = []
    sys.modules["src.backtest"] = backtest

    vectorized = types.ModuleType("src.backtest.vectorized")

    class VectorizedBacktester:
        pass

    vectorized.VectorizedBacktester = VectorizedBacktester
    sys.modules["src.backtest.vectorized"] = vectorized

    core = types.ModuleType("src.core")
    core.__path__ = []
    sys.modules["src.core"] = core

    apex = types.ModuleType("src.core.apex")

    class ApexPhaseSimulator:
        INSTRUMENT_CONFIG = {}

    apex.ApexPhaseSimulator = ApexPhaseSimulator
    sys.modules["src.core.apex"] = apex


def import_refresh_module():
    install_import_shims()
    scripts_dir = Path(__file__).resolve().parent
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    sys.modules.pop("refresh_winner_scores", None)
    return importlib.import_module("refresh_winner_scores")


def fake_run_backtest_on_window(
    strategy_type_id: str,
    instrument_id: str,
    params: dict,
    data_start: datetime | None = None,
    data_end: datetime | None = None,
) -> dict:
    if params.get("force_error"):
        return {"error": "synthetic failure"}

    if data_start is None:
        bucket = "fresh"
        bucket_offset = 0
    elif data_start == RUN_TS - timedelta(days=30):
        bucket = "recent"
        bucket_offset = 200
    else:
        bucket = "forward"
        bucket_offset = 100

    stable = sum(ord(ch) for ch in f"{strategy_type_id}:{instrument_id}:{bucket}")
    total_trades = 12 + stable % 9
    net_profit = float(500 + bucket_offset + stable % 70)
    max_drawdown = float(100 + stable % 30)
    wins = 6 + stable % 5
    win_rate = float(wins / total_trades)
    profit_factor = float(1.2 + (stable % 10) / 10)

    return {
        "total_trades": total_trades,
        "net_profit": net_profit,
        "win_rate": win_rate,
        "profit_factor": profit_factor,
        "max_drawdown": max_drawdown,
        "avg_trade": float(net_profit / total_trades),
        "data_start": datetime(2026, 1, 1) + timedelta(days=bucket_offset),
        "data_end": datetime(2026, 2, 1) + timedelta(days=bucket_offset),
        "data_days": 31,
    }


class FakeDb:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    def execute(self, sql, params=None):
        self.calls.append((str(sql), copy.deepcopy(params or {})))
        return self

    def commit(self) -> None:
        return None


class ForkProcessPoolExecutor(RealProcessPoolExecutor):
    def __init__(self, *args, **kwargs):
        kwargs.setdefault("mp_context", multiprocessing.get_context("fork"))
        super().__init__(*args, **kwargs)


def identity(value: int) -> int:
    return value


def fork_process_pool_available() -> bool:
    if "fork" not in multiprocessing.get_all_start_methods():
        return False
    try:
        with ForkProcessPoolExecutor(max_workers=1) as executor:
            return executor.submit(identity, 1).result(timeout=10) == 1
    except (NotImplementedError, OSError, PermissionError):
        return False


class InlineExecutor:
    """Fallback executor for sandboxes without fork. Returns REAL resolved Futures
    so the production `as_completed(...)` path works identically (no fake future)."""

    def __init__(self, *args, **kwargs):
        return None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False

    def submit(self, fn, *args):
        f: Future = Future()
        try:
            f.set_result(fn(*args))
        except Exception as e:  # noqa: BLE001
            f.set_exception(e)
        return f


class BrokenPoolExecutor:
    """Simulates a pool that dies: every future resolves to BrokenProcessPool, so
    the production code must recompute ALL winners inline (no silent drop)."""

    def __init__(self, *args, **kwargs):
        return None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False

    def submit(self, fn, *args):
        f: Future = Future()
        f.set_exception(BrokenProcessPool("simulated worker death"))
        return f


def synthetic_winners() -> list[dict]:
    return [
        {
            "id": "winner-001",
            "strategy_type_id": "trend",
            "instrument_id": "ES.v.0",
            "parameters": {"tp_ticks": 40, "sl_ticks": 20},
            "apex_potential_score": 80.0,
            "created_at": datetime(2026, 3, 1),
            "status": "validated",
        },
        {
            "id": "winner-002",
            "strategy_type_id": "mr",
            "instrument_id": "NQ.v.0",
            "parameters": {"tp_ticks": 20, "sl_ticks": 12, "force_error": True},
            "apex_potential_score": 55.0,
            "created_at": datetime(2026, 3, 2),
            "status": "validated",
        },
        {
            "id": "winner-003",
            "strategy_type_id": "orb",
            "instrument_id": "CL.v.0",
            "parameters": {"tp_ticks": 30, "sl_ticks": 18},
            "apex_potential_score": 70.0,
            "created_at": datetime(2026, 3, 3),
            "status": "validated",
        },
    ]


def run_compute_persist_pipeline(refresh, winners: list[dict], workers: int) -> list[dict]:
    db = FakeDb()
    if workers == 1:
        computed_results = [
            refresh.compute_winner_scores(winner, "manual", RUN_TS)
            for winner in winners
        ]
    else:
        computed_results = refresh.compute_all_winner_scores(
            winners, "manual", RUN_TS, workers
        )

    for winner, computed in zip(winners, computed_results):
        if computed.get("error"):
            continue
        refresh.persist_winner_scores(db, winner, computed)
    db.commit()
    return [params for _sql, params in db.calls]


def test_worker_count_does_not_change_persisted_payloads(monkeypatch):
    refresh = import_refresh_module()
    monkeypatch.setattr(refresh, "run_backtest_on_window", fake_run_backtest_on_window)
    # Production uses "spawn" (deadlock-safe), but spawn re-imports the module fresh
    # and would lose the monkeypatched fake. Force "fork" here so workers inherit the
    # fake via the forked address space; determinism is a property of the pure compute
    # fn, independent of start method. No-fork sandboxes fall back to an inline executor.
    if fork_process_pool_available():
        monkeypatch.setattr(refresh, "_MP_START_METHOD", "fork")
    else:
        monkeypatch.setattr(refresh, "ProcessPoolExecutor", InlineExecutor)

    winners = synthetic_winners()
    sequential_payloads = run_compute_persist_pipeline(refresh, winners, workers=1)
    parallel_payloads = run_compute_persist_pipeline(refresh, winners, workers=4)

    assert sequential_payloads == parallel_payloads
    assert len(sequential_payloads) == 4
    assert [payload["wid"] for payload in sequential_payloads if "wid" in payload] == [
        "winner-001",
        "winner-003",
    ]
    assert all(
        payload.get("now", payload.get("computed_at")) == RUN_TS
        for payload in sequential_payloads
    )


def test_pool_break_recomputes_inline_deterministically(monkeypatch):
    """If the worker pool dies (BrokenProcessPool), every winner is recomputed
    inline and the persisted payloads are IDENTICAL to the all-sequential run —
    one OOM'd worker can never silently drop or mass-error its siblings."""
    refresh = import_refresh_module()
    monkeypatch.setattr(refresh, "run_backtest_on_window", fake_run_backtest_on_window)

    winners = synthetic_winners()
    sequential_payloads = run_compute_persist_pipeline(refresh, winners, workers=1)

    # Force the pool to die on every future; the fallback must fill all results.
    monkeypatch.setattr(refresh, "ProcessPoolExecutor", BrokenPoolExecutor)
    broken = refresh.compute_all_winner_scores(winners, "manual", RUN_TS, workers=4)
    assert len(broken) == len(winners)
    assert all(r is not None for r in broken)
    # winner-002 carries force_error → its inline recompute is a clean compute error
    # (NOT a "worker:"/"inline-fallback:" infra error); the others compute normally.
    assert broken[1].get("error") == "fresh: synthetic failure"
    assert broken[0].get("error") is None and broken[2].get("error") is None

    # And the end-to-end persisted payloads match the sequential run byte-for-byte.
    db = FakeDb()
    for winner, computed in zip(winners, broken):
        if computed.get("error"):
            continue
        refresh.persist_winner_scores(db, winner, computed)
    db.commit()
    broken_payloads = [params for _sql, params in db.calls]
    assert broken_payloads == sequential_payloads
