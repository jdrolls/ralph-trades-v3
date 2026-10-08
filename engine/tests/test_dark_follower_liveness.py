"""Pure, database-free tests for the #1057 dark-follower monitor."""

from __future__ import annotations

import importlib.util
import os
import sys
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

_MONITOR = Path(__file__).resolve().parents[2] / "scripts" / "dark_follower_liveness.py"
_SPEC = importlib.util.spec_from_file_location("dark_follower_liveness", _MONITOR)
assert _SPEC is not None and _SPEC.loader is not None
monitor = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = monitor
_SPEC.loader.exec_module(monitor)

_REAL_LOAD_REJECTED_COPIES = monitor.load_rejected_copies
_RESTRICTION_LOADER_PATCH = None


def setUpModule() -> None:
    """Keep every pre-#2100 run() test hermetic: the restriction pass sees no rows.

    Tests that exercise the #2100 detector patch ``load_rejected_copies`` explicitly.
    """
    global _RESTRICTION_LOADER_PATCH
    from unittest.mock import patch

    _RESTRICTION_LOADER_PATCH = patch.object(monitor, "load_rejected_copies", lambda *a, **k: [])
    _RESTRICTION_LOADER_PATCH.start()


def tearDownModule() -> None:
    if _RESTRICTION_LOADER_PATCH is not None:
        _RESTRICTION_LOADER_PATCH.stop()


