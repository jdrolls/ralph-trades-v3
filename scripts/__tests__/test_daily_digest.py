import io
import json
import os
import subprocess
import sys
import urllib.error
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

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, *_args):
            pass

    def cursor(self):
        return self.Cursor()

    def commit(self):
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

    def test_record_delivery_receipt_upserts_target_with_ordered_params(self):
        class RecordingCursor:
            def __init__(self):
                self.execute_args = None

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def execute(self, *args):
                self.execute_args = args

        class RecordingConnection:
            def __init__(self):
                self.cursor_instance = RecordingCursor()

            def cursor(self):
                return self.cursor_instance

        target = __import__("datetime").date(2026, 7, 18)
        conn = RecordingConnection()
        signals = [{"kind": "slo_alert", "key": "capacity"}]
        daily_digest.record_delivery_receipt(conn, target, "fingerprint", 2, signals, 1, 3)
        sql, params = conn.cursor_instance.execute_args
        self.assertIn("ON CONFLICT (trading_date)", sql)
        self.assertIn("DO UPDATE SET", sql)
        self.assertIn("%s::jsonb", sql)
        self.assertEqual((target, "fingerprint", 2, json.dumps(signals, sort_keys=True), 1, 3), params)

    def test_clean_campaign_has_no_actionable_signals(self):
        clean = {**FIXTURE, "campaign": {**ACTIONABLE_CAMPAIGN,
            "fingerprint_history": [],
            "controller": {"latest": {"mode": "observe"}, "planned_count": 0, "applied_count": 0},
            "slo": {"checks": [], "alerts": [], "stop_conditions": []},
        }}
        self.assertEqual([], daily_digest.campaign_actionable_signals(clean, __import__("datetime").date(2026, 7, 10)))

    def test_campaign_actionable_signals_emit_each_supported_kind_only(self):
        target = __import__("datetime").date(2026, 7, 10)
        data = {**FIXTURE, "overnight_health": {"failed": ["failed.service"], "stale": ["stale.service", "failed.service"]},
                "campaign": {**ACTIONABLE_CAMPAIGN, "fingerprint_history": [
                    {"event_type": "certified", "archetype_key": "trend:ES", "created_at": "2026-07-10T15:00:00Z"}
                ]}}
        kinds = {signal["kind"] for signal in daily_digest.campaign_actionable_signals(data, target)}
        self.assertEqual(set(daily_digest.ACTIONABLE_SIGNAL_KINDS) - {"campaign_unavailable", "controller_absent"}, kinds)
        self.assertTrue(kinds <= set(daily_digest.ACTIONABLE_SIGNAL_KINDS))
        unavailable = daily_digest.campaign_actionable_signals({**FIXTURE, "campaign": None}, target)
        absent = daily_digest.campaign_actionable_signals(
            {**FIXTURE, "campaign": {**ACTIONABLE_CAMPAIGN, "controller": {"latest": None}}}, target)
        self.assertEqual([{"kind": "campaign_unavailable", "key": "campaign_unavailable"}], unavailable)
        self.assertIn({"kind": "controller_absent", "key": "controller_absent"}, absent)

    def test_campaign_error_and_malformed_campaign_are_safe(self):
        target = __import__("datetime").date(2026, 7, 10)
        self.assertIn(
            {"kind": "campaign_unavailable", "key": "campaign_unavailable"},
            daily_digest.campaign_actionable_signals({**FIXTURE, "campaign": ACTIONABLE_CAMPAIGN, "campaign_error": "down"}, target),
        )
        malformed = {**FIXTURE, "campaign": {**ACTIONABLE_CAMPAIGN,
            "slo": "wrong", "controller": [], "fingerprint_history": {}}}
        self.assertEqual([], daily_digest.campaign_actionable_signals(malformed, target))

    def test_partition_signals_carries_repeats_but_reports_changes_and_missing_history(self):
        signals = [{"kind": "slo_alert", "key": "old"}, {"kind": "slo_alert", "key": "new"}]
        new, carried = daily_digest.partition_signals(signals, [{"kind": "slo_alert", "key": "old"}])
        self.assertEqual([{"kind": "slo_alert", "key": "new"}], new)
        self.assertEqual([{"kind": "slo_alert", "key": "old"}], carried)
        new, carried = daily_digest.partition_signals(signals, None)
        self.assertEqual([{"kind": "slo_alert", "key": "new"}, {"kind": "slo_alert", "key": "old"}], new)
        self.assertEqual([], carried)

    def test_never_deduplicated_signals_remain_new(self):
        signals = [
            {"kind": "campaign_unavailable", "key": "campaign_unavailable"},
            {"kind": "controller_absent", "key": "controller_absent"},
        ]
        new, carried = daily_digest.partition_signals(signals, signals)
        self.assertEqual(signals, new)
        self.assertEqual([], carried)

    def test_quiet_partition_renders_only_status_and_summary(self):
        lines = daily_digest.render_campaign(
            ACTIONABLE_CAMPAIGN, __import__("datetime").date(2026, 7, 10),
            new_signals=[], carried_signals=[{"kind": "slo_alert", "key": "capacity"}],
        )
        self.assertEqual(2, len(lines))
        self.assertNotIn("next five", "\n".join(lines))
        self.assertNotIn("controller", "\n".join(lines))
        self.assertIn("1 carried over: slo_alert", lines[1])

    def test_no_partition_campaign_rendering_is_pinned(self):
        expected = [
            "\n<b>Evidence campaign</b>: blocked · certified 4/12 · 1 recertified · 1 reopened",
            " • controller observe · seat changes 2 planned / 1 applied",
            " • next five: trend:ES: 3d",
            " • WARNING: simultaneous_safe_capacity_required",
        ]
        self.assertEqual(expected, daily_digest.render_campaign(ACTIONABLE_CAMPAIGN, __import__("datetime").date(2026, 7, 10)))
        self.assertEqual(expected, daily_digest.render_campaign(ACTIONABLE_CAMPAIGN, __import__("datetime").date(2026, 7, 10), new_signals=None))

    def test_read_previous_signals_uses_prior_day_and_fails_open(self):
        class Cursor:
            def __init__(self, row):
                self.row = row
                self.executed = None
            def __enter__(self): return self
            def __exit__(self, *_args): return False
            def execute(self, *args): self.executed = args
            def fetchone(self): return self.row
        class Connection:
            def __init__(self, row): self.cursor_instance = Cursor(row)
            def cursor(self): return self.cursor_instance
        target = __import__("datetime").date(2026, 7, 18)
        conn = Connection(([{"kind": "slo_alert", "key": "capacity"}],))
        self.assertEqual([{"kind": "slo_alert", "key": "capacity"}], daily_digest.read_previous_signals(conn, target))
        self.assertIn("trading_date < %s", conn.cursor_instance.executed[0])
        self.assertIsNone(daily_digest.read_previous_signals(Connection(None), target))
        self.assertIsNone(daily_digest.read_previous_signals(Connection(({"bad": "shape"},)), target))
        errors = []
        self.assertIsNone(daily_digest.read_previous_signals(mock.Mock(cursor=mock.Mock(side_effect=RuntimeError("read failed"))), target, errors))
        self.assertEqual(["previous actionability unavailable: read failed"], errors)

    def test_fixture_cli_prints_actionability_without_db_or_network(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Path(tmp) / "fixture.json"
            fixture.write_text(json.dumps({**FIXTURE, "campaign": ACTIONABLE_CAMPAIGN}))
            proc = subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "daily_digest.py"), "--fixture", str(fixture), "--dry-run"],
                text=True, capture_output=True, env={}, check=False,
            )
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertIn("actionable:", proc.stdout)


