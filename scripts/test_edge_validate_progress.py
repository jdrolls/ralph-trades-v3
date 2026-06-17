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