class DarkFollowerLivenessTests(unittest.TestCase):
    def setUp(self) -> None:
        self.now = datetime(2026, 7, 13, 15, tzinfo=timezone.utc)
        self.session_start = monitor.session_start_for(self.now)

    def follower(self, name: str, *, fresh: bool = True, master: int = 2,
                 mirror: int = 0, unmatched: int = 0,
                 matched: int | None = None) -> object:
        # `matched` defaults to the old two-bucket derivation so pre-#1371 cases keep
        # their meaning; pass it explicitly to model the third bucket (a mirror paired
        # only with an excluded-class master leg, e.g. the pre-session test).
        resolved = mirror - unmatched if matched is None else matched
        return monitor.FollowerObservation(
            name, "Apex", "SIM-1", fresh, master, mirror, resolved, unmatched)

    def history_row(self, name: str, master_fills: int, mirror: int,
                    unmatched: int, *, matched: int | None = None,
                    day: object = None, account_master: str = "SIM-1") -> object:
        resolved = mirror - unmatched if matched is None else matched
        return monitor.CoverageHistoryRow(
            name, account_master, day or self.now.date(),
            master_fills, mirror, resolved, unmatched)

    def test_isolated_dark_follower_has_one_per_follower_finding(self) -> None:
        result = monitor.evaluate_dark_followers(
            [self.follower("PA-dark"), self.follower("PA-healthy", mirror=1)],
            2, self.now, self.session_start)
        self.assertEqual(1, result.findings)
        self.assertEqual(1, len(result.isolated_findings))
        self.assertIsNone(result.whole_host_finding)
        self.assertFalse(result.whole_host)

    def test_all_dark_followers_have_one_whole_host_finding(self) -> None:
        result = monitor.evaluate_dark_followers(
            [self.follower("PA-1"), self.follower("PA-2")], 2, self.now, self.session_start)
        self.assertEqual(1, result.findings)
        self.assertEqual(0, len(result.isolated_findings))
        self.assertIsNotNone(result.whole_host_finding)
        self.assertTrue(result.whole_host)

    def test_master_that_did_not_trade_is_not_qualified(self) -> None:
        result = monitor.evaluate_dark_followers(
            [self.follower("PA-1", master=1)], 2, self.now, self.session_start)
        self.assertEqual(0, result.findings)
        self.assertEqual(1, result.ok)

    def test_default_threshold_qualifies_one_master_fill(self) -> None:
        result = monitor.evaluate_dark_followers(
            [self.follower("PA-1", master=1)], monitor._DEFAULT_MIN_MASTER_FILLS,
            self.now, self.session_start)
        self.assertEqual(1, monitor._DEFAULT_MIN_MASTER_FILLS)
        self.assertEqual(1, result.findings)
        self.assertTrue(result.whole_host)

    def test_stale_follower_is_skipped(self) -> None:
        result = monitor.evaluate_dark_followers(
            [self.follower("PA-1", fresh=False)], 2, self.now, self.session_start)
        self.assertEqual(0, result.findings)
        self.assertEqual(1, result.skipped_stale)
        self.assertEqual(0, result.ok)

    def test_mirror_fill_is_healthy_and_has_no_finding(self) -> None:
        result = monitor.evaluate_dark_followers(
            [self.follower("PA-1", mirror=1)], 2, self.now, self.session_start)
        self.assertEqual(0, result.findings)
        self.assertEqual(1, result.ok)

    def test_session_start_uses_today_after_0930_et_and_yesterday_before(self) -> None:
        eastern = ZoneInfo("America/New_York")
        after = datetime(2026, 7, 13, 9, 31, tzinfo=eastern).astimezone(timezone.utc)
        before = datetime(2026, 7, 13, 9, 29, tzinfo=eastern).astimezone(timezone.utc)
        self.assertEqual(datetime(2026, 7, 13, 9, 30, tzinfo=eastern),
                         monitor.session_start_for(after).astimezone(eastern))
        self.assertEqual(datetime(2026, 7, 12, 9, 30, tzinfo=eastern),
                         monitor.session_start_for(before).astimezone(eastern))

    def evaluate(self, followers: list[object], **kwargs: object) -> object:
        return monitor.evaluate_dark_followers(
            followers, 2, self.now, self.session_start, **kwargs)

    def payload(self, surfaced: list[object], **overrides: object) -> dict[str, object]:
        base: dict[str, object] = {
            "followers_checked": 1, "findings": len(surfaced), "ok": 0, "errors": 0,
            "skipped_stale": 0, "whole_host": False, "partial_coverage": 0,
            "unmatched_mirror": 0, "coverage_floor": 0.95, "pair_window_seconds": 120,
            "stamp_skew_seconds": 60,
            "suppressed_dedup": 0,
            "session_start": self.session_start.isoformat(), "surfaced": surfaced, "resolved": [],
        }
        base.update(overrides)
        return base

    def test_partial_coverage_reproduces_1371_measured_row(self) -> None:
        result = self.evaluate([self.follower("PA-partial", master=8, mirror=4)])
        self.assertEqual(1, result.findings)
        self.assertEqual(1, result.partial_coverage)
        self.assertEqual(0, result.ok)
        self.assertEqual((), result.isolated_findings)
        self.assertIsNone(result.whole_host_finding)
        self.assertEqual(0.5, result.partial_findings[0].coverage)
        self.assertEqual("coverage:PA-partial", result.partial_findings[0].subject_id)

    def test_full_and_over_coverage_do_not_alarm(self) -> None:
        for mirror in (8, 9):
            with self.subTest(mirror=mirror):
                # A real partial-fill split can create an extra mirror fill, but every
                # fill is still paired to master work and must remain silent.
                result = self.evaluate([
                    self.follower("PA-healthy", master=8, mirror=mirror, unmatched=0),
                ])
                self.assertEqual(0, result.findings)
                self.assertEqual(1, result.ok)

    def test_0731_over_coverage_has_unmatched_alarm_but_no_partial(self) -> None:
        result = self.evaluate([self.follower("PA-0731", master=8, mirror=9, unmatched=1)])
        self.assertEqual(1, result.findings)
        self.assertEqual(0, result.partial_coverage)
        self.assertEqual((), result.partial_findings)
        self.assertEqual(1, result.unmatched_mirror)
        self.assertEqual(8, 9 - result.unmatched_findings[0].unmatched_mirror_fills)
        self.assertEqual("unmatched:PA-0731", result.unmatched_findings[0].subject_id)
        history_lines = monitor._coverage_history_lines([
            self.history_row("PA-0731", 8, 9, 1),
        ], 14)
        self.assertIn("matched_fills=8 unmatched=1 coverage=1.00", history_lines[0])

    def test_0727_unmatched_mirrors_make_the_seat_dark(self) -> None:
        result = self.evaluate([self.follower("PA-0727", master=8, mirror=2, unmatched=2)])
        self.assertTrue(result.whole_host)
        self.assertEqual(0, result.partial_coverage)
        self.assertEqual(1, result.unmatched_mirror)
        self.assertEqual(2, result.findings)

    def test_0722_unmatched_mirrors_alarm_without_master_work(self) -> None:
        result = monitor.evaluate_dark_followers(
            [self.follower("PA-0722", master=0, mirror=15, unmatched=15)],
            1, self.now, self.session_start,
        )
        self.assertEqual(1, result.findings)
        self.assertEqual(1, result.unmatched_mirror)
        self.assertFalse(result.whole_host)
        self.assertEqual(0, result.ok)

    def test_unmatched_and_coverage_findings_have_distinct_subjects(self) -> None:
        result = self.evaluate([self.follower("PA-both", master=10, mirror=5, unmatched=1)])
        self.assertEqual(1, result.partial_coverage)
        self.assertEqual(1, result.unmatched_mirror)
        self.assertEqual("coverage:PA-both", result.partial_findings[0].subject_id)
        self.assertEqual("unmatched:PA-both", result.unmatched_findings[0].subject_id)
        self.assertEqual(2, result.findings)

    def test_partial_coverage_respects_sample_and_master_work_floors(self) -> None:
        sample_result = self.evaluate(
            [self.follower("PA-thin", master=2, mirror=1)], min_coverage_sample=4)
        self.assertEqual(0, sample_result.findings)
        self.assertEqual(1, sample_result.ok)
        master_result = monitor.evaluate_dark_followers(
            [self.follower("PA-no-work", master=1, mirror=0)], 2, self.now, self.session_start,
        )
        self.assertEqual(0, master_result.findings)
        self.assertEqual(0, master_result.partial_coverage)

    def test_dark_and_stale_followers_never_get_partial_findings(self) -> None:
        dark = self.evaluate([self.follower("PA-dark", master=8, mirror=0)])
        self.assertEqual(0, dark.partial_coverage)
        self.assertTrue(dark.whole_host)
        stale = self.evaluate([self.follower("PA-stale", fresh=False, master=8, mirror=4)])
        self.assertEqual(0, stale.findings)
        self.assertEqual(0, stale.partial_coverage)
        self.assertEqual(1, stale.skipped_stale)

    def test_coverage_floor_boundary_is_strictly_below(self) -> None:
        equal = self.evaluate([self.follower("PA-equal", master=20, mirror=19)], coverage_floor=0.95)
        lower = self.evaluate([self.follower("PA-lower", master=20, mirror=18)], coverage_floor=0.95)
        self.assertEqual(0, equal.findings)
        self.assertEqual(1, lower.partial_coverage)

    def test_invalid_coverage_parameters_fail_loudly(self) -> None:
        for floor in (0.0, 1.5, -0.1):
            with self.subTest(floor=floor):
                with self.assertRaises(ValueError):
                    self.evaluate([], coverage_floor=floor)
        with self.assertRaises(ValueError):
            self.evaluate([], min_coverage_sample=0)

    def test_partial_seat_still_counts_as_peer_health_for_a_dark_peer(self) -> None:
        # A partially-covered seat is producing mirror fills, so the copier host is NOT
        # wholly dark: the dark peer must stay an isolated, per-account finding (#1371).
        result = self.evaluate([
            self.follower("PA-dark", master=8, mirror=0),
            self.follower("PA-partial", master=8, mirror=4),
        ])
        self.assertFalse(result.whole_host)
        self.assertIsNone(result.whole_host_finding)
        self.assertEqual(("PA-dark",), tuple(f.account_name for f in result.isolated_findings))
        self.assertEqual(2, result.findings)
        self.assertEqual(1, result.partial_coverage)
        self.assertEqual(0, result.ok)

    def test_partial_rendering_and_summary_contract(self) -> None:
        finding = monitor.PartialCoverageFinding(
            "coverage:PA-partial", "PA-partial", "Apex", "SIM-1", 8, 4, 4, 0, 0.5,
        )
        lines = monitor._output_lines(self.payload([finding], partial_coverage=1), False)
        self.assertEqual(
            "🚨 ALARM: dark-follower-liveness PARTIAL_MIRROR_COVERAGE "
            f"account=PA-partial firm=Apex master=SIM-1 master_fills=8 mirror_fills=4 "
            f"matched_fills=4 unmatched=0 coverage=0.50 floor=0.95 session_start={self.session_start.isoformat()}",
            lines[0],
        )
        self.assertIn("partial_coverage=1", lines[-1])
        self.assertTrue(lines[0].startswith("🚨 ALARM: dark-follower-liveness "))

    def test_output_has_one_summary_and_omits_zero_partial_coverage(self) -> None:
        dark = monitor.DarkFollowerFinding("PA-dark", "PA-dark", "Apex", "SIM-1", 8)
        partial = monitor.PartialCoverageFinding(
            "coverage:PA-partial", "PA-partial", "Apex", "SIM-1", 8, 4, 4, 0, 0.5,
        )
        mixed = monitor._output_lines(self.payload([dark, partial], partial_coverage=1), False)
        self.assertEqual(1, sum(line.startswith("SUMMARY:") for line in mixed))
        zero = monitor._output_lines(self.payload([], findings=0, ok=1), False)
        self.assertNotIn("partial_coverage=", zero[-1])

    def test_unmatched_rendering_and_summary_contract(self) -> None:
        finding = monitor.UnmatchedMirrorFinding(
            "unmatched:PA-unmatched", "PA-unmatched", "Apex", "SIM-1", 9, 1,
        )
        lines = monitor._output_lines(
            self.payload([finding], unmatched_mirror=1), False,
        )
        self.assertEqual(
            "🚨 ALARM: dark-follower-liveness UNMATCHED_MIRROR_FILLS "
            f"account=PA-unmatched firm=Apex master=SIM-1 mirror_fills=9 unmatched=1 "
            f"pair_window_s=120 stamp_skew_s=60 session_start={self.session_start.isoformat()}",
            lines[0],
        )
        self.assertIn("unmatched_mirror=1", lines[-1])

    def test_coverage_history_cli_honors_the_stamp_skew_override(self) -> None:
        """#1849 review finding: the report path must honor the same knob as run()."""
        from io import StringIO
        from unittest.mock import patch

        captured: dict[str, object] = {}

        def fake_history(*args: object, **kwargs: object) -> list[object]:
            captured.update(kwargs)
            return []

        with patch.object(sys, "argv", [
            str(_MONITOR), "--coverage-history", "--stamp-skew-seconds", "17",
        ]), \
                patch.object(monitor, "load_coverage_history", fake_history), \
                patch("sys.stdout", new_callable=StringIO):
            self.assertEqual(0, monitor.main())
        self.assertEqual(17, captured.get("stamp_skew_seconds"))

    def test_invalid_new_cli_knobs_fail_closed_without_traceback(self) -> None:
        from io import StringIO
        from unittest.mock import patch

        for arguments in (
            ["--coverage-floor", "0"], ["--coverage-floor", "abc"],
            ["--min-coverage-sample", "0"], ["--settle-seconds", "-1"],
            ["--pair-window-seconds", "0"], ["--pair-window-seconds", "abc"],
            ["--stamp-skew-seconds", "0"], ["--stamp-skew-seconds", "abc"],
        ):
            with self.subTest(arguments=arguments), \
                    patch.object(sys, "argv", [str(_MONITOR), *arguments]), \
                    patch("sys.stdout", new_callable=StringIO) as out:
                self.assertEqual(1, monitor.main())
            output = out.getvalue()
            self.assertIn("🚨 ALARM: dark-follower-liveness ERROR (fail-closed)", output)
            self.assertIn("errors=1", output)
            self.assertNotIn("Traceback", output)

    def test_coverage_history_uses_its_separate_read_only_contract(self) -> None:
        from io import StringIO
        from unittest.mock import patch

        rows = [
            self.history_row("PA-1", 8, 4, 0),
            self.history_row("PA-2", 0, 1, 1, account_master="SIM-2"),
        ]
        lines = monitor._coverage_history_lines(rows, 14)
        self.assertIn("coverage=0.50", lines[0])
        self.assertIn("coverage=n/a", lines[1])
        self.assertIn("matched_fills=4 unmatched=0", lines[0])
        self.assertIn("CLOSURE_VERDICT account=PA-1", lines[2])
        self.assertEqual(
            "SUMMARY: coverage_history rows=2 accounts=2 days=14 closure_met=0 errors=0", lines[-1],
        )
        with patch.object(sys, "argv", [str(_MONITOR), "--coverage-history", "--dry-run"]), \
                patch.object(monitor, "load_coverage_history", return_value=rows), \
                patch.object(monitor, "run") as run, \
                patch("sys.stdout", new_callable=StringIO) as out:
            self.assertEqual(0, monitor.main())
        run.assert_not_called()
        output = out.getvalue().splitlines()
        self.assertTrue(all(not line.startswith("🚨 ALARM:") for line in output))
        self.assertEqual(1, sum(line.startswith("SUMMARY:") for line in output))

    def test_coverage_history_closure_verdict_requires_matched_work(self) -> None:
        dates = [self.now.date() - timedelta(days=offset) for offset in range(4, -1, -1)]
        passing = [
            self.history_row("PA-closure", 8, 8, 0, day=day)
            for day in dates
        ]
        met_lines = monitor._coverage_history_lines(passing, 5)
        self.assertIn(
            "required=5 streak=5 floor=0.95 verdict=met first_failing_date=none", met_lines[-2],
        )

        no_work = list(passing)
        no_work[2] = self.history_row("PA-closure", 0, 0, 0, day=dates[2])
        no_work_lines = monitor._coverage_history_lines(no_work, 5)
        self.assertIn(
            f"streak=2 floor=0.95 verdict=not-met first_failing_date={dates[2].isoformat()}",
            no_work_lines[-2],
        )

        unmatched = list(passing)
        unmatched[2] = self.history_row("PA-closure", 8, 8, 1, day=dates[2])
        unmatched_lines = monitor._coverage_history_lines(unmatched, 5)
        self.assertIn(
            f"streak=2 floor=0.95 verdict=not-met first_failing_date={dates[2].isoformat()}",
            unmatched_lines[-2],
        )

    def test_attribution_requires_side_aggregate_quantity_and_current_session(self) -> None:
        """Same-symbol groups within the window cannot be credited by themselves."""
        predicate = monitor._group_attribution_predicate("m", "mg")
        self.assertIn("m.instrument = mg.instrument", predicate)
        self.assertIn("m.side = mg.side", predicate)
        self.assertIn("m.valid_quantity", predicate)
        self.assertIn("mg.valid_quantity", predicate)
        self.assertIn("m.quantity = mg.quantity", predicate)
        self.assertIn("mg.first_nt_time >= m.first_nt_time - :stamp_skew", predicate)
        self.assertIn("mg.last_nt_time <= m.last_nt_time + :pair_window", predicate)
        self.assertIn("m.session_date = mg.session_date", predicate)

    def test_attribution_tolerates_bounded_pre_master_stamp_skew(self) -> None:
        """#1849: a real-time copy stamped BEFORE its master still pairs.

        On 2026-09-10 every flagged mirror was stamped 0.1-55.1s before its master
        (CrossTrade fill-event stamp vs order-pipeline ingest stamp). The old
        one-directional ``master <= mirror`` clause misread all of them as dark
        and unattributed while the copier executed within one second.
        """
        predicate = monitor._group_attribution_predicate("m", "mg")
        # The window is two-sided: a bounded backward skew, not unbounded history.
        self.assertIn("mg.first_nt_time >= m.first_nt_time - :stamp_skew", predicate)
        self.assertIn("mg.last_nt_time <= m.last_nt_time + :pair_window", predicate)
        self.assertNotIn("m.first_nt_time <= mg.first_nt_time", predicate)

    def test_logical_order_key_groups_only_nonblank_order_ids(self) -> None:
        key = monitor._logical_order_key_sql("ne")
        self.assertIn("NULLIF(BTRIM(ne.order_id), '')", key)
        self.assertIn("'order:' || BTRIM(ne.order_id)", key)
        self.assertIn("'execution:' || ne.execution_id", key)

    def test_active_attribution_counts_only_settled_mirrors(self) -> None:
        from unittest.mock import patch

        row = types.SimpleNamespace(_mapping={
            "account_name": "PA-1", "firm": "Apex", "master_name": "SIM-1",
            "received_at": self.now, "master_matched_fills": 1,
            "own_mirror_fills": 1, "matched_mirror_fills": 1, "unmatched_mirror_fills": 0,
        })
        calls: list[tuple[str, dict[str, object]]] = []

        class FakeDb:
            def __enter__(self) -> object:
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def execute(self, query: object, params: dict[str, object]) -> object:
                calls.append((str(query), params))
                return types.SimpleNamespace(fetchall=lambda: [row])

        sqlalchemy = types.ModuleType("sqlalchemy")
        sqlalchemy.text = lambda query: query
        connection = types.ModuleType("src.database.connection")
        connection.get_db = lambda: FakeDb()
        with patch.dict(sys.modules, {
            "sqlalchemy": sqlalchemy,
            "src.database.connection": connection,
        }):
            monitor.load_active_followers(None, 90, self.now, self.session_start)

        self.assertEqual(1, len(calls))
        sql, params = calls[0]
        self.assertGreaterEqual(sql.count("last_nt_time <= :settle_cutoff"), 4)
        self.assertIn("SUM(ne.quantity)::bigint AS quantity", sql)
        self.assertIn("MIN(ne.nt_time) AS first_nt_time", sql)
        self.assertIn("MAX(ne.nt_time) AS last_nt_time", sql)
        self.assertIn("BOOL_OR(", sql)
        self.assertIn("AND EXISTS (", sql)
        self.assertIn("mg.first_nt_time >= m.first_nt_time - :stamp_skew", sql)
        self.assertEqual(self.now - timedelta(seconds=300), params["settle_cutoff"])
        self.assertEqual(timedelta(seconds=60), params["stamp_skew"])
        self.assertEqual(timedelta(seconds=120), params["pair_window"])

    def test_active_attribution_rejects_nonpositive_stamp_skew(self) -> None:
        with self.assertRaisesRegex(ValueError, "stamp_skew_seconds must be > 0"):
            monitor.load_active_followers(
                None, 90, self.now, self.session_start, stamp_skew_seconds=0)

    def test_history_attribution_rejects_cross_session_near_boundary_fills(self) -> None:
        """The NY 09:30 boundary, not a symmetric lag window, defines a session."""
        predicate = monitor._group_attribution_predicate("m", "mg")
        self.assertIn("m.session_date = mg.session_date", predicate)

    def test_coverage_history_uses_0930_session_key_for_rows_and_bounds(self) -> None:
        """A pre-open report addresses the prior 09:30 ET session consistently."""
        from unittest.mock import patch

        calls: list[tuple[str, dict[str, object]]] = []

        class FakeDb:
            def __enter__(self) -> object:
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def execute(self, query: object, params: dict[str, object]) -> object:
                calls.append((str(query), params))
                return types.SimpleNamespace(fetchall=lambda: [])

        sqlalchemy = types.ModuleType("sqlalchemy")
        sqlalchemy.text = lambda query: query
        connection = types.ModuleType("src.database.connection")
        connection.get_db = lambda: FakeDb()
        # 09:29 EDT is before the 09:30 session boundary, so July 12 remains active.
        pre_open = datetime(2026, 7, 13, 13, 29, tzinfo=timezone.utc)
        with patch.dict(sys.modules, {
            "sqlalchemy": sqlalchemy,
            "src.database.connection": connection,
        }):
            self.assertEqual([], monitor.load_coverage_history(None, 14, pre_open))

        self.assertEqual(1, len(calls))
        sql, params = calls[0]
        session_key = monitor._session_date_sql("ne")
        self.assertIn(f"{session_key} AS session_date", sql)
        self.assertIn(f"WHERE {session_key} >= :first_date", sql)
        self.assertIn(f"AND {session_key} <= :last_date", sql)
        self.assertIn(f"{monitor._logical_order_key_sql('ne')}, {session_key}", sql)
        self.assertIn("SUM(ne.quantity)::bigint AS quantity", sql)
        self.assertIn("AND EXISTS (", sql)
        self.assertIn("m.session_date = mg.session_date", sql)
        self.assertNotIn("(ne.nt_time AT TIME ZONE 'America/New_York')::date AS session_date", sql)
        self.assertEqual(datetime(2026, 7, 12, tzinfo=timezone.utc).date(), params["last_date"])
        self.assertEqual(datetime(2026, 6, 29, tzinfo=timezone.utc).date(), params["first_date"])
        self.assertEqual(timedelta(seconds=120), params["pair_window"])
        self.assertEqual(timedelta(seconds=60), params["stamp_skew"])

    def test_history_attribution_rejects_nonpositive_stamp_skew(self) -> None:
        with self.assertRaisesRegex(ValueError, "stamp_skew_seconds must be > 0"):
            monitor.load_coverage_history(None, 14, self.now, stamp_skew_seconds=-1)

    def test_load_active_followers_rejects_impossible_unmatched_count(self) -> None:
        from unittest.mock import patch

        row = types.SimpleNamespace(_mapping={
            "account_name": "PA-1", "firm": "Apex", "master_name": "SIM-1",
            "received_at": self.now, "master_matched_fills": 8,
            "own_mirror_fills": 1, "matched_mirror_fills": 0, "unmatched_mirror_fills": 2,
        })

        class FakeDb:
            def __enter__(self) -> object:
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def execute(self, query: object, params: object) -> object:
                return types.SimpleNamespace(fetchall=lambda: [row])

        sqlalchemy = types.ModuleType("sqlalchemy")
        sqlalchemy.text = lambda query: query
        connection = types.ModuleType("src.database.connection")
        connection.get_db = lambda: FakeDb()
        with patch.dict(sys.modules, {
            "sqlalchemy": sqlalchemy,
            "src.database.connection": connection,
        }):
            with self.assertRaisesRegex(RuntimeError, "unmatched fills above mirror fills"):
                monitor.load_active_followers(
                    None, 90, self.now, self.session_start, pair_window_seconds=120,
                )

    def test_pre_session_test_mirror_is_neither_coverage_nor_anomaly(self) -> None:
        """The 2026-08-07 BX-M103090050562 session, as prod actually recorded it.

        3 counted master fills went entirely unmirrored; the only 2 mirror fills are
        the pre-market check's own GC test trade, whose master leg is classified
        `pre_session_test`. Those two must not alarm as unattributed orders and must
        not count as coverage.
        """
        result = self.evaluate([
            self.follower("PA-0807", master=3, mirror=2, matched=0, unmatched=0),
        ])
        self.assertEqual(0, result.unmatched_mirror)
        self.assertEqual((), result.unmatched_findings)
        # Zero matched fills is a DARK seat, which is exactly the true story here.
        self.assertTrue(result.whole_host)
        line = monitor._coverage_history_lines(
            [self.history_row("PA-0807", 3, 2, 0, matched=0)], 14)[0]
        self.assertIn("mirror_fills=2 matched_fills=0 unmatched=0 coverage=0.00", line)

    def test_canary_mirror_no_longer_breaks_an_otherwise_clean_closure_streak(self) -> None:
        """The bar this umbrella closes on was unsatisfiable before #1371's fix.

        A perfectly-covered session on a seat whose master runs a pre-session test
        booked its canary mirrors as `unmatched`, and the streak requires
        `unmatched == 0`. Five perfect sessions could never assemble a streak.
        """
        dates = [self.now.date() - timedelta(days=offset) for offset in range(4, -1, -1)]
        # 8 master fills all mirrored, PLUS a 2-fill canary round trip: 10 mirror rows.
        clean = [
            self.history_row("PA-canary", 8, 10, 0, matched=8, day=day) for day in dates
        ]
        lines = monitor._coverage_history_lines(clean, 5)
        self.assertIn("mirror_fills=10 matched_fills=8 unmatched=0 coverage=1.00", lines[0])
        self.assertIn(
            "required=5 streak=5 floor=0.95 verdict=met first_failing_date=none", lines[-2],
        )

    def test_genuinely_unattributed_mirror_fill_still_alarms(self) -> None:
        """Narrowing guard: the 07-22 shape (15 mirror fills, zero master work) and
        the 07-31 orphan must both still fire. Only the canary bucket was removed."""
        orphan = self.evaluate([
            self.follower("PA-0731", master=8, mirror=9, matched=8, unmatched=1),
        ])
        self.assertEqual(1, orphan.unmatched_mirror)
        no_master_work = monitor.evaluate_dark_followers(
            [self.follower("PA-0722", master=0, mirror=15, matched=0, unmatched=15)],
            1, self.now, self.session_start,
        )
        self.assertEqual(1, no_master_work.unmatched_mirror)

    def test_load_active_followers_rejects_overlapping_buckets(self) -> None:
        from unittest.mock import patch

        row = types.SimpleNamespace(_mapping={
            "account_name": "PA-1", "firm": "Apex", "master_name": "SIM-1",
            "received_at": self.now, "master_matched_fills": 8,
            "own_mirror_fills": 4, "matched_mirror_fills": 3, "unmatched_mirror_fills": 2,
        })

        class FakeDb:
            def __enter__(self) -> object:
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def execute(self, query: object, params: object) -> object:
                return types.SimpleNamespace(fetchall=lambda: [row])

        sqlalchemy = types.ModuleType("sqlalchemy")
        sqlalchemy.text = lambda query: query
        connection = types.ModuleType("src.database.connection")
        connection.get_db = lambda: FakeDb()
        with patch.dict(sys.modules, {
            "sqlalchemy": sqlalchemy,
            "src.database.connection": connection,
        }):
            with self.assertRaisesRegex(RuntimeError, "unmatched fills above mirror fills"):
                monitor.load_active_followers(
                    None, 90, self.now, self.session_start, pair_window_seconds=120,
                )

    def test_load_active_followers_rejects_nonpositive_pair_window(self) -> None:
        with self.assertRaisesRegex(ValueError, "pair_window_seconds must be > 0"):
            monitor.load_active_followers(None, 90, self.now, self.session_start, pair_window_seconds=0)


