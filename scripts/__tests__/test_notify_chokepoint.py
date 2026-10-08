from __future__ import annotations

import importlib
import os
import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS_DIR))
notify_module = importlib.import_module("notify")


@pytest.fixture(autouse=True)
def telegram_creds(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "chat")
    monkeypatch.setattr(notify_module, "_load_telegram_environment", lambda: None)


def test_dedup_db_unreachable_still_delivers(monkeypatch):
    monkeypatch.setattr(notify_module, "send_telegram", lambda *args, **kwargs: True)
    monkeypatch.setattr(notify_module, "write_alert_fire", lambda **kwargs: None)

    # The production helper itself owns the fail-open catch; model its DB failure
    # by making the connector fail before a cursor can be opened.
    monkeypatch.setattr(notify_module, "db_connect", lambda: (_ for _ in ()).throw(OSError("db down")))
    assert notify_module.notify("dedup", "subject", "CRITICAL", "body", source="test", dedup_minutes=5) is True


def test_alert_fires_write_failure_never_suppresses_delivery(monkeypatch):
    sent = []
    monkeypatch.setattr(notify_module, "send_telegram", lambda message, **kwargs: sent.append(message) or True)
    monkeypatch.setattr(notify_module, "write_alert_fire", lambda **kwargs: (_ for _ in ()).throw(RuntimeError("log down")))

    assert notify_module.notify("write", "subject", "CRITICAL", "body", source="test") is True
    assert sent == ["body"]


def test_exactly_one_row_per_call(monkeypatch):
    rows = []
    monkeypatch.setattr(notify_module, "write_alert_fire", lambda **kwargs: rows.append(kwargs))
    monkeypatch.setattr(notify_module, "send_telegram", lambda *args, **kwargs: True)

    notify_module.notify("delivered", "1", "CRITICAL", "one", source="test")
    monkeypatch.setattr(notify_module, "should_fire", lambda *args: False)
    notify_module.notify("dedup", "2", "CRITICAL", "two", source="test", dedup_minutes=5)
    notify_module.notify(
        "drop", "3", "INFO", "three", source="test", enforce_policy=True,
        routine_success=True,
    )
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN")
    notify_module.notify("creds", "4", "CRITICAL", "four", source="test")

    assert len(rows) == 4
    assert [row["delivered"] for row in rows] == [True, False, False, False]
    assert [row["delivery_action"] for row in rows] == ["immediate", "immediate", "drop", "immediate"]


def test_explicit_telegram_suppression_still_audits_undelivered_attempt(monkeypatch):
    rows = []
    sent = []
    monkeypatch.setattr(notify_module, "write_alert_fire", lambda **kwargs: rows.append(kwargs))
    monkeypatch.setattr(notify_module, "send_telegram", lambda *args, **kwargs: sent.append(args) or True)

    delivered = notify_module.notify(
        "eval_pass_postcommit_broker_exposure",
        "241",
        "CRITICAL",
        "residual position",
        source="manual-test",
        suppress_telegram=True,
    )

    assert delivered is False
    assert sent == []
    assert len(rows) == 1
    assert rows[0]["subject_id"] == "241"
    assert rows[0]["delivered"] is False
    assert rows[0]["delivery_action"] == "immediate"


def test_advisory_policy_does_not_suppress(monkeypatch):
    rows = []
    monkeypatch.setattr(notify_module, "write_alert_fire", lambda **kwargs: rows.append(kwargs))
    monkeypatch.setattr(notify_module, "send_telegram", lambda *args, **kwargs: True)

    assert notify_module.notify("info", "subject", "INFO", "body", source="test") is True
    assert rows[0]["delivery_action"] == "immediate"
    assert rows[0]["payload"]["details"]["policy_advice"]["action"] == "batch"


def test_message_text_is_unmodified(monkeypatch):
    messages = []
    monkeypatch.setattr(notify_module, "write_alert_fire", lambda **kwargs: None)
    monkeypatch.setattr(notify_module, "send_telegram", lambda message, **kwargs: messages.append(message) or True)
    message = "<b>Keep & preserve</b>\n100% — exactly"

    assert notify_module.notify("message", "subject", "CRITICAL", message, source="test") is True
    assert messages == [message]


# The autouse fixture above stubs the dotenv fallback out, so hold a reference to
# the real implementation for the #1549 cases that exercise it directly.
_REAL_LOAD_TELEGRAM_ENVIRONMENT = notify_module._load_telegram_environment


