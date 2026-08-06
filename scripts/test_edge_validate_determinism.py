"""
Determinism tests for edge_validate parallel scorer plumbing.

Imports are shimmed so these tests do not need sqlalchemy, pandas, numpy, or the
engine venv. The expensive pandas-dependent compute function is monkeypatched
with a pure deterministic fake keyed by winner id.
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


def import_edge_validate_module():
    install_import_shims()
    scripts_dir = Path(__file__).resolve().parent
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    sys.modules.pop("edge_validate", None)
    return importlib.import_module("edge_validate")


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

    def shutdown(self, *args, **kwargs):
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
        self.fail_commit_on = fail_commit_on
        self.rowcount = 1

    def execute(self, sql, params=None):
        self.calls.append((str(sql), copy.deepcopy(params or {})))
        return self

    def commit(self) -> None:
        self.commit_count += 1
        if self.fail_commit_on == self.commit_count:
            raise RuntimeError(f"commit {self.commit_count} failed")

    def begin_nested(self):
        class _CM:
            def __enter__(self):
                return None

            def __exit__(self, exc_type, exc, traceback):
                return False

        return _CM()


def args():
    return SimpleNamespace(dry_run=False)


def synthetic_winners() -> list[dict]:
    return [
        {"id": "winner-001", "strategy_type_id": "trend", "instrument_id": "ES.v.0"},
        {"id": "winner-002", "strategy_type_id": "mr", "instrument_id": "NQ.v.0"},
        {"id": "winner-003", "strategy_type_id": "orb", "instrument_id": "CL.v.0"},
        {"id": "winner-004", "strategy_type_id": "keltner", "instrument_id": "RTY.v.0"},
        {"id": "winner-005", "strategy_type_id": "va", "instrument_id": "YM.v.0"},
    ]


def fake_winner_verdict(winner, args, slippage_eta):
    wid = winner["id"]
    if wid == "winner-003":
        return {
            "winner_id": wid,
            "strategy_type": winner["strategy_type_id"],
            "instrument": winner["instrument_id"],
            "edge_status": "discovered",
            "reason": "defer: synthetic uncomputable mark",
            "oos_expectancy": None,
            "oos_ci_low": None,
            "oos_trade_count": None,
            "error": "synthetic",
            "is_error_defer": True,
            # #1470 provenance — compute_winner_verdict stamps these on every exit path,
            # so a synthetic verdict must carry them or _persist_result raises KeyError.
            "edge_gate_version": "edge_validate/2.0",
            "edge_fill_model": "pessimistic+conservative_tp",
            "edge_oos_start": None,
            "edge_oos_end": None,
        }
    idx = int(wid.rsplit("-", 1)[1])
    return {
        "winner_id": wid,
        "strategy_type": winner["strategy_type_id"],
        "instrument": winner["instrument_id"],
        "edge_status": "edge_rejected" if idx % 2 else "discovered",
        "reason": f"synthetic verdict {idx}",
        "oos_expectancy": float(idx) / 10.0,
        "oos_ci_low": -float(idx) / 100.0,
        "oos_trade_count": 20 + idx,
        "error": None,
        "is_error_defer": False,
        "edge_gate_version": "edge_validate/2.0",   # #1470
        "edge_fill_model": "pessimistic+conservative_tp",
        "edge_oos_start": None,
        "edge_oos_end": None,
    }


def run_persist(edge_validate, winners, computed_results, chunk_size, fake_db):
    for offset in range(0, len(winners), chunk_size):
        chunk_results = computed_results[offset: offset + chunk_size]
        for result in chunk_results:
            with fake_db.begin_nested():
                # Route through the production result->column mapper (#1470) rather than
                # re-deriving the argument list here: a mapper that drops a field must fail
                # THIS determinism test too, not just the unit test that owns the mapper.
                edge_validate._persist_result(fake_db, result, dry_run=False)
        fake_db.commit()
    return fake_db.calls


def test_worker_count_does_not_change_verdicts(monkeypatch):
    edge_validate = import_edge_validate_module()
    monkeypatch.setattr(edge_validate, "compute_winner_verdict", fake_winner_verdict)
    if fork_process_pool_available():
        monkeypatch.setattr(edge_validate, "_MP_START_METHOD", "fork")
    else:
        monkeypatch.setattr(edge_validate, "ProcessPoolExecutor", InlineExecutor)

    winners = synthetic_winners()
    one = edge_validate.compute_all_winner_verdicts(winners, args(), 0.10, 1)
    four = edge_validate.compute_all_winner_verdicts(winners, args(), 0.10, 4)

    assert one == four
    assert [r["winner_id"] for r in four] == [w["id"] for w in winners]
    assert four[2]["is_error_defer"] is True


# #1470 made `edge_scored_at` (:sa) unconditional, so two runs over identical input differ by
# microseconds. A clock is not a verdict — but deleting the field would let a regression that
# STOPPED writing provenance slip through this test. Replace each wall-clock value with a token
# encoding presence + tz-awareness, so determinism still compares everything that is supposed
# to be deterministic and provenance-absence still shows up as a diff.
_WALL_CLOCK_PARAMS = ("sa", "va")


def normalize_wall_clock(calls):
    normalized = []
    for stmt, params in calls:
        p = dict(params)
        for key in _WALL_CLOCK_PARAMS:
            if key in p:
                v = p[key]
                p[key] = None if v is None else f"<{type(v).__name__} tz={v.tzinfo}>"
        normalized.append((stmt, p))
    return normalized


def test_persisted_writes_identical_across_workers_and_chunk_sizes(monkeypatch):
    edge_validate = import_edge_validate_module()
    monkeypatch.setattr(edge_validate, "compute_winner_verdict", fake_winner_verdict)
    monkeypatch.setattr(edge_validate, "ProcessPoolExecutor", InlineExecutor)

    winners = synthetic_winners()
    one = edge_validate.compute_all_winner_verdicts(winners, args(), 0.10, 1)
    four = edge_validate.compute_all_winner_verdicts(winners, args(), 0.10, 4)

    calls_one = run_persist(edge_validate, winners, one, 2, FakeDb())
    calls_four = run_persist(edge_validate, winners, four, 2, FakeDb())
    calls_large_chunk = run_persist(edge_validate, winners, four, 50, FakeDb())

    assert (normalize_wall_clock(calls_one)
            == normalize_wall_clock(calls_four)
            == normalize_wall_clock(calls_large_chunk))
    assert [params["wid"] for _sql, params in calls_one] == [w["id"] for w in winners]

    # #1470: every persisted verdict — including the rejections and defers this fixture
    # produces, which is the whole point of the issue — carries a tz-aware scored-at stamp.
    # Without this the normalization above would happily pass on all-None provenance.
    for _sql, params in calls_one:
        assert params["sa"] is not None, "edge_scored_at must be stamped on EVERY verdict"
        assert params["sa"].tzinfo is not None, "edge_scored_at must be tz-aware (timestamptz)"
        assert params["gv"] == "edge_validate/2.0"
        assert params["fm"] == "pessimistic+conservative_tp"
    assert {params["s"] for _sql, params in calls_one} == {"edge_rejected", "discovered"}, \
        "fixture must exercise the non-pass verdicts that had no timestamp before #1470"


def test_chunk_kill_preserves_prior_chunks(monkeypatch):
    edge_validate = import_edge_validate_module()
    monkeypatch.setattr(edge_validate, "compute_winner_verdict", fake_winner_verdict)

    winners = synthetic_winners()
    computed = edge_validate.compute_all_winner_verdicts(winners, args(), 0.10, 1)
    db = FakeDb(fail_commit_on=2)

    with pytest.raises(RuntimeError, match="commit 2 failed"):
        run_persist(edge_validate, winners, computed, 2, db)

    assert db.commit_count == 2
    assert [params["wid"] for _sql, params in db.calls[:2]] == ["winner-001", "winner-002"]
    assert [params["wid"] for _sql, params in db.calls[2:4]] == ["winner-003", "winner-004"]
    assert "winner-005" not in [params["wid"] for _sql, params in db.calls]


class RecordingDb(FakeDb):
    def __init__(self, fail_commit_on: int | None = None) -> None:
        super().__init__(fail_commit_on=fail_commit_on)
        self.commit_attempts = 0

    def commit(self) -> None:
        self.commit_attempts += 1
        if self.fail_commit_on == self.commit_attempts:
            raise RuntimeError(f"commit {self.commit_attempts} failed")
        self.commit_count += 1

    def close(self):
        return None


class RecordingGetDb:
    def __init__(self, db):
        self.db = db

    def __enter__(self):
        return self.db

    def __exit__(self, exc_type, exc, traceback):
        return False


def install_recording_get_db(monkeypatch, db):
    fake_conn = types.ModuleType("src.database.connection")
    fake_conn.get_db = lambda: RecordingGetDb(db)

    class _FakeEngine:
        def dispose(self):
            return None

    fake_conn.sync_engine = _FakeEngine()
    monkeypatch.setitem(sys.modules, "src.database.connection", fake_conn)


def main_winners() -> list[dict]:
    return [
        {
            "id": f"w-{i}",
            "strategy_type_id": "trend",
            "instrument_id": "ES.v.0",
            "parameters": {},
            "discovery_data_end": "2026-01-01",
        }
        for i in range(1, 6)
    ]


def fake_main_winner_verdict(winner, args, slippage_eta):
    return {
        "winner_id": winner["id"],
        "strategy_type": winner["strategy_type_id"],
        "instrument": winner["instrument_id"],
        "edge_status": "discovered",
        "reason": "synthetic main verdict",
        "oos_expectancy": None,
        "oos_ci_low": None,
        "oos_trade_count": 0,
        "error": None,
        "is_error_defer": False,
        "edge_gate_version": "edge_validate/2.0",   # #1470
        "edge_fill_model": "pessimistic+conservative_tp",
        "edge_oos_start": None,
        "edge_oos_end": None,
    }


def test_main_commits_per_chunk_and_workers_arm(monkeypatch):
    edge_validate = import_edge_validate_module()
    monkeypatch.setattr(edge_validate, "_load_winners",
                        lambda db, args, **kw: main_winners())
    monkeypatch.setattr(edge_validate, "compute_winner_verdict", fake_main_winner_verdict)
    monkeypatch.setattr(edge_validate, "_prepare_for_fork", lambda winners: None)
    monkeypatch.setattr(edge_validate, "_conservative_slippage_eta", lambda: 0.10)

    db = RecordingDb()
    install_recording_get_db(monkeypatch, db)
    monkeypatch.setattr(sys, "argv", ["edge_validate.py", "--chunk-size", "2"])
    edge_validate.main()
    assert db.commit_count == 3

    db = RecordingDb(fail_commit_on=2)
    install_recording_get_db(monkeypatch, db)
    monkeypatch.setattr(sys, "argv", ["edge_validate.py", "--chunk-size", "2"])
    with pytest.raises(RuntimeError, match="commit 2 failed"):
        edge_validate.main()
    assert db.commit_count == 1

    db = RecordingDb()
    install_recording_get_db(monkeypatch, db)
    monkeypatch.setattr(edge_validate, "ProcessPoolExecutor", InlineExecutor)
    monkeypatch.setattr(sys, "argv", ["edge_validate.py", "--chunk-size", "2", "--workers", "2"])
    edge_validate.main()
    assert db.commit_count == 3


def test_worker_exception_error_defers_one_winner(monkeypatch):
    edge_validate = import_edge_validate_module()

    def maybe_raise(winner, args, slippage_eta):
        if winner["id"] == "winner-004":
            raise RuntimeError("synthetic boom")
        return fake_winner_verdict(winner, args, slippage_eta)

    monkeypatch.setattr(edge_validate, "compute_winner_verdict", maybe_raise)
    monkeypatch.setattr(edge_validate, "ProcessPoolExecutor", InlineExecutor)

    results = edge_validate.compute_all_winner_verdicts(synthetic_winners(), args(), 0.10, 4)
    by_id = {result["winner_id"]: result for result in results}

    assert by_id["winner-004"]["is_error_defer"] is True
    assert by_id["winner-004"]["edge_status"] == "discovered"
    assert by_id["winner-004"]["reason"].startswith(
        ("defer: compute exception:", "defer: compute exception: worker:", "defer: compute exception: inline-fallback:")
    )
    assert by_id["winner-001"]["reason"] == "synthetic verdict 1"
    assert by_id["winner-005"]["reason"] == "synthetic verdict 5"


def test_broken_process_pool_error_defers_gap_fail_closed(monkeypatch):
    """#618 fail-closed: on a pool break (every future raises BrokenProcessPool at result),
    the unfilled gap winners are ERROR-DEFERRED in the parent — NEVER recomputed inline.
    No winner dropped, no parent crash, and ZERO inline compute calls (a deterministic
    worker-killing input must not be re-run in the parent)."""
    edge_validate = import_edge_validate_module()
    calls = {"n": 0}

    def counting_verdict(winner, args, slippage_eta):
        calls["n"] += 1
        return fake_winner_verdict(winner, args, slippage_eta)

    monkeypatch.setattr(edge_validate, "compute_winner_verdict", counting_verdict)
    monkeypatch.setattr(edge_validate, "ProcessPoolExecutor", BrokenPoolExecutor)
    winners = synthetic_winners()
    broken = edge_validate.compute_all_winner_verdicts(winners, args(), 0.10, 4)

    assert len(broken) == len(winners)
    assert all(result is not None for result in broken)
    # Every gap winner is error-deferred (fail-closed), not recomputed.
    for result in broken:
        assert result["is_error_defer"] is True
        assert "pool_broke" in result["reason"]
    # BrokenPoolExecutor sets the future's exception without calling the fn, and the fix does
    # NOT inline-recompute → compute_winner_verdict is never invoked. ZERO inline calls.
    assert calls["n"] == 0


def test_partial_pool_break_keeps_completed_defers_gap(monkeypatch):
    """#618: a MID-CHUNK break — the first `ok` winners come back from the pool (completed,
    identical to serial), then the pool dies. The COMPLETED results are kept; the remaining
    gap winners are error-deferred (NOT inline-recomputed). Proves 'keep completed pool
    results' AND 'error-defer the gap' simultaneously, with zero extra inline compute."""
    edge_validate = import_edge_validate_module()
    monkeypatch.setattr(edge_validate, "compute_winner_verdict", fake_winner_verdict)
    winners = synthetic_winners()
    sequential = edge_validate.compute_all_winner_verdicts(winners, args(), 0.10, 1)

    calls = {"n": 0}

    def counting_verdict(winner, args, slippage_eta):
        calls["n"] += 1
        return fake_winner_verdict(winner, args, slippage_eta)

    monkeypatch.setattr(edge_validate, "compute_winner_verdict", counting_verdict)
    # Drive the helper directly with a partial executor so the completed/gap split is
    # deterministic (submit-time break: the first `ok` submits succeed, then submit raises).
    broken = edge_validate._compute_all_winner_verdicts_with_executor(
        winners, args(), 0.10, SubmitPartialBreakExecutor(ok=2)
    )

    assert len(broken) == len(winners)
    assert all(r is not None for r in broken)
    # First 2 are real pool results, byte-identical to the serial verdicts.
    assert broken[0] == sequential[0]
    assert broken[1] == sequential[1]
    # The remaining 3 are error-deferred gap items (fail-closed), not recomputed.
    for result in broken[2:]:
        assert result["is_error_defer"] is True
        assert "pool_broke" in result["reason"]
    # Only the 2 pool-submitted winners were computed; the 3 gap items were NOT recomputed
    # inline (that would make calls == 5). Proves zero inline recompute.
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


