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
    firm_configs.APEX_ACCOUNTS = {}
    firm_configs.CURRENT_SCORE_VERSION = "test"
    firm_configs.FIRM_ECONOMIC_EVALUATION_VERSION = "test-economic-v1"
    firm_configs.FIRM_SCORE_EPOCH = "test-epoch-v1"
    firm_configs.FIRM_SIMULATION_CONTRACT_VERSION = "test-simulation-v1"
    firm_configs.canonical_pa_lifecycle_contract_for_firm = (
        lambda config, contracts: ({"version": "test-lifecycle-v1"}, None)
    )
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


def test_unsupported_economic_pairs_skip_the_backtest(monkeypatch):
    module = import_firm_score_worker_module()
    pairs = [("bulenox", 50_000), ("tradeify", 100_000)]
    monkeypatch.setattr(
        module,
        "lifecycle_contracts_for_pairs",
        lambda selected, winner: ({}, {pair: "missing product contract" for pair in selected}),
    )
    monkeypatch.setattr(
        module,
        "score_winner_all_firms_batched",
        lambda *args, **kwargs: pytest.fail("unsupported pairs must not start a backtest"),
    )

    batch, errors = module.score_supported_economic_pairs("winner-1", pairs, None)

    assert errors == {pair: "missing product contract" for pair in pairs}
    assert set(batch) == set(pairs)
    assert all(
        result["error"]
        == "economic_evaluation_unavailable: missing product contract"
        for result in batch.values()
    )


def test_mixed_economic_batch_scores_only_supported_pairs(monkeypatch):
    module = import_firm_score_worker_module()
    supported = ("apex", 50_000)
    unsupported = ("bulenox", 50_000)
    observed = {}

    monkeypatch.setattr(
        module,
        "lifecycle_contracts_for_pairs",
        lambda selected, winner: (
            {supported: {"version": "apex-test-v1"}},
            {unsupported: "missing product contract"},
        ),
    )

    def scorer(winner_id, selected, winner_row, *, lifecycle_contracts):
        observed.update(
            winner_id=winner_id,
            pairs=selected,
            contracts=lifecycle_contracts,
        )
        return {supported: {"error": None}, "__meta__": {"trade_count": 1}}

    monkeypatch.setattr(module, "score_winner_all_firms_batched", scorer)

    batch, _ = module.score_supported_economic_pairs(
        "winner-2", [supported, unsupported], None
    )

    assert observed == {
        "winner_id": "winner-2",
        "pairs": [supported],
        "contracts": {supported: {"version": "apex-test-v1"}},
    }
    assert batch[supported]["error"] is None
    assert batch[unsupported]["error"] == (
        "economic_evaluation_unavailable: missing product contract"
    )


def test_isolated_persist_helper_runs_no_compute_and_savepoints_each_winner():
    src = (Path(__file__).resolve().parent / "firm_score_worker.py").read_text()
    tree = ast.parse(src)
    persist_fn = next(
        n for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef) and n.name == "persist_winner_outcome"
    )

    persist_block = next(
        (n for n in ast.walk(persist_fn)
         if isinstance(n, ast.With) and _is_get_db_with(n)
         and "upsert_score" in _call_names(n)),
        None,
    )
    assert persist_block is not None, "no isolated persist `with get_db()` block found"

    calls = _call_names(persist_block)
    assert "score_winner_all_firms_batched" not in calls, \
        "score_winner_all_firms_batched() is called inside the persist transaction"
    assert "begin_nested" in calls, \
        "persist helper must wrap each winner in db.begin_nested() (SAVEPOINT)"