def _write_dotenv(tmp_path, monkeypatch, token="dotenv-production-token"):
    """Point the chokepoint's dotenv fallback at a throwaway engine/.env."""
    engine_dir = tmp_path / "engine"
    engine_dir.mkdir()
    (engine_dir / ".env").write_text(
        f"TELEGRAM_BOT_TOKEN={token}\nTELEGRAM_CHAT_ID=99999\n", encoding="utf-8"
    )
    monkeypatch.setattr(notify_module, "ENGINE_DIR", engine_dir)
    monkeypatch.setattr(notify_module, "REPO_ROOT", tmp_path)
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    return engine_dir


def test_dotenv_fallback_is_refused_under_pytest(tmp_path, monkeypatch):
    """#1549: the dotenv fallback is what turns a test into a real Telegram.

    A test that patches only its caller's module attribute leaves os.environ
    empty, and this fallback then loads the box's production bot token — verified
    on ralph-discovery, where a bare shell exports no credentials and the fallback
    yielded a live 46-character token.
    """
    _write_dotenv(tmp_path, monkeypatch)
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "tests/test_x.py::test_y (call)")
    monkeypatch.delenv("RALPH_NOTIFY_ALLOW_PYTEST_DOTENV", raising=False)

    _REAL_LOAD_TELEGRAM_ENVIRONMENT()

    assert os.environ.get("TELEGRAM_BOT_TOKEN") is None
    assert os.environ.get("TELEGRAM_CHAT_ID") is None


def test_dotenv_fallback_still_loads_outside_pytest(tmp_path, monkeypatch):
    _write_dotenv(tmp_path, monkeypatch)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)

    _REAL_LOAD_TELEGRAM_ENVIRONMENT()

    assert os.environ["TELEGRAM_BOT_TOKEN"] == "dotenv-production-token"


def test_dotenv_escape_hatch_re_enables_the_fallback_under_pytest(tmp_path, monkeypatch):
    _write_dotenv(tmp_path, monkeypatch, token="explicitly-allowed")
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "tests/test_x.py::test_y (call)")
    monkeypatch.setenv("RALPH_NOTIFY_ALLOW_PYTEST_DOTENV", "1")

    _REAL_LOAD_TELEGRAM_ENVIRONMENT()

    assert os.environ["TELEGRAM_BOT_TOKEN"] == "explicitly-allowed"


def test_a_test_that_exports_its_own_credentials_is_unaffected(tmp_path, monkeypatch):
    # monkeypatch.setenv still wins: load_dotenv only ever used setdefault, and
    # the pytest refusal happens before it, so an explicit test credential is the
    # one the chokepoint sees either way.
    _write_dotenv(tmp_path, monkeypatch)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-owned-token")
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "tests/test_x.py::test_y (call)")

    _REAL_LOAD_TELEGRAM_ENVIRONMENT()

    assert os.environ["TELEGRAM_BOT_TOKEN"] == "test-owned-token"


# --- issue #1781: outcome classification on the alert_fires row ---------------


def test_default_outcome_is_actionable_in_the_audit_row(monkeypatch):
    rows = []
    monkeypatch.setattr(notify_module, "write_alert_fire", lambda **kwargs: rows.append(kwargs))
    monkeypatch.setattr(notify_module, "send_telegram", lambda *args, **kwargs: True)

    notify_module.notify("failure", "subject", "CRITICAL", "body", source="test")

    assert rows[0]["outcome"] == "actionable"


def test_explicit_outcome_is_persisted_in_row_and_envelope(monkeypatch):
    rows = []
    monkeypatch.setattr(notify_module, "write_alert_fire", lambda **kwargs: rows.append(kwargs))
    monkeypatch.setattr(notify_module, "send_telegram", lambda *args, **kwargs: True)

    assert (
        notify_module.notify(
            "winner_refresh", "subject", "INFO", "body", source="test",
            outcome="lifecycle_success",
        )
        is True
    )

    assert rows[0]["outcome"] == "lifecycle_success"
    # The envelope is the payload persisted on the row, so the classification
    # must ride in it too.
    assert rows[0]["payload"]["outcome"] == "lifecycle_success"


