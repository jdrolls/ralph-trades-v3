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


if __name__ == "__main__":
    unittest.main()
