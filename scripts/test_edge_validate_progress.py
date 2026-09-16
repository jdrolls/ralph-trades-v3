#!/usr/bin/env python3
"""Producer-side unit test for the edge_validate progress sentinel (#573).

edge_validate.py writes the count of winners whose verdict it has COMMITTED this run
to ``$EDGE_VALIDATE_PROGRESS_FILE`` (incrementally, after each chunk commit). The
nightly-batch CONSUMER reads it after a clean rc=124 to tell a healthy backlog-drain
(count>0 → PARTIAL) from a WEDGED run (count==0 → escalate). This pins the PRODUCER
side of that contract: the helper writes the integer atomically, no-ops on an unset
path, and never crashes the run on an I/O error (it would convert a banked-progress
night into a hard failure).

edge_validate's module top imports only stdlib (the heavy ``src.*`` imports live inside
main()), so this runs under a bare interpreter without the engine venv. Run either way:
    python3 scripts/test_edge_validate_progress.py     # standalone runner (exit 0 = pass)
    pytest scripts/test_edge_validate_progress.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import edge_validate  # noqa: E402  (after the path insert)


def test_write_then_read_roundtrip(tmpdir_path):
    pf = os.path.join(tmpdir_path, ".edge_validate_progress")
    edge_validate._write_progress(pf, 0)
    assert _read_int(pf) == 0, "initial reset must write 0"
    edge_validate._write_progress(pf, 50)
    assert _read_int(pf) == 50, "incremented count must overwrite the file"
    edge_validate._write_progress(pf, 9600)
    assert _read_int(pf) == 9600, "later count must overwrite the earlier one"


def test_atomic_no_tmp_residue(tmpdir_path):
    pf = os.path.join(tmpdir_path, ".edge_validate_progress")
    edge_validate._write_progress(pf, 42)
    assert not os.path.exists(pf + ".tmp"), "temp file must be os.replace'd away (atomic)"


def test_unset_path_is_noop(tmpdir_path):
    # An unset $EDGE_VALIDATE_PROGRESS_FILE → main() passes None → disabled, no file.
    edge_validate._write_progress(None, 5)
    edge_validate._write_progress("", 5)
    assert os.listdir(tmpdir_path) == [], "None/empty path must write nothing"


def test_io_error_is_loud_but_nonfatal(tmpdir_path, capsys=None):
    # Target a path whose parent is a FILE → open() raises NotADirectoryError. The
    # helper must swallow it (never crash the scoring run) AND print a warning — a
    # silently-unwritten sentinel would FALSE-escalate an otherwise-healthy drain.
    not_a_dir = os.path.join(tmpdir_path, "regular_file")
    with open(not_a_dir, "w") as fh:
        fh.write("x")
    bad_path = os.path.join(not_a_dir, "nested", ".edge_validate_progress")
    # Must NOT raise.
    edge_validate._write_progress(bad_path, 7)
    if capsys is not None:
        out = capsys.readouterr().out
        assert "could not write progress sentinel" in out, "I/O failure must be loud"


def _drive_main(n_winners, chunk_size, persist_fails, commit_ok):
    """Drive edge_validate.main() with DB + compute fully stubbed, recording every
    _write_progress(path, n) call. Proves main() actually EMITS the sentinel (0 at
    reset, then the cumulative COMMITTED count per chunk) — the producer half of the
    producer/consumer contract the shell tests can't reach (they inject the count via
    stub). Returns the recorded list of n values.

    The src.* package chain is stubbed so `from src.database.connection import get_db`
    inside main() resolves on a bare interpreter (no engine venv); all three modules are
    restored afterward, so on dora's real venv subsequent tests see the real src.
    """
    import types
    import contextlib

    calls = []

    class _FakeDB:
        def execute(self, sql, params=None):
            return types.SimpleNamespace(rowcount=1)

        def begin_nested(self):
            return contextlib.nullcontext()

        def commit(self):
            if not commit_ok:
                raise RuntimeError("simulated commit failure")

    @contextlib.contextmanager
    def _fake_get_db():
        yield _FakeDB()

    # Signature mirrors the real _persist, whose #1470 provenance params are
    # keyword-only WITHOUT defaults — a stub that omits them would mask a caller
    # that forgot to forward them.
    def _fake_persist(db, wid, status, oos_exp, oos_ci_low, oos_n, *,
                      gate_version, fill_model, oos_start, oos_end, dry_run,
                      appeal_consumed=False, appeal_ci_confidence=None, **kw):
        if persist_fails:
            raise RuntimeError("simulated per-winner persist failure")

    def _fake_result(wid):
        return {"winner_id": wid, "edge_status": "edge_validated",
                "oos_expectancy": 1.0, "oos_ci_low": 0.5, "oos_trade_count": 30,
                "strategy_type": "x", "instrument": "ES", "reason": "ok",
                "is_error_defer": False,
                # #1473 — persist_result REFUSES a verdict whose appeal status is unknown,
                # so a fixture must carry what every production producer now stamps.
                "is_appeal": False, "appeal_consumed": False, "appeal_ci_confidence": None,
                "is_rescore": False, "prior_verdict": None,
                "decisive_reason": "pass_edge_generalizes", "failed_conditions": [],
                "attempt_kind": "validation", "scoring_fingerprint": "a" * 64,
                "gate_config": {}, "data_context": {},
                "edge_gate_version": "edge_validate/2.0",   # #1470
                "edge_fill_model": "pessimistic+conservative_tp",
                "edge_oos_start": None, "edge_oos_end": None}

    conn_mod = types.ModuleType("src.database.connection")
    conn_mod.get_db = _fake_get_db
    db_mod = types.ModuleType("src.database")
    db_mod.connection = conn_mod
    src_mod = types.ModuleType("src")
    src_mod.database = db_mod

    saved_mods = {k: sys.modules.get(k) for k in ("src", "src.database", "src.database.connection")}
    saved_attrs = {
        "_write_progress": edge_validate._write_progress,
        "_load_winners": edge_validate._load_winners,
        "compute_all_winner_verdicts": edge_validate.compute_all_winner_verdicts,
        "_persist": edge_validate._persist,
        "_count_inactive_winners": edge_validate._count_inactive_winners,
    }
    saved_argv = sys.argv[:]
    try:
        sys.modules["src"] = src_mod
        sys.modules["src.database"] = db_mod
        sys.modules["src.database.connection"] = conn_mod
        edge_validate._write_progress = lambda path, n: calls.append(n)
        # Winners are DICTS in production; filter_appeal_eligible (#1473) reads
        # .get("edge_status") off each one, so ints would only ever have passed by
        # never reaching the appeal chokepoint.
        edge_validate._load_winners = lambda db, args, **kw: [
            {"id": f"{i:032d}", "edge_status": "discovered"} for i in range(n_winners)
        ]
        edge_validate.compute_all_winner_verdicts = \
            lambda chunk, args, eta, workers: [_fake_result(w["id"]) for w in chunk]
        edge_validate._persist = _fake_persist
        edge_validate._count_inactive_winners = lambda _db: 0
        sys.argv = ["edge_validate.py", "--workers", "1", "--chunk-size", str(chunk_size)]
        try:
            edge_validate.main()
        except SystemExit as exc:
            # Zero banked verdicts must fail loudly (#1485), while leaving the
            # progress sentinel at zero for the nightly wrapper.
            if not persist_fails or exc.code != 2:
                raise
        else:
            assert not persist_fails, "all writes failing must exit nonzero"
    finally:
        for k, v in saved_attrs.items():
            setattr(edge_validate, k, v)
        sys.argv = saved_argv
        for k, v in saved_mods.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v
    return calls


def test_main_resets_then_counts_committed(tmpdir_path):
    # 5 winners, chunk 2 → reset 0, then chunks [2,2,1] all persist → cumulative [0,2,4,5].
    calls = _drive_main(n_winners=5, chunk_size=2, persist_fails=False, commit_ok=True)
    assert calls == [0, 2, 4, 5], \
        f"main() must emit 0-at-reset then the cumulative committed count per chunk: got {calls}"


def test_main_zero_committed_chunk_not_counted(tmpdir_path):
    # Every per-winner persist fails (savepoint rolls back) but db.commit() succeeds →
    # zero verdicts banked → progress MUST stay 0, not len(chunk) (Forge HIGH fail-open):
    # else a systemic write bug masks a wedge as a healthy PARTIAL drain.
    # #1485 deliberately turns a selected-but-zero-progress run into a non-zero
    # exit so the drain loop cannot re-select the same batch forever. Keep the
    # sentinel assertions below: the exit is part of the producer contract, not
    # a reason to abort before checking the final value.
    import pytest

    with pytest.raises(SystemExit) as exc:
        calls = _drive_main(n_winners=5, chunk_size=2, persist_fails=True, commit_ok=True)
    assert exc.value.code == 2, "zero committed progress must fail the run loudly"
    calls = exc.value.progress_calls
    assert calls == [0, 0, 0, 0], \
        f"a chunk that banks zero verdicts must not count as progress: got {calls}"
    assert calls[-1] == 0, "final sentinel must be 0 → consumer reads WEDGED, not a false PARTIAL"


def _read_int(path):
    with open(path) as fh:
        return int(fh.read().strip())


# ─────────────────────────────────────────────────────────────────────────────
# Standalone runner (no pytest required — the engine Mac venv is dead; dora's venv
# runs the pytest path). Manages its own temp dir + capture so the same test bodies
# work under both `pytest` and `python3 this_file.py`.
# ─────────────────────────────────────────────────────────────────────────────
def _run_standalone():
    import io
    import shutil
    import tempfile
    import contextlib

    failures = 0
    for name, fn in sorted(globals().items()):
        if not name.startswith("test_") or not callable(fn):
            continue
        td = tempfile.mkdtemp(prefix="edgeprog-")
        try:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                if "capsys" in fn.__code__.co_varnames:
                    fn(td, capsys=_Capsys(buf))
                else:
                    fn(td)
            print(f"  PASS {name}")
        except AssertionError as e:
            print(f"  FAIL {name}: {e}")
            failures += 1
        except Exception as e:  # noqa: BLE001
            print(f"  ERROR {name}: {type(e).__name__}: {e}")
            failures += 1
        finally:
            shutil.rmtree(td, ignore_errors=True)
    print(f"\n{'ALL PASS' if failures == 0 else str(failures) + ' FAILURE(S)'}")
    return 1 if failures else 0


class _Capsys:
    """Minimal capsys shim for the standalone runner: redirect_stdout already
    captures into ``buf``; readouterr() returns its accumulated text."""
    def __init__(self, buf):
        self._buf = buf

    def readouterr(self):
        class _R:
            out = self._buf.getvalue()
            err = ""
        return _R()


# pytest fixture shim: provide a tmpdir_path string. Defined only if pytest is present.
try:
    import pytest

    @pytest.fixture
    def tmpdir_path(tmp_path):
        return str(tmp_path)
except ImportError:
    pass


if __name__ == "__main__":
    sys.exit(_run_standalone())