def test_main_nulls_executor_after_break_then_serial(monkeypatch, capsys):
    """#614 fix 1: when the pool breaks on the FIRST chunk, main() nulls the (dead) executor so
    EVERY later chunk runs serial — the executor is touched once (submit_chunks==1), shut down
    once, and the break WARNING appears exactly once (no per-chunk re-warn)."""
    edge_validate = import_edge_validate_module()
    monkeypatch.setattr(edge_validate, "_load_winners",
                        lambda db, args, **kw: main_winners())
    monkeypatch.setattr(edge_validate, "compute_winner_verdict", fake_main_winner_verdict)
    monkeypatch.setattr(edge_validate, "_prepare_for_fork", lambda winners: None)
    monkeypatch.setattr(edge_validate, "_conservative_slippage_eta", lambda: 0.10)
    CountingBrokenPoolExecutor.instances = []
    monkeypatch.setattr(edge_validate, "ProcessPoolExecutor", CountingBrokenPoolExecutor)

    db = RecordingDb()
    install_recording_get_db(monkeypatch, db)
    # 5 winners / chunk-size 2 -> 3 chunks. Without nulling, the dead pool is hit 3×.
    monkeypatch.setattr(sys, "argv", ["edge_validate.py", "--chunk-size", "2", "--workers", "2"])
    edge_validate.main()

    assert len(CountingBrokenPoolExecutor.instances) == 1
    ex = CountingBrokenPoolExecutor.instances[0]
    assert ex.submit_chunks == 1, "dead executor was reused for later chunks (#614 regression)"
    assert ex.shutdown_calls == 1, "dead executor not shut down on null"

    out = capsys.readouterr().out
    assert out.count("worker pool broke") == 1, "per-chunk re-warn (#614 regression)"
    assert "degraded to serial" in out
    # No winner dropped: chunk 1's gap winners are error-deferred (and still persist), chunks
    # 2-3 run serial — all 3 chunks commit (#618 fail-closed keeps the per-chunk commit cadence).
    assert db.commit_count == 3


