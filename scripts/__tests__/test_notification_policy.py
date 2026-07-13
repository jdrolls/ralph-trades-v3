import os
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from notification_policy import DeliveryAction, Severity, decide_delivery, dedup_window_minutes, market_session_open


class NotificationPolicyTests(unittest.TestCase):
    def test_critical_always_immediate(self):
        self.assertEqual(DeliveryAction.IMMEDIATE, decide_delivery(Severity.CRITICAL, market_open=False, reminder=True).action)

    def test_first_warning_always_immediate(self):
        self.assertEqual(DeliveryAction.IMMEDIATE, decide_delivery(Severity.WARNING, market_open=False, first_detection=True).action)

    def test_warning_reminder_freezes_closed(self):
        self.assertEqual(DeliveryAction.BATCH, decide_delivery(Severity.WARNING, market_open=False, reminder=True).action)
        self.assertEqual(DeliveryAction.IMMEDIATE, decide_delivery(Severity.WARNING, market_open=True, reminder=True).action)

    def test_info_digest_batch_and_routine_success_drops(self):
        self.assertEqual(DeliveryAction.BATCH, decide_delivery(Severity.INFO).action)
        self.assertEqual(DeliveryAction.BATCH, decide_delivery(Severity.DIGEST).action)
        self.assertEqual(DeliveryAction.DROP, decide_delivery(Severity.INFO, routine_success=True).action)

    def test_per_type_dedup_env_precedence(self):
        env = {"RALPH_ALERT_DEDUP_REJECTION_STORM_MINUTES": "240", "RALPH_ALERT_DEDUP_WINDOWS": '{"rejection-storm": 90}'}
        self.assertEqual(240, dedup_window_minutes("rejection-storm", 60, env))
        self.assertEqual(None, dedup_window_minutes("blowout", 60, {"RALPH_ALERT_DEDUP_BLOWOUT_MINUTES": "none"}))
        self.assertEqual(60, dedup_window_minutes("bad", 60, {"RALPH_ALERT_DEDUP_BAD_MINUTES": "0"}))

    def test_weekend_and_daily_halt_are_closed(self):
        self.assertFalse(market_session_open(datetime(2026, 7, 11, 18, 0, tzinfo=timezone.utc)))  # Saturday
        self.assertFalse(market_session_open(datetime(2026, 7, 13, 21, 0, tzinfo=timezone.utc)))  # 17:00 ET halt


if __name__ == "__main__":
    unittest.main()