@unittest.skipUnless(
    os.environ.get("RALPH_TEST_PG") == "docker",
    "split-fill SQL replay requires the explicit ephemeral Postgres fixture",
)
class SplitFillPostgresTests(unittest.TestCase):
    """#1887 regression replay against PostgreSQL's actual grouping semantics."""

    def setUp(self) -> None:
        from sqlalchemy import create_engine, text

        url = (
            f"postgresql+psycopg2://{os.environ['POSTGRES_USER']}:"
            f"{os.environ['POSTGRES_PASSWORD']}@{os.environ['POSTGRES_HOST']}:"
            f"{os.environ['POSTGRES_PORT']}/{os.environ['POSTGRES_DB']}"
        )
        self.engine = create_engine(url)
        self.connection = self.engine.connect()
        self.connection.execute(text("""
            CREATE TEMP TABLE sim_accounts (
                id integer PRIMARY KEY, name text NOT NULL,
                broker_account_name text
            );
            CREATE TEMP TABLE prop_farm_accounts (
                id integer PRIMARY KEY, firm text NOT NULL, account_name text,
                sim_account_id integer, status text NOT NULL
            );
            CREATE TEMP TABLE nt_latest_account_snapshots (
                account_name text PRIMARY KEY, received_at timestamptz
            );
            CREATE TEMP TABLE nt_executions (
                id integer PRIMARY KEY, execution_id text NOT NULL UNIQUE,
                order_id text, account text NOT NULL, instrument text NOT NULL,
                side text NOT NULL, price numeric NOT NULL, quantity integer NOT NULL,
                nt_time timestamptz NOT NULL, classification text
            );
            INSERT INTO sim_accounts VALUES (1887, 'SIM-ISSUE-1887', 'SIM-ISSUE-1887');
            INSERT INTO prop_farm_accounts
            VALUES (1887, 'bulenox', 'PA-ISSUE-1887', 1887, 'pa_active');
            INSERT INTO nt_latest_account_snapshots
            VALUES ('PA-ISSUE-1887', TIMESTAMPTZ '2026-09-11 15:39:00+00');
        """))
        self.connection.commit()
        self.now = datetime(2026, 9, 11, 15, 40, tzinfo=timezone.utc)
        self.session_start = monitor.session_start_for(self.now)

    def tearDown(self) -> None:
        self.connection.close()
        self.engine.dispose()

    def _load(self) -> object:
        from unittest.mock import patch

        connection = self.connection

        class BoundDb:
            def __enter__(self) -> object:
                return connection

            def __exit__(self, *args: object) -> None:
                return None

        database = types.ModuleType("src.database.connection")
        database.get_db = BoundDb
        with patch.dict(sys.modules, {"src.database.connection": database}):
            rows = monitor.load_active_followers(
                "PA-ISSUE-1887", 90, self.now, self.session_start,
                settle_seconds=300, pair_window_seconds=120, stamp_skew_seconds=60,
            )
        self.assertEqual(1, len(rows))
        return rows[0]

    def _history(self) -> object:
        from unittest.mock import patch

        connection = self.connection

        class BoundDb:
            def __enter__(self) -> object:
                return connection

            def __exit__(self, *args: object) -> None:
                return None

        database = types.ModuleType("src.database.connection")
        database.get_db = BoundDb
        with patch.dict(sys.modules, {"src.database.connection": database}):
            rows = monitor.load_coverage_history(
                "PA-ISSUE-1887", 14, self.now,
                pair_window_seconds=120, stamp_skew_seconds=60,
            )
        self.assertEqual(1, len(rows))
        return rows[0]

    def _insert_executions(self, rows: list[dict[str, object]]) -> None:
        from sqlalchemy import text

        self.connection.execute(text("""
            INSERT INTO nt_executions
                (id, execution_id, order_id, account, instrument, side,
                 price, quantity, nt_time, classification)
            VALUES
                (:id, :execution_id, :order_id, :account, 'GC DEC26', 'Long',
                 :price, :quantity, :nt_time, :classification)
        """), rows)
        self.connection.commit()

    def test_two_one_lot_mirror_executions_match_one_two_lot_master_order(self) -> None:
        """Replay the 2026-09-11 production shape named in issue #1887."""
        self._insert_executions([
            {"id": 1, "execution_id": "mirror-1", "order_id": "2628978850",
             "account": "PA-ISSUE-1887", "price": 4411.1, "quantity": 1,
             "nt_time": datetime(2026, 9, 11, 15, 30, 24, 225000, tzinfo=timezone.utc),
             "classification": "mirror"},
            {"id": 2, "execution_id": "mirror-2", "order_id": "2628978850",
             "account": "PA-ISSUE-1887", "price": 4411.2, "quantity": 1,
             "nt_time": datetime(2026, 9, 11, 15, 30, 24, 226000, tzinfo=timezone.utc),
             "classification": "mirror"},
            {"id": 3, "execution_id": "master-1", "order_id": "master-order-1",
             "account": "SIM-ISSUE-1887", "price": 4411.1, "quantity": 2,
             "nt_time": datetime(2026, 9, 11, 15, 30, 26, 335619, tzinfo=timezone.utc),
             "classification": "matched_position_backfill"},
        ])
        row = self._load()
        self.assertEqual(1, row.master_matched_fills)
        self.assertEqual(1, row.own_mirror_fills)
        self.assertEqual(1, row.matched_mirror_fills)
        self.assertEqual(0, row.unmatched_mirror_fills)
        history = self._history()
        self.assertEqual((1, 1, 1, 0), (
            history.master_fills, history.mirror_fills,
            history.matched_fills, history.unmatched_mirror_fills,
        ))

    def test_one_of_two_partial_copy_remains_unmatched_and_dark(self) -> None:
        self._insert_executions([
            {"id": 1, "execution_id": "mirror-partial", "order_id": "mirror-order-1",
             "account": "PA-ISSUE-1887", "price": 4411.1, "quantity": 1,
             "nt_time": datetime(2026, 9, 11, 15, 30, 24, tzinfo=timezone.utc),
             "classification": "mirror"},
            {"id": 2, "execution_id": "master-full", "order_id": "master-order-1",
             "account": "SIM-ISSUE-1887", "price": 4411.1, "quantity": 2,
             "nt_time": datetime(2026, 9, 11, 15, 30, 26, tzinfo=timezone.utc),
             "classification": "matched_position_backfill"},
        ])
        row = self._load()
        self.assertEqual(1, row.master_matched_fills)
        self.assertEqual(1, row.own_mirror_fills)
        self.assertEqual(0, row.matched_mirror_fills)
        self.assertEqual(1, row.unmatched_mirror_fills)
        history = self._history()
        self.assertEqual((1, 1, 0, 1), (
            history.master_fills, history.mirror_fills,
            history.matched_fills, history.unmatched_mirror_fills,
        ))
        evaluation = monitor.evaluate_dark_followers(
            [row], 1, self.now, self.session_start,
        )
        self.assertTrue(evaluation.whole_host)
        self.assertEqual(1, evaluation.unmatched_mirror)

    def test_overlapping_same_shape_master_orders_do_not_false_page(self) -> None:
        """Preserve pre-#1887 EXISTS behavior for high-frequency scale-ins."""
        self._insert_executions([
            {"id": 1, "execution_id": "mirror-a", "order_id": "mirror-order-a",
             "account": "PA-ISSUE-1887", "price": 4411.1, "quantity": 2,
             "nt_time": datetime(2026, 9, 11, 15, 30, 1, tzinfo=timezone.utc),
             "classification": "mirror"},
            {"id": 2, "execution_id": "mirror-b", "order_id": "mirror-order-b",
             "account": "PA-ISSUE-1887", "price": 4411.2, "quantity": 2,
             "nt_time": datetime(2026, 9, 11, 15, 30, 31, tzinfo=timezone.utc),
             "classification": "mirror"},
            {"id": 3, "execution_id": "master-a", "order_id": "master-order-a",
             "account": "SIM-ISSUE-1887", "price": 4411.1, "quantity": 2,
             "nt_time": datetime(2026, 9, 11, 15, 30, 26, tzinfo=timezone.utc),
             "classification": "matched_position_backfill"},
            {"id": 4, "execution_id": "master-b", "order_id": "master-order-b",
             "account": "SIM-ISSUE-1887", "price": 4410.9, "quantity": 2,
             "nt_time": datetime(2026, 9, 11, 15, 30, 30, tzinfo=timezone.utc),
             "classification": "matched_position_backfill"},
        ])
        row = self._load()
        self.assertEqual(2, row.master_matched_fills)
        self.assertEqual(2, row.own_mirror_fills)
        self.assertEqual(2, row.matched_mirror_fills)
        self.assertEqual(0, row.unmatched_mirror_fills)
        evaluation = monitor.evaluate_dark_followers(
            [row], 1, self.now, self.session_start,
        )
        self.assertFalse(evaluation.whole_host)
        self.assertEqual(0, evaluation.findings)

    def test_one_counted_partial_keeps_mixed_class_master_order_in_scope(self) -> None:
        """An excluded-class sibling cannot erase strategy activity fail-open."""
        self._insert_executions([
            {"id": 1, "execution_id": "mirror-a", "order_id": "mirror-order-a",
             "account": "PA-ISSUE-1887", "price": 4411.1, "quantity": 2,
             "nt_time": datetime(2026, 9, 11, 15, 30, 1, tzinfo=timezone.utc),
             "classification": "mirror"},
            {"id": 2, "execution_id": "master-a", "order_id": "master-order-a",
             "account": "SIM-ISSUE-1887", "price": 4411.1, "quantity": 1,
             "nt_time": datetime(2026, 9, 11, 15, 30, 2, tzinfo=timezone.utc),
             "classification": "matched_position_backfill"},
            {"id": 3, "execution_id": "master-b", "order_id": "master-order-a",
             "account": "SIM-ISSUE-1887", "price": 4411.1, "quantity": 1,
             "nt_time": datetime(2026, 9, 11, 15, 30, 3, tzinfo=timezone.utc),
             "classification": "pre_session_test"},
        ])
        row = self._load()
        self.assertEqual(1, row.master_matched_fills)
        self.assertEqual(1, row.matched_mirror_fills)
        self.assertEqual(0, row.unmatched_mirror_fills)


