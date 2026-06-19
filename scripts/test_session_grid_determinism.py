"""
Determinism tests for session_grid_score's #613 parallel scorer plumbing.

Imports are shimmed so these tests need no sqlalchemy / pandas / numpy / engine venv —
session_grid_score's heavy imports (edge_validate, src.live.session, src.database) are all
LAZY (inside functions), so the module imports bare. The expensive per-winner compute
(compute_session_score) is monkeypatched with a pure deterministic fake keyed by winner id.

Mirrors test_edge_validate_determinism.py (the #544 sibling): proves --workers N produces
byte-identical, INPUT-ORDER verdicts vs serial, a BrokenProcessPool never drops a winner,
and main() arms the executor + persists per chunk.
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
        or k == "edge_validate"
        or k == "session_grid_score"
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

    src = types.ModuleType("src"); src.__path__ = []
    sys.modules["src"] = src
    database = types.ModuleType("src.database"); database.__path__ = []
    sys.modules["src.database"] = database
    connection = types.ModuleType("src.database.connection")
    connection.get_db = lambda: None

    class _FakeEngine:
        def dispose(self):
            return None

    connection.sync_engine = _FakeEngine()
    sys.modules["src.database.connection"] = connection

    live = types.ModuleType("src.live"); live.__path__ = []
    sys.modules["src.live"] = live
    session = types.ModuleType("src.live.session")
    session.SESSION_GRID_VERSION = 1
    sys.modules["src.live.session"] = session

    # edge_validate is imported lazily as `ev` inside main(); shim the two members main() uses.
    edge_validate = types.ModuleType("edge_validate")
    edge_validate._conservative_slippage_eta = lambda: 0.10
    edge_validate._prepare_for_fork = lambda winners: None
    sys.modules["edge_validate"] = edge_validate


def import_sgs_module():
    install_import_shims()
    scripts_dir = Path(__file__).resolve().parent
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    sys.modules.pop("session_grid_score", None)
    return importlib.import_module("session_grid_score")


class ForkProcessPoolExecutor(RealProcessPoolExecutor):
    def __init__(self, *args, **kwargs):
        kwargs.setdefault("mp_context", multiprocessing.get_context("fork"))
        super().__init__(*args, **kwargs)


class InlineExecutor:
    """Runs submitted work synchronously in-process; same Future contract as a real pool."""
    def __init__(self, *a, **k):
        return None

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
    """result-time break: submit() returns a Future already carrying BrokenProcessPool."""
    def __init__(self, *a, **k):
        return None

    def submit(self, fn, *args):
        future: Future = Future()
        future.set_exception(BrokenProcessPool("simulated worker death"))
        return future

    def shutdown(self, *a, **k):
        return None


class SubmitRaisesBrokenPoolExecutor:
    """submit-time break: submit() ITSELF raises BrokenProcessPool (a real dead pool rejects
    new work at submit, not at result) — exercises the submit-loop `break` + fail-closed gap defer (#618)."""
    def __init__(self, *a, **k):
        return None

    def submit(self, fn, *args):
        raise BrokenProcessPool("submit-time worker death")

    def shutdown(self, *a, **k):
        return None


class PartialBreakExecutor:
    """The first `ok` submits succeed (synchronously), then submit() raises BrokenProcessPool —
    a mid-chunk break: some slots filled from the pool, the rest error-deferred (fail-closed, #618)."""
    def __init__(self, ok):
        self._ok = ok
        self._n = 0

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


def args():
    return SimpleNamespace(dry_run=False, validation_frac=0.3)


def synthetic_winners() -> list[dict]:
    return [
        {"id": "winner-001", "strategy_type_id": "trend", "instrument_id": "ES.v.0"},
        {"id": "winner-002", "strategy_type_id": "mr", "instrument_id": "NQ.v.0"},
        {"id": "winner-003", "strategy_type_id": "orb", "instrument_id": "CL.v.0"},
        {"id": "winner-004", "strategy_type_id": "keltner", "instrument_id": "RTY.v.0"},
        {"id": "winner-005", "strategy_type_id": "va", "instrument_id": "YM.v.0"},
    ]


def fake_session_score(winner, args, slippage_eta):
    """Deterministic synthetic verdict. winner-003 is a permanent <2-in-sample sentinel
    (scored=True GLOBEX); winner-002/004 are transient defers; the rest score a window."""
    wid = winner["id"]
    base = {"winner_id": wid, "instrument": winner["instrument_id"],
            "strategy_type": winner["strategy_type_id"]}
    idx = int(wid.rsplit("-", 1)[1])
    if wid == "winner-003":
        return {**base, "scored": True, "best_session": "GLOBEX", "sessions_tried": 0,
                "reason": "sentinel: synthetic permanent <2-in-sample", "is_error_defer": False}
    if idx % 2 == 0:
        return {**base, "scored": False, "best_session": None, "sessions_tried": None,
                "reason": "defer: synthetic transient too-few-OOS", "is_error_defer": False}
    return {**base, "scored": True, "best_session": "RTH", "sessions_tried": 3,
            "reason": f"synthetic window verdict {idx}", "is_error_defer": False}


def test_worker_count_does_not_change_verdicts(monkeypatch):
    sgs = import_sgs_module()
    monkeypatch.setattr(sgs, "compute_session_score", fake_session_score)
    winners = synthetic_winners()
    serial = sgs._compute_chunk(winners, args(), 0.10, None)
    parallel = sgs._compute_chunk(winners, args(), 0.10, InlineExecutor())
    assert serial == parallel
    # INPUT ORDER preserved (as_completed returns out of order; position-indexed must restore it).
    assert [r["winner_id"] for r in parallel] == [w["id"] for w in winners]
    assert parallel[2]["best_session"] == "GLOBEX" and parallel[2]["scored"] is True  # sentinel


def test_broken_process_pool_error_defers_gap_fail_closed(monkeypatch):
    """#618 fail-closed: a result-time pool break (every future raises BrokenProcessPool) →
    every gap winner is error-deferred in the parent, NEVER recomputed inline. No winner
    dropped, no parent crash, ZERO inline compute calls."""
    sgs = import_sgs_module()
    calls = {"n": 0}

    def counting_score(w, args, slippage_eta):
        calls["n"] += 1
        return fake_session_score(w, args, slippage_eta)

    monkeypatch.setattr(sgs, "compute_session_score", counting_score)
    winners = synthetic_winners()
    broken = sgs._compute_chunk(winners, args(), 0.10, BrokenPoolExecutor())  # every submit dies
    assert len(broken) == len(winners)
    assert all(r is not None for r in broken)
    for r in broken:
        assert r["is_error_defer"] is True
        assert "pool_broke" in r["reason"]
    # No inline recompute: BrokenPoolExecutor never calls the fn and the fix defers gaps.
    assert calls["n"] == 0


def test_submit_time_broken_pool_error_defers_gap(monkeypatch):
    """#618: a real dead pool raises BrokenProcessPool at SUBMIT (not result). The submit-loop
    `break` leaves every slot None, then the parent ERROR-DEFERS them all (fail-closed) — never
    inline-recomputes. ZERO inline compute calls."""
    sgs = import_sgs_module()
    calls = {"n": 0}

    def counting_score(w, args, slippage_eta):
        calls["n"] += 1
        return fake_session_score(w, args, slippage_eta)

    monkeypatch.setattr(sgs, "compute_session_score", counting_score)
    winners = synthetic_winners()
    broken = sgs._compute_chunk(winners, args(), 0.10, SubmitRaisesBrokenPoolExecutor())
    assert len(broken) == len(winners) and all(r is not None for r in broken)
    for r in broken:
        assert r["is_error_defer"] is True
        assert "pool_broke" in r["reason"]
    assert calls["n"] == 0


def test_partial_pool_break_keeps_completed_defers_gap(monkeypatch):
    """#618: a MID-CHUNK break — the first 2 winners come back from the pool (completed,
    identical to serial), then submit() dies; slots 2..4 are ERROR-DEFERRED (NOT inline-
    recomputed), in order. Proves 'keep completed' + 'error-defer the gap' + zero extra inline."""
    sgs = import_sgs_module()
    monkeypatch.setattr(sgs, "compute_session_score", fake_session_score)
    winners = synthetic_winners()
    serial = sgs._compute_chunk(winners, args(), 0.10, None)

    calls = {"n": 0}

    def counting_score(w, args, slippage_eta):
        calls["n"] += 1
        return fake_session_score(w, args, slippage_eta)

    monkeypatch.setattr(sgs, "compute_session_score", counting_score)
    partial = sgs._compute_chunk(winners, args(), 0.10, PartialBreakExecutor(ok=2))
    assert [r["winner_id"] for r in partial] == [w["id"] for w in winners]
    # First 2 are real pool results, identical to serial.
    assert partial[0] == serial[0] and partial[1] == serial[1]
    # Slots 2..4 are error-deferred gap items (fail-closed), not recomputed.
    for r in partial[2:]:
        assert r["is_error_defer"] is True
        assert "pool_broke" in r["reason"]
    # Only the 2 pool-submitted winners were computed; gaps NOT recomputed inline (would be 5).
    assert calls["n"] == 2


def test_worker_exception_error_defers_one_winner(monkeypatch):
    sgs = import_sgs_module()

    def maybe_raise(winner, args, slippage_eta):
        if winner["id"] == "winner-004":
            raise RuntimeError("synthetic boom")
        return fake_session_score(winner, args, slippage_eta)

    monkeypatch.setattr(sgs, "compute_session_score", maybe_raise)
    results = sgs._compute_chunk(synthetic_winners(), args(), 0.10, InlineExecutor())
    by_id = {r["winner_id"]: r for r in results}
    assert by_id["winner-004"]["is_error_defer"] is True
    assert by_id["winner-004"]["scored"] is False
    assert by_id["winner-004"]["reason"].startswith("defer: compute exception:")
    # the other winners are untouched
    assert by_id["winner-001"]["reason"] == "synthetic window verdict 1"
    assert by_id["winner-005"]["reason"] == "synthetic window verdict 5"


def test_real_fork_pool_byte_identical(monkeypatch):
    """When a real fork pool is available, prove serial == fork-pool on a module-level fake
    (picklable). Skips on platforms without fork. The dora real-data byte-identical run is the
    production proof; this guards the plumbing in CI."""
    if "fork" not in multiprocessing.get_all_start_methods():
        pytest.skip("no fork start method")
    sgs = import_sgs_module()
    monkeypatch.setattr(sgs, "compute_session_score", fake_session_score)
    winners = synthetic_winners()
    serial = sgs._compute_chunk(winners, args(), 0.10, None)
    try:
        with ForkProcessPoolExecutor(max_workers=2) as ex:
            forked = sgs._compute_chunk(winners, args(), 0.10, ex)
    except (NotImplementedError, OSError, PermissionError) as e:
        pytest.skip(f"fork pool unavailable: {e}")
    assert forked == serial
    assert [r["winner_id"] for r in forked] == [w["id"] for w in winners]


# --------------------------------------------------------------------------- #
# main() — the executor arms with --workers and persist_chunk commits per chunk.
# --------------------------------------------------------------------------- #

class RecordingDb:
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.commit_count = 0
        self.rowcount = 1

    def execute(self, sql, params=None):
        self.calls.append((str(sql), copy.deepcopy(params or {})))
        return self

    def commit(self):
        self.commit_count += 1

    def begin_nested(self):
        class _CM:
            def __enter__(self):
                return None

            def __exit__(self, *a):
                return False

        return _CM()


class RecordingGetDb:
    def __init__(self, db):
        self.db = db

    def __enter__(self):
        return self.db

    def __exit__(self, *a):
        return False


def install_recording_get_db(monkeypatch, db):
    conn = types.ModuleType("src.database.connection")
    conn.get_db = lambda: RecordingGetDb(db)

    class _FakeEngine:
        def dispose(self):
            return None

    conn.sync_engine = _FakeEngine()
    monkeypatch.setitem(sys.modules, "src.database.connection", conn)


def main_winners() -> list[dict]:
    return [
        {"id": f"w-{i}", "strategy_type_id": "trend", "instrument_id": "ES.v.0",
         "parameters": {}, "discovery_data_end": "2026-01-01"}
        for i in range(1, 6)
    ]


def fake_main_score(winner, args, slippage_eta):
    # every winner SCORES (so persist_chunk writes one row per winner -> one commit per chunk)
    return {"winner_id": winner["id"], "instrument": winner["instrument_id"],
            "strategy_type": winner["strategy_type_id"], "scored": True,
            "best_session": "GLOBEX", "sessions_tried": 0,
            "reason": "synthetic main verdict", "is_error_defer": False}


def test_main_commits_per_chunk_and_workers_arm(monkeypatch):
    sgs = import_sgs_module()
    monkeypatch.setattr(sgs, "_load_winners", lambda db, args, gv: main_winners())
    monkeypatch.setattr(sgs, "compute_session_score", fake_main_score)

    # Serial: 5 winners / chunk-size 2 -> 3 chunks -> 3 commits.
    db = RecordingDb()
    install_recording_get_db(monkeypatch, db)
    monkeypatch.setattr(sys, "argv", ["session_grid_score.py", "--chunk-size", "2"])
    assert sgs.main() == 0
    assert db.commit_count == 3
    assert [p["wid"] for _s, p in db.calls] == [w["id"] for w in main_winners()]

    # --workers 2 arms the (Inline) executor and still commits 3 chunks, same writes.
    db2 = RecordingDb()
    install_recording_get_db(monkeypatch, db2)
    monkeypatch.setattr(sgs, "ProcessPoolExecutor", InlineExecutor)
    monkeypatch.setattr(sys, "argv", ["session_grid_score.py", "--chunk-size", "2", "--workers", "2"])
    assert sgs.main() == 0
    assert db2.commit_count == 3
    assert [p["wid"] for _s, p in db2.calls] == [w["id"] for w in main_winners()]


# --------------------------------------------------------------------------- #
# #614/#618 — null the executor after a break (#614); FAIL-CLOSED on break:
# error-defer gap items, never inline-recompute in the parent (#618).
# --------------------------------------------------------------------------- #

class CountingBrokenPoolExecutor:
    """Breaks at submit (real dead-pool behavior) and counts how many chunks reached it.
    Once main() nulls it after the first break, NO later chunk should call submit again —
    so submit_chunks stays 1 across a multi-chunk run (#614 fix 1)."""
    instances: list = []

    def __init__(self, *a, **k):
        self._in_chunk = False
        self.submit_chunks = 0
        self.shutdown_calls = 0
        CountingBrokenPoolExecutor.instances.append(self)

    def submit(self, fn, *args):
        if not self._in_chunk:
            self._in_chunk = True
            self.submit_chunks += 1
        raise BrokenProcessPool("counting worker death")

    def shutdown(self, *a, **k):
        self.shutdown_calls += 1


def test_main_nulls_executor_after_break_then_serial(monkeypatch, capsys):
    """#614 fix 1 + #618 fail-closed: when the pool breaks on the FIRST chunk, main() nulls the
    (dead) executor so EVERY later chunk runs serial — the executor is touched once
    (submit_chunks==1), shut down once, and the break WARNING appears exactly once (no per-chunk
    re-warn). Chunk 1's winners are ERROR-DEFERRED (#618 — not inline-recomputed); session_grid
    persists only SCORED winners, so chunk 1 commits nothing and chunks 2-3 (serial, scored)
    commit one each."""
    sgs = import_sgs_module()
    monkeypatch.setattr(sgs, "_load_winners", lambda db, args, gv: main_winners())
    monkeypatch.setattr(sgs, "compute_session_score", fake_main_score)
    CountingBrokenPoolExecutor.instances = []
    monkeypatch.setattr(sgs, "ProcessPoolExecutor", CountingBrokenPoolExecutor)

    db = RecordingDb()
    install_recording_get_db(monkeypatch, db)
    # 5 winners / chunk-size 2 -> 3 chunks. Without nulling, the dead pool is hit 3×.
    monkeypatch.setattr(sys, "argv", ["session_grid_score.py", "--chunk-size", "2", "--workers", "2"])
    assert sgs.main() == 0

    assert len(CountingBrokenPoolExecutor.instances) == 1
    ex = CountingBrokenPoolExecutor.instances[0]
    assert ex.submit_chunks == 1, "dead executor was reused for later chunks (#614 regression)"
    assert ex.shutdown_calls == 1, "dead executor not shut down on null"

    out = capsys.readouterr().out
    assert out.count("worker pool broke") == 1, "per-chunk re-warn (#614 regression)"
    assert "degraded to serial" in out

    # #618 fail-closed: chunk 1's winners (w-1, w-2) are error-deferred → NOT persisted (session_grid
    # persists only scored winners); chunks 2-3 (w-3, w-4, w-5) score serially and each commits.
    assert db.commit_count == 2
    assert [p["wid"] for _s, p in db.calls] == [w["id"] for w in main_winners()[2:]]


def test_pool_break_never_inline_recomputes(monkeypatch):
    """#618 (Forge LOW): on a SUBMIT-time pool break, every gap winner is error-deferred
    (is_error_defer=True) — the parent makes ZERO inline compute calls. A deterministic
    worker-killing input must never be re-run in the parent."""
    sgs = import_sgs_module()
    calls: dict = {}

    def boom_on_004(winner, args, slippage_eta):
        # If the parent EVER inline-recomputes, this would fire (and historically re-crash).
        if winner["id"] == "winner-004":
            calls[winner["id"]] = calls.get(winner["id"], 0) + 1
            raise RuntimeError("deterministic native crash")
        return fake_session_score(winner, args, slippage_eta)

    monkeypatch.setattr(sgs, "compute_session_score", boom_on_004)
    # SubmitRaises -> submit raises on the FIRST winner -> every slot is a gap -> all deferred.
    results = sgs._compute_chunk(synthetic_winners(), args(), 0.10, SubmitRaisesBrokenPoolExecutor())
    by_id = {r["winner_id"]: r for r in results}

    assert all(r is not None for r in results) and len(results) == 5
    for r in results:
        assert r["is_error_defer"] is True
        assert r["scored"] is False
        assert "pool_broke" in r["reason"]
    # ZERO inline compute calls — the poison winner-004 was deferred, never re-run.
    assert calls.get("winner-004", 0) == 0