def test_batch_compute_is_hoisted_out_of_get_db_session():
    src = (Path(__file__).resolve().parent / "firm_score_worker.py").read_text()
    tree = ast.parse(src)
    main_fn = next(
        n for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef) and n.name == "main"
    )

    assert "score_supported_economic_pairs" in _call_names(main_fn)
    helper_fn = next(
        n for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef) and n.name == "score_supported_economic_pairs"
    )
    assert "score_winner_all_firms_batched" in _call_names(helper_fn)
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
        lambda db, firms, sizes, data_end_date, shard=None, **kwargs: [("w1", "apex", 50000, 0)],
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
    telemetry: dict = {}

    class _Result:
        def __init__(self, scalar_val=None, rows=None):
            self._scalar, self._rows = scalar_val, rows or []

        def scalar(self):
            return self._scalar

        def fetchone(self):
            return self._rows[0] if self._rows else None

        def fetchall(self):
            return self._rows

    class _ReadDb:
        def execute(self, sql, params=None):
            s = str(sql)
            if "FROM economic_model_epoch_current_state" in s:
                return _Result(rows=[(
                    1, fsw.TARGET_EPOCH_OBJECTIVE_IDENTITY,
                    fsw.FIRM_ECONOMIC_EVALUATION_VERSION,
                    fsw.TARGET_COST_MODEL_VERSION, fsw.TARGET_FILL_MODEL_VERSION,
                    fsw.FIRM_SIMULATION_CONTRACT_VERSION,
                    "test-revision", "snapshot", "hash", "2026-09-14",
                )])
            if "INSERT INTO firm_score_runs" in s:
                return _Result(scalar_val=7)
            if "id = ANY" in s:
                return _Result(rows=[("w1", "trend", "ES.v.0", {}, 80.0, "eval")])
            if "UPDATE firm_score_runs" in s:
                telemetry.update(params or {})
            return _Result()

        def commit(self):
            pass

    class _Ctx:
        def __init__(self, db):
            self.db = db

        def __enter__(self):
            return self.db

        def __exit__(self, *a):
            return False

    def _fake_get_db():
        return _Ctx(_ReadDb())

    monkeypatch.setattr(fsw, "get_db", _fake_get_db)
    monkeypatch.setattr(fsw, "current_source_revision", lambda: "test-revision")
    # The persist helper owns the per-winner transaction. Simulate its failed commit
    # here so main must retain the durable count at zero and exit non-zero.
    monkeypatch.setattr(
        fsw, "persist_winner_outcome",
        lambda outcome: (_ for _ in ()).throw(RuntimeError("simulated commit failure")),
    )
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


def _success_batch():
    return {
        ("apex", 50000): {
            "contract_compatible": True, "eval_pass_rate": 0.5, "eval_score": 50.0,
            "pa_survival_rate": 0.4, "pa_avg_cycles": 1.0, "pa_avg_extracted": 100.0,
            "pa_score": 50.0,
        },
        "__meta__": {"data_end_timestamp": None},
    }


def _install_main_fakes(monkeypatch, fsw, queue, events, telemetry):
    """Install a no-DB main harness that records session boundaries and telemetry."""
    monkeypatch.setattr(fsw, "ALL_FIRM_CONFIGS", {"apex": {50000: {}}})
    monkeypatch.setattr(fsw, "get_firm_config", lambda firm, size: {})
    monkeypatch.setattr(fsw, "latest_data_date", lambda: None)
    monkeypatch.setattr(fsw, "current_source_revision", lambda: "test-revision")
    monkeypatch.setattr(
        fsw, "build_priority_queue",
        lambda db, firms, sizes, data_end_date, shard=None, **kwargs: queue,
    )

    class _Result:
        def __init__(self, scalar_val=None, rows=None):
            self._scalar, self._rows = scalar_val, rows or []

        def scalar(self): return self._scalar
        def fetchone(self): return self._rows[0] if self._rows else None
        def fetchall(self): return self._rows

    class _Db:
        def execute(self, sql, params=None):
            statement = str(sql)
            if "FROM economic_model_epoch_current_state" in statement:
                return _Result(rows=[(
                    1, fsw.TARGET_EPOCH_OBJECTIVE_IDENTITY,
                    fsw.FIRM_ECONOMIC_EVALUATION_VERSION,
                    fsw.TARGET_COST_MODEL_VERSION, fsw.TARGET_FILL_MODEL_VERSION,
                    fsw.FIRM_SIMULATION_CONTRACT_VERSION,
                    "test-revision", "snapshot", "hash", "2026-09-14",
                )])
            if "INSERT INTO firm_score_runs" in statement:
                return _Result(scalar_val=99)
            if "id = ANY" in statement:
                rows = [(wid, "trend", "ES.v.0", {}, 80.0, "eval")
                        for wid in dict.fromkeys(item[0] for item in queue)]
                return _Result(rows=rows)
            if "UPDATE firm_score_runs" in statement:
                telemetry.update(params or {})
            return _Result()

        def commit(self): events.append("db-commit")

    active_sessions = {"count": 0}

    class _Ctx:
        def __enter__(self):
            active_sessions["count"] += 1
            events.append("db-open")
            return _Db()

        def __exit__(self, *a):
            active_sessions["count"] -= 1
            events.append("db-close")
            return False

    monkeypatch.setattr(fsw, "get_db", _Ctx)
    monkeypatch.setattr(
        sys, "argv",
        ["firm_score_worker.py", "--firm", "apex", "--account-sizes", "50000"],
    )
    return active_sessions