def test_pool_break_never_inline_recomputes(monkeypatch):
    """#618 (Forge LOW): on a SUBMIT-time pool break (submit() raises BrokenProcessPool), every
    gap winner is error-deferred (is_error_defer=True) — the parent makes ZERO inline compute
    calls. A deterministic worker-killing input must never be re-run in the parent (a native
    segfault would re-crash and zero the run)."""
    edge_validate = import_edge_validate_module()
    calls: dict = {}

    def boom_on_004(winner, args, slippage_eta):
        # If the parent EVER inline-recomputes, this would fire (and historically re-crash).
        if winner["id"] == "winner-004":
            calls[winner["id"]] = calls.get(winner["id"], 0) + 1
            raise RuntimeError("deterministic native crash")
        return fake_winner_verdict(winner, args, slippage_eta)

    monkeypatch.setattr(edge_validate, "compute_winner_verdict", boom_on_004)
    monkeypatch.setattr(edge_validate, "ProcessPoolExecutor", SubmitRaisesBrokenPoolExecutor)
    results = edge_validate.compute_all_winner_verdicts(synthetic_winners(), args(), 0.10, 4)
    by_id = {r["winner_id"]: r for r in results}

    # Submit raises on the FIRST winner → every slot is a gap → all error-deferred.
    assert all(r is not None for r in results) and len(results) == 5
    for r in results:
        assert r["is_error_defer"] is True
        assert "pool_broke" in r["reason"]
    assert by_id["winner-004"]["edge_status"] == "discovered"
    # ZERO inline compute calls — the poison winner-004 was deferred, never re-run.
    assert calls.get("winner-004", 0) == 0


