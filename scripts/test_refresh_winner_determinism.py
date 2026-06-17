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

import ast
import copy
import importlib
import multiprocessing
import re
import sys
import types
from concurrent.futures import ProcessPoolExecutor as RealProcessPoolExecutor
from concurrent.futures import Future
from concurrent.futures.process import BrokenProcessPool
from datetime import datetime, timedelta
from pathlib import Path

import pytest

RUN_TS = datetime(2026, 6, 8, 12, 30, 45, 123456)


def _shim_key(k: str) -> bool:
    return (
        k == "sqlalchemy"
        or k.startswith("sqlalchemy.")
        or k == "src"
        or k.startswith("src.")
        or k == "refresh_winner_scores"
    )


@pytest.fixture(autouse=True)
def _restore_sys_modules():
    """install_import_shims() installs inert `sqlalchemy`/`src.*` fakes into
    sys.modules with no restore. Snapshot + restore around each test so this file
    can't silently pollute co-collected engine tests on dora's real venv
    (pr-test-analyzer C1, #533). Each test re-installs its own shims, so cleaning
    up AFTER never starves the test body."""
    before = {k: sys.modules[k] for k in list(sys.modules) if _shim_key(k)}
    try:
        yield
    finally:
        for k in [k for k in list(sys.modules) if _shim_key(k)]:
            sys.modules.pop(k, None)
        sys.modules.update(before)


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

    # refresh_winner_scores.py imports `from src.live.session import get_session_config`
    # at MODULE LOAD (used only inside run_backtest_on_window, which every test
    # monkeypatches), so the shim only needs the symbol to EXIST for the import to
    # succeed. Without these two modules the whole module import raises
    # ModuleNotFoundError and every import_refresh_module() test fails (#617).
    live = types.ModuleType("src.live")
    live.__path__ = []
    sys.modules["src.live"] = live

    session = types.ModuleType("src.live.session")
    session.get_session_config = lambda *a, **k: None
    sys.modules["src.live.session"] = session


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


# ─────────────────────────────────────────────────────────────────────────────
# #533 / #531 — idle-in-transaction leak root-fix (root fix 2: producer hygiene).
#
# The leak: a winner-refresh ran a multi-minute backtest INSIDE the open persist
# `with get_db()` transaction, so the connection sat `idle in transaction` for the
# whole run, held locks, and pile-blocked DDL on the live tables. The fix hoists ALL
# compute into `compute_winner_results(...)` called BEFORE the persist transaction
# opens — the persist loop now only does fast INSERT/UPDATE inside the transaction.
# ─────────────────────────────────────────────────────────────────────────────


def _ok_winners() -> list[dict]:
    """The non-error synthetic winners (force_error winner stripped)."""
    return [w for w in synthetic_winners() if not w["parameters"].get("force_error")]


def test_compute_winner_results_workers1_one_per_winner_in_order(monkeypatch):
    """workers==1 returns exactly one computed result per winner, in input order,
    and preserves per-winner compute errors as that winner's error dict."""
    refresh = import_refresh_module()
    monkeypatch.setattr(refresh, "run_backtest_on_window", fake_run_backtest_on_window)

    winners = synthetic_winners()  # includes the force_error winner at index 1
    results = refresh.compute_winner_results(winners, "manual", RUN_TS, 1)

    assert len(results) == len(winners)
    assert results[1].get("error") == "fresh: synthetic failure"  # error passthrough
    assert results[0].get("error") is None and results[2].get("error") is None
    # Order is positional (results[i] ↔ winners[i]).
    assert results[0]["winner_id"] == "winner-001"
    assert results[2]["winner_id"] == "winner-003"


