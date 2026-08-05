from __future__ import annotations

import importlib
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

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


def test_advisory_policy_does_not_suppress(monkeypatch):
    rows = []
    monkeypatch.setattr(notify_module, "write_alert_fire", lambda **kwargs: rows.append(kwargs))
    monkeypatch.setattr(notify_module, "send_telegram", lambda *args, **kwargs: True)

    assert notify_module.notify("info", "subject", "INFO", "body", source="test") is True
    assert rows[0]["delivery_action"] == "immediate"
    assert rows[0]["payload"]["policy_advice"]["action"] == "batch"


def test_message_text_is_unmodified(monkeypatch):
    messages = []
    monkeypatch.setattr(notify_module, "write_alert_fire", lambda **kwargs: None)
    monkeypatch.setattr(notify_module, "send_telegram", lambda message, **kwargs: messages.append(message) or True)
    message = "<b>Keep & preserve</b>\n100% — exactly"

    assert notify_module.notify("message", "subject", "CRITICAL", message, source="test") is True
    assert messages == [message]


def test_buzz_sink_respects_delivery_and_dry_run_boundaries(monkeypatch):
    buzz_calls = []
    monkeypatch.setattr(notify_module, "write_alert_fire", lambda **kwargs: None)
    monkeypatch.setattr(notify_module, "send_telegram", lambda *args, **kwargs: True)
    monkeypatch.setattr(
        notify_module,
        "_send_buzz_alert",
        lambda message, **kwargs: buzz_calls.append((message, kwargs)),
    )

    assert notify_module.notify("normal", "subject", "CRITICAL", "body", source="test") is True
    assert buzz_calls == [("body", {"source": "test", "severity": "CRITICAL", "subject": "subject"})]

    buzz_calls.clear()
    assert notify_module.notify("dry", "subject", "CRITICAL", "body", source="test", dry_run=True) is False
    assert buzz_calls == []

    monkeypatch.setattr(notify_module, "should_fire", lambda *args: False)
    assert notify_module.notify("dedup", "subject", "CRITICAL", "body", source="test", dedup_minutes=5) is False
    assert buzz_calls == []

    batch = SimpleNamespace(action=notify_module.DeliveryAction.BATCH, reason="durable log")
    assert notify_module.notify(
        "batch", "subject", "INFO", "body", source="test", enforce_policy=True, decision=batch
    ) is False
    assert buzz_calls == [("body", {"source": "test", "severity": "INFO", "subject": "subject"})]


def test_buzz_sink_failures_do_not_change_notify_return(monkeypatch):
    monkeypatch.setattr(notify_module, "write_alert_fire", lambda **kwargs: None)
    monkeypatch.setattr(notify_module, "send_telegram", lambda *args, **kwargs: True)

    # A real non-zero subprocess result is swallowed by the helper.
    monkeypatch.setattr(
        notify_module.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args[0], returncode=7),
    )
    assert notify_module.notify("nonzero", "subject", "CRITICAL", "body", source="test") is True

    # notify() also protects its historical return contract if the helper itself
    # is replaced by a runner that raises unexpectedly.
    monkeypatch.setattr(
        notify_module,
        "_send_buzz_alert",
        lambda *args, **kwargs: (_ for _ in ()).throw(OSError("missing sink")),
    )
    assert notify_module.notify("raises", "subject", "CRITICAL", "body", source="test") is True