# --------------------------------------------------------------------------- #
# Day-clustered block bootstrap CI (#1471) — determinism across worker processes.
# --------------------------------------------------------------------------- #
# The CI is computed INSIDE each fork-pool worker (compute_winner_verdict), so any
# hash-order dependence in the day-cluster grouping would make the same winner score
# differently in different workers — a verdict that depends on which process drew it.
# Python randomizes str hashing per interpreter (PYTHONHASHSEED), so dict/set iteration
# order over day keys is NOT stable across processes; first-seen ordering is.

_CI_CLUSTER_PROFITS = [30.0] * 13 + [30.0] * 13 + [-20.0] * 13
_CI_CLUSTER_DAYS = ["2026-06-01"] * 13 + ["2026-06-02"] * 13 + ["2026-06-03"] * 13


def test_day_cluster_grouping_is_first_seen_order_not_hash_order():
    """_day_clusters must emit clusters in FIRST-SEEN order.

    Emitting them in dict/set iteration order would be stable within one interpreter and
    unstable across forked workers under hash randomization — the bootstrap draws integer
    indices into this list, so a reordered list silently maps draws onto different days.
    """
    edge_validate = import_edge_validate_module()
    profits = [1.0, 2.0, 3.0, 4.0]
    days = ["2026-06-03", "2026-06-01", "2026-06-03", "2026-06-02"]
    sums, counts = edge_validate._day_clusters(profits, days)
    # first-seen order is 06-03, 06-01, 06-02 — NOT sorted, NOT hash order.
    assert sums == [4.0, 2.0, 4.0], f"clusters not in first-seen order: {sums}"
    assert counts == [2, 1, 1], f"cluster counts wrong: {counts}"
    assert sum(counts) == len(profits), "every trade must land in exactly one day cluster"


