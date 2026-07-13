import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import notification_dispatcher as dispatcher


class DispatcherPolicyIntegrationTests(unittest.TestCase):
    def test_stable_warning_keys_allow_per_type_window(self):
        self.assertEqual("rejection-storm", dispatcher.alert_type_for("rejection-storm-42"))
        self.assertEqual("engine-stopped", dispatcher.alert_type_for("engine-stopped"))

    def test_env_tunes_dispatcher_window(self):
        key = "RALPH_ALERT_DEDUP_REJECTION_STORM_MINUTES"
        old = dispatcher.os.environ.get(key)
        dispatcher.os.environ[key] = "240"
        try:
            self.assertEqual(240, dispatcher.dedupe_minutes_for("rejection-storm-42"))
        finally:
            if old is None:
                dispatcher.os.environ.pop(key, None)
            else:
                dispatcher.os.environ[key] = old

    def test_resolved_rejection_storm_clears_state_and_emits_edge(self):
        state = {"fired": {"rejection-storm-42": "2026-07-12T12:00:00+00:00"}}
        resolved = dispatcher.clear_resolved_incidents(
            state, active_ids=set(), clearable_types={"rejection-storm"}
        )
        self.assertNotIn("rejection-storm-42", state["fired"])
        self.assertEqual("REJECTION STORM RESOLVED", resolved[0].title)

    def test_unobserved_db_detector_does_not_false_clear(self):
        state = {"fired": {"rejection-storm-42": "2026-07-12T12:00:00+00:00"}}
        resolved = dispatcher.clear_resolved_incidents(
            state, active_ids=set(), clearable_types={"engine-stopped"}
        )
        self.assertIn("rejection-storm-42", state["fired"])
        self.assertEqual([], resolved)


if __name__ == "__main__":
    unittest.main()