def test_compute_happens_before_persist_transaction_opens(monkeypatch):
    """THE leak-fix invariant: every backtest compute completes BEFORE the first DB
    write of the persist transaction — no compute runs while a transaction is open.

    Mirrors main()'s order exactly: compute_winner_results(...) THEN `with get_db()`.
    A shared event log proves all 'compute' events precede the first 'execute'."""
    refresh = import_refresh_module()
    events: list[str] = []

    def recording_backtest(*args, **kwargs):
        events.append("compute")
        return fake_run_backtest_on_window(*args, **kwargs)

    monkeypatch.setattr(refresh, "run_backtest_on_window", recording_backtest)
    winners = _ok_winners()

    # main() step 1: compute ALL scores before opening the persist transaction.
    computed_results = refresh.compute_winner_results(winners, "manual", RUN_TS, 1)

    class RecordingDb(FakeDb):
        def execute(self, sql, params=None):
            events.append("execute")
            return super().execute(sql, params)

    # main() step 2: persist loop — consumes precomputed results, NEVER computes here.
    db = RecordingDb()
    for i, _w in enumerate(winners, 1):
        computed = computed_results[i - 1]
        refresh.persist_winner_scores(db, winners[i - 1], computed)
    db.commit()

    assert "execute" in events, "persist loop never wrote — test is vacuous"
    first_execute = events.index("execute")
    total_compute = events.count("compute")
    # Each winner triggers several backtest windows (fresh/forward/recent), so compute
    # count > winner count — the invariant is that ALL of them land before the first
    # persist write (no backtest inside the open transaction).
    assert total_compute >= len(winners)
    assert "compute" not in events[first_execute:]
    assert events[:first_execute].count("compute") == total_compute


def test_compute_winner_results_does_not_touch_the_db(monkeypatch):
    """compute_winner_results is DB-independent (the proof it's hoisted out of any
    transaction): it returns full results even if acquiring a DB session would fail."""
    refresh = import_refresh_module()
    monkeypatch.setattr(refresh, "run_backtest_on_window", fake_run_backtest_on_window)

    def exploding_get_db(*_a, **_k):
        raise AssertionError("compute_winner_results must not open a DB session")

    monkeypatch.setattr(refresh, "get_db", exploding_get_db)
    winners = _ok_winners()
    results = refresh.compute_winner_results(winners, "manual", RUN_TS, 1)
    assert len(results) == len(winners)
    assert all(r.get("error") is None for r in results)


def _worker_fn_source() -> str:
    """Source of bulk_refresh_winners' fork-worker function (the persist loop)."""
    src = (Path(__file__).resolve().parent / "bulk_refresh_winners.py").read_text()
    tree = ast.parse(src)
    fn = next(
        n for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef) and n.name == "_worker_process_instruments"
    )
    return ast.get_source_segment(src, fn)


def test_bulk_refresh_commit_is_not_modulo_gated():
    """bulk_refresh_winners root-fix: the worker commits per-winner so the connection
    returns to `idle` (not `idle in transaction`) during each backtest. The old
    `summary["processed"] % 20 == 0` gate held the transaction open across ~20
    backtests. Assert NO modulo-gated commit (`% <int> == 0`) survives in the worker
    and an unconditional commit exists — robust to renaming the batch constant
    (pr-test-analyzer B1). (The fork-worker persist loop has no cheap behavioural
    seam; the authoritative behavioural proof is the evening dora `pg_stat_activity`
    check during a live refresh — see RUNBOOK 'Postgres idle in transaction'.)"""
    worker_src = _worker_fn_source()
    # No `% <int> == 0` modulo gate anywhere in the worker (would re-introduce batching).
    assert not re.search(r"%\s*\d+\s*==\s*0", worker_src), \
        "a modulo-gated commit survives in the worker — the idle-in-txn window is back"
    # And an unconditional per-winner commit is present.
    assert "db.commit()" in worker_src


