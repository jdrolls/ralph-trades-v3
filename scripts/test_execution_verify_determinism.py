"""
Determinism tests for execution_verify parallel scorer plumbing.

Imports are shimmed so these tests do not need sqlalchemy, pandas, numpy, or the
engine venv. The expensive DB/data-dependent compute function is monkeypatched
with a pure deterministic fake keyed by seat id.
"""

from __future__ import annotations

import copy
import importlib
import multiprocessing
import sys
import types
from concurrent.futures import Future
from concurrent.futures import ProcessPoolExecutor as RealProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from pathlib import Path
from types import SimpleNamespace

import pytest


def _shim_key(k: str) -> bool:
    return (
        k == "sqlalchemy"
        or k.startswith("sqlalchemy.")
        or k == "src"
        or k.startswith("src.")
        or k == "execution_verify"
    )


@pytest.fixture(autouse=True)
def _restore_sys_modules():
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
        def dispose(self):
            return None

    class _FakeSession:
        def close(self):
            return None

    connection.sync_engine = _FakeEngine()
    connection.SyncSessionLocal = lambda: _FakeSession()
    sys.modules["src.database.connection"] = connection

    data = types.ModuleType("src.data")
    data.__path__ = []
    sys.modules["src.data"] = data

    loader = types.ModuleType("src.data.loader")

    class DataLoader:
        pass

    loader.DataLoader = DataLoader
    sys.modules["src.data.loader"] = loader


def import_execution_verify_module():
    install_import_shims()
    scripts_dir = Path(__file__).resolve().parent
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    sys.modules.pop("execution_verify", None)
    return importlib.import_module("execution_verify")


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
    def __init__(self, *args, **kwargs):
        return None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False

    def submit(self, fn, *args):
        future: Future = Future()
        try:
            future.set_result(fn(*args))
        except Exception as exc:  # noqa: BLE001
            future.set_exception(exc)
        return future

    def shutdown(self, *a, **k):
        return None


class BrokenPoolExecutor:
    def __init__(self, *args, **kwargs):
        return None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False

    def submit(self, fn, *args):
        future: Future = Future()
        future.set_exception(BrokenProcessPool("simulated worker death"))
        return future

    def shutdown(self, *a, **k):
        return None


class SubmitPartialBreakExecutor:
    """The first ``ok`` submits succeed (compute synchronously, real result), then submit()
    raises BrokenProcessPool — a deterministic MID-CHUNK break. Used to prove #618 keeps the
    completed pool results and error-defers the remaining gap (without inline recompute)."""
    def __init__(self, ok):
        self._ok = ok
        self._n = 0

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def submit(self, fn, *args):
        if self._n >= self._ok:
            raise BrokenProcessPool("partial worker death")
        self._n += 1
        future: Future = Future()
        try:
            future.set_result(fn(*args))
        except Exception as exc:  # noqa: BLE001
            future.set_exception(exc)
        return future

    def shutdown(self, *a, **k):
        return None


class FakeDb:
    def __init__(self, fail_commit_on: int | None = None) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.commit_count = 0
        self.rollback_count = 0
        self.fail_commit_on = fail_commit_on
        self.rowcount = 1

    def execute(self, sql, params=None):
        self.calls.append((str(sql), copy.deepcopy(params or {})))
        return self

    def commit(self) -> None:
        self.commit_count += 1
        if self.fail_commit_on == self.commit_count:
            raise RuntimeError(f"commit {self.commit_count} failed")

    def rollback(self) -> None:
        self.rollback_count += 1


def args():
    return SimpleNamespace(dry_run=False)


def synthetic_seats() -> list[dict]:
    return [
        {"id": 101, "execution_status": "verifying", "live_roundtrips": [], "window_start": None, "target_date": None},
        {"id": 102, "execution_status": "pending", "live_roundtrips": [], "window_start": None, "target_date": None},
        {"id": 103, "execution_status": "verifying", "live_roundtrips": [], "window_start": None, "target_date": None},
        {"id": 104, "execution_status": "verifying", "live_roundtrips": [], "window_start": None, "target_date": None},
        {"id": 105, "execution_status": "verifying", "live_roundtrips": [], "window_start": None, "target_date": None},
    ]


