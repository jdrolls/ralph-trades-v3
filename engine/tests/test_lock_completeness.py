"""Lockfile completeness + #1335 DB-name isolation (issue #1709)."""

from __future__ import annotations

import importlib
import importlib.util
import re
import sys
from pathlib import Path
from types import ModuleType

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_LOCK_PATH = _REPO_ROOT / "engine" / "requirements.lock"
_CHECKER_PATH = _REPO_ROOT / "scripts" / "check_engine_lock.py"
_CONFTEST_PATH = Path(__file__).resolve().parent / "conftest.py"


def _load_lock_checker() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_engine_lock", _CHECKER_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load lock checker from {_CHECKER_PATH}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _load_conftest() -> ModuleType:
    """Get pytest's root conftest module, with a path-based fallback for direct runs."""
    try:
        return importlib.import_module("conftest")
    except ImportError:
        spec = importlib.util.spec_from_file_location(
            "ralph_lock_completeness_conftest", _CONFTEST_PATH
        )
        if spec is None or spec.loader is None:
            raise RuntimeError(f"Unable to load engine conftest from {_CONFTEST_PATH}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module


_LOCK_CHECKER = _load_lock_checker()
_CONFTST = _load_conftest()


def test_runtime_lock_contains_every_pyproject_dependency() -> None:
    result = _LOCK_CHECKER.check(root=_REPO_ROOT)
    assert result.error is None, result.error
    assert result.missing == (), "MISSING:\n" + "\n".join(result.missing)
    assert result.ok
    assert _LOCK_CHECKER.main([]) == 0


def test_runtime_lock_contains_pandas_market_calendars() -> None:
    text = _LOCK_PATH.read_text(encoding="utf-8")
    assert re.search(
        r"(?i)^pandas.market.calendars==",
        text,
        flags=re.MULTILINE,
    ), "engine/requirements.lock is missing pandas_market_calendars==<version>"


def test_lock_is_not_an_incomplete_environment_freeze() -> None:
    text = _LOCK_PATH.read_text(encoding="utf-8")
    header_lines: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped == "" or stripped.startswith("#"):
            header_lines.append(line)
            continue
        break
    header = "\n".join(header_lines)
    header_lower = header.lower()
    assert "pip freeze" not in header_lower, (
        "engine/requirements.lock header still documents pip freeze as the "
        "regenerate path; lock from a declared compile (uv pip compile)"
    )
    assert (
        "uv pip compile" in header_lower
        or "uv lock" in header_lower
        or "pip-compile" in header_lower
    ), (
        "engine/requirements.lock header must mention uv pip compile "
        "(or equivalent compile-from-declared) as the regenerate path"
    )


def test_production_database_name_is_refused_by_engine_conftest_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("RALPH_TEST_DB", raising=False)
    assert _CONFTST._db_target_allowed("ralph") is False
    assert _CONFTST._db_target_allowed("ralph_test") is True
