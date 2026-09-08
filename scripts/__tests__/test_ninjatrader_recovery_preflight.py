from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(SCRIPTS.parent / "engine"))

import ninjatrader_recovery_preflight as preflight  # noqa: E402
from ninjatrader_recovery_preflight import _heartbeat_evidence, run_preflight  # noqa: E402

NOW = datetime(2026, 9, 8, 12, tzinfo=timezone.utc)


class Cursor:
    def __init__(self, rows):
        self.rows = rows

    def execute(self, sql):
        assert "FROM nt_tick_heartbeats" in sql
        assert "received_at >= NOW()" in sql

    def fetchall(self):
        return self.rows

    def close(self):
        pass


class Connection:
    def __init__(self, rows):
        self._cursor = Cursor(rows)

    def cursor(self):
        return self._cursor


class Broker:
    all_accounts_flat = True
    working_orders_clear = True

    def read(self):
        return self


def test_heartbeat_requires_exact_contract_and_fresh_received_clock():
    rows = [
        ("ES SEP26", NOW - timedelta(seconds=2), NOW - timedelta(seconds=1), "IBKR", "nt_marketdata"),
        ("ES", NOW - timedelta(seconds=1), NOW - timedelta(seconds=1), "IBKR", "nt_marketdata"),
        ("NQ 09-26", NOW - timedelta(seconds=90), NOW - timedelta(seconds=20), "IBKR", "nt_marketdata"),
    ]
    evidence = _heartbeat_evidence(Connection(rows), now=NOW, expected_contracts=("ES 09-26", "NQ 09-26"), max_age_seconds=60)
    assert evidence[0]["state"] == "fresh"
    assert evidence[1]["state"] == "stale"


def test_missing_contract_is_deferred_only_when_authoritative_calendar_is_closed(monkeypatch):
    monkeypatch.setattr(preflight, "_market_session_state", lambda now: "closed")
    evidence = _heartbeat_evidence(Connection([]), now=NOW,
                                   expected_contracts=("ZS 11-26",), max_age_seconds=60)
    assert evidence == ({"contract": "ZS 11-26", "state": "deferred", "session_state": "closed"},)
    result = run_preflight(addon={"assertions": {"process_loaded": "pass", "assembly_compiled": "pass"}},
                           broker_reader=Broker(), heartbeat_rows=evidence)
    assert result["assertions"]["exact_feed_heartbeat"] == "pass"
    assert not any(item["code"] == "heartbeat_unproven" for item in result["blockers"])


def test_missing_contract_remains_blocked_when_calendar_is_unknown(monkeypatch):
    monkeypatch.setattr(preflight, "_market_session_state", lambda now: "unknown")
    evidence = _heartbeat_evidence(Connection([]), now=NOW,
                                   expected_contracts=("ZS 11-26",), max_age_seconds=60)
    assert evidence[0]["state"] == "missing"
    result = run_preflight(addon={"assertions": {"process_loaded": "pass", "assembly_compiled": "pass"}},
                           broker_reader=Broker(), heartbeat_rows=evidence)
    assert any(item["code"] == "heartbeat_unproven" for item in result["blockers"])


def test_preflight_keeps_ui_unavailable_and_broker_unknown_as_blockers():
    result = run_preflight(
        addon={"assertions": {"process_loaded": "pass", "assembly_compiled": "pass"}},
        broker_reader=type("Unavailable", (), {"read": lambda self: (_ for _ in ()).throw(RuntimeError("broker down"))})(),
        heartbeat_rows=({"instrument": "ES 09-26", "state": "fresh"},),
    )
    assert result["verdict"] == "blocked"
    assert result["assertions"]["control_center_visible"] == "unknown"
    assert result["assertions"]["broker_state"] == "unknown"
    assert any(item["code"] == "broker_read_degraded" for item in result["blockers"])


def test_preflight_pass_requires_ui_contract_even_when_broker_and_feed_are_green():
    result = run_preflight(
        addon={"assertions": {"process_loaded": "pass", "assembly_compiled": "pass"}},
        broker_reader=Broker(),
        heartbeat_rows=({"instrument": "ES 09-26", "state": "fresh"},),
    )
    assert result["verdict"] == "blocked"
    assert any(item["code"] == "control_center_visible_unproven" for item in result["blockers"])


def test_malformed_probe_defaults_to_unknown():
    result = run_preflight(addon={"_error": "transport failed"}, broker_reader=Broker(), heartbeat_rows=())
    assert result["assertions"]["process_loaded"] == "unknown"
    assert result["assertions"]["addon_loaded"] == "unknown"
    assert result["assertions"]["exact_feed_heartbeat"] == "unknown"
