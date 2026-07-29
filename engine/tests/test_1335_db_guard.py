"""Regression tests for the #1335 DB guard (incident: 2026-07-29)."""

from __future__ import annotations

import importlib
import importlib.util
import os
from pathlib import Path
import sys
from types import ModuleType

import pytest


def _load_conftest() -> ModuleType:
    """Get pytest's root conftest module, with a path-based fallback for direct runs."""
    try:
        return importlib.import_module("conftest")
    except ImportError:
        path = Path(__file__).parent / "conftest.py"
        spec = importlib.util.spec_from_file_location("ralph_db_guard_conftest", path)
        if spec is None or spec.loader is None:
            raise RuntimeError(f"Unable to load #1335 conftest from {path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module


_CONFTST = _load_conftest()


def test_allowlist_rejects_non_test_database(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RALPH_TEST_DB", raising=False)
    assert _CONFTST._db_target_allowed("ralph") is False
    assert _CONFTST._db_target_allowed("ralph_test") is True
    assert _CONFTST._db_target_allowed(None) is False
    assert _CONFTST._db_target_allowed("") is False


def test_explicit_ephemeral_opt_in_allows_any_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("RALPH_TEST_DB", "1")
    assert _CONFTST._db_target_allowed("ralph") is True


@pytest.mark.skipif(
    os.environ.get("RALPH_TEST_DB") == "1",
    reason="RALPH_TEST_DB=1 intentionally disables the #1335 database-name allowlist",
)
def test_sqlalchemy_blocks_live_database_before_network_io() -> None:
    from sqlalchemy import create_engine

    engine = create_engine("postgresql+psycopg2://x:y@127.0.0.1:59999/ralph")
    with pytest.raises(RuntimeError, match="#1335"):
        engine.connect()
    engine.dispose()


@pytest.mark.skipif(
    os.environ.get("RALPH_TEST_DB") == "1",
    reason="RALPH_TEST_DB=1 intentionally disables the #1335 database-name allowlist",
)
def test_psycopg2_blocks_live_database_before_network_io() -> None:
    import psycopg2

    with pytest.raises(RuntimeError, match="#1335"):
        psycopg2.connect(
            host="127.0.0.1",
            port=59999,
            dbname="ralph",
            user="x",
            password="y",
            connect_timeout=1,
        )


@pytest.mark.skipif(
    os.environ.get("RALPH_TEST_DB") == "1",
    reason="RALPH_TEST_DB=1 intentionally disables the #1335 database-name allowlist",
)
def test_test_suffix_reaches_network_instead_of_guard() -> None:
    from sqlalchemy import create_engine

    engine = create_engine(
        "postgresql+psycopg2://x:y@127.0.0.1:59999/ralph_test?connect_timeout=1"
    )
    try:
        with pytest.raises(Exception) as raised:
            engine.connect()
        assert not (
            isinstance(raised.value, RuntimeError) and "#1335" in str(raised.value)
        )
    finally:
        engine.dispose()
