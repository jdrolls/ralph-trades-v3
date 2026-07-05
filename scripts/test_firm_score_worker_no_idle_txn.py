"""AST guards for firm_score_worker idle-in-transaction hygiene (#541)."""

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
        or k == "firm_score_worker"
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

    core = types.ModuleType("src.core")
    core.__path__ = []
    sys.modules["src.core"] = core

    firm_configs = types.ModuleType("src.core.firm_configs")
    firm_configs.ALL_FIRM_CONFIGS = {}
    firm_configs.CURRENT_SCORE_VERSION = "test"
    firm_configs.get_firm_config = lambda firm, size: {}
    firm_configs.score_winner_all_firms_batched = lambda winner_id, pairs, winner_row: {}
    sys.modules["src.core.firm_configs"] = firm_configs

    # firm_score_worker imports honest_floor at module top (#862); shim it so the
    # module imports under the inert `src` package above (src.core.__path__ = [] can't
    # resolve the real submodule). The escalation test monkeypatches build_priority_queue
    # wholesale, so the shimmed predicate is never exercised — the import just needs to
    # succeed.
    honest_floor = types.ModuleType("src.core.honest_floor")
    honest_floor.fails_honest_floor = (
        lambda fresh_score, fresh_pf, min_fresh_score, min_fresh_pf,
        require_fresh=False: False
    )
    honest_floor.DEFAULT_MIN_FRESH_PF = 1.0
    honest_floor.DEFAULT_MIN_FRESH_SCORE = 0.0
    sys.modules["src.core.honest_floor"] = honest_floor


def import_firm_score_worker_module():
    install_import_shims()
    scripts_dir = Path(__file__).resolve().parent
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    sys.modules.pop("firm_score_worker", None)
    return importlib.import_module("firm_score_worker")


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


def test_winners_lookup_casts_ids_bind_to_uuid_array():
    """#907 regression: the winners batch-lookup binds ``winner_order`` — a list of
    Python ``str`` (build_priority_queue SELECTs ``w.id::text``) — against
    ``winners.id``, a PG ``UUID`` column. A bare ``id = ANY(:ids)`` makes psycopg2
    send ``text[]`` and PG has no ``uuid = text`` operator, crashing the nightly run
    (``operator does not exist: uuid = text``). The bind MUST cast to ``uuid[]``.

    Two independent traps, both pinned here:
      1. The cast must be present (no bare ``ANY(:ids)`` str-list-vs-uuid bind).
      2. The cast must use ``CAST(:ids AS uuid[])``, NOT ``:ids::uuid[]`` — SQLAlchemy
         text()'s bindparam regex breaks on ``:name`` immediately followed by ``::``,
         dropping the ``ids`` bind (binds a phantom ``id``) and raising a
         missing-parameter error at execute — swapping one crash for another. The file
         documents this exact footgun (~line 112). Verified on the real SQLAlchemy:
         ``text("... ANY(:ids::uuid[])")._bindparams`` == {'id'} (BROKEN);
         ``ANY(CAST(:ids AS uuid[]))`` == {'ids'} (OK). Also proven end-to-end against a
         real postgres@14 cluster through the SQLAlchemy text() layer.

    SQLite (the repo's hermetic DB-path stand-in) is lenient on the ``uuid`` type and
    would NOT catch trap 1, so this is a source-pin guard."""
    src = (Path(__file__).resolve().parent / "firm_score_worker.py").read_text()
    # Normalize whitespace so the assertion is layout-insensitive.
    flat = " ".join(src.split())
    # Trap 1: the winners lookup must carry the uuid[] cast on its ids bind.
    assert "ANY(CAST(:ids AS uuid[]))" in flat, \
        "winners batch-lookup must cast the :ids bind to uuid[] via CAST(:ids AS " \
        "uuid[]) (#907: str list vs uuid column raises 'operator does not exist: " \
        "uuid = text')"
    # Trap 1: no un-cast ANY(:ids) survives (a str-list bind against a uuid column).
    assert "ANY(:ids)" not in flat, \
        "found an un-cast ANY(:ids) bind — a str list vs uuid column will crash " \
        "with 'operator does not exist: uuid = text' (#907)"
    # Trap 2: the SQLAlchemy-breaking ``:ids::`` form must NOT be used — it drops the
    # bind and re-crashes with a missing-parameter error (#907 Forge CRITICAL).
    assert ":ids::" not in flat, \
        "':ids::' breaks SQLAlchemy text() bindparam parsing (drops the ids bind); " \
        "use CAST(:ids AS uuid[]) instead (#907)"


