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
import daily_digest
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

ACTIONABLE_CAMPAIGN = {
    "schema_version": "evidence-velocity-campaign/v1",
    "overall": "blocked",
    "catalog": {"certified_unique_keys": 4, "current": 12},
    "targets": {},
    "controller": {"latest": {"mode": "observe"}, "planned_count": 2, "applied_count": 1},
    "capacity": {}, "breadth": {}, "activation_readiness": {},
    "fingerprint_history": [
        {"event_type": "recertified", "created_at": "2026-07-10T15:00:00Z"},
        {"event_type": "reopened", "created_at": "2026-07-11T05:30:00Z"},
        {"event_type": "recertified", "created_at": "2026-07-10T05:59:59Z"},
        {"event_type": "reopened", "created_at": "not-a-timestamp"},
    ],
    "next_five_forecasts": [{"key": "trend:ES", "forecast": {"projected_days": 3}}],
    "slo": {"checks": [], "alerts": ["safe_capacity_ceiling_unmeasured"], "stop_conditions": ["simultaneous_safe_capacity_required"]},
}


class FakeConnection:
    def set_session(self, **_kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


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

    def test_campaign_rendering_counts_only_same_mountain_day_activity(self):
        data = dict(FIXTURE, campaign=ACTIONABLE_CAMPAIGN)
        text = render_digest(data)
        self.assertIn("certified 4/12 · 1 recertified · 1 reopened", text)
        self.assertIn("seat changes 2 planned / 1 applied", text)
        self.assertIn("next five: trend:ES: 3d", text)
        self.assertIn("simultaneous_safe_capacity_required", text)

    def test_campaign_degraded_or_no_run_is_an_explicit_warning(self):
        text = render_digest(dict(FIXTURE, campaign={**ACTIONABLE_CAMPAIGN, "controller": {"latest": None}}))
        self.assertIn("WARNING: no controller plan available", text)
        unavailable = render_digest(dict(FIXTURE, campaign=None, campaign_error="campaign API HTTP 500"))
        self.assertIn("Evidence campaign</b>: unavailable", unavailable)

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

    def test_expected_run_date_is_target_date_for_every_unit(self):
        # IBKR backfill and edge validation now complete before the 18:10 MT
        # digest, so every monitored unit must have run on the target date.
        import datetime
        monday = datetime.date(2026, 7, 13)
        self.assertEqual(
            monday,
            expected_run_date("ralph-daily-ibkr-backfill.service", monday),
        )
        self.assertEqual(
            monday,
            expected_run_date("ralph-db-backup.service", monday),
        )

    def test_persistent_weekend_catchup_uses_most_recent_weekday(self):
        import datetime
        self.assertEqual(
            datetime.date(2026, 7, 17),
            daily_digest.trading_day_on_or_before(datetime.date(2026, 7, 18)),
        )
        self.assertEqual(
            datetime.date(2026, 7, 13),
            daily_digest.trading_day_on_or_before(datetime.date(2026, 7, 13)),
        )

    def test_health_collector_marks_wrong_scheduled_date_stale(self):
        import datetime

        def fake_run(command, **_kwargs):
            unit = next(part for part in command if part.endswith(".service"))
            # Yesterday's IBKR backfill is stale: this digest requires the
            # target-date run, just like every other monitored unit.
            run_date = "2026-07-12" if unit == "ralph-daily-ibkr-backfill.service" else "2026-07-13"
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

    def test_identical_delivery_is_deduplicated_after_successful_send(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "ledger.json"
            fixture = Path(tmp) / "fixture.json"
            fixture.write_text(json.dumps(FIXTURE))
            data = dict(FIXTURE, campaign=ACTIONABLE_CAMPAIGN)
            with mock.patch("daily_digest.db_connect", return_value=FakeConnection()), \
                 mock.patch("daily_digest.collect_from_db", return_value=data), \
                 mock.patch("daily_digest.attach_campaign"), \
                 mock.patch("daily_digest.send_telegram") as send:
                self.assertEqual(0, daily_digest.main(["--date", "2026-07-10", "--state-path", str(state)]))
                self.assertEqual(0, daily_digest.main(["--date", "2026-07-10", "--state-path", str(state)]))
            self.assertEqual(1, send.call_count)
            self.assertTrue(daily_digest.already_delivered(state, __import__("datetime").date(2026, 7, 10), daily_digest.delivery_fingerprint(render_digest(data))))

    def test_failed_send_never_acknowledges_delivery(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "ledger.json"
            data = dict(FIXTURE, campaign=ACTIONABLE_CAMPAIGN)
            with mock.patch("daily_digest.db_connect", return_value=FakeConnection()), \
                 mock.patch("daily_digest.collect_from_db", return_value=data), \
                 mock.patch("daily_digest.attach_campaign"), \
                 mock.patch("daily_digest.send_telegram", side_effect=RuntimeError("telegram down")):
                self.assertEqual(1, daily_digest.main(["--date", "2026-07-10", "--state-path", str(state)]))
            self.assertFalse(state.exists())

    def test_fixture_and_dry_run_never_access_network_or_write_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Path(tmp) / "fixture.json"
            state = Path(tmp) / "ledger.json"
            fixture.write_text(json.dumps(FIXTURE))
            with mock.patch("daily_digest.urlrequest.urlopen") as urlopen:
                self.assertEqual(0, daily_digest.main(["--fixture", str(fixture), "--state-path", str(state)]))
                self.assertEqual(0, daily_digest.main(["--fixture", str(fixture), "--dry-run", "--state-path", str(state)]))
            urlopen.assert_not_called()
            self.assertFalse(state.exists())

    def test_malformed_fixture_never_sends_failure_alert(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Path(tmp) / "fixture.json"
            fixture.write_text("{")
            with mock.patch("daily_digest.send_telegram") as send:
                self.assertEqual(1, daily_digest.main(["--fixture", str(fixture)]))
            send.assert_not_called()

    def test_campaign_request_uses_digest_target_as_history_date(self):
        target = __import__("datetime").date(2026, 7, 10)
        response = mock.MagicMock(status=200)
        response.read.return_value = json.dumps(ACTIONABLE_CAMPAIGN).encode()
        with mock.patch.dict("os.environ", {"RALPH_API_INTERNAL_SECRET": "test-secret"}, clear=True), \
             mock.patch("daily_digest.urlrequest.urlopen", return_value=response) as urlopen:
            urlopen.return_value.__enter__.return_value = response
            daily_digest.collect_campaign(target)
        self.assertIn("history_date=2026-07-10", urlopen.call_args.args[0].full_url)

    def test_timer_is_dst_aware_weekday_post_market(self):
        timer = (ROOT / "scripts" / "systemd" / "ralph-daily-digest.timer").read_text()
        self.assertIn("OnCalendar=Mon..Fri *-*-* 18:10:00 America/Denver", timer)
        self.assertIn("Persistent=true", timer)


if __name__ == "__main__":
    unittest.main()
