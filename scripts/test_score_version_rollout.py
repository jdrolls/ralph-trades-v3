"""Regression coverage for score-version 6 rollout follow-ups (#1232).

Runs with stdlib-only Python by shimming the engine-only import dependencies before
loading the real script modules.
"""
from __future__ import annotations

import ast
import importlib
from contextlib import redirect_stdout
from io import StringIO
import sys
import types
import unittest
from pathlib import Path


SCRIPTS_DIR = Path(__file__).resolve().parent


def _shim_key(name: str) -> bool:
    return (
        name in {"pandas", "numpy", "sqlalchemy", "src", "firm_score_worker", "revalidate_winners"}
        or name.startswith("src.")
        or name.startswith("sqlalchemy.")
    )


def _install_package(name: str) -> types.ModuleType:
    module = types.ModuleType(name)
    module.__path__ = []
    sys.modules[name] = module
    return module


def install_firm_worker_shims() -> None:
    sqlalchemy = types.ModuleType("sqlalchemy")
    sqlalchemy.text = lambda sql: sql
    sys.modules["sqlalchemy"] = sqlalchemy

    _install_package("src")
    _install_package("src.database")
    connection = types.ModuleType("src.database.connection")
    connection.get_db = lambda: None
    sys.modules["src.database.connection"] = connection

    _install_package("src.core")
    firm_configs = types.ModuleType("src.core.firm_configs")
    firm_configs.ALL_FIRM_CONFIGS = {"apex": {50000: {}}}
    firm_configs.CURRENT_SCORE_VERSION = 6
    firm_configs.get_firm_config = lambda firm, size: {}
    firm_configs.score_winner_all_firms_batched = lambda *args: {}
    sys.modules["src.core.firm_configs"] = firm_configs

    honest_floor = types.ModuleType("src.core.honest_floor")
    honest_floor.fails_honest_floor = lambda *args, **kwargs: False
    honest_floor.DEFAULT_MIN_FRESH_PF = 1.0
    honest_floor.DEFAULT_MIN_FRESH_SCORE = 0.0
    sys.modules["src.core.honest_floor"] = honest_floor


def import_firm_worker():
    install_firm_worker_shims()
    if str(SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPTS_DIR))
    sys.modules.pop("firm_score_worker", None)
    return importlib.import_module("firm_score_worker")


def install_revalidate_shims() -> None:
    pandas = types.ModuleType("pandas")
    pandas.DataFrame = object
    sys.modules["pandas"] = pandas
    sys.modules["numpy"] = types.ModuleType("numpy")

    sqlalchemy = types.ModuleType("sqlalchemy")
    sqlalchemy.text = lambda sql: sql
    sys.modules["sqlalchemy"] = sqlalchemy

    _install_package("src")
    _install_package("src.database")
    connection = types.ModuleType("src.database.connection")
    connection.get_db = lambda: None
    sys.modules["src.database.connection"] = connection

    _install_package("src.data")
    loader = types.ModuleType("src.data.loader")
    loader.DataLoader = object
    sys.modules["src.data.loader"] = loader

    strategies = types.ModuleType("src.strategies")
    strategies.get_strategy = lambda *args: None
    sys.modules["src.strategies"] = strategies

    _install_package("src.backtest")
    vectorized = types.ModuleType("src.backtest.vectorized")
    vectorized.VectorizedBacktester = object
    sys.modules["src.backtest.vectorized"] = vectorized
    signal_align = types.ModuleType("src.backtest.signal_align")
    signal_align.align_signals_to_1m = lambda signals, *args, **kwargs: (signals, 0)
    sys.modules["src.backtest.signal_align"] = signal_align

    _install_package("src.core")
    apex = types.ModuleType("src.core.apex")
    apex.ApexPhaseSimulator = type("ApexPhaseSimulator", (), {"INSTRUMENT_CONFIG": {}})
    apex.evaluate_strategy_v5 = lambda *args: {}
    apex.score_for_eval = lambda *args: 0.0
    apex.score_for_pa = lambda *args: 0.0
    sys.modules["src.core.apex"] = apex

    config = types.ModuleType("src.config")
    config.SLIPPAGE_TIERS = {}
    sys.modules["src.config"] = config