class WholeHostDedupSubjectTests(unittest.TestCase):
    """#1502: the whole-host dedup subject must track WHICH followers are dark."""

    def setUp(self) -> None:
        self.now = datetime(2026, 8, 7, 17, tzinfo=timezone.utc)
        self.session_start = monitor.session_start_for(self.now)

    def follower(self, name: str, *, master: int = 3, mirror: int = 0) -> object:
        return monitor.FollowerObservation(name, "Bulenox", "SimCT-Bulenox-2", True, master, mirror, 0, 0)

    def dark_subject(self, names: list[str]) -> str:
        result = monitor.evaluate_dark_followers(
            [self.follower(name) for name in names], 1, self.now, self.session_start)
        self.assertIsNotNone(result.whole_host_finding)
        return result.whole_host_finding.subject_id

    def test_a_follower_joining_the_dark_set_changes_the_dedup_subject(self) -> None:
        before = self.dark_subject(["TDFYSL50820595056"])
        after = self.dark_subject(["TDFYSL50820595056", "BX-M103090050562"])
        self.assertNotEqual(before, after)
        self.assertIn("BX-M103090050562", after)

    def test_same_membership_in_any_row_order_keeps_one_subject(self) -> None:
        # A stable outage must dedup exactly as before; DB row order is not a change.
        self.assertEqual(
            self.dark_subject(["BX-M103090050562", "TDFYSL50820595056"]),
            self.dark_subject(["TDFYSL50820595056", "BX-M103090050562"]),
        )

    def test_paged_account_list_matches_the_subject_membership(self) -> None:
        result = monitor.evaluate_dark_followers(
            [self.follower("TDFYSL50820595056"), self.follower("BX-M103090050562")],
            1, self.now, self.session_start)
        finding = result.whole_host_finding
        self.assertEqual(("BX-M103090050562", "TDFYSL50820595056"), finding.account_names)
        self.assertEqual(monitor.whole_host_subject_id(finding.account_names), finding.subject_id)


