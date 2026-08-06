"""AST guards for edge_validate idle-in-transaction hygiene (#541)."""

from __future__ import annotations

import ast
import importlib
import sys
import types
from pathlib import Path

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
    """install_import_shims() installs inert `sqlalchemy`/`src.*` fakes into
    sys.modules with no restore. Snapshot + restore around each test so this file
    can't silently pollute co-collected engine tests on dora's real venv
    (pr-test-analyzer C1, #533). Each test re-installs its own shims, so cleaning
    up AFTER never starves the test body."""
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
    sys.modules["src.database.connection"] = connection


def import_edge_validate_module():
    install_import_shims()
    scripts_dir = Path(__file__).resolve().parent
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    sys.modules.pop("edge_validate", None)
    return importlib.import_module("edge_validate")


def _is_get_db_with(node: ast.With) -> bool:
    return any(
        isinstance(it.context_expr, ast.Call)
        and isinstance(it.context_expr.func, ast.Name)
        and it.context_expr.func.id == "get_db"
        for it in node.items
    )


def _call_names(node: ast.AST) -> set[str]:
    names: set[str] = set()
    for c in ast.walk(node):
        if isinstance(c, ast.Call):
            if isinstance(c.func, ast.Attribute):
                names.add(c.func.attr)
            elif isinstance(c.func, ast.Name):
                names.add(c.func.id)
    return names


def test_main_persist_block_runs_no_compute_and_savepoints_each_winner():
    src = (Path(__file__).resolve().parent / "edge_validate.py").read_text()
    tree = ast.parse(src)
    main_fn = next(
        n for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef) and n.name == "main"
    )

    persist_block = next(
        (n for n in ast.walk(main_fn)
         if isinstance(n, ast.With) and _is_get_db_with(n)
         # #1470 routed both persist sites through the _persist_result mapper; #1473 put the
         # appeal-policy wrapper `persist_result` in front of it at the drain site. Accept the
         # names explicitly: a prefix/substring match would also swallow a future helper that
         # merely mentions persist, and this predicate is what SELECTS the block every
         # assertion below runs against — silently matching nothing would pass vacuously.
         and {"_persist", "_persist_result", "persist_result"} & _call_names(n)),
        None,
    )
    assert persist_block is not None, "no persist `with get_db()` block found in main()"

    calls = _call_names(persist_block)
    for forbidden in (
        "run_full_backtest",
        "compute_winner_verdict",
        "compute_all_winner_verdicts",
        "_compute_all_winner_verdicts_with_executor",
        "validate_winner",
    ):
        assert forbidden not in calls, \
            f"{forbidden}() is called inside main()'s persist transaction — #541 leak reintroduced"
    assert "begin_nested" in calls, \
        "persist loop must wrap each winner in db.begin_nested() (SAVEPOINT)"

    get_db_blocks = [
        n for n in ast.walk(main_fn)
        if isinstance(n, ast.With) and _is_get_db_with(n)
    ]
    assert get_db_blocks, "no `with get_db()` blocks found in main()"
    for block in get_db_blocks:
        block_calls = _call_names(block)
        for forbidden in ("compute_all_winner_verdicts", "_compute_all_winner_verdicts_with_executor"):
            assert forbidden not in block_calls, \
                f"{forbidden}() is called inside a main() `with get_db()` block — #533 leak reintroduced"


def test_score_winner_all_firms_batched_signature_uses_preloaded_winner_row():
    src = (
        Path(__file__).resolve().parent.parent
        / "engine" / "src" / "core" / "firm_configs.py"
    ).read_text()
    tree = ast.parse(src)
    fn = next(
        n for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef) and n.name == "score_winner_all_firms_batched"
    )
    args = [a.arg for a in fn.args.args]
    assert "winner_row" in args
    assert "db_session" not in args
