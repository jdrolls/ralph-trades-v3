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


def test_execution_rereads_kill_config_at_every_fence(monkeypatch):
    from types import SimpleNamespace
    calls = [0]
    def config():
        calls[0] += 1
        return {"enabled": True, "kill_switch_active": calls[0] >= 3}
    monkeypatch.setattr(entry, "_load_config", config)
    backend = SimpleNamespace(p=SimpleNamespace(assert_protected_root=lambda path: None))
    monkeypatch.setattr(entry, "_runtime", lambda config: (object(), b"k" * 32, backend, None, None, None, config))
    monkeypatch.setattr(entry, "_validate_code_manifest", lambda grant: None)
    observed = []
    def execute(grant, **kwargs):
        observed.extend([kwargs["kill_switch"](), kwargs["kill_switch"]()])
        return {"result": "test"}
    monkeypatch.setattr(entry, "execute_maintenance", execute)
    entry.run("execute")
    assert observed == [False, True]


def test_lease_free_check_never_clears_human_or_rdp_latch():
    class Probe:
        def human_input_fresh(self):
            raise AssertionError("fresh-input probe must not run for a latched lease")

    class Lease:
        probe = Probe()
        def _read(self):
            return {"state": "HUMAN_OWNED", "rdp_latched": True}

    with pytest.raises(entry.PolicyError, match="lease is not free"):
        entry._assert_lease_free(Lease())


def test_manifest_fixed_set_digest_and_release_binding(tmp_path, monkeypatch):
    import hashlib
    from types import SimpleNamespace
    monkeypatch.setattr(entry, "CODE_ROOT", tmp_path)
    manifest_path = tmp_path / "manifest.json"
    monkeypatch.setattr(entry, "CODE_MANIFEST_PATH", manifest_path)
    files = {}
    for relative in entry.CODE_FILES:
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"reviewed-code")
        files[relative] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps({"ref": "a" * 40, "files": files}))
    entry._validate_code_manifest(SimpleNamespace(ref="a" * 40))
    with pytest.raises(entry.PolicyError): entry._validate_code_manifest(SimpleNamespace(ref="b" * 40))
    (tmp_path / entry.CODE_FILES[0]).write_bytes(b"changed-code")
    with pytest.raises(entry.PolicyError): entry._validate_code_manifest(SimpleNamespace(ref="a" * 40))


def test_manifest_rejects_unlisted_python_shadow(tmp_path, monkeypatch):
    import hashlib
    from types import SimpleNamespace
    monkeypatch.setattr(entry, "BUNDLE_ROOT", tmp_path)
    monkeypatch.setattr(entry, "CODE_ROOT", tmp_path)
    manifest_path = tmp_path / "manifest.json"
    monkeypatch.setattr(entry, "CODE_MANIFEST_PATH", manifest_path)
    files = {}
    for relative in entry.CODE_FILES:
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"reviewed-code")
        files[relative] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps({"ref": "a" * 40, "files": files}))
    (tmp_path / "scripts" / "ninjatrader-console" / "nt_heartbeat_maintenance.pyc").write_bytes(b"planted")
    with pytest.raises(entry.PolicyError, match="unexpected executable code"):
        entry._validate_code_manifest(SimpleNamespace(ref="a" * 40))


def test_unknown_error_is_sanitized_without_trace_or_secret(monkeypatch, capsys):
    monkeypatch.setattr(entry, "run", lambda command: (_ for _ in ()).throw(RuntimeError("private-token-do-not-print")))
    assert entry.main(["execute"]) == 2
    output = capsys.readouterr()
    assert output.err == "ERROR: HEARTBEAT_MAINTENANCE_REFUSED\n"
    assert "private-token" not in output.out + output.err