class TelegramDigestTests(unittest.TestCase):
    @staticmethod
    def _tagged_text(line_count: int = 120) -> str:
        return "\n".join(f"<b>strategy-{index:03d}</b> {'x' * 60}" for index in range(line_count))

    @staticmethod
    def _without_header(part: str) -> str:
        return part.split("\n", 1)[1] if part.startswith("(") else part

    def test_short_message_is_unchanged_without_part_header(self):
        text = "📬 <b>Quiet daily digest</b>"
        self.assertEqual([text], daily_digest.split_for_telegram(text))

    def test_long_message_splits_within_telegram_unit_limit(self):
        parts = daily_digest.split_for_telegram(self._tagged_text())
        self.assertGreater(len(parts), 1)
        self.assertTrue(all(
            daily_digest.telegram_length(part) <= daily_digest.TELEGRAM_MAX_UNITS
            for part in parts
        ))

    def test_split_parts_keep_html_tags_balanced(self):
        for part in daily_digest.split_for_telegram(self._tagged_text()):
            self.assertEqual(part.count("<b>"), part.count("</b>"))

    def test_split_parts_reassemble_all_lines_without_truncation(self):
        text = "\n".join(
            f"<b>strategy-{index:03d}</b> {'x' * 60}" if index % 3 else ""
            for index in range(120)
        )
        parts = daily_digest.split_for_telegram(text)
        self.assertEqual(text, "\n".join(self._without_header(part) for part in parts))

    def test_blank_lines_survive_chunk_boundaries(self):
        text = "\n".join(
            [("<b>section %d</b>: value" % index) if index % 3 else "" for index in range(600)]
        )
        parts = daily_digest.split_for_telegram(text)
        rebuilt = "\n".join(self._without_header(part) for part in parts)
        self.assertEqual(text, rebuilt)
        self.assertEqual(
            sum(line == "" for line in text.split("\n")),
            sum(line == "" for line in rebuilt.split("\n")),
        )

    def test_chunk_of_only_blank_lines_is_not_dropped(self):
        text = f"{'x' * 10}\n\n\n{'y' * 10}"
        parts = daily_digest.split_for_telegram(text, budget=10)
        contents = [self._without_header(part) for part in parts]
        rebuilt = "\n".join(contents)
        self.assertEqual(["x" * 10, "\n", "y" * 10], contents)
        self.assertEqual(text, rebuilt)
        self.assertEqual(len(text.split("\n")), len(rebuilt.split("\n")))

    def test_excess_parts_report_exact_omitted_line_count(self):
        lines = [f"<b>strategy-{index:03d}</b> {'x' * 70}" for index in range(500)]
        parts = daily_digest.split_for_telegram("\n".join(lines))
        self.assertEqual(daily_digest.TELEGRAM_MAX_PARTS, len(parts))
        contents = [self._without_header(part) for part in parts]
        last_content, marker = contents[-1].split("\n\n⚠️ ", 1)
        delivered_lines = "\n".join([*contents[:-1], last_content]).split("\n")
        omitted = len(lines) - len(delivered_lines)
        self.assertIn("TRUNCATED", marker)
        self.assertIn(f"{omitted} more lines omitted", marker)

    def test_single_long_line_is_hard_sliced(self):
        text = "x" * (daily_digest.TELEGRAM_PART_BUDGET + 100)
        parts = daily_digest.split_for_telegram(text)
        self.assertGreater(len(parts), 1)
        self.assertTrue(all(
            daily_digest.telegram_length(part) <= daily_digest.TELEGRAM_MAX_UNITS
            for part in parts
        ))

    def test_telegram_length_uses_utf16_code_units(self):
        self.assertEqual(3, daily_digest.telegram_length("📬a"))

    def test_send_telegram_surfaces_telegram_error_description(self):
        error = urllib.error.HTTPError(
            "https://api.telegram.org/bottest/sendMessage",
            400,
            "Bad Request",
            {},
            io.BytesIO(b'{"ok":false,"description":"message is too long"}'),
        )
        with mock.patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "token", "TELEGRAM_CHAT_ID": "chat"}), \
             mock.patch("daily_digest.urlrequest.urlopen", side_effect=error):
            with self.assertRaisesRegex(RuntimeError, "message is too long"):
                daily_digest.send_telegram("short message")

    def test_send_telegram_posts_once_per_part(self):
        response = mock.MagicMock(status=200)
        text = self._tagged_text()
        expected_parts = len(daily_digest.split_for_telegram(text))
        with mock.patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "token", "TELEGRAM_CHAT_ID": "chat"}), \
             mock.patch("daily_digest.urlrequest.urlopen") as urlopen:
            urlopen.return_value.__enter__.return_value = response
            daily_digest.send_telegram(text)
            self.assertEqual(expected_parts, urlopen.call_count)
            urlopen.reset_mock()
            daily_digest.send_telegram("short message")
            self.assertEqual(1, urlopen.call_count)

    def test_send_telegram_returns_part_count(self):
        response = mock.MagicMock(status=200)
        text = self._tagged_text()
        expected_parts = len(daily_digest.split_for_telegram(text))
        with mock.patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "token", "TELEGRAM_CHAT_ID": "chat"}), \
             mock.patch("daily_digest.urlrequest.urlopen") as urlopen:
            urlopen.return_value.__enter__.return_value = response
            self.assertEqual(1, daily_digest.send_telegram("short message"))
            self.assertEqual(expected_parts, daily_digest.send_telegram(text))


if __name__ == "__main__":
    unittest.main()
