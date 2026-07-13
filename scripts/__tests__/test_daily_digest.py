import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
from daily_digest import render_digest
from daily_digest import collect_overnight_health, expected_run_date


FIXTURE = {
    "date": "2026-07-10",
    "trades": [
        {"strategy_id": 1, "seat": "SimRalph-1", "strategy": "trend ES", "trades": 2, "net_pnl": 125.5},
        {"strategy_id": 2, "seat": "SimRalph-2", "strategy": "mr CL", "trades": 1, "net_pnl": -25.0},
    ],
    "ft_funnel": [{"execution_status": "execution_verified", "count": 3}],
    "prop_balances": [{"account_name": "PA-1", "firm": "apex", "current_balance": 50100, "status": "pa"}],
    "overnight_health": {"checked": 7, "failed": [], "stale": []},
    "winner_refresh": {"refreshed": 42, "never_scored": 3, "latest_refresh": "2026-07-10 11:15:00"},
    "divergences": [{"subject_id": "243:PA-1:ES:POSITION_MISMATCH"}],
}


class DailyDigestTests(unittest.TestCase):
    def test_deterministic_summary(self):
        text = render_digest(FIXTURE)
        self.assertIn("3 trades · 2 strategies · net sim P&amp;L $100.50", text)
        self.assertIn("all green (7 checked)", text)
        self.assertIn("Weekly winner refresh</b>: 42 scored today", text)
        self.assertIn("Open divergences</b>: 1", text)

    def test_missing_evidence_is_explicitly_unavailable(self):
        text = render_digest({"date": "2026-07-10", "trades": []})
        self.assertIn("FT funnel</b>: unavailable", text)
        self.assertIn("Prop balances</b>: unavailable", text)
        self.assertIn("Overnight jobs</b>: unavailable", text)
        self.assertIn("Open divergences</b>: unavailable", text)
        self.assertIn("Weekly winner refresh</b>: unavailable", text)

    def test_stale_unit_can_never_render_all_green(self):
        data = dict(FIXTURE)
        data["overnight_health"] = {
            "checked": 7,
            "failed": [],
            "stale": ["ralph-db-backup.service"],
        }
        text = render_digest(data)
        self.assertIn("1 stale/unrun", text)
        self.assertNotIn("all green", text)

    def test_expected_run_window_is_schedule_specific(self):
        # Monday's 14:30 digest expects after-digest jobs from Friday, while
        # morning/pre-digest jobs must have run Monday.
        import datetime
        monday = datetime.date(2026, 7, 13)
        self.assertEqual(
            datetime.date(2026, 7, 10),
            expected_run_date("ralph-daily-ibkr-backfill.service", monday),
        )
        self.assertEqual(
            monday,
            expected_run_date("ralph-db-backup.service", monday),
        )

    def test_health_collector_marks_wrong_scheduled_date_stale(self):
        import datetime

        def fake_run(command, **_kwargs):
            unit = next(part for part in command if part.endswith(".service"))
            # Monday's after-digest units must come from Friday; Thursday is
            # stale even though the old two-calendar-day rule accepted it.
            run_date = "2026-07-09" if unit == "ralph-daily-ibkr-backfill.service" else "2026-07-13"
            stdout = (
                f"Id={unit}\nLoadState=loaded\nResult=success\nExecMainStatus=0\n"
                "ActiveState=inactive\nSubState=dead\n"
                f"ExecMainStartTimestamp=Mon {run_date} 12:00:00 UTC\n"
            )
            return SimpleNamespace(returncode=0, stdout=stdout)

        with mock.patch("daily_digest.subprocess.run", side_effect=fake_run):
            health = collect_overnight_health(datetime.date(2026, 7, 13))
        self.assertIn("ralph-daily-ibkr-backfill.service", health["stale"])
        self.assertNotEqual([], health["stale"])

    def test_running_oneshot_never_counts_as_green(self):
        import datetime

        def fake_run(command, **_kwargs):
            unit = next(part for part in command if part.endswith(".service"))
            active = "activating" if unit == "ralph-nightly-batch.service" else "inactive"
            stdout = (
                f"Id={unit}\nLoadState=loaded\nResult=success\nExecMainStatus=0\n"
                f"ActiveState={active}\nSubState={'start' if active == 'activating' else 'dead'}\n"
                "ExecMainStartTimestamp=Mon 2026-07-13 14:05:00 MDT\n"
            )
            return SimpleNamespace(returncode=0, stdout=stdout)

        with mock.patch("daily_digest.subprocess.run", side_effect=fake_run):
            health = collect_overnight_health(datetime.date(2026, 7, 13))
        self.assertEqual("in-progress", health["statuses"]["ralph-nightly-batch.service"])
        self.assertIn("ralph-nightly-batch.service", health["stale"])

    def test_cli_fixture_dry_run_never_needs_db_or_telegram(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Path(tmp) / "fixture.json"
            fixture.write_text(json.dumps(FIXTURE))
            proc = subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "daily_digest.py"), "--fixture", str(fixture), "--dry-run"],
                text=True, capture_output=True, env={}, check=False,
            )
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertIn("Ralph Daily Digest", proc.stdout)
        self.assertIn("$100.50", proc.stdout)

    def test_timer_is_dst_aware_weekday_post_market(self):
        timer = (ROOT / "scripts" / "systemd" / "ralph-daily-digest.timer").read_text()
        self.assertIn("OnCalendar=Mon..Fri *-*-* 14:30:00 America/Denver", timer)
        self.assertIn("Persistent=true", timer)


if __name__ == "__main__":
    unittest.main()