class WholeHostDedupReplayTests(unittest.TestCase):
    """#1502 regression: replay the 2026-08-07 sequence end-to-end through run().

    14:31Z one follower dark -> page. 16:45Z funded BX-M103090050562 joins the dark
    set mid-trade (strategy 913 / position 13821). Before the fix every run between
    the first page and the 240-minute reminder classified `suppressed`, so the newly
    unprotected money-path seat was never named; the post-market audit found it the
    next day as F_COPY_TRADE_PNL_DIVERGENCE.
    """

    REMINDER_MINUTES = 240

    def setUp(self) -> None:
        self.fired: dict[str, datetime] = {}
        self.now = datetime(2026, 8, 7, 14, 31, tzinfo=timezone.utc)

    def _dedup_helpers(self) -> tuple[object, object, object, object]:
        def classify_fire(alert_type: str, subject_id: str, reminder_minutes: int) -> str:
            last = self.fired.get(subject_id)
            if last is None:
                return "new"
            if self.now - last < timedelta(minutes=reminder_minutes):
                return "suppressed"
            return "reminder"

        def record_fire(alert_type: str, subject_id: str) -> None:
            self.fired[subject_id] = self.now

        def list_open(alert_type: str) -> list[str]:
            return sorted(self.fired)

        def acknowledge(alert_type: str, subject_id: str) -> None:
            self.fired.pop(subject_id, None)

        return classify_fire, record_fire, list_open, acknowledge

    def run_at(self, when: datetime, dark_accounts: list[str]) -> dict[str, object]:
        from unittest.mock import patch

        self.now = when
        followers = [
            monitor.FollowerObservation(name, "Bulenox", "SimCT-Bulenox-2", True, 3, 0, 0, 0)
            for name in dark_accounts
        ]
        with patch.object(monitor, "load_active_followers", lambda *a, **k: followers), \
             patch.object(monitor, "_dedup_helpers", self._dedup_helpers):
            _, payload = monitor.run(90, 1, self.REMINDER_MINUTES, False, None, now_utc=when)
        return payload

    def test_newly_dark_funded_follower_pages_instead_of_being_suppressed(self) -> None:
        first = self.run_at(datetime(2026, 8, 7, 14, 31, tzinfo=timezone.utc),
                            ["TDFYSL50820595056"])
        self.assertEqual(1, first["findings"])

        # 16:45Z — position 13821 opens on SimCT-Bulenox-2 and the funded Bulenox
        # follower goes dark alongside the already-dark peers. This is the page that
        # never went out on 2026-08-07.
        joined = self.run_at(datetime(2026, 8, 7, 16, 46, tzinfo=timezone.utc),
                             ["BX-M103090050562", "TDFYSL50820595056", "TDFYSL50948981871"])
        self.assertEqual(1, joined["findings"], "newly-dark funded follower must page")
        self.assertEqual(0, joined["suppressed_dedup"])
        surfaced = joined["surfaced"][0]
        self.assertIsInstance(surfaced, monitor.WholeHostFinding)
        self.assertIn("BX-M103090050562", surfaced.account_names)
        # The superseded membership resolves rather than lingering open forever.
        self.assertEqual([monitor.whole_host_subject_id(["TDFYSL50820595056"])],
                         joined["resolved"])

    def test_unchanged_dark_membership_still_suppresses_inside_the_reminder(self) -> None:
        # The fix must not turn a stable outage into a page every 15 minutes.
        self.run_at(datetime(2026, 8, 7, 14, 31, tzinfo=timezone.utc), ["TDFYSL50820595056"])
        for minute in (46, 61, 76):
            repeat = self.run_at(
                datetime(2026, 8, 7, 14, tzinfo=timezone.utc) + timedelta(minutes=minute),
                ["TDFYSL50820595056"])
            self.assertEqual(0, repeat["findings"])
            self.assertEqual(1, repeat["suppressed_dedup"])
            self.assertEqual([], repeat["resolved"])

    def test_reminder_still_re_fires_once_the_window_elapses(self) -> None:
        self.run_at(datetime(2026, 8, 7, 14, 31, tzinfo=timezone.utc), ["TDFYSL50820595056"])
        reminder = self.run_at(datetime(2026, 8, 7, 18, 31, tzinfo=timezone.utc),
                               ["TDFYSL50820595056"])
        self.assertEqual(1, reminder["findings"])
        self.assertEqual(0, reminder["suppressed_dedup"])


