from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "simralph_test_ownership.py"
spec = importlib.util.spec_from_file_location("simralph_test_ownership", SCRIPT)
assert spec and spec.loader
ownership = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = ownership
spec.loader.exec_module(ownership)


class Row:
    def __init__(self, **values): self._mapping = values
    def __getitem__(self, index): return list(self._mapping.values())[index]
class Result:
    def __init__(self, **values): self.row=Row(**values)
    def fetchone(self): return self.row
class Session:
    def __init__(self, *, contender=False, lost=False, release=True): self.contender,self.lost,self.release=contender,lost,release; self.closed=False
    def execute(self, statement, parameters=None):
        sql=str(statement)
        if "pg_try" in sql: return Result(acquired=not self.contender)
        if "backend" in sql:
            if self.lost: raise RuntimeError("connection closed")
            return Result(backend_pid=123)
        return Result(released=self.release)
    def close(self): self.closed=True
class Context:
    def __init__(self, session): self.session=session; self.exited=False
    def __enter__(self): return self.session
    def __exit__(self, *_): self.exited=True


def test_contention_fails_closed_and_closes_session():
    session=Session(contender=True); context=Context(session)
    with pytest.raises(ownership.OwnershipError, match="contention"):
        ownership.acquire_simralph_test_ownership(lambda:context)
    assert context.exited


def test_session_loss_and_release_error_fail_closed():
    session=Session(lost=True); context=Context(session)
    with pytest.raises(ownership.OwnershipError, match="session lost"):
        ownership.acquire_simralph_test_ownership(lambda:context)
    session=Session(release=False); lease=ownership.acquire_simralph_test_ownership(lambda:Context(session))
    with pytest.raises(ownership.OwnershipError, match="release"):
        lease.release()
    assert lease.released