def test_invalid_outcome_fails_loud(monkeypatch):
    monkeypatch.setattr(notify_module, "write_alert_fire", lambda **kwargs: None)
    sent = []
    monkeypatch.setattr(
        notify_module, "send_telegram", lambda message, **kwargs: sent.append(message) or True
    )

    with pytest.raises(ValueError, match="invalid alert outcome"):
        notify_module.notify("typo", "subject", "CRITICAL", "body", source="test", outcome="success")
    assert sent == []

    # CLI path: argparse rejects an unknown outcome with a non-zero exit before
    # any delivery or audit write is attempted.
    with pytest.raises(SystemExit) as exc:
        notify_module.main(
            [
                "--type", "t", "--subject", "s", "--severity", "CRITICAL",
                "--source", "test", "--message", "body", "--outcome", "success",
            ]
        )
    assert exc.value.code != 0


def test_log_only_path_carries_outcome(monkeypatch):
    rows = []
    monkeypatch.setattr(notify_module, "write_alert_fire", lambda **kwargs: rows.append(kwargs) or True)

    rc = notify_module.main(
        [
            "--type", "weekend_winner_refresh_alert", "--subject", "winner_refresh",
            "--severity", "INFO", "--source", "test", "--message", "done",
            "--log-only", "--delivered", "true", "--delivery-action", "immediate",
            "--outcome", "lifecycle_success",
        ]
    )

    assert rc == 0
    assert rows[0]["outcome"] == "lifecycle_success"
    assert rows[0]["payload"]["outcome"] == "lifecycle_success"


def test_log_only_default_outcome_is_actionable(monkeypatch):
    rows = []
    monkeypatch.setattr(notify_module, "write_alert_fire", lambda **kwargs: rows.append(kwargs) or True)

    rc = notify_module.main(
        [
            "--type", "t", "--subject", "s", "--severity", "CRITICAL",
            "--source", "test", "--message", "body",
            "--log-only", "--delivered", "false", "--delivery-action", "immediate",
        ]
    )

    assert rc == 0
    assert rows[0]["outcome"] == "actionable"


def test_log_only_supplied_envelope_gets_outcome_stamped(monkeypatch):
    rows = []
    monkeypatch.setattr(notify_module, "write_alert_fire", lambda **kwargs: rows.append(kwargs) or True)
    envelope_json = notify_module.serialize_alert_envelope(
        notify_module.build_alert_envelope(
            alert_type="overnight_follower_heartbeat_alert",
            subject_id="funded_followers",
            severity="CRITICAL",
            source="test",
        )
    )

    rc = notify_module.main(
        [
            "--type", "overnight_follower_heartbeat_alert", "--subject", "funded_followers",
            "--severity", "CRITICAL", "--source", "test", "--message", "cleared",
            "--log-only", "--delivered", "true", "--delivery-action", "immediate",
            "--outcome", "lifecycle_resolved", "--envelope", envelope_json,
        ]
    )

    assert rc == 0
    assert rows[0]["outcome"] == "lifecycle_resolved"
    assert rows[0]["payload"]["outcome"] == "lifecycle_resolved"


# --- issue #2104: RALPH_TELEGRAM_MODE delivery switch -------------------------


def _record(monkeypatch):
    rows, sent = [], []
    monkeypatch.setattr(notify_module, "write_alert_fire", lambda **kwargs: rows.append(kwargs) or True)
    monkeypatch.setattr(
        notify_module, "send_telegram", lambda message, **kwargs: sent.append(message) or True
    )
    return rows, sent