class StaleScopeExitReplayTests(unittest.TestCase):
    """#1888: stale scope is not a recovery and a fresh re-open is actionable."""

    def setUp(self) -> None:
        self.now = datetime(2026, 9, 12, 14, 0, tzinfo=timezone.utc)
        self.open_subjects: dict[str, set[str]] = {}
        self.recorded: list[tuple[str, str]] = []
        self.acknowledged: list[tuple[str, str]] = []

    def _dedup_helpers(self) -> tuple[object, object, object, object]:
        def classify_fire(alert_type: str, subject_id: str, reminder_minutes: int) -> str:
            return "suppressed" if subject_id in self.open_subjects.get(alert_type, set()) else "new"

        def record_fire(alert_type: str, subject_id: str) -> None:
            self.open_subjects.setdefault(alert_type, set()).add(subject_id)
            self.recorded.append((alert_type, subject_id))

        def list_open(alert_type: str) -> list[str]:
            return sorted(self.open_subjects.get(alert_type, set()))

        def acknowledge(alert_type: str, subject_id: str) -> None:
            self.open_subjects.setdefault(alert_type, set()).discard(subject_id)
            self.acknowledged.append((alert_type, subject_id))

        return classify_fire, record_fire, list_open, acknowledge

    def run_followers(self, when: datetime, followers: list[object]) -> dict[str, object]:
        from unittest.mock import patch

        self.now = when
        with patch.object(monitor, "load_active_followers", lambda *a, **k: followers), \
             patch.object(monitor, "_dedup_helpers", self._dedup_helpers):
            _, payload = monitor.run(90, 1, 240, False, None, now_utc=when)
        return payload

    def run_at(self, when: datetime, *, fresh: bool, mirror: int = 0,
               master: int = 2, matched: int | None = None,
               unmatched: int = 0) -> dict[str, object]:
        resolved_matched = mirror - unmatched if matched is None else matched
        follower = monitor.FollowerObservation(
            "PA-stale", "Apex", "SIM-1", fresh, master, mirror,
            resolved_matched, unmatched,
        )
        return self.run_followers(when, [follower])

    def test_stale_scope_exit_preserves_original_and_is_edge_deduped(self) -> None:
        first = self.run_at(self.now, fresh=True)
        self.assertEqual(1, first["findings"])
        original = monitor.whole_host_subject_id(["PA-stale"])
        self.assertIn((monitor._ALERT_TYPE, original), self.recorded)

        stale = self.run_at(self.now.replace(minute=15), fresh=False)
        self.assertEqual([], stale["resolved"])
        self.assertEqual(1, len(stale["stale_scope_exits"]))
        notice = stale["stale_scope_exits"][0]
        self.assertEqual(original, notice.original_subject_id)
        self.assertIn(original, self.open_subjects[monitor._ALERT_TYPE])
        self.assertIn(
            (monitor._STALE_SCOPE_ALERT_TYPE, monitor.stale_scope_subject_id(original)),
            self.recorded,
        )

        repeated = self.run_at(self.now.replace(minute=30), fresh=False)
        self.assertEqual([], repeated["stale_scope_exits"])
        self.assertEqual(1, repeated["stale_scope_suppressed"])
        self.assertEqual([], repeated["resolved"])

    def test_fresh_unhealthy_reopens_and_fresh_healthy_resolves(self) -> None:
        original = monitor.whole_host_subject_id(["PA-stale"])
        self.run_at(self.now, fresh=True)
        self.run_at(self.now.replace(minute=15), fresh=False)

        reopened = self.run_at(self.now.replace(minute=45), fresh=True)
        self.assertEqual(1, reopened["findings"],
                         "first unhealthy fresh observation must re-surface")
        self.assertEqual([], reopened["resolved"])
        self.assertEqual([], reopened["stale_scope_exits"])

        healthy = self.run_at(self.now + timedelta(minutes=60), fresh=True, mirror=1)
        self.assertEqual([], healthy["surfaced"])
        self.assertEqual([original], healthy["resolved"])
        self.assertNotIn(original, self.open_subjects[monitor._ALERT_TYPE])
        self.assertNotIn(
            monitor.stale_scope_subject_id(original),
            self.open_subjects[monitor._STALE_SCOPE_ALERT_TYPE],
        )

    def test_account_findings_survive_stale_scope_and_reopen(self) -> None:
        """Both account-level finding families must get the same stale proof."""
        for finding_kind, unhealthy, healthy, prefix in (
            (
                "coverage",
                {"master": 8, "mirror": 4, "matched": 4, "unmatched": 0},
                {"master": 8, "mirror": 8, "matched": 8, "unmatched": 0},
                "coverage:",
            ),
            (
                "unmatched",
                {"master": 8, "mirror": 9, "matched": 8, "unmatched": 1},
                {"master": 8, "mirror": 8, "matched": 8, "unmatched": 0},
                "unmatched:",
            ),
        ):
            with self.subTest(finding_kind=finding_kind):
                self.open_subjects = {}
                self.recorded = []
                self.acknowledged = []
                first = self.run_at(self.now, fresh=True, **unhealthy)
                self.assertEqual(1, first["findings"])
                original = f"{prefix}PA-stale"

                stale = self.run_at(self.now.replace(minute=15), fresh=False, **unhealthy)
                self.assertEqual([], stale["resolved"])
                self.assertEqual(1, len(stale["stale_scope_exits"]))
                self.assertEqual(original, stale["stale_scope_exits"][0].original_subject_id)
                self.assertEqual(("PA-stale",), stale["stale_scope_exits"][0].account_names)

                reopened = self.run_at(self.now.replace(minute=45), fresh=True, **unhealthy)
                self.assertEqual(1, reopened["findings"])
                self.assertEqual([], reopened["resolved"])

                healthy_result = self.run_at(
                    self.now + timedelta(minutes=15), fresh=True, **healthy,
                )
                self.assertEqual([], healthy_result["surfaced"])
                self.assertEqual([original], healthy_result["resolved"])

    def test_mixed_whole_host_notice_names_only_stale_members(self) -> None:
        first_followers = [
            monitor.FollowerObservation("PA-stale", "Apex", "SIM-1", True, 2, 0, 0, 0),
            monitor.FollowerObservation("PA-fresh", "Apex", "SIM-1", True, 2, 0, 0, 0),
        ]
        original = monitor.whole_host_subject_id(["PA-fresh", "PA-stale"])
        first = self.run_followers(self.now, first_followers)
        self.assertEqual(1, first["findings"])

        mixed = self.run_followers(self.now.replace(minute=15), [
            monitor.FollowerObservation("PA-stale", "Apex", "SIM-1", False, 2, 0, 0, 0),
            monitor.FollowerObservation("PA-fresh", "Apex", "SIM-1", True, 2, 1, 1, 0),
        ])
        self.assertEqual([], mixed["resolved"])
        self.assertEqual(1, len(mixed["stale_scope_exits"]))
        notice = mixed["stale_scope_exits"][0]
        self.assertEqual(original, notice.original_subject_id)
        self.assertEqual(("PA-stale",), notice.account_names)
        self.assertIn(original, self.open_subjects[monitor._ALERT_TYPE])

    def test_legacy_whole_host_subject_closes_only_after_full_fleet_is_fresh(self) -> None:
        """A pre-#1502 bare subject must not leak forever after stale scope."""
        legacy = monitor._WHOLE_HOST_SUBJECT_PREFIX
        self.open_subjects[monitor._ALERT_TYPE] = {legacy}

        stale = self.run_at(self.now, fresh=False)
        self.assertEqual([], stale["resolved"])
        self.assertIn(legacy, self.open_subjects[monitor._ALERT_TYPE])
        self.assertEqual(legacy, stale["stale_scope_exits"][0].original_subject_id)

        healthy = self.run_at(self.now + timedelta(minutes=15), fresh=True, mirror=1)
        self.assertEqual([legacy], healthy["resolved"])
        self.assertNotIn(legacy, self.open_subjects[monitor._ALERT_TYPE])
        self.assertNotIn(
            monitor.stale_scope_subject_id(legacy),
            self.open_subjects[monitor._STALE_SCOPE_ALERT_TYPE],
        )

    def test_targeted_run_does_not_resolve_unobserved_subject(self) -> None:
        """The account-name diagnostic cannot mutate an unrelated lifecycle."""
        from unittest.mock import patch

        unrelated = "coverage:PA-other"
        self.open_subjects[monitor._ALERT_TYPE] = {unrelated}
        follower = monitor.FollowerObservation(
            "PA-target", "Apex", "SIM-1", True, 2, 1, 1, 0,
        )
        with patch.object(monitor, "load_active_followers", lambda *a, **k: [follower]), \
             patch.object(monitor, "_dedup_helpers", self._dedup_helpers):
            _, payload = monitor.run(
                90, 1, 240, False, "PA-target", now_utc=self.now,
            )

        self.assertEqual([], payload["resolved"])
        self.assertIn(unrelated, self.open_subjects[monitor._ALERT_TYPE])

    def test_stale_scope_notice_rendering_is_distinct_from_resolved(self) -> None:
        original = monitor.whole_host_subject_id(["PA-stale"])
        notice = monitor.StaleScopeExit(
            monitor.stale_scope_subject_id(original), original, ("PA-stale",),
        )
        payload = {
            "followers_checked": 1, "findings": 0, "ok": 0, "errors": 0,
            "skipped_stale": 1, "whole_host": False, "partial_coverage": 0,
            "unmatched_mirror": 0, "coverage_floor": 0.95, "pair_window_seconds": 120,
            "stamp_skew_seconds": 60, "suppressed_dedup": 0,
            "stale_scope_suppressed": 0,
            "session_start": self.now.isoformat(), "surfaced": [], "resolved": [],
            "stale_scope_exits": [notice],
        }
        lines = monitor._output_lines(payload, False)
        self.assertTrue(lines[0].startswith("⚠️ STALE_SCOPE_EXIT:"))
        self.assertNotIn("✅ RESOLVED", lines[0])
        self.assertIn("stale_scope_exits=1", lines[-1])


