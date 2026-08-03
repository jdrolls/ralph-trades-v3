"""Pure, database-free tests for the #1057 dark-follower monitor."""

from __future__ import annotations

import importlib.util
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

_MONITOR = Path(__file__).resolve().parents[2] / "scripts" / "dark_follower_liveness.py"
_SPEC = importlib.util.spec_from_file_location("dark_follower_liveness", _MONITOR)
assert _SPEC is not None and _SPEC.loader is not None
monitor = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = monitor
_SPEC.loader.exec_module(monitor)


class DarkFollowerLivenessTests(unittest.TestCase):
    def setUp(self) -> None:
        self.now = datetime(2026, 7, 13, 15, tzinfo=timezone.utc)
        self.session_start = monitor.session_start_for(self.now)

    def follower(self, name: str, *, fresh: bool = True, master: int = 2,
                 mirror: int = 0) -> object:
        return monitor.FollowerObservation(name, "Apex", "SIM-1", fresh, master, mirror)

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
            "coverage_floor": 0.95, "suppressed_dedup": 0,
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
                result = self.evaluate([self.follower("PA-healthy", master=8, mirror=mirror)])
                self.assertEqual(0, result.findings)
                self.assertEqual(1, result.ok)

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
            "coverage:PA-partial", "PA-partial", "Apex", "SIM-1", 8, 4, 0.5,
        )
        lines = monitor._output_lines(self.payload([finding], partial_coverage=1), False)
        self.assertEqual(
            "🚨 ALARM: dark-follower-liveness PARTIAL_MIRROR_COVERAGE "
            f"account=PA-partial firm=Apex master=SIM-1 master_fills=8 mirror_fills=4 "
            f"coverage=0.50 floor=0.95 session_start={self.session_start.isoformat()}",
            lines[0],
        )
        self.assertIn("partial_coverage=1", lines[-1])
        self.assertTrue(lines[0].startswith("🚨 ALARM: dark-follower-liveness "))

    def test_output_has_one_summary_and_omits_zero_partial_coverage(self) -> None:
        dark = monitor.DarkFollowerFinding("PA-dark", "PA-dark", "Apex", "SIM-1", 8)
        partial = monitor.PartialCoverageFinding(
            "coverage:PA-partial", "PA-partial", "Apex", "SIM-1", 8, 4, 0.5,
        )
        mixed = monitor._output_lines(self.payload([dark, partial], partial_coverage=1), False)
        self.assertEqual(1, sum(line.startswith("SUMMARY:") for line in mixed))
        zero = monitor._output_lines(self.payload([], findings=0, ok=1), False)
        self.assertNotIn("partial_coverage=", zero[-1])

    def test_invalid_new_cli_knobs_fail_closed_without_traceback(self) -> None:
        from io import StringIO
        from unittest.mock import patch

        for arguments in (
            ["--coverage-floor", "0"], ["--coverage-floor", "abc"],
            ["--min-coverage-sample", "0"], ["--settle-seconds", "-1"],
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
            monitor.CoverageHistoryRow("PA-1", "SIM-1", self.now.date(), 8, 4),
            monitor.CoverageHistoryRow("PA-2", "SIM-2", self.now.date(), 0, 1),
        ]
        lines = monitor._coverage_history_lines(rows, 14)
        self.assertIn("coverage=0.50", lines[0])
        self.assertIn("coverage=n/a", lines[1])
        self.assertEqual("SUMMARY: coverage_history rows=2 accounts=2 days=14 errors=0", lines[-1])
        with patch.object(sys, "argv", [str(_MONITOR), "--coverage-history", "--dry-run"]), \
                patch.object(monitor, "load_coverage_history", return_value=rows), \
                patch.object(monitor, "run") as run, \
                patch("sys.stdout", new_callable=StringIO) as out:
            self.assertEqual(0, monitor.main())
        run.assert_not_called()
        output = out.getvalue().splitlines()
        self.assertTrue(all(not line.startswith("🚨 ALARM:") for line in output))
        self.assertEqual(1, sum(line.startswith("SUMMARY:") for line in output))


if __name__ == "__main__":
    unittest.main()