def fake_seat_verdict(seat, args, slippage_eta):
    sid = int(seat["id"])
    if sid == 103:
        return {
            "id": sid,
            "current_status": seat["execution_status"],
            "status": "verifying",
            "reason": "defer: synthetic uncomputable mark",
            "t0": 0,
            "t1": 0,
            "t2": 0,
            "matched": 0,
            "unmatched_bt": 0,
            "unmatched_live": 0,
            "coverage": 0.0,
            "regimes": 0,
            "pnl_gap": 0.0,
            "is_error_defer": True,
        }
    return {
        "id": sid,
        "current_status": seat["execution_status"],
        "status": "exec_failed" if sid == 102 else "quarantined",
        "reason": f"synthetic verdict {sid}",
        "t0": sid % 3,
        "t1": sid % 5,
        "t2": sid % 7,
        "matched": 20 + sid,
        "unmatched_bt": sid % 2,
        "unmatched_live": sid % 4,
        "coverage": 0.5 + (sid % 10) / 100.0,
        "regimes": 1 + sid % 3,
        "pnl_gap": float(sid) / 10.0,
        "is_error_defer": False,
    }


def run_persist(execution_verify, computed_results, chunk_size, fake_db):
    for offset in range(0, len(computed_results), chunk_size):
        chunk_results = computed_results[offset: offset + chunk_size]
        for result in chunk_results:
            execution_verify.persist_seat_result(fake_db, result, args())
            fake_db.commit()
    return fake_db.calls


def run_commit_bookkeeping(execution_verify, computed_results, fake_db):
    commit_failures = 0
    for result in computed_results:
        if not args().dry_run:
            try:
                execution_verify.persist_seat_result(fake_db, result, args())
                fake_db.commit()
                result["committed"] = True
            except Exception:
                fake_db.rollback()
                commit_failures += 1
                result["committed"] = False
    return commit_failures, computed_results, 1 if commit_failures > 0 else 0


def test_worker_count_does_not_change_seat_verdicts(monkeypatch):
    execution_verify = import_execution_verify_module()
    monkeypatch.setattr(execution_verify, "compute_seat_verdict", fake_seat_verdict)
    if fork_process_pool_available():
        monkeypatch.setattr(execution_verify, "_MP_START_METHOD", "fork")
    else:
        monkeypatch.setattr(execution_verify, "ProcessPoolExecutor", InlineExecutor)

    seats = synthetic_seats()
    one = execution_verify.compute_all_seat_verdicts(seats, args(), 0.10, 1)
    four = execution_verify.compute_all_seat_verdicts(seats, args(), 0.10, 4)

    assert one == four
    assert [r["id"] for r in four] == [seat["id"] for seat in seats]
    assert four[2]["is_error_defer"] is True


def test_persisted_writes_identical_across_workers(monkeypatch):
    execution_verify = import_execution_verify_module()
    monkeypatch.setattr(execution_verify, "compute_seat_verdict", fake_seat_verdict)
    monkeypatch.setattr(execution_verify, "ProcessPoolExecutor", InlineExecutor)

    seats = synthetic_seats()
    one = execution_verify.compute_all_seat_verdicts(seats, args(), 0.10, 1)
    four = execution_verify.compute_all_seat_verdicts(seats, args(), 0.10, 4)

    calls_one = run_persist(execution_verify, one, 2, FakeDb())
    calls_four = run_persist(execution_verify, four, 2, FakeDb())
    calls_large_chunk = run_persist(execution_verify, four, 50, FakeDb())

    assert calls_one == calls_four == calls_large_chunk
    assert [params["sid"] for _sql, params in calls_one] == [101, 102, 102, 103, 104, 105]
    assert calls_one[1][1] == {"sid": 102}


def test_per_seat_commit_bookkeeping_and_escalation(monkeypatch):
    execution_verify = import_execution_verify_module()
    monkeypatch.setattr(execution_verify, "compute_seat_verdict", fake_seat_verdict)

    results = execution_verify.compute_all_seat_verdicts(synthetic_seats(), args(), 0.10, 1)
    commit_failures, marked, rc = run_commit_bookkeeping(
        execution_verify, results, FakeDb(fail_commit_on=2)
    )

    assert commit_failures == 1
    assert rc == 1
    assert [r["committed"] for r in marked] == [True, False, True, True, True]


def test_worker_exception_error_defers_one_seat(monkeypatch):
    execution_verify = import_execution_verify_module()

    def maybe_raise(seat, args, slippage_eta):
        if seat["id"] == 104:
            raise RuntimeError("synthetic boom")
        return fake_seat_verdict(seat, args, slippage_eta)

    monkeypatch.setattr(execution_verify, "compute_seat_verdict", maybe_raise)
    monkeypatch.setattr(execution_verify, "ProcessPoolExecutor", InlineExecutor)

    results = execution_verify.compute_all_seat_verdicts(synthetic_seats(), args(), 0.10, 4)
    by_id = {result["id"]: result for result in results}

    assert by_id[104]["is_error_defer"] is True
    assert by_id[104]["status"] == "verifying"
    assert by_id[104]["reason"].startswith("defer:")
    assert by_id[101]["reason"] == "synthetic verdict 101"
    assert by_id[105]["reason"] == "synthetic verdict 105"