class FollowerRestrictionTests(unittest.TestCase):
    """#2100: page when a prop follower's broker refuses copied orders (gotcha #87)."""

    ADMIN_ONLY = "Order can be placed by administrators only"

    def setUp(self) -> None:
        self.now = datetime(2026, 10, 8, 15, tzinfo=timezone.utc)
        self.open_subjects: dict[str, dict[str, datetime]] = {}
        self.recorded: list[tuple[str, str]] = []
        self.acknowledged: list[tuple[str, str]] = []

    def reject(self, account: str = "BX103090-09", *, order_type: str = "Market",
               reason: str | None = None, minutes_ago: int = 30,
               firm: str = "bulenox") -> object:
        return monitor.RejectedCopyRow(
            account, firm, order_type, reason, self.now - timedelta(minutes=minutes_ago))

    def _dedup_helpers(self) -> tuple[object, object, object, object]:
        def classify_fire(alert_type: str, subject_id: str, reminder_minutes: int) -> str:
            last = self.open_subjects.get(alert_type, {}).get(subject_id)
            if last is None:
                return "new"
            if self.now - last < timedelta(minutes=reminder_minutes):
                return "suppressed"
            return "reminder"

        def record_fire(alert_type: str, subject_id: str) -> None:
            self.open_subjects.setdefault(alert_type, {})[subject_id] = self.now
            self.recorded.append((alert_type, subject_id))

        def list_open(alert_type: str) -> list[str]:
            return sorted(self.open_subjects.get(alert_type, {}))

        def acknowledge(alert_type: str, subject_id: str) -> None:
            self.open_subjects.get(alert_type, {}).pop(subject_id, None)
            self.acknowledged.append((alert_type, subject_id))

        return classify_fire, record_fire, list_open, acknowledge

    def run_with(self, rejects: object, *, followers: list[object] | None = None,
                 when: datetime | None = None, dry_run: bool = False,
                 account_name: str | None = None) -> dict[str, object]:
        from unittest.mock import patch

        if when is not None:
            self.now = when
        loader = rejects if callable(rejects) else (lambda *a, **k: list(rejects))
        with patch.object(monitor, "load_active_followers", lambda *a, **k: followers or []), \
             patch.object(monitor, "load_rejected_copies", loader), \
             patch.object(monitor, "_dedup_helpers", self._dedup_helpers):
            _, payload = monitor.run(90, 1, 240, dry_run, account_name, now_utc=self.now)
        return payload

    # ── pure classification ────────────────────────────────────────────────

    def test_single_admin_only_reject_is_confirmed(self) -> None:
        findings = monitor.evaluate_follower_restrictions(
            [self.reject(order_type="Limit", reason=self.ADMIN_ONLY)])
        self.assertEqual(1, len(findings))
        finding = findings[0]
        self.assertEqual("confirmed", finding.classification)
        self.assertEqual("restriction:confirmed:BX103090-09", finding.subject_id)
        self.assertEqual(self.ADMIN_ONLY, finding.sample_native_reason)

    def test_liquidation_only_is_confirmed_case_insensitively(self) -> None:
        findings = monitor.evaluate_follower_restrictions(
            [self.reject(reason="Account is LIQUIDATION ONLY", firm="apex")])
        self.assertEqual(["confirmed"], [f.classification for f in findings])

    def test_two_null_reason_market_rejects_are_a_candidate(self) -> None:
        findings = monitor.evaluate_follower_restrictions(
            [self.reject(minutes_ago=90), self.reject(minutes_ago=30)])
        self.assertEqual(1, len(findings))
        finding = findings[0]
        self.assertEqual("candidate", finding.classification)
        self.assertEqual(2, finding.market_reject_count)
        self.assertEqual(self.now - timedelta(minutes=90), finding.first_reject_at)
        self.assertEqual(self.now - timedelta(minutes=30), finding.last_reject_at)
        self.assertIsNone(finding.sample_native_reason)

    def test_one_null_reason_reject_does_not_page(self) -> None:
        self.assertEqual((), monitor.evaluate_follower_restrictions([self.reject()]))

    def test_known_non_restriction_reasons_do_not_page(self) -> None:
        for reason in (
            "sell order stop price must be below trade price",
            "Please check the order price. The current price is outside the price "
            "limits set for this product.",
            "There is no market data available to drive the simulation engine.",
        ):
            with self.subTest(reason=reason):
                self.assertEqual((), monitor.evaluate_follower_restrictions(
                    [self.reject(reason=reason, minutes_ago=90),
                     self.reject(reason=reason, minutes_ago=30)]))

    def test_benign_market_reject_does_not_veto_unknown_rejects(self) -> None:
        # Sol review: one earlier price-limit reject must not hide a later run of
        # unexplained entry rejections.
        findings = monitor.evaluate_follower_restrictions(
            [self.reject(reason="The current price is outside the price limits set for this product.",
                         minutes_ago=1200),
             self.reject(minutes_ago=90), self.reject(minutes_ago=30)])
        self.assertEqual(1, len(findings))
        self.assertEqual("candidate", findings[0].classification)
        self.assertEqual(2, findings[0].market_reject_count)

    def test_one_unknown_plus_one_benign_is_not_a_candidate(self) -> None:
        self.assertEqual((), monitor.evaluate_follower_restrictions(
            [self.reject(reason="sell order stop price must be below trade price", minutes_ago=90),
             self.reject(minutes_ago=30)]))

    def test_non_market_rejects_alone_are_not_a_candidate(self) -> None:
        self.assertEqual((), monitor.evaluate_follower_restrictions(
            [self.reject(order_type="StopMarket"), self.reject(order_type="Limit")]))

    def test_restriction_threshold_constants(self) -> None:
        self.assertEqual(2, monitor._RESTRICTION_CANDIDATE_MIN_MARKET_REJECTS)
        self.assertEqual(168, monitor._DEFAULT_RESTRICTION_LOOKBACK_HOURS)
        self.assertIn("administrators only", monitor._RESTRICTION_REASON_PATTERNS)
        self.assertIn("liquidation only", monitor._RESTRICTION_REASON_PATTERNS)

    # ── SQL scope: Copied + Rejected + non-terminal followers ──────────────

    def test_loader_fails_closed_when_row_cap_exceeded(self) -> None:
        # Sol review: a truncated result must raise, never evaluate a partial set
        # (which would acknowledge dropped accounts' open alerts as resolved).
        from unittest.mock import patch

        row = types.SimpleNamespace(_mapping={
            "account_name": "AAA", "firm": "bulenox", "order_type": "Limit",
            "native_reason": None, "nt_time": self.now,
        })
        rows = [row] * (monitor._RESTRICTION_ROW_LIMIT + 1)

        class FakeDb:
            def __enter__(self) -> object:
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def execute(self, query: object, params: dict[str, object]) -> object:
                assert f"LIMIT {monitor._RESTRICTION_ROW_LIMIT + 1}" in str(query)
                return types.SimpleNamespace(fetchall=lambda: rows)

        sqlalchemy = types.ModuleType("sqlalchemy")
        sqlalchemy.text = lambda query: query
        connection = types.ModuleType("src.database.connection")
        connection.get_db = lambda: FakeDb()
        with patch.dict(sys.modules, {
            "sqlalchemy": sqlalchemy, "src.database.connection": connection,
        }):
            with self.assertRaises(RuntimeError):
                _REAL_LOAD_REJECTED_COPIES(None, 168, self.now)

    def test_loader_sql_scopes_to_copied_rejects_on_non_terminal_followers(self) -> None:
        from unittest.mock import patch

        row = types.SimpleNamespace(_mapping={
            "account_name": "BX103090-09", "firm": "bulenox", "order_type": "Market",
            "native_reason": "  ", "nt_time": self.now,
        })
        calls: list[tuple[str, dict[str, object]]] = []

        class FakeDb:
            def __enter__(self) -> object:
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def execute(self, query: object, params: dict[str, object]) -> object:
                calls.append((str(query), params))
                return types.SimpleNamespace(fetchall=lambda: [row])

        sqlalchemy = types.ModuleType("sqlalchemy")
        sqlalchemy.text = lambda query: query
        connection = types.ModuleType("src.database.connection")
        connection.get_db = lambda: FakeDb()
        with patch.dict(sys.modules, {
            "sqlalchemy": sqlalchemy, "src.database.connection": connection,
        }):
            rows = _REAL_LOAD_REJECTED_COPIES(None, 24, self.now)

        sql, params = calls[0]
        self.assertIn("noe.order_state = 'Rejected'", sql)
        self.assertIn("BTRIM(noe.order_name) = 'Copied'", sql)
        self.assertIn("JOIN sim_accounts sa ON sa.id = pfa.sim_account_id", sql)
        self.assertIn(
            "pfa.status IN ('eval', 'eval_passed', 'pa_pending', 'pa_active', "
            "'funded', 'payout_received')", sql)
        self.assertNotIn("'blown'", sql)
        self.assertNotIn("'closed'", sql)
        self.assertNotRegex(sql.upper(), r"\b(UPDATE|INSERT|DELETE)\b")
        self.assertEqual(self.now - timedelta(hours=24), params["since"])
        # Whitespace-only native text is unknown, not evidence.
        self.assertIsNone(rows[0].native_reason)

    def test_active_status_constant_matches_the_follower_query(self) -> None:
        statuses = ", ".join(f"'{s}'" for s in monitor._ACTIVE_FOLLOWER_STATUSES)
        source = _MONITOR.read_text()
        # Both pre-existing follower queries carry the same literal scope.
        self.assertGreaterEqual(source.count(f"pfa.status IN ({statuses})"), 2)

    # ── run(): paging, dedup, isolation ────────────────────────────────────

    def test_confirmed_restriction_is_surfaced_with_action_and_confirm_sql(self) -> None:
        payload = self.run_with([self.reject(reason=self.ADMIN_ONLY, minutes_ago=600)])
        self.assertEqual(0, payload["restriction_check_errors"])
        findings = payload["restriction_findings"]
        self.assertEqual(1, len(findings))
        self.assertIn((monitor._RESTRICTION_ALERT_TYPE, "restriction:confirmed:BX103090-09"),
                      self.recorded)
        lines = monitor._output_lines(payload, include_json=True)
        page = next(line for line in lines if line.startswith("⚠️ FOLLOWER_RESTRICTION:"))
        self.assertIn("account=BX103090-09", page)
        self.assertIn("firm=bulenox", page)
        self.assertIn("gotcha #87", page)
        self.assertIn(self.ADMIN_ONLY, page)
        self.assertIn("disarm the Apex Copier tab mirroring to BX103090-09", page)
        self.assertIn("UPDATE prop_farm_accounts SET status='blown', blown_date='2026-10-08' "
                      "WHERE account_name='BX103090-09';", page)
        self.assertFalse(page.startswith("🚨 ALARM"), "restriction must page WARNING, not CRITICAL")
        summary = next(line for line in lines if line.startswith("SUMMARY:"))
        self.assertIn("follower_restrictions=1", summary)
        self.assertEqual(1, sum(1 for line in lines if line.startswith("SUMMARY:")))
        import json as _json
        data = _json.loads(lines[-1])
        self.assertEqual("BX103090-09", data["restriction_findings"][0]["account_name"])
        self.assertEqual("confirmed", data["restriction_findings"][0]["classification"])

    def test_no_page_cases_surface_nothing(self) -> None:
        cases = {
            "single null reject": [self.reject()],
            "stop-price rejects": [
                self.reject(reason="sell order stop price must be below trade price",
                            minutes_ago=90),
                self.reject(reason="sell order stop price must be below trade price"),
            ],
            # The SQL filters terminal statuses and non-Copied rows (asserted in the
            # loader test), so the loader returns nothing for those accounts.
            "terminal or non-Copied": [],
        }
        for name, rows in cases.items():
            with self.subTest(name):
                payload = self.run_with(rows)
                self.assertEqual([], payload["restriction_findings"])
                self.assertEqual([], self.recorded)

    def test_dedup_suppresses_within_a_day_then_reminds_and_closes_when_gone(self) -> None:
        start = self.now
        rejects = [self.reject(minutes_ago=90), self.reject(minutes_ago=30)]
        first = self.run_with(rejects)
        self.assertEqual(1, len(first["restriction_findings"]))

        repeat = self.run_with(rejects, when=start + timedelta(minutes=15))
        self.assertEqual([], repeat["restriction_findings"])
        self.assertEqual(1, repeat["restriction_suppressed_dedup"])
        lines = monitor._output_lines(repeat, include_json=False)
        self.assertFalse(any(line.startswith("⚠️ FOLLOWER_RESTRICTION:") for line in lines))
        self.assertIn("restriction_suppressed_dedup=1", lines[-1])

        reminder = self.run_with(rejects, when=start + timedelta(minutes=1440))
        self.assertEqual(1, len(reminder["restriction_findings"]))

        # Upgrade to confirmed is a distinct subject and pages immediately.
        upgraded = self.run_with(
            rejects + [self.reject(reason=self.ADMIN_ONLY, minutes_ago=5)],
            when=start + timedelta(minutes=1455))
        self.assertEqual(["confirmed"],
                         [f.classification for f in upgraded["restriction_findings"]])
        self.assertIn((monitor._RESTRICTION_ALERT_TYPE, "restriction:candidate:BX103090-09"),
                      self.acknowledged)

        cleared = self.run_with([], when=start + timedelta(minutes=1470))
        self.assertEqual([], cleared["restriction_findings"])
        self.assertEqual({}, self.open_subjects[monitor._RESTRICTION_ALERT_TYPE])

    def test_restriction_ack_never_touches_foreign_subjects(self) -> None:
        self.open_subjects[monitor._ALERT_TYPE] = {"PA-1": self.now}
        self.open_subjects[monitor._RESTRICTION_ALERT_TYPE] = {"not-a-restriction": self.now}
        self.run_with([])
        # (The main pass legitimately resolves PA-1: no follower observed it.)
        self.assertEqual([], [ack for ack in self.acknowledged
                              if ack[0] == monitor._RESTRICTION_ALERT_TYPE])
        self.assertIn("not-a-restriction", self.open_subjects[monitor._RESTRICTION_ALERT_TYPE])

    def test_scoped_run_only_closes_its_own_account(self) -> None:
        self.open_subjects[monitor._RESTRICTION_ALERT_TYPE] = {
            "restriction:candidate:OTHER-1": self.now,
            "restriction:candidate:BX103090-09": self.now,
        }
        self.run_with([], account_name="BX103090-09")
        self.assertEqual(
            [(monitor._RESTRICTION_ALERT_TYPE, "restriction:candidate:BX103090-09")],
            self.acknowledged)

    def test_dry_run_never_touches_dedup(self) -> None:
        from unittest.mock import patch

        def boom() -> object:
            raise AssertionError("dry-run touched alert_dedup")

        with patch.object(monitor, "load_active_followers", lambda *a, **k: []), \
             patch.object(monitor, "load_rejected_copies",
                          lambda *a, **k: [self.reject(reason=self.ADMIN_ONLY)]), \
             patch.object(monitor, "_dedup_helpers", boom):
            _, payload = monitor.run(90, 1, 240, True, None, now_utc=self.now)
        self.assertEqual(1, len(payload["restriction_findings"]))
        self.assertEqual(0, payload["restriction_check_errors"])

    def test_detector_failure_is_isolated_from_the_dark_follower_result(self) -> None:
        def broken(*args: object, **kwargs: object) -> list[object]:
            raise RuntimeError('column "native_reason" does not exist')

        dark = monitor.FollowerObservation("PA-dark", "Apex", "SIM-1", True, 2, 0, 0, 0)
        payload = self.run_with(broken, followers=[dark])
        self.assertEqual(1, payload["findings"])
        self.assertTrue(payload["whole_host"])
        self.assertEqual(0, payload["errors"])
        self.assertEqual(1, payload["restriction_check_errors"])
        self.assertEqual([], payload["restriction_findings"])
        lines = monitor._output_lines(payload, include_json=False)
        self.assertTrue(any("WHOLE_COPIER_DARK" in line for line in lines))
        summary = next(line for line in lines if line.startswith("SUMMARY:"))
        self.assertIn("errors=0", summary)
        self.assertIn("restriction_check_errors=1", summary)

    def test_pre_2100_payload_without_restriction_keys_still_renders(self) -> None:
        payload = {
            "followers_checked": 0, "findings": 0, "ok": 0, "errors": 0,
            "skipped_stale": 0, "whole_host": False, "partial_coverage": 0,
            "unmatched_mirror": 0, "coverage_floor": 0.95, "pair_window_seconds": 120,
            "stamp_skew_seconds": 60, "suppressed_dedup": 0,
            "session_start": self.now.isoformat(), "surfaced": [], "resolved": [],
        }
        lines = monitor._output_lines(payload, include_json=False)
        self.assertEqual(["SUMMARY: followers_checked=0 findings=0 ok=0 errors=0"], lines)


if __name__ == "__main__":
    unittest.main()