def test_main_persist_block_runs_no_compute_and_savepoints_each_winner():
    src = (Path(__file__).resolve().parent / "firm_score_worker.py").read_text()
    tree = ast.parse(src)
    main_fn = next(
        n for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef) and n.name == "main"
    )

    persist_block = next(
        (n for n in ast.walk(main_fn)
         if isinstance(n, ast.With) and _is_get_db_with(n)
         and "upsert_score" in _call_names(n)),
        None,
    )
    assert persist_block is not None, "no persist `with get_db()` block found in main()"

    calls = _call_names(persist_block)
    assert "score_winner_all_firms_batched" not in calls, \
        "score_winner_all_firms_batched() is called inside main()'s persist transaction"
    assert "begin_nested" in calls, \
        "persist loop must wrap each winner in db.begin_nested() (SAVEPOINT)"


def test_batch_compute_is_hoisted_out_of_get_db_session():
    src = (Path(__file__).resolve().parent / "firm_score_worker.py").read_text()
    tree = ast.parse(src)
    main_fn = next(
        n for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef) and n.name == "main"
    )

    assert "score_winner_all_firms_batched" in _call_names(main_fn)
    get_db_blocks_calling_compute = [
        n for n in ast.walk(main_fn)
        if isinstance(n, ast.With)
        and _is_get_db_with(n)
        and "score_winner_all_firms_batched" in _call_names(n)
    ]
    assert get_db_blocks_calling_compute == []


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


def test_persist_commit_failure_escalates_to_nonzero_exit(monkeypatch, capsys):
    """Behavioural proof of the #541 escalation: a per-winner PERSIST commit failure must
    NOT report green. It increments persist_failures, prints a 🚨 CRITICAL alarm, exits
    non-zero (so run-firm-score.sh / systemd reports FAILED), and writes the PERSISTED
    (committed) count to firm_score_runs — not the COMPUTE total (silent-failure-hunter
    CRITICAL). Drives the real main() under shims (so the import helpers are exercised)."""
    fsw = import_firm_score_worker_module()

    monkeypatch.setattr(fsw, "ALL_FIRM_CONFIGS", {"apex": {50000: {}}})
    monkeypatch.setattr(fsw, "get_firm_config", lambda firm, size: {})
    monkeypatch.setattr(fsw, "latest_data_date", lambda: None)
    monkeypatch.setattr(
        fsw, "build_priority_queue",
        lambda db, firms, sizes, data_end_date, shard=None: [("w1", "apex", 50000, 0)],
    )
    monkeypatch.setattr(
        fsw, "score_winner_all_firms_batched",
        lambda winner_id, pairs, winner_row: {
            ("apex", 50000): {
                "contract_compatible": True, "eval_pass_rate": 0.5, "eval_score": 50.0,
                "pa_survival_rate": 0.4, "pa_avg_cycles": 1.0, "pa_avg_extracted": 100.0,
                "pa_score": 50.0,
            },
            "__meta__": {"data_end_timestamp": None},
        },
    )
    monkeypatch.setattr(fsw, "upsert_score", lambda *a, **k: None)

    telemetry: dict = {}

    class _Result:
        def __init__(self, scalar_val=None, rows=None):
            self._scalar, self._rows = scalar_val, rows or []

        def scalar(self):
            return self._scalar

        def fetchall(self):
            return self._rows

    class _ReadDb:
        def execute(self, sql, params=None):
            s = str(sql)
            if "INSERT INTO firm_score_runs" in s:
                return _Result(scalar_val=7)
            if "id = ANY" in s:
                return _Result(rows=[("w1", "trend", "ES.v.0", {}, 80.0, "eval")])
            return _Result()

        def commit(self):
            pass

    class _Savepoint:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class _PersistDb:
        def __init__(self):
            self.n_commits = 0

        def begin_nested(self):
            return _Savepoint()

        def execute(self, sql, params=None):
            telemetry.update(params or {})
            return _Result()

        def commit(self):
            self.n_commits += 1
            if self.n_commits == 1:  # per-winner commit fails; telemetry commit succeeds
                raise RuntimeError("simulated commit failure")

        def rollback(self):
            pass

    class _Ctx:
        def __init__(self, db):
            self.db = db

        def __enter__(self):
            return self.db

        def __exit__(self, *a):
            return False

    sessions: list = []

    def _fake_get_db():
        db = _ReadDb() if not sessions else _PersistDb()
        sessions.append(db)
        return _Ctx(db)

    monkeypatch.setattr(fsw, "get_db", _fake_get_db)
    monkeypatch.setattr(
        sys, "argv",
        ["firm_score_worker.py", "--firm", "apex", "--account-sizes", "50000"],
    )

    with pytest.raises(SystemExit) as exc:
        fsw.main()
    assert exc.value.code == 1

    out = capsys.readouterr().out
    assert "🚨 CRITICAL: firm_score_worker" in out
    assert "Persist failures:1" in out
    # firm_score_runs telemetry records the PERSISTED count (0), not the COMPUTE total (1).
    assert telemetry.get("s") == 0
    assert telemetry.get("e") == 0