def test_day_clustered_ci_identical_under_different_hash_seeds():
    """Same inputs → same clustered CI in a fresh interpreter with a different PYTHONHASHSEED.

    This is the cross-process leg of the determinism contract: the fork-pool workers that
    call compute_expectancy_ci must not disagree with the serial parent about a verdict.
    """
    import json
    import os
    import subprocess

    edge_validate = import_edge_validate_module()
    in_process = edge_validate.compute_expectancy_ci(
        _CI_CLUSTER_PROFITS, days=_CI_CLUSTER_DAYS
    )
    assert in_process[1] is not None, "3 day-clusters must still yield a bounded CI"

    scripts_dir = Path(__file__).resolve().parent
    snippet = (
        "import json,sys;sys.path.insert(0,%r);import edge_validate as ev;"
        "print(json.dumps(ev.compute_expectancy_ci(%r, days=%r)))"
        % (str(scripts_dir), _CI_CLUSTER_PROFITS, _CI_CLUSTER_DAYS)
    )
    seen = []
    for hash_seed in ("0", "12345"):
        env = dict(os.environ, PYTHONHASHSEED=hash_seed)
        out = subprocess.run(
            [sys.executable, "-c", snippet], capture_output=True, text=True, env=env, timeout=120
        )
        assert out.returncode == 0, f"subprocess failed (PYTHONHASHSEED={hash_seed}): {out.stderr}"
        seen.append(tuple(json.loads(out.stdout.strip())))

    assert seen[0] == seen[1], f"clustered CI differs across hash seeds: {seen}"
    assert seen[0] == tuple(in_process), (
        f"forked-worker CI {seen[0]} != in-process CI {tuple(in_process)} — a winner's verdict "
        "must not depend on which process scored it"
    )