def test_broken_process_pool_error_defers_gap_fail_closed(monkeypatch):
    """#618 fail-closed: on a pool break (every future raises BrokenProcessPool at result),
    the unfilled gap seats are ERROR-DEFERRED in the parent — NEVER recomputed inline. No
    seat dropped, no parent crash, and ZERO inline compute calls."""
    execution_verify = import_execution_verify_module()
    calls = {"n": 0}

    def counting_verdict(seat, args, slippage_eta):
        calls["n"] += 1
        return fake_seat_verdict(seat, args, slippage_eta)

    monkeypatch.setattr(execution_verify, "compute_seat_verdict", counting_verdict)
    monkeypatch.setattr(execution_verify, "ProcessPoolExecutor", BrokenPoolExecutor)
    seats = synthetic_seats()
    broken = execution_verify.compute_all_seat_verdicts(seats, args(), 0.10, 4)

    assert len(broken) == len(seats)
    assert all(result is not None for result in broken)
    for result in broken:
        assert result["is_error_defer"] is True
        assert "pool_broke" in result["reason"]
    # No fn call: BrokenPoolExecutor sets the exception without invoking it, and the fix does
    # NOT inline-recompute. ZERO inline calls.
    assert calls["n"] == 0


def test_partial_pool_break_keeps_completed_defers_gap(monkeypatch):
    """#618: a MID-CHUNK break — the first `ok` seats come back from the pool (completed,
    identical to serial), then the pool dies; the remaining gap seats are error-deferred
    (NOT inline-recomputed). Proves 'keep completed' AND 'error-defer the gap' at once."""
    execution_verify = import_execution_verify_module()
    monkeypatch.setattr(execution_verify, "compute_seat_verdict", fake_seat_verdict)
    seats = synthetic_seats()
    sequential = execution_verify.compute_all_seat_verdicts(seats, args(), 0.10, 1)

    calls = {"n": 0}

    def counting_verdict(seat, args, slippage_eta):
        calls["n"] += 1
        return fake_seat_verdict(seat, args, slippage_eta)

    monkeypatch.setattr(execution_verify, "compute_seat_verdict", counting_verdict)
    broken = execution_verify._compute_all_seat_verdicts_with_executor(
        seats, args(), 0.10, SubmitPartialBreakExecutor(ok=2)
    )

    assert len(broken) == len(seats)
    assert all(r is not None for r in broken)
    assert broken[0] == sequential[0]
    assert broken[1] == sequential[1]
    for result in broken[2:]:
        assert result["is_error_defer"] is True
        assert "pool_broke" in result["reason"]
    # Only the 2 pool-submitted seats were computed; the 3 gap seats were NOT recomputed inline.
    assert calls["n"] == 2


# --------------------------------------------------------------------------- #
# #614/#618 — null the executor after a break (#614); FAIL-CLOSED on break:
# error-defer gap items, never inline-recompute in the parent (#618).
# --------------------------------------------------------------------------- #

class SubmitRaisesBrokenPoolExecutor:
    """A real dead pool rejects new work at SUBMIT (not at result). submit() raises
    BrokenProcessPool, so the submit-loop breaks and every gap item is error-deferred (#618)."""
    def __init__(self, *a, **k):
        return None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def submit(self, fn, *args):
        raise BrokenProcessPool("submit-time worker death")

    def shutdown(self, *a, **k):
        return None


class CountingBrokenPoolExecutor:
    """Breaks at submit and counts how many CHUNKS reached it. Once main() nulls it after the
    first break, no later chunk should call submit again — submit_chunks stays 1 (#614 fix 1)."""
    instances: list = []

    def __init__(self, *a, **k):
        self._in_chunk = False
        self.submit_chunks = 0
        self.shutdown_calls = 0
        CountingBrokenPoolExecutor.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def submit(self, fn, *args):
        if not self._in_chunk:
            self._in_chunk = True
            self.submit_chunks += 1
        raise BrokenProcessPool("counting worker death")

    def shutdown(self, *a, **k):
        self.shutdown_calls += 1


class MainFakeDb:
    """Per-seat commit model of execution_verify.main()'s persist loop (own SyncSessionLocal)."""
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.commit_count = 0
        self.rollback_count = 0
        self.rowcount = 1

    def execute(self, sql, params=None):
        self.calls.append((str(sql), copy.deepcopy(params or {})))
        return self

    def commit(self):
        self.commit_count += 1

    def rollback(self):
        self.rollback_count += 1

    def close(self):
        return None


