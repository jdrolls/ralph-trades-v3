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


if __name__ == "__main__":
    unittest.main()