def test_rescore_gate_version_and_original_snapshot_reach_persist():
    """#1474's re-score provenance is carried by the sole result→SQL mapper."""
    edge_validate = import_edge_validate_module()
    original = {"edge_status": "edge_validated", "edge_gate_version": "edge_validate/2.1"}
    result = {
        "winner_id": "rescore-winner", "edge_status": "edge_rejected",
        "oos_expectancy": -1.0, "oos_ci_low": -0.5, "oos_trade_count": 40,
        "edge_gate_version": edge_validate.EDGE_GATE_VERSION_RESCORE,
        "edge_fill_model": "pessimistic+conservative_tp",
        "edge_oos_start": None, "edge_oos_end": None,
        "rescore_original": original,
    }
    db = FakeDb()
    edge_validate._persist_result(db, result, dry_run=False)
    sql, params = db.calls[0]
    assert params["gv"] == edge_validate.EDGE_GATE_VERSION_RESCORE
    assert params["ro"] == original
    assert "edge_rescore_original_verdict" in sql


def test_snapshot_original_verdict_serialises_datetimes():
    """#1474 snapshots must be JSON-safe before they reach the jsonb column."""
    from datetime import date as _date, datetime as _datetime, timezone as _tz
    edge_validate = import_edge_validate_module()
    winner = {
        "edge_status": "edge_validated",
        "edge_validated_at": _datetime(2026, 6, 15, 10, 0, 0),
        "edge_scored_at": _datetime(2026, 6, 15, 10, 0, 0, tzinfo=_tz.utc),
        "edge_gate_version": "edge_validate/pre-2.0?",
        "edge_fill_model": "pessimistic+conservative_tp?",
        "edge_oos_start": _date(2026, 6, 1),
        "edge_oos_end": _date(2026, 6, 10),
        "oos_expectancy": 1.2,
        "oos_ci_low": 0.3,
        "oos_trade_count": 40,
    }
    snapshot = edge_validate._snapshot_original_verdict(winner)
    # json.dumps must not raise — proves the snapshot is JSONB-ready.
    import json
    dumped = json.dumps(snapshot)
    assert "2026-06-15T10:00:00+00:00" in dumped
    assert "2026-06-01" in dumped
    assert snapshot["oos_trade_count"] == 40