def import_revalidate():
    install_revalidate_shims()
    if str(SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPTS_DIR))
    sys.modules.pop("revalidate_winners", None)
    return importlib.import_module("revalidate_winners")


class ScoreVersionRolloutTests(unittest.TestCase):
    def setUp(self):
        self._modules_before = {
            name: module for name, module in sys.modules.items() if _shim_key(name)
        }

    def tearDown(self):
        for name in [name for name in sys.modules if _shim_key(name)]:
            sys.modules.pop(name, None)
        sys.modules.update(self._modules_before)

    def test_manual_winner_score_upsert_stamps_and_binds_version(self):
        source = (SCRIPTS_DIR / "score_winners_for_firms.py").read_text()
        insert = source[source.index("INSERT INTO winner_firm_scores"):source.index("""),
                            {""", source.index("INSERT INTO winner_firm_scores"))]
        self.assertIn("score_version", insert)
        self.assertIn(":ver", insert)
        self.assertIn("score_version = EXCLUDED.score_version", insert)
        self.assertIn("CURRENT_SCORE_VERSION", source)
        self.assertIn('"ver": CURRENT_SCORE_VERSION', source)

    def test_revalidation_supports_python_39_annotation_evaluation(self):
        source = (SCRIPTS_DIR / "revalidate_winners.py").read_text()
        self.assertIn("from __future__ import annotations", source)

    def test_revalidation_removes_dead_scorers_and_imports_canonical_ones(self):
        source = (SCRIPTS_DIR / "revalidate_winners.py").read_text()
        self.assertNotIn("def score_for_eval(", source)
        self.assertNotIn("def score_for_pa(", source)
        self.assertNotIn("engine/src/main.py", source)
        self.assertIn("evaluate_strategy_v5", source)
        self.assertIn("score_for_eval", source)
        self.assertIn("score_for_pa", source)
        self.assertIn("from src.core.apex import (", source)

    def test_priority_one_sql_selects_version_mismatches_not_unscored_rows(self):
        worker = import_firm_worker()

        class Result:
            def fetchall(self):
                return []

        class Db:
            def __init__(self):
                self.sql = None

            def execute(self, sql, params):
                self.sql = sql
                return Result()

        db = Db()
        worker.build_priority_queue(db, ["apex"], [50000], None, only_priority={1})
        where_clause = str(db.sql).rsplit("WHERE", 1)[1].split("ORDER BY", 1)[0]
        self.assertIn("wfs.score_version < :current_version", where_clause)
        self.assertNotIn("wfs.id IS NULL", where_clause)

    def test_priority_one_drops_rows_labeled_as_other_priorities(self):
        worker = import_firm_worker()

        class Result:
            def fetchall(self):
                # winner, firm, account size, computed priority, old score, fresh score, fresh PF
                return [("winner", "apex", 50000, 0, 50.0, 50.0, 1.2)]

        class Db:
            def execute(self, sql, params):
                return Result()

        self.assertEqual(
            worker.build_priority_queue(Db(), ["apex"], [50000], None, only_priority={1}),
            [],
        )

    def test_invalid_only_priority_exits_nonzero(self):
        worker = import_firm_worker()
        old_argv = sys.argv
        try:
            for bad_value in ("3", "x"):
                sys.argv = ["firm_score_worker.py", "--only-priority", bad_value]
                with self.assertRaises(SystemExit) as exit_:
                    worker.main()
                self.assertNotEqual(exit_.exception.code, 0)
        finally:
            sys.argv = old_argv

    def test_divergence_alert_notifies_only_when_backlog_grows(self):
        worker = import_firm_worker()
        calls = []

        class Completed:
            returncode = 0

        original_run = worker.subprocess.run
        worker.subprocess.run = lambda argv, **kwargs: (calls.append((argv, kwargs)) or Completed())
        try:
            # Grew (10 -> 11): the sweep diverged this cycle, so it must alert.
            self.assertTrue(worker.maybe_alert_divergence(10, "nightly", 11, True, None))
            self.assertEqual(len(calls), 1)
            argv, kwargs = calls[0]
            self.assertIn("--severity", argv)
            # WARNING or above is mandatory: INFO/DIGEST map to BATCH and there is
            # no batch drain, so an INFO alert would be logged and never delivered.
            self.assertEqual(argv[argv.index("--severity") + 1], "WARNING")
            message = argv[argv.index("--message") + 1]
            self.assertIn("--only-priority 1", message)
            self.assertIn("previous remaining=10", message)
            self.assertIn("current remaining=11", message)
            self.assertEqual(kwargs["timeout"], 30)

            # Flat and shrinking backlogs are converging — silence is correct.
            self.assertFalse(worker.maybe_alert_divergence(11, "nightly", 11, False, None))
            self.assertFalse(worker.maybe_alert_divergence(12, "nightly", 11, False, None))
            # No predecessor run to compare against (first ever run of this mode).
            self.assertFalse(worker.maybe_alert_divergence(None, "nightly", 11, True, None))
            self.assertEqual(len(calls), 1)
        finally:
            worker.subprocess.run = original_run

    def test_sharded_run_skips_divergence_alert(self):
        """A sharded backlog is not comparable to a sibling shard's — never alert."""
        worker = import_firm_worker()
        notifications = []

        original_run = worker.subprocess.run
        worker.subprocess.run = lambda *args, **kwargs: notifications.append((args, kwargs))
        try:
            self.assertFalse(worker.maybe_alert_divergence(
                10, "backfill", 11, True, (0, 8),
            ))
            self.assertEqual(notifications, [])
        finally:
            worker.subprocess.run = original_run

    def test_divergence_check_failure_is_nonfatal(self):
        """Nothing inside the convergence check may escape and fail a healthy run."""
        worker = import_firm_worker()

        class Uncomparable:
            """Stands in for any value that blows up during the divergence decision."""

            def __ge__(self, other):
                raise RuntimeError("backlog comparison exploded")

            def __le__(self, other):
                raise RuntimeError("backlog comparison exploded")

        output = StringIO()
        with redirect_stdout(output):
            self.assertFalse(
                worker.maybe_alert_divergence(Uncomparable(), "nightly", 11, True, None)
            )
        self.assertIn(
            "🚨 CRITICAL: convergence check FAILED: backlog comparison exploded",
            output.getvalue(),
        )

    def test_divergence_notification_failure_is_nonfatal(self):
        worker = import_firm_worker()
        original_run = worker.subprocess.run
        worker.subprocess.run = lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("notify failed"))
        output = StringIO()
        try:
            with redirect_stdout(output):
                # Divergence was still detected and reported to stdout even though
                # the Telegram chokepoint call failed.
                self.assertTrue(worker.maybe_alert_divergence(10, "nightly", 11, True, None))
        finally:
            worker.subprocess.run = original_run
        self.assertIn("🚨 CRITICAL: convergence alert FAILED to send: notify failed",
                      output.getvalue())

    def test_divergence_check_opens_no_db_session_of_its_own(self):
        """#541 hygiene: the alarm must not add a DB session at the tail of main()."""
        tree = ast.parse((SCRIPTS_DIR / "firm_score_worker.py").read_text())
        fn = next(
            node for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef) and node.name == "maybe_alert_divergence"
        )
        referenced = {
            node.id for node in ast.walk(fn) if isinstance(node, ast.Name)
        }
        self.assertNotIn("get_db", referenced)

    def test_pa_modes_require_a_pa_threshold(self):
        revalidate = import_revalidate()
        with self.assertRaises(ValueError):
            revalidate.resolve_thresholds(["eval", "pa"], 30.0, None)
        self.assertEqual(revalidate.resolve_thresholds(["eval", "pa"], 30.0, 500.0)["pa"], 500.0)

    def test_canonical_scoring_failure_is_error_never_stale(self):
        revalidate = import_revalidate()
        status, score = revalidate.classify_winner(
            {
                "winner_mode_score_source": "canonical-failed",
                "canonical_error": "simulator failed",
                "eval_score": None,
                "pa_score": None,
            },
            "eval",
            30.0,
        )
        self.assertEqual(status, "ERROR")
        self.assertIsNone(score)


if __name__ == "__main__":
    unittest.main(verbosity=2)