def test_incremental_persist_commits_before_second_compute_and_compute_has_no_db_session(
    monkeypatch,
):
    """A second expensive score cannot start before the first outcome is banked."""
    fsw = import_firm_score_worker_module()
    events: list[str] = []
    telemetry: dict = {}
    active = _install_main_fakes(
        monkeypatch, fsw,
        [("w1", "apex", 50000, 0), ("w2", "apex", 50000, 0)],
        events, telemetry,
    )

    def compute(winner_id, pairs, winner_row):
        assert active["count"] == 0, "expensive compute ran with a DB session open"
        if winner_id == "w2":
            assert events[-1] == "persist:w1", "second compute started before w1 committed"
        events.append(f"compute:{winner_id}")
        return _success_batch()

    def persist(outcome):
        assert active["count"] == 0, "test harness persist must follow closed compute session"
        events.append(f"persist:{outcome['winner_id']}")

    monkeypatch.setattr(fsw, "score_winner_all_firms_batched", compute)
    monkeypatch.setattr(fsw, "persist_winner_outcome", persist)

    fsw.main()

    assert [e for e in events if e.startswith(("compute:", "persist:"))] == [
        "compute:w1", "persist:w1", "compute:w2", "persist:w2",
    ]
    assert telemetry["s"] == 2 and telemetry["e"] == 0 and telemetry["r"] == 0


def test_internal_time_cap_reports_only_durably_committed_progress(monkeypatch):
    fsw = import_firm_score_worker_module()
    events: list[str] = []
    telemetry: dict = {}
    _install_main_fakes(
        monkeypatch, fsw,
        [("w1", "apex", 50000, 0), ("w2", "apex", 50000, 0)],
        events, telemetry,
    )
    monkeypatch.setattr(fsw, "score_winner_all_firms_batched",
                        lambda winner_id, pairs, winner_row: _success_batch())
    monkeypatch.setattr(fsw, "persist_winner_outcome",
                        lambda outcome: events.append(f"persist:{outcome['winner_id']}"))
    # deadline setup -> 0; first loop check -> 0; second loop check -> deadline.
    ticks = iter((0.0, 0.0, 3600.0))
    monkeypatch.setattr(fsw.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(
        sys, "argv",
        ["firm_score_worker.py", "--firm", "apex", "--account-sizes", "50000", "--max-hours", "1"],
    )

    fsw.main()

    assert events == ["db-open", "db-commit", "db-close", "persist:w1", "db-open", "db-commit", "db-close"]
    assert telemetry["s"] == 1 and telemetry["e"] == 0
    assert telemetry["r"] == 1 and telemetry["t"] is True


def test_persist_helper_rolls_back_only_the_failed_winner_and_next_can_commit(monkeypatch):
    fsw = import_firm_score_worker_module()
    events: list[str] = []

    class _Nested:
        def __enter__(self): return self
        def __exit__(self, *a): return False

    class _Db:
        def __init__(self, label): self.label = label
        def begin_nested(self): return _Nested()
        def commit(self): events.append(f"commit:{self.label}")
        def rollback(self): events.append(f"rollback:{self.label}")

    class _Ctx:
        def __init__(self, db): self.db = db
        def __enter__(self): return self.db
        def __exit__(self, *a): return False

    dbs = iter((_Db("w1"), _Db("w2")))
    monkeypatch.setattr(fsw, "get_db", lambda: _Ctx(next(dbs)))

    def upsert(db, winner_id, *args):
        events.append(f"upsert:{winner_id}")
        if winner_id == "w1":
            raise RuntimeError("simulated winner-one write failure")

    monkeypatch.setattr(fsw, "upsert_score", upsert)
    monkeypatch.setattr(fsw, "record_economic_failure", lambda *args: {})
    failed = {"winner_id": "w1", "pairs": [("apex", 50000)], "error": "compute failed",
              "batch": None, "data_end_ts": None, "per_pair_ms": 0}
    succeeded = {**failed, "winner_id": "w2"}

    with pytest.raises(RuntimeError):
        fsw.persist_winner_outcome(failed)
    fsw.persist_winner_outcome(succeeded)

    assert events == ["upsert:w1", "rollback:w1", "upsert:w2", "commit:w2"]


def test_priority_queue_orders_edge_validated_before_existing_priority_and_score():
    src = (Path(__file__).resolve().parent / "firm_score_worker.py").read_text()
    flat = " ".join(src.split())
    assert ("ORDER BY CASE WHEN n.edge_status = 'edge_validated' THEN 0 ELSE 1 END ASC, "
            "priority ASC, n.apex_potential_score DESC NULLS LAST") in flat
