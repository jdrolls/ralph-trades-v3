"""Regression coverage for score-version 6 rollout follow-ups (#1232).

Runs with stdlib-only Python by shimming the engine-only import dependencies before
loading the real script modules.
"""
from __future__ import annotations

import ast
import importlib
from contextlib import redirect_stdout
from datetime import datetime, timezone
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
    firm_configs.APEX_ACCOUNTS = {}
    firm_configs.CURRENT_SCORE_VERSION = 6
    firm_configs.FIRM_ECONOMIC_EVALUATION_VERSION = "test-economic-v1"
    firm_configs.FIRM_SCORE_EPOCH = "test-epoch-v1"
    firm_configs.FIRM_SIMULATION_CONTRACT_VERSION = "test-simulation-v1"
    firm_configs.canonical_pa_lifecycle_contract_for_firm = (
        lambda config, contracts: (None, "unsupported in test")
    )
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

    def test_manual_winner_score_failure_invalidates_prior_candidate_row(self):
        source = (SCRIPTS_DIR / "score_winners_for_firms.py").read_text()
        helper = source[source.index("def _invalidate_firm_score"):source.index("def _demote_stale_losers")]
        self.assertIn("error_message = EXCLUDED.error_message", helper)
        self.assertIn("score_version = EXCLUDED.score_version", helper)
        self.assertIn("contract_compatible = false", helper)
        self.assertIn("session_calendar_id = NULL", helper)
        self.assertIn("simulation_contract_version = NULL", helper)
        self.assertIn("_invalidate_firm_score(", source)

    def test_error_upsert_invalidates_existing_score_version_for_pure_error(self):
        worker = import_firm_worker()
        captured_calls = []

        class CapturingDatabase:
            def execute(self, statement, parameters):
                captured_calls.append((str(statement), parameters))

        worker.upsert_score(
            CapturingDatabase(), "winner-id", "apex", 50000,
            {"error": "recomputation failed"}, None, 17,
        )

        self.assertEqual(len(captured_calls), 1)
        statement, parameters = captured_calls[0]
        insert_columns = statement.split("VALUES", 1)[0]
        conflict_clause = statement.split("ON CONFLICT", 1)[1]
        self.assertNotIn("eval_pass_rate", insert_columns)
        self.assertIn("score_version", insert_columns)
        self.assertIn("score_version = EXCLUDED.score_version", conflict_clause)
        self.assertEqual(parameters["ver"], worker.UNSCORED_SCORE_VERSION)
        # #1899: an error invalidates an older healthy-looking cache row at the
        # current version; error_message keeps it in priority zero for retry.
        self.assertEqual(parameters["ver"], worker.CURRENT_SCORE_VERSION)
        self.assertNotIn("epr", parameters)

    def test_error_upsert_rejects_path_ineligible_metadata_without_score_fields(self):
        worker = import_firm_worker()
        captured_calls = []

        class CapturingDatabase:
            def execute(self, statement, parameters):
                captured_calls.append((str(statement), parameters))

        worker.upsert_score(
            CapturingDatabase(), "winner-id", "apex", 50000,
            {"error": "Ineligible equity-path data", "contract_compatible": True},
            None,
            19,
        )

        self.assertEqual(len(captured_calls), 1)
        statement, parameters = captured_calls[0]
        insert_columns = statement.split("VALUES", 1)[0]
        conflict_clause = statement.split("ON CONFLICT", 1)[1]
        self.assertNotIn("eval_pass_rate", insert_columns)
        self.assertIn("score_version", insert_columns)
        self.assertIn("score_version = EXCLUDED.score_version", conflict_clause)
        self.assertEqual(parameters["ver"], worker.UNSCORED_SCORE_VERSION)
        self.assertNotIn("epr", parameters)
        self.assertNotIn("cc", parameters)

    def test_successful_upsert_advances_version_with_all_score_fields(self):
        worker = import_firm_worker()
        captured_calls = []

        class CapturingDatabase:
            def execute(self, statement, parameters):
                captured_calls.append((str(statement), parameters))

        successful_result = {
            "eval_pass_rate": 0.75,
            "eval_avg_days": 12.0,
            "eval_score": 64.0,
            "pa_survival_rate": 0.5,
            "pa_avg_cycles": 1.0,
            "pa_avg_extracted": 300.0,
            "pa_score": 150.0,
            "pa_violation_rate": 0.2,
            "contract_compatible": True,
            "news_safe": True,
            "news_pct_pnl": 0.1,
            "news_n_trades_in_lockout": 2,
        }
        worker.upsert_score(
            CapturingDatabase(), "winner-id", "apex", 50000,
            successful_result, "2026-01-06T00:00:00Z", 23,
            {
                "provenance": {
                    "data_end_timestamp": datetime(2026, 1, 6, tzinfo=timezone.utc),
                },
            },
        )

        self.assertEqual(len(captured_calls), 1)
        statement, parameters = captured_calls[0]
        insert_columns = statement.split("VALUES", 1)[0]
        conflict_clause = statement.split("ON CONFLICT", 1)[1]
        expected_parameters = {
            "epr", "ead", "es", "psr", "pac", "pae", "ps", "pvr", "cc",
            "det", "ver", "dur", "news_safe", "news_pct_pnl", "news_n",
        }
        self.assertTrue(expected_parameters.issubset(parameters))
        self.assertEqual(parameters["ver"], worker.CURRENT_SCORE_VERSION)
        self.assertTrue(parameters["cc"])
        self.assertIn("2026-01-06T00:00:00+00:00", parameters["economic_provenance"])
        self.assertIn("eval_pass_rate", insert_columns)
        self.assertIn("score_version", insert_columns)
        self.assertIn("score_version = EXCLUDED.score_version", conflict_clause)
        self.assertIn("eval_pass_rate = EXCLUDED.eval_pass_rate", conflict_clause)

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
        self.assertIn('historical_replay=False', source)

    def test_scheduled_bulk_refresh_uses_corrected_execution_contract(self):
        source = (SCRIPTS_DIR / "bulk_refresh_winners.py").read_text()
        self.assertNotIn("historical_replay=True", source)
        self.assertIn("historical_replay=False", source)
        self.assertIn('fill_profile="baseline"', source)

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

    def test_non_finite_score_is_error_not_stale(self):
        """NaN fails every comparison, so `NaN >= threshold` is False -> STALE -> archived."""
        revalidate = import_revalidate()
        for bad in (float("nan"), float("inf"), float("-inf")):
            status, score = revalidate.classify_winner(
                {"winner_mode_score_source": "canonical", "eval_score": bad, "pa_score": bad},
                "eval", 30.0,
            )
            self.assertEqual(status, "ERROR", f"score {bad!r} must not classify")
            self.assertIsNone(score)

    def test_non_finite_thresholds_are_rejected(self):
        """`--archive --threshold nan` would otherwise mark the whole population stale."""
        revalidate = import_revalidate()
        for bad in (float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                revalidate.resolve_thresholds(["eval"], bad, None)
            with self.assertRaises(ValueError):
                revalidate.resolve_thresholds(["eval", "pa"], 30.0, bad)

    def test_queue_scope_key_separates_incomparable_backlogs(self):
        """Two runs' unscored_remaining are only comparable within one queue scope."""
        worker = import_firm_worker()
        full = worker.queue_scope_key(["apex", "bulenox"], [50000, 100000], None, None)
        # Every flag that changes the queue universe must change the key.
        self.assertNotEqual(full, worker.queue_scope_key(["apex"], [50000, 100000], None, None))
        self.assertNotEqual(full, worker.queue_scope_key(["apex", "bulenox"], [50000], None, None))
        self.assertNotEqual(
            full, worker.queue_scope_key(["apex", "bulenox"], [50000, 100000], {1}, None))
        self.assertNotEqual(
            full, worker.queue_scope_key(["apex", "bulenox"], [50000, 100000], None, (0, 8)))
        self.assertNotEqual(
            full, worker.queue_scope_key(
                ["apex", "bulenox"], [50000, 100000], None, None,
                "00000000-0000-0000-0000-000000000001",
            ))
        self.assertNotEqual(
            full, worker.queue_scope_key(
                ["apex", "bulenox"], [50000, 100000], None, None,
                include_archived=True,
            ))
        # Distinct shards of one backfill are distinct scopes, not siblings.
        self.assertNotEqual(
            worker.queue_scope_key(["apex"], [50000], {1}, (0, 8)),
            worker.queue_scope_key(["apex"], [50000], {1}, (1, 8)))
        # Stable under argument ordering so a reordered CLI does not orphan history.
        self.assertEqual(full, worker.queue_scope_key(
            ["bulenox", "apex"], [100000, 50000], None, None))

    def test_predecessor_lookup_is_scope_filtered(self):
        """The convergence read must not compare against an arbitrary previous row."""
        source = (SCRIPTS_DIR / "firm_score_worker.py").read_text()
        select = source[source.index("SELECT unscored_remaining FROM firm_score_runs"):]
        select = select[:select.index("\"\"\"")]
        self.assertIn("notes = :scope", select)
        self.assertIn("id <> :id", select)
        # ...and the scope must actually be stamped at INSERT time, or the filter
        # would silently match nothing forever.
        insert = source[source.index("INSERT INTO firm_score_runs"):]
        insert = insert[:insert.index("RETURNING id")]
        self.assertIn("notes", insert)
        self.assertIn(":scope", insert)

    def test_unknown_or_null_winner_mode_is_never_archivable(self):
        """Prod carries winners with winner_mode IS NULL; they must not be guessed at.

        `dict(zip(result.keys(), row)).get("winner_mode", "eval")` returns None (the
        key exists with a NULL value), so a NULL-mode winner would otherwise fall
        through to the PA branch and be judged on a dollar-EV threshold.
        """
        revalidate = import_revalidate()
        canonical = {
            "winner_mode_score_source": "canonical",
            "eval_score": 55.0,
            "pa_score": 12.0,
        }
        # A NULL mode judged as PA against a 500-dollar bar would read STALE (12 < 500)
        # and become archivable. It must be an error instead.
        for bad_mode in (None, "PA", "funded", ""):
            status, score = revalidate.classify_winner(canonical, bad_mode, 500.0)
            self.assertEqual(status, "ERROR", f"mode {bad_mode!r} must not classify")
            self.assertIsNone(score)

        # A missing threshold for a known mode is also an error, not a crash.
        status, score = revalidate.classify_winner(canonical, "pa", None)
        self.assertEqual(status, "ERROR")
        self.assertIsNone(score)

        # Known modes with a threshold still classify normally.
        self.assertEqual(revalidate.classify_winner(canonical, "eval", 30.0), ("OK", 55.0))
        self.assertEqual(revalidate.classify_winner(canonical, "pa", 500.0), ("STALE", 12.0))

    def test_null_mode_alone_does_not_demand_a_pa_threshold(self):
        """Only a real 'pa' mode requires --pa-threshold; NULL is handled per-winner."""
        revalidate = import_revalidate()
        # No PA winners present -> the eval-only run is allowed to proceed.
        self.assertEqual(
            revalidate.resolve_thresholds([None, "eval"], 30.0, None), {"eval": 30.0}
        )
        with self.assertRaises(ValueError):
            revalidate.resolve_thresholds(["eval", "pa"], 30.0, None)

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