def _install_main_shims(monkeypatch, execution_verify, persist_db, compute_fn):
    """Wire execution_verify.main() to run against in-memory fakes (no DB, no engine)."""
    seats = synthetic_seats()
    monkeypatch.setattr(execution_verify, "_load_seats", lambda db, args: list(seats))
    # _seat_to_dict gained an `args` param (#666 cross-seat fills); accept it so the shim
    # matches main()'s 5-arg call site (was a stale 4-arg lambda → pre-existing TypeError).
    monkeypatch.setattr(execution_verify, "_seat_to_dict",
                        lambda seat, db, ws, td, a=None: seat)
    monkeypatch.setattr(execution_verify, "_prepare_for_fork", lambda seats: None)
    monkeypatch.setattr(execution_verify, "compute_seat_verdict", compute_fn)
    monkeypatch.setattr(execution_verify, "persist_seat_result",
                        lambda db, result, args: db.execute("UPSERT", {"sid": result["id"]}))
    monkeypatch.setattr(execution_verify, "_import_edge_validate",
                        lambda: SimpleNamespace(_conservative_slippage_eta=lambda: 0.10))
    # The owned session: main() opens one SyncSessionLocal for the READ, then a fresh one per
    # persist chunk. Hand the same recording db every time so we observe the whole run.
    conn = types.ModuleType("src.database.connection")
    conn.SyncSessionLocal = lambda: persist_db
    monkeypatch.setitem(sys.modules, "src.database.connection", conn)
    return seats


def test_main_nulls_executor_after_break_then_serial(monkeypatch, capsys):
    """#614 fix 1: when the pool breaks on the FIRST chunk, main() nulls the (dead) executor so
    EVERY later chunk runs serial — the executor is touched once (submit_chunks==1), shut down
    once, and the ALARM appears exactly once (no per-chunk re-warn). No seat is dropped: chunk
    1's gap seats are error-deferred (and still persist), chunks 2-3 run serial (#618)."""
    execution_verify = import_execution_verify_module()
    db = MainFakeDb()
    seats = _install_main_shims(monkeypatch, execution_verify, db, fake_seat_verdict)
    CountingBrokenPoolExecutor.instances = []
    monkeypatch.setattr(execution_verify, "ProcessPoolExecutor", CountingBrokenPoolExecutor)

    # 5 seats / chunk-size 2 -> 3 chunks. Without nulling, the dead pool is hit 3×.
    execution_verify.main(["--chunk-size", "2", "--workers", "2"])

    assert len(CountingBrokenPoolExecutor.instances) == 1
    ex = CountingBrokenPoolExecutor.instances[0]
    assert ex.submit_chunks == 1, "dead executor was reused for later chunks (#614 regression)"
    assert ex.shutdown_calls == 1, "dead executor not shut down on null"

    out = capsys.readouterr().out
    assert out.count("worker pool broke") == 1, "per-chunk re-warn (#614 regression)"
    assert "degraded to serial" in out
    # Every seat persisted in input order (chunk-1 gaps error-deferred but still persisted).
    assert [p["sid"] for _s, p in db.calls] == [seat["id"] for seat in seats]


def test_pool_break_never_inline_recomputes(monkeypatch):
    """#618 (Forge LOW): on a SUBMIT-time pool break (submit() raises BrokenProcessPool), every
    gap seat is error-deferred (is_error_defer=True) — the parent makes ZERO inline compute
    calls. A deterministic worker-killing input must never be re-run in the parent."""
    execution_verify = import_execution_verify_module()
    calls: dict = {}

    def boom_on_104(seat, args, slippage_eta):
        # If the parent EVER inline-recomputes, this would fire (and historically re-crash).
        if seat["id"] == 104:
            calls[seat["id"]] = calls.get(seat["id"], 0) + 1
            raise RuntimeError("deterministic native crash")
        return fake_seat_verdict(seat, args, slippage_eta)

    monkeypatch.setattr(execution_verify, "compute_seat_verdict", boom_on_104)
    # SubmitRaises -> submit raises on the FIRST seat -> every slot is a gap -> all deferred.
    results = execution_verify._compute_all_seat_verdicts_with_executor(
        synthetic_seats(), args(), 0.10, SubmitRaisesBrokenPoolExecutor()
    )
    by_id = {r["id"]: r for r in results}

    assert all(r is not None for r in results) and len(results) == 5
    for r in results:
        assert r["is_error_defer"] is True
        assert "pool_broke" in r["reason"]
    assert by_id[104]["status"] == "verifying"
    # ZERO inline compute calls — the poison seat 104 was deferred, never re-run.
    assert calls.get(104, 0) == 0
