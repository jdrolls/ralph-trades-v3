from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "ninjatrader-console"))
import run_nt_heartbeat_maintenance as entry


def test_config_requires_explicit_enable_and_exact_fields(tmp_path, monkeypatch):
    config = tmp_path / "config.json"
    monkeypatch.setattr(entry, "CONFIG_PATH", config)
    config.write_text(json.dumps({"enabled": True, "kill_switch_active": False}), encoding="utf-8")
    assert entry._load_config() == {"enabled": True, "kill_switch_active": False}
    config.write_text(json.dumps({"enabled": False, "kill_switch_active": False}), encoding="utf-8")
    with pytest.raises(entry.PolicyError):
        entry._load_config()
    config.write_text(json.dumps({"enabled": True, "kill_switch_active": False, "extra": 1}), encoding="utf-8")
    with pytest.raises(entry.PolicyError):
        entry._load_config()


def test_missing_owner_key_is_refused_without_generation(tmp_path, monkeypatch):
    key = tmp_path / "owner-hmac.key"
    monkeypatch.setattr(entry, "OWNER_KEY_PATH", key)
    with pytest.raises(entry.PolicyError):
        entry._load_owner_key()
    assert not key.exists()
    key.write_bytes(b"too-short")
    with pytest.raises(entry.PolicyError):
        entry._load_owner_key()


def test_execute_kill_switch_refuses_before_runtime(monkeypatch):
    monkeypatch.setattr(entry, "_load_config", lambda: {"enabled": True, "kill_switch_active": True})
    monkeypatch.setattr(entry, "_runtime", lambda _config: (_ for _ in ()).throw(AssertionError("runtime touched")))
    with pytest.raises(entry.PolicyError):
        entry.run("execute")


def test_preflight_is_refused_off_windows_after_owner_file_validation(monkeypatch):
    monkeypatch.setattr(entry, "_assert_fixed_roots", lambda: None)
    monkeypatch.setattr(entry, "_load_config", lambda: {"enabled": True, "kill_switch_active": True})
    monkeypatch.setattr(entry, "_load_owner_key", lambda: b"k" * 32)
    monkeypatch.setattr(entry, "_load_request", lambda: {})
    monkeypatch.setattr(entry, "validate_grant", lambda request, secret: {})
    assert entry.main(["preflight"]) == 2


def test_cli_has_only_explicit_readonly_or_execute_commands():
    with pytest.raises(SystemExit):
        entry.main(["shell", "anything"])
