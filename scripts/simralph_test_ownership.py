#!/usr/bin/env python3
"""Exclusive, session-scoped ownership of the reserved SimRalph-Test account.

The lock deliberately has no table or migration dependency.  PostgreSQL releases a
session advisory lock when its connection dies, which is preferable to a durable
lease that could strand the account after a canary process crashes.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Protocol

TEST_ACCOUNT = "SimRalph-Test"
_LOCK_NAMESPACE = 1593
_LOCK_KEY = 0x53494D52  # "SIMR"; stable, non-secret advisory-lock key


class OwnershipError(RuntimeError):
    """Raised when exclusive ownership cannot be established or retained."""


class SessionLike(Protocol):
    def execute(self, statement: object, parameters: dict[str, object] | None = None) -> object: ...
    def close(self) -> object: ...


class SessionContextLike(Protocol):
    def __enter__(self) -> SessionLike: ...
    def __exit__(self, exc_type: object, exc: object, tb: object) -> object: ...


def _text(sql: str) -> object:
    from sqlalchemy import text
    return text(sql)


def _scalar(result: object, name: str) -> object:
    row = getattr(result, "fetchone", lambda: None)()
    if row is None:
        raise OwnershipError(f"ownership query returned no {name}")
    mapping = getattr(row, "_mapping", None)
    if mapping is not None and name in mapping:
        return mapping[name]
    try:
        return row[0]
    except (IndexError, KeyError, TypeError) as exc:
        raise OwnershipError(f"ownership query returned malformed {name}") from exc


@dataclass
class SimRalphTestOwnership:
    """One acquired advisory-lock session, released exactly once by ``release``."""

    session: SessionLike
    context: SessionContextLike | None = None
    acquired: bool = True
    released: bool = False

    def assert_held(self) -> None:
        """Fail closed when the dedicated database session is no longer usable."""
        if not self.acquired or self.released:
            raise OwnershipError("SimRalph-Test ownership is not held")
        try:
            value = _scalar(self.session.execute(_text("SELECT pg_backend_pid() AS backend_pid")), "backend_pid")
        except Exception as exc:
            raise OwnershipError(f"SimRalph-Test ownership session lost: {exc}") from exc
        if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
            raise OwnershipError("SimRalph-Test ownership session returned malformed backend pid")

    def release(self) -> None:
        """Unlock before returning the dedicated session to a pool; never hide failure."""
        if self.released:
            return
        try:
            value = _scalar(self.session.execute(
                _text("SELECT pg_advisory_unlock(:namespace, :key) AS released"),
                {"namespace": _LOCK_NAMESPACE, "key": _LOCK_KEY},
            ), "released")
            if value is not True:
                raise OwnershipError("SimRalph-Test ownership release was not acknowledged")
        except OwnershipError:
            raise
        except Exception as exc:
            raise OwnershipError(f"SimRalph-Test ownership release failed: {exc}") from exc
        finally:
            self.released = True
            if self.context is not None:
                self.context.__exit__(None, None, None)
            else:
                self.session.close()


def acquire_simralph_test_ownership(
    session_factory: Callable[[], SessionContextLike],
) -> SimRalphTestOwnership:
    """Acquire the dedicated session lock, or raise without normalizing contention."""
    context = session_factory()
    session = context.__enter__()
    try:
        acquired = _scalar(session.execute(
            _text("SELECT pg_try_advisory_lock(:namespace, :key) AS acquired"),
            {"namespace": _LOCK_NAMESPACE, "key": _LOCK_KEY},
        ), "acquired")
        if acquired is not True:
            raise OwnershipError("SimRalph-Test ownership contention")
        lease = SimRalphTestOwnership(session=session, context=context)
        lease.assert_held()
        return lease
    except Exception:
        context.__exit__(None, None, None)
        raise
