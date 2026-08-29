#!/usr/bin/env python3
"""Hermetic direct-script tests for the SimRalph-Test advisory-lock owner."""
from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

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
    def __init__(self, **values): self.row = Row(**values)
    def fetchone(self): return self.row


class Session:
    def __init__(self, *, contender=False, lost=False, release=True):
        self.contender, self.lost, self.release = contender, lost, release
        self.closed = False

    def execute(self, statement, parameters=None):
        sql = str(statement)
        if "pg_try" in sql: return Result(acquired=not self.contender)
        if "backend" in sql:
            if self.lost: raise RuntimeError("connection closed")
            return Result(backend_pid=123)
        return Result(released=self.release)

    def close(self): self.closed = True


class Context:
    def __init__(self, session): self.session, self.exited = session, False
    def __enter__(self): return self.session
    def __exit__(self, *_): self.exited = True


class OwnershipTests(unittest.TestCase):
    def setUp(self):
        # Production has no SQLAlchemy fallback.  Direct-script fakes inject a
        # transparent statement factory so this suite has no SQLAlchemy import.
        self.text = patch.object(ownership, "_text", side_effect=lambda sql: sql)
        self.text.start()

    def tearDown(self): self.text.stop()

    def test_contention_fails_closed_and_closes_context(self):
        session = Session(contender=True)
        context = Context(session)
        with self.assertRaisesRegex(ownership.OwnershipError, "contention"):
            ownership.acquire_simralph_test_ownership(lambda: context)
        self.assertTrue(context.exited)

    def test_session_loss_fails_closed(self):
        context = Context(Session(lost=True))
        with self.assertRaisesRegex(ownership.OwnershipError, "session lost"):
            ownership.acquire_simralph_test_ownership(lambda: context)
        self.assertTrue(context.exited)

    def test_release_failure_marks_lease_released_and_closes_context(self):
        session = Session(release=False)
        context = Context(session)
        lease = ownership.acquire_simralph_test_ownership(lambda: context)
        with self.assertRaisesRegex(ownership.OwnershipError, "release"):
            lease.release()
        self.assertTrue(lease.released)
        self.assertTrue(context.exited)

    def test_successful_release_is_idempotent(self):
        session = Session()
        context = Context(session)
        lease = ownership.acquire_simralph_test_ownership(lambda: context)
        lease.release()
        lease.release()
        self.assertTrue(lease.released)
        self.assertTrue(context.exited)


if __name__ == "__main__":
    unittest.main()