@pytest.mark.parametrize(
    "raw, expected",
    [
        (None, "off"),
        ("", "off"),
        ("   ", "off"),
        ("off", "off"),
        ("critical", "critical"),
        (" CRITICAL \n", "critical"),
        ("All", "all"),
        ("yes", "off"),
        ("1", "off"),
        ("crit", "off"),
    ],
)
def test_telegram_mode_parsing(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv("RALPH_TELEGRAM_MODE", raising=False)
    else:
        monkeypatch.setenv("RALPH_TELEGRAM_MODE", raw)
    assert notify_module.telegram_mode() == expected


def test_default_unset_mode_sends_nothing_but_audits(monkeypatch):
    monkeypatch.delenv("RALPH_TELEGRAM_MODE", raising=False)
    rows, sent = _record(monkeypatch)

    # Suppressed is success for the caller: no exception, truthy return.
    assert notify_module.notify("x", "s", "CRITICAL", "body", source="test") is True

    assert sent == []
    assert len(rows) == 1
    assert rows[0]["delivered"] is False
    assert rows[0]["delivery_action"] == notify_module.DeliveryAction.DROP.value
    assert rows[0]["payload"]["telegram_suppressed"] == "mode=off"


def test_garbage_mode_is_off(monkeypatch):
    monkeypatch.setenv("RALPH_TELEGRAM_MODE", "loud-please")
    rows, sent = _record(monkeypatch)

    assert notify_module.notify("x", "s", "CRITICAL", "body", source="test") is True
    assert sent == []
    assert rows[0]["delivered"] is False
    assert rows[0]["payload"]["telegram_suppressed"] == "mode=off"


def test_critical_mode_sends_only_critical(monkeypatch):
    monkeypatch.setenv("RALPH_TELEGRAM_MODE", "critical")
    rows, sent = _record(monkeypatch)

    assert notify_module.notify("crit", "s", "CRITICAL", "page me", source="test") is True
    assert notify_module.notify("warn", "s", "WARNING", "not me", source="test") is True
    assert notify_module.notify("info", "s", "info", "nor me", source="test") is True

    assert sent == ["page me"]
    assert [row["delivered"] for row in rows] == [True, False, False]
    assert [row["delivery_action"] for row in rows] == ["immediate", "drop", "drop"]
    assert "telegram_suppressed" not in rows[0]["payload"]
    assert rows[1]["payload"]["telegram_suppressed"] == "mode=critical"


def test_all_mode_sends_every_severity(monkeypatch):
    monkeypatch.setenv("RALPH_TELEGRAM_MODE", "ALL")
    rows, sent = _record(monkeypatch)

    assert notify_module.notify("warn", "s", "WARNING", "w", source="test") is True
    assert notify_module.notify("info", "s", "INFO", "i", source="test") is True
    assert sent == ["w", "i"]
    assert all(row["delivered"] is True for row in rows)
    assert all("telegram_suppressed" not in row["payload"] for row in rows)


def test_off_mode_cli_exit_is_success(monkeypatch):
    monkeypatch.delenv("RALPH_TELEGRAM_MODE", raising=False)
    rows, sent = _record(monkeypatch)

    rc = notify_module.main(
        ["--type", "t", "--subject", "s", "--severity", "WARNING", "--source", "test", "--message", "m"]
    )

    assert rc == 0
    assert sent == []
    assert rows[0]["delivered"] is False


def test_send_telegram_transport_refuses_when_off(monkeypatch):
    monkeypatch.delenv("RALPH_TELEGRAM_MODE", raising=False)
    opened = []
    monkeypatch.setattr(notify_module.urlrequest, "urlopen", lambda *a, **k: opened.append(a))

    assert notify_module.send_telegram("m") is False
    assert opened == []


def test_log_only_records_telegram_suppressed_reason(monkeypatch):
    rows = []
    monkeypatch.setattr(notify_module, "write_alert_fire", lambda **kwargs: rows.append(kwargs) or True)

    rc = notify_module.main(
        [
            "--type", "t", "--subject", "s", "--severity", "WARNING", "--source", "test",
            "--message", "m", "--log-only", "--delivered", "false", "--delivery-action", "drop",
            "--telegram-suppressed", "mode=off",
        ]
    )

    assert rc == 0
    assert rows[0]["delivery_action"] == "drop"
    assert rows[0]["payload"]["telegram_suppressed"] == "mode=off"


@pytest.mark.parametrize(
    "mode, severity, expected_action, suppressed",
    [
        ("off", "CRITICAL", "drop", "mode=off"),
        ("critical", "WARNING", "drop", "mode=critical"),
        ("critical", "CRITICAL", "immediate", None),
        ("all", "WARNING", "immediate", None),
    ],
)
def test_dedup_rejection_keeps_return_value_and_audits_drop_when_mode_suppresses(
    monkeypatch, mode, severity, expected_action, suppressed,
):
    """#2104 review: a dedup-rejected alert still returns False (pre-#2104, every
    mode), but the row says drop when the mode would have suppressed it anyway."""
    monkeypatch.setenv("RALPH_TELEGRAM_MODE", mode)
    rows, sent = _record(monkeypatch)
    monkeypatch.setattr(notify_module, "should_fire", lambda *args: False)

    assert notify_module.notify(
        "dup", "s", severity, "body", source="test", dedup_minutes=5,
    ) is False

    assert sent == []
    assert len(rows) == 1
    assert rows[0]["delivered"] is False
    assert rows[0]["delivery_action"] == expected_action
    assert rows[0]["payload"].get("telegram_suppressed") == suppressed