def test_main_persist_block_runs_no_compute_and_savepoints_each_winner():
    """Binds the leak-fix to main()'s ACTUAL structure (pr-test-analyzer A1): a
    regression that re-inlines a backtest into main()'s persist `with get_db()` loop
    is the exact #533 bug, and the behavioural ordering test (which hardcodes the
    order) would stay green through it. This AST guard fails if compute returns to the
    persist transaction, and also asserts each winner is persisted inside a SAVEPOINT
    (`db.begin_nested()`) so one error can't poison the batch (Forge MED-1)."""
    src = (Path(__file__).resolve().parent / "refresh_winner_scores.py").read_text()
    tree = ast.parse(src)
    main_fn = next(
        n for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef) and n.name == "main"
    )

    def _is_get_db_with(node: ast.With) -> bool:
        return any(
            isinstance(it.context_expr, ast.Call)
            and isinstance(it.context_expr.func, ast.Name)
            and it.context_expr.func.id == "get_db"
            for it in node.items
        )

    def _call_names(node: ast.AST) -> set[str]:
        names: set[str] = set()
        for c in ast.walk(node):
            if isinstance(c, ast.Call):
                if isinstance(c.func, ast.Attribute):
                    names.add(c.func.attr)
                elif isinstance(c.func, ast.Name):
                    names.add(c.func.id)
        return names

    # The persist block = the `with get_db()` in main() that calls persist_winner_scores.
    persist_block = next(
        (n for n in ast.walk(main_fn)
         if isinstance(n, ast.With) and _is_get_db_with(n)
         and "persist_winner_scores" in _call_names(n)),
        None,
    )
    assert persist_block is not None, "no persist `with get_db()` block found in main()"

    calls = _call_names(persist_block)
    # NO backtest compute inside the open persist transaction (the #533 leak class).
    for forbidden in ("compute_winner_scores", "compute_all_winner_scores",
                      "compute_winner_results"):
        assert forbidden not in calls, \
            f"{forbidden}() is called inside main()'s persist transaction — #533 leak reintroduced"
    # Each winner persisted inside a SAVEPOINT (Forge MED-1 transaction-poison guard).
    assert "begin_nested" in calls, \
        "persist loop must wrap each winner in db.begin_nested() (SAVEPOINT)"


# ─────────────────────────────────────────────────────────────────────────────
# #614 fork-pool hardening (#617) — fix 2: inline-fallback error-defer cap.
#
# #614 fix 1 (null the executor after a break so later chunks go serial) is N/A for
# refresh_winner_scores: it submits ALL winners in a SINGLE batch under one
# `with ProcessPoolExecutor` block (no chunk loop reusing a dead executor). Fix 2 —
# the inline fallback attempts each winner EXACTLY ONCE and error-defers a winner
# whose inline recompute RAISES (a deterministic native crash/OOM surfacing in the
# parent), instead of propagating and taking the whole run down — is the applicable
# property and is locked below.
# ─────────────────────────────────────────────────────────────────────────────


def test_inline_fallback_caps_at_one_retry_and_error_defers(monkeypatch):
    """#614 fix 2: after the pool dies, a winner whose INLINE recompute raises is
    error-deferred (`inline-fallback:` error) — attempted exactly ONCE, never re-raised
    (a deterministic crash in the parent would otherwise abort every remaining winner)."""
    refresh = import_refresh_module()
    monkeypatch.setattr(refresh, "run_backtest_on_window", fake_run_backtest_on_window)

    real_compute = refresh.compute_winner_scores
    inline_calls: dict[str, int] = {}

    def flaky_compute(winner, trigger, run_ts):
        wid = str(winner["id"])
        inline_calls[wid] = inline_calls.get(wid, 0) + 1
        if wid == "winner-003":
            raise RuntimeError("deterministic inline crash")
        return real_compute(winner, trigger, run_ts)

    monkeypatch.setattr(refresh, "compute_winner_scores", flaky_compute)
    # Pool dies on every future → ALL winners take the inline path (BrokenPoolExecutor.submit
    # never calls the fn, so inline_calls counts ONLY the inline recompute attempts).
    monkeypatch.setattr(refresh, "ProcessPoolExecutor", BrokenPoolExecutor)

    winners = synthetic_winners()
    results = refresh.compute_all_winner_scores(winners, "manual", RUN_TS, workers=4)

    assert len(results) == len(winners)
    assert all(r is not None for r in results)  # no silent drop
    # winner-003 raised inline → error-deferred (NOT propagated), feeds the alarm.
    assert results[2]["error"] == "inline-fallback: deterministic inline crash"
    # Exactly ONE inline attempt for the crashing winner — the cap (no retry storm).
    assert inline_calls["winner-003"] == 1
    # Siblings still compute: winner-001 clean, winner-002 is the clean compute-error path.
    assert results[0].get("error") is None
    assert results[1].get("error") == "fresh: synthetic failure"


