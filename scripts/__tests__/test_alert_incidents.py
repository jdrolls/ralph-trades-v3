"""Tests for scripts/alert_incidents.py (issue #1781 foundation layer).

What these prove, in the order #1781's correlation contract lists them:

  * a burst of per-strategy fires within the cluster gap aggregates into ONE
    incident carrying the full affected-subject list (the 2026-09-02
    reconciliation burst would have been one issue, not twelve),
  * below the min_subjects floor nothing is an incident and nothing is
    absorbed,
  * two temporally distant bursts of the same type stay two incidents,
  * identical timestamps do not break determinism (stable, sorted output),
  * empty input produces empty output,
  * the min_subjects boundary is exact (5 in, 4 out),
  * a custom cluster_gap is honored.

Pure function under test: no clock, no I/O, fully deterministic.
"""
from __future__ import annotations

import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import alert_incidents as ai  # noqa: E402


T0 = datetime(2026, 9, 2, 10, 0, 0, tzinfo=timezone.utc)


def burst(count, start, step_minutes=1, prefix="strat"):
    """`count` (subject, first_fired) candidates spaced `step_minutes` apart."""
    return [
        (f"{prefix}-{i:02d}", start + timedelta(minutes=i * step_minutes))
        for i in range(count)
    ]


class TestCorrelate(unittest.TestCase):
    def test_twelve_subjects_within_five_minutes_one_incident(self):
        # 12 subjects over 11 minutes: every consecutive gap inside the
        # default 15-minute cluster_gap -> one incident, twelve absorbed keys.
        candidates = burst(12, T0)
        incidents, absorbed = ai.correlate({"reconcile_mismatch": candidates})
        self.assertEqual(len(incidents), 1)
        incident = incidents[0]
        self.assertEqual(incident.alert_type, "reconcile_mismatch")
        self.assertEqual(incident.window_start, T0)
        self.assertEqual(incident.window_end, T0 + timedelta(minutes=11))
        self.assertEqual(len(incident.subjects), 12)
        self.assertEqual(incident.subjects, tuple(sorted(incident.subjects)))
        self.assertEqual(len(absorbed), 12)
        self.assertEqual(
            absorbed, {("reconcile_mismatch", subject) for subject in incident.subjects}
        )

    def test_four_subjects_no_incident(self):
        incidents, absorbed = ai.correlate({"reconcile_mismatch": burst(4, T0)})
        self.assertEqual(incidents, [])
        self.assertEqual(absorbed, set())

    def test_two_distant_clusters_of_six(self):
        cluster_a = burst(6, T0)
        cluster_b = burst(6, T0 + timedelta(hours=4), prefix="other")
        incidents, absorbed = ai.correlate(
            {"reconcile_mismatch": cluster_a + cluster_b}
        )
        self.assertEqual(len(incidents), 2)
        # Sorted by window_start.
        self.assertEqual(incidents[0].window_start, T0)
        self.assertEqual(incidents[1].window_start, T0 + timedelta(hours=4))
        self.assertEqual(len(absorbed), 12)

    def test_identical_timestamps_stable_order(self):
        stamp = T0 + timedelta(minutes=3)
        candidates = [
            ("echo", stamp),
            ("alpha", stamp),
            ("charlie", stamp),
            ("bravo", stamp),
            ("delta", stamp),
        ]
        incidents, _ = ai.correlate({"reconcile_mismatch": candidates})
        self.assertEqual(len(incidents), 1)
        self.assertEqual(
            incidents[0].subjects, ("alpha", "bravo", "charlie", "delta", "echo")
        )
        self.assertEqual(incidents[0].window_start, stamp)
        self.assertEqual(incidents[0].window_end, stamp)

    def test_empty_input(self):
        self.assertEqual(ai.correlate({}), ([], set()))
        self.assertEqual(ai.correlate({"reconcile_mismatch": []}), ([], set()))

    def test_min_subjects_boundary(self):
        # Exactly 5 distinct subjects -> incident; 4 -> none.
        five, absorbed_five = ai.correlate({"reconcile_mismatch": burst(5, T0)})
        self.assertEqual(len(five), 1)
        self.assertEqual(len(absorbed_five), 5)
        four, absorbed_four = ai.correlate({"reconcile_mismatch": burst(4, T0)})
        self.assertEqual(four, [])
        self.assertEqual(absorbed_four, set())

    def test_custom_cluster_gap_honored(self):
        # Subjects every 20 minutes: splits under the default 15-minute gap,
        # aggregates under a custom 30-minute gap.
        candidates = burst(6, T0, step_minutes=20)
        incidents_default, _ = ai.correlate({"reconcile_mismatch": candidates})
        self.assertEqual(incidents_default, [])
        incidents_custom, absorbed_custom = ai.correlate(
            {"reconcile_mismatch": candidates}, cluster_gap=timedelta(minutes=30)
        )
        self.assertEqual(len(incidents_custom), 1)
        self.assertEqual(incidents_custom[0].window_end, T0 + timedelta(minutes=100))
        self.assertEqual(len(absorbed_custom), 6)

    def test_boundary_gap_keeps_cluster_together(self):
        # Consecutive gap EXACTLY equal to cluster_gap is not "more than" the
        # gap, so the cluster holds: 6 subjects spaced exactly 15 minutes.
        candidates = burst(6, T0, step_minutes=15)
        incidents, absorbed = ai.correlate({"reconcile_mismatch": candidates})
        self.assertEqual(len(incidents), 1)
        self.assertEqual(len(absorbed), 6)

    def test_multiple_types_are_independent(self):
        incidents, absorbed = ai.correlate(
            {
                "reconcile_mismatch": burst(5, T0),
                "unit_failure": burst(5, T0 + timedelta(minutes=1)),
            }
        )
        self.assertEqual(len(incidents), 2)
        self.assertEqual({i.alert_type for i in incidents}, {"reconcile_mismatch", "unit_failure"})
        self.assertEqual(len(absorbed), 10)


if __name__ == "__main__":
    unittest.main()
