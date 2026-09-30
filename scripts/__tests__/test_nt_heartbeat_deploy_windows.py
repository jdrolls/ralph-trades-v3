import hashlib
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "ninjatrader-console"))
from nt_heartbeat_deploy_windows import (ACTIVE, BACKUP, DLL, EXE, STAGED,
                                         Backend, DeployError, Scope)


SOURCE_OLD = b'private const string AUTH_TOKEN = "' + b"a" * 64 + b'";\nprivate const string ADDON_VERSION = "old";'
SOURCE_NEW = b'private const string AUTH_TOKEN_ENV = "RALPH_NT_WEBHOOK_TOKEN";\nprivate const string ADDON_VERSION = "v-test";\nRalphTickHeartbeatExporter HEARTBEAT_TICK heartbeat-config-;'


class Probe:
    def __init__(self):
        self.files = {STAGED: SOURCE_NEW, ACTIVE: SOURCE_OLD, DLL: b"old dll"}
        self.mtimes = {DLL: 1}
        self.env = {}
        self.proc = []
        self.actions = []
        self.ancestors = {}
        self.errors = []
        self.t = 10
        self.proc = [{"pid": 44, "start_ticks": 4, "session": "2", "user_sid": "S-1-5-21"}]

    def inspect_path(self, path):
        result = {"exists": path in self.files, "ancestors": self.ancestors.get(path, []), "mtime": self.mtimes.get(path, 1)}
        if path == DLL: result["compile_errors"] = self.errors
        if path.startswith("%LOCALAPPDATA%"):
            result["json"] = getattr(self, "receipt", None)
        return result
    def read_bytes(self, path): return self.files[path]
    def atomic_replace(self, source, target): self.files[target] = self.files[source]
    def copy_file(self, source, target): self.files[target] = self.files[source]
    def read_user_env(self, name): return self.env.get(name)
    def set_user_env(self, name, value): self.env[name] = value
    def write_receipt(self, path, receipt): self.receipt = dict(receipt)
    def processes(self): return list(self.proc)
    def launch(self, executable, *, user_sid, session): self.actions.append(("launch", executable, user_sid, session))
    def now(self): return self.t
    def sleep(self, seconds): self.t += seconds
    def input_hashes(self): return {"fills_sha": "b" * 64, "all_custom_sha": "c" * 64}
    def runtime_receipt(self, pid): return getattr(self, "runtime", None)


class UI:
    def __init__(self): self.calls = []
    def action(self, callback): self.calls.append("action"); return callback()
    def ui_action(self, name): self.calls.append(name); return True
    def ui_close_owned_window(self): self.calls.append("close"); return True


def scope(p):
    return {"host": "nt-windows", "machine_hostname": "NINJATRADER-JDR", "user_sid": "S-1-5-21",
            "pid": 44, "session": "2", "start_ticks": 4, "merged_ref": "main",
            "artifact_sha": hashlib.sha256(SOURCE_NEW).hexdigest(), "version": "v-test",
            "old_source_sha": hashlib.sha256(SOURCE_OLD).hexdigest(), "fills_sha": "b" * 64,
            "all_custom_sha": "c" * 64, "request_uuid": "12345678-1234-5678-1234-567812345678"}


def ready(p):
    b = Backend(p, timeout=1); s = scope(p); b.preflight(s); return b, s


def test_scope_is_exact_and_hashes_are_pinned():
    p = Probe(); b = Backend(p)
    with pytest.raises(DeployError): b.preflight({**scope(p), "extra": 1})
    with pytest.raises(DeployError): b.preflight({**scope(p), "artifact_sha": "0" * 64})


def test_backup_and_auth_migration_do_not_return_secret():
    p = Probe(); b, s = ready(p)
    receipt = b.backup(s); assert receipt["sha256"] == s["old_source_sha"] and "a" * 64 not in repr(receipt)
    migrated = b.migrate_auth(s); assert migrated["configured"] is True and "a" * 64 not in repr(migrated)
    assert p.env["RALPH_NT_WEBHOOK_TOKEN"] == "a" * 64
    p.env["RALPH_NT_WEBHOOK_TOKEN"] = "f" * 64
    with pytest.raises(DeployError): b.migrate_auth(s)


def test_reparse_ancestor_and_source_takeover_abort():
    p = Probe(); p.ancestors[STAGED] = [{"reparse": True}]
    with pytest.raises(DeployError): Backend(p).preflight(scope(p))
    p = Probe(); b, s = ready(p); p.files[STAGED] = b"changed"
    with pytest.raises(DeployError): b.replace_source(s)


def test_compile_requires_one_action_each_and_detects_failure():
    p = Probe(); b, s = ready(p); b.replace_source(s); ui = UI()
    p.mtimes[DLL] = 2
    # A probe simulates the compiler result only after the F5 callback.
    old = ui.ui_action
    def compile_action(name):
        result = old(name)
        if name == "compile_f5": p.files[DLL] = (s["version"] + " RalphTickHeartbeatExporter HEARTBEAT_TICK HEARTBEAT_POSTED RALPH_NT_WEBHOOK_TOKEN").encode("utf-16") ; p.mtimes[DLL] = 3
        return result
    ui.ui_action = compile_action
    out = b.compile(s, ui); assert out["dll_sha256"]
    assert ui.calls.count("action") == 4
    p.errors = ["CS1002"]
    with pytest.raises(DeployError): b.compile(s, ui)


def test_close_timeout_never_kills_and_verify_rejects_stale_process_or_receipt():
    p = Probe(); b, s = ready(p); ui = UI(); p.proc = [{"pid": 44, "start_ticks": 4}]
    with pytest.raises(DeployError): b.close(s, ui)
    p.proc = [{"pid": 44, "start_ticks": 4, "session": "2", "user_sid": s["user_sid"]}]
    b.replace_source(s); p.mtimes[DLL] = 2; p.files[DLL] = (s["version"] + " RalphTickHeartbeatExporter HEARTBEAT_TICK heartbeat-config-").encode("utf-16")
    p.proc = [{"name": "NinjaTrader", "pid": 99, "start_ticks": 3, "user_sid": s["user_sid"], "session": s["session"]}]
    with pytest.raises(DeployError): b.verify(s)


def test_launch_uses_fixed_exe():
    p = Probe(); b, s = ready(p); b.launch(s)
    assert p.actions == [("launch", EXE, s["user_sid"], s["session"])]


def test_verify_accepts_actual_four_field_runtime_receipt():
    p = Probe(); b, s = ready(p); b.replace_source(s)
    p.mtimes[DLL] = 2
    p.files[DLL] = (s["version"] + " RalphTickHeartbeatExporter HEARTBEAT_TICK HEARTBEAT_POSTED RALPH_NT_WEBHOOK_TOKEN").encode("utf-16")
    b._dll_sha = hashlib.sha256(p.files[DLL]).hexdigest()
    ticks = 621355968000000000 + 20 * 10_000_000
    p.proc = [{"name": "NinjaTrader.exe", "pid": 99, "start_ticks": ticks, "user_sid": s["user_sid"], "session": s["session"]}]
    p.runtime = {"addonVersion": s["version"], "ntPid": 99, "ntStartUnixSeconds": 20, "configured": True}
    assert b.verify(s)["verified"] is True
    for key, value in (("ntPid", 98), ("ntStartUnixSeconds", 19), ("addonVersion", "old"), ("configured", 1)):
        p.runtime[key] = value
        with pytest.raises(DeployError): b.verify(s)
        p.runtime[key] = {"ntPid": 99, "ntStartUnixSeconds": 20, "addonVersion": s["version"], "configured": True}[key]