def test_bulk_worker_error_defers_per_winner_not_propagates():
    """#614 fix 2 (bulk analog, #617): bulk_refresh_winners uses mp.Pool.map (one task per
    worker), NOT a ProcessPoolExecutor with inline recompute — so fix 1 (null the executor
    after a break) is N/A. Fix 2's property must hold: a deterministic per-winner crash is
    ERROR-DEFERRED inside the worker (errors += 1; continue / return None) and NEVER re-raised
    out of pool.map — main() wraps pool.map in nothing, so an escaping exception aborts the
    whole money-path refresh run.

    Three asserts that are each load-bearing (pr-test/Forge mutation-checked the prior
    try-presence-only version as verified-by-coincidence):
      1. The worker contains NO `raise` at all — a per-winner crash must be swallowed, never
         re-propagated. Kills the `except: return None` → `except: raise` mutation (which the
         old try-ancestor check passed through).
      2. Every raise-capable per-winner call (strategy load, data load, backtester construct,
         backtest .run(), each _run_window() invocation) is inside a try. Kills "delete a guard".
      3. The error-defer telemetry is intact (errors counter + continue + returns a summary)."""
    worker_src = _worker_fn_source()
    tree = ast.parse(worker_src)

    # (1) The worker NEVER re-raises out to pool.map.
    raises = [n for n in ast.walk(tree) if isinstance(n, ast.Raise)]
    assert not raises, (
        "_worker_process_instruments contains a `raise` — a per-winner crash would escape "
        "pool.map and abort the whole run; per-winner failures must error-defer, not propagate"
    )

    # (2) Every raise-capable per-winner call is inside a try.
    def _is_target(call: ast.Call) -> bool:
        if isinstance(call.func, ast.Name):
            return call.func.id in {"VectorizedBacktester", "_run_window", "get_strategy"}
        if isinstance(call.func, ast.Attribute):
            return call.func.attr in {"run", "get_data", "get_multi_timeframe_data"}
        return False

    targets = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and _is_target(n)]
    assert targets, "no raise-capable per-winner calls found in worker — test is vacuous"

    def _has_try_ancestor(target: ast.AST) -> bool:
        # Guarded == inside a try BODY (not its except/else/finally — a call living in a
        # handler is NOT protected by that try). Forge re-verify LOW: walking the whole
        # Try node would count a handler-resident call as guarded.
        return any(
            isinstance(node, ast.Try)
            and any(c is target for stmt in node.body for c in ast.walk(stmt))
            for node in ast.walk(tree)
        )

    unguarded = [
        (t.func.id if isinstance(t.func, ast.Name) else t.func.attr)
        for t in targets if not _has_try_ancestor(t)
    ]
    assert not unguarded, (
        f"raise-capable per-winner call(s) not inside a try: {unguarded} — a crash there "
        "would propagate out of pool.map and abort the whole run"
    )

    # (3) Error-defer telemetry intact.
    assert 'summary["errors"] += 1' in worker_src  # per-winner failure is counted...
    assert "continue" in worker_src                # ...and skipped
    assert "return summary" in worker_src          # worker returns rather than propagating
