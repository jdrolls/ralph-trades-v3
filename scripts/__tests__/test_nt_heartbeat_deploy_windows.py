import hashlib
import json
import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "ninjatrader-console"))
import nt_heartbeat_deploy_windows as deploy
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
        self._fence = None

    def inspect_path(self, path):
        result = {"exists": path in self.files, "ancestors": self.ancestors.get(path, []), "mtime": self.mtimes.get(path, 1)}
        if path == DLL: result["compile_errors"] = self.errors
        if path.startswith("%LOCALAPPDATA%"):
            result["json"] = getattr(self, "receipt", None)
        return result
    def read_bytes(self, path): return self.files[path]
    def atomic_replace(self, source, target, *, expected_sha):
        data = self.files[source]
        if hashlib.sha256(data).hexdigest() != expected_sha: raise DeployError("source pin mismatch")
        if self._fence: self._fence()
        self.files[target] = data
    def copy_file(self, source, target):
        if self._fence: self._fence()
        self.files[target] = self.files[source]
    def read_user_env(self, name): return self.env.get(name)
    def set_user_env(self, name, value):
        if self._fence: self._fence()
        self.env[name] = value
    def write_receipt(self, path, receipt): self.receipt = dict(receipt)
    def processes(self): return list(self.proc)
    def identity(self): return {"machine_hostname": "NINJATRADER-JDR", "user_sid": "S-1-5-21"}
    def assert_profile(self): return None
    def launch(self, executable, *, user_sid, session, final_authorize):
        final_authorize()
        self.actions.append(("launch", executable, user_sid, session))
    def now(self): return self.t
    def sleep(self, seconds): self.t += seconds
    def input_hashes(self): return {"fills_sha": "b" * 64, "all_custom_sha": "c" * 64}
    def runtime_receipt(self, pid): return getattr(self, "runtime", None)
    def bind_effect_fence(self, callback): self._fence = callback


class UI:
    def __init__(self): self.calls = []
    def action(self, callback): self.calls.append("action"); return callback()
    def prepare_actions(self): return ["open_new", "open_editor", "compile"]
    def ui_action(self, name): self.calls.append(name); return True
    def ui_close_owned_window(self): self.calls.append("close"); return True
    def assert_compile_clean(self):
        self.calls.append("compile-clean")
        if getattr(self, "compile_errors", False): raise DeployError("compile errors")
        return True


def scope(p):
    return {"host": "nt-windows", "machine_hostname": "NINJATRADER-JDR", "user_sid": "S-1-5-21",
            "pid": 44, "session": "2", "start_ticks": 4, "merged_ref": "main",
            "artifact_sha": hashlib.sha256(SOURCE_NEW).hexdigest(), "version": "v-test",
            "old_source_sha": hashlib.sha256(SOURCE_OLD).hexdigest(), "fills_sha": "b" * 64,
            "all_custom_sha": "c" * 64, "request_uuid": "12345678-1234-5678-1234-567812345678"}


def ready(p):
    b = Backend(p, timeout=1); b.bind_effect_fence(lambda: None); b.ui = UI(); s = scope(p); b.preflight(s); return b, s


def test_scope_is_exact_and_hashes_are_pinned():
    p = Probe(); b = Backend(p)
    with pytest.raises(DeployError): b.preflight({**scope(p), "extra": 1})
    with pytest.raises(DeployError): b.preflight({**scope(p), "artifact_sha": "0" * 64})


def test_native_profile_requires_exact_admin_documents(monkeypatch):
    native = deploy.NativeWindowsProbe.__new__(deploy.NativeWindowsProbe)
    monkeypatch.setattr(deploy.NativeWindowsProbe, "_personal_folder", staticmethod(lambda: r"C:\Users\Administrator\Documents"))
    native.assert_profile()
    monkeypatch.setattr(deploy.NativeWindowsProbe, "_personal_folder", staticmethod(lambda: r"C:\Users\Other\Documents"))
    with pytest.raises(DeployError, match="approved Administrator"):
        native.assert_profile()
    monkeypatch.setattr(deploy.NativeWindowsProbe, "_personal_folder", staticmethod(lambda: r"D:\Redirected\Documents"))
    with pytest.raises(DeployError, match="approved Administrator"):
        native.assert_profile()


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
    p = Probe(); b, s = ready(p); b.replace_source(s); ui = UI(); b.ui = ui
    p.mtimes[DLL] = 2
    # A probe simulates the compiler result only after the F5 callback.
    old = ui.ui_action
    def compile_action(name):
        result = old(name)
        if name == "compile": p.files[DLL] = (s["version"] + " HEARTBEAT_TICK_SKIPPED reason=batch_in_flight counters_preserved=true HEARTBEAT_POSTED RALPH_NT_WEBHOOK_TOKEN heartbeat-config-").encode("utf-16") ; p.mtimes[DLL] = 3
        return result
    ui.ui_action = compile_action
    out = b.compile(s, ui); assert out["dll_sha256"]
    assert ui.calls.count("action") == 3
    assert "compile" in ui.calls
    ui.compile_errors = True
    p.mtimes[DLL] = 4
    with pytest.raises(DeployError): b.compile(s, ui)


def test_close_timeout_never_kills_and_verify_rejects_stale_process_or_receipt():
    p = Probe(); b, s = ready(p); ui = UI(); p.proc = [{"pid": 44, "start_ticks": 4}]
    with pytest.raises(DeployError): b.close(s, ui)
    p.proc = [{"pid": 44, "start_ticks": 4, "session": "2", "user_sid": s["user_sid"]}]
    b.replace_source(s); p.mtimes[DLL] = 2; p.files[DLL] = (s["version"] + " RalphTickHeartbeatExporter HEARTBEAT_TICK heartbeat-config-").encode("utf-16")
    p.proc = [{"name": "NinjaTrader", "pid": 99, "start_ticks": 3, "user_sid": s["user_sid"], "session": s["session"]}]
    with pytest.raises(DeployError): b.verify(s)


def test_launch_uses_fixed_exe():
    p = Probe(); b, s = ready(p); b.replace_source(s); ui = UI(); b.ui = ui
    ui.ui_action = lambda name: (p.files.__setitem__(DLL, (s["version"] + " HEARTBEAT_TICK_SKIPPED reason=batch_in_flight counters_preserved=true HEARTBEAT_POSTED RALPH_NT_WEBHOOK_TOKEN heartbeat-config-").encode("utf-16")), p.mtimes.__setitem__(DLL, 3), True)[-1] if name == "compile" else True
    b.compile(s, ui)
    p.proc = []
    b._closed = True
    b.launch(s, final_authorize=lambda: None)
    assert p.actions == [("launch", EXE, s["user_sid"], s["session"])]


def test_native_launch_passes_fresh_user_token_and_rejects_missing(monkeypatch):
    native = deploy.NativeWindowsProbe.__new__(deploy.NativeWindowsProbe)
    native.read_user_env = lambda name: "b" * 64
    native.identity = lambda: {"user_sid": "S-1-5-21"}
    native.processes = lambda: []
    native.inspect_path = lambda path: {"exists": True, "ancestors": []}
    monkeypatch.setattr(deploy.NativeWindowsProbe, "_session_id", staticmethod(lambda pid: 2))
    captured = {}
    monkeypatch.setattr(deploy.subprocess, "Popen", lambda args, **kwargs: captured.update(args=args, kwargs=kwargs))
    monkeypatch.setenv("RALPH_NT_WEBHOOK_TOKEN", "a" * 64)
    monkeypatch.setenv("ralph_nt_webhook_token", "c" * 64)
    monkeypatch.setenv("CROSSTRADE_SECRET_KEY", "other-private-key")
    native.launch(EXE, user_sid="S-1-5-21", session="2", final_authorize=lambda: None)
    assert captured["kwargs"]["env"]["RALPH_NT_WEBHOOK_TOKEN"] == "b" * 64
    assert "ralph_nt_webhook_token" not in captured["kwargs"]["env"]
    assert "CROSSTRADE_SECRET_KEY" not in captured["kwargs"]["env"]
    native.read_user_env = lambda name: None
    with pytest.raises(DeployError): native.launch(EXE, user_sid="S-1-5-21", session="2", final_authorize=lambda: None)


def test_native_launch_final_authorization_runs_before_popen(monkeypatch):
    native = deploy.NativeWindowsProbe.__new__(deploy.NativeWindowsProbe)
    native.read_user_env = lambda name: "b" * 64
    native.identity = lambda: {"user_sid": "S-1-5-21"}
    native.processes = lambda: []
    native.inspect_path = lambda path: {"exists": True, "ancestors": []}
    monkeypatch.setattr(deploy.NativeWindowsProbe, "_session_id", staticmethod(lambda pid: 2))
    called = []
    monkeypatch.setattr(deploy.subprocess, "Popen", lambda *args, **kwargs: called.append(True))
    def refuse(): raise DeployError("authority expired")
    with pytest.raises(DeployError, match="authority expired"):
        native.launch(EXE, user_sid="S-1-5-21", session="2", final_authorize=refuse)
    assert called == []


def test_existing_editor_blocks_compile_until_clean_fresh_sequence(monkeypatch):
    class ExistingEditor:
        def window_text(self): return "NinjaScript Editor"
    class Desktop:
        def __init__(self, **kwargs): pass
        def windows(self, **kwargs): return [ExistingEditor()]
    monkeypatch.setitem(sys.modules, "pywinauto", types.SimpleNamespace(Desktop=Desktop))
    with pytest.raises(DeployError, match="existing NinjaScript Editor"):
        deploy.NativeNinjaTraderSession(44, "2").prepare_actions()


def test_native_ui_uses_direct_automation_patterns():
    class Pattern:
        def __init__(self): self.calls = []
        def Expand(self): self.calls.append("expand")
        def Invoke(self): self.calls.append("invoke")
    class Info:
        control_type = "MenuItem"
        automation_id = "NTWindowButtonClose"
        handle = 1
    class Node:
        def __init__(self, title, pattern, kind="MenuItem"):
            self.title, self.iface_invoke, self.iface_expand_collapse = title, pattern, pattern
            self.element_info = Info(); self.element_info.control_type = kind
        def window_text(self): return self.title
        def is_visible(self): return True
        def is_enabled(self): return True
    class Root:
        def __init__(self, nodes): self.nodes = nodes
        def descendants(self, control_type=None): return [n for n in self.nodes if control_type is None or n.element_info.control_type == control_type]
    expand, invoke = Pattern(), Pattern()
    root = Root([Node("New", expand)])
    ui = deploy.NativeNinjaTraderSession(44, "2"); ui.bind_effect_fence(lambda: None)
    ui._expand_unique(root, "New", "MenuItem")
    ui._invoke_unique(Root([Node("NinjaScript Editor", invoke)]), "NinjaScript Editor", "MenuItem")
    assert expand.calls == ["expand"] and invoke.calls == ["invoke"]
    close = Pattern()
    session = deploy.NativeNinjaTraderSession(44, "2")
    session.bind_effect_fence(lambda: None)
    session._control_center = lambda: Root([Node("Close", close, "Button")])
    assert session.ui_close_owned_window() is True
    assert close.calls == ["invoke"]
    session._control_center = lambda: Root([Node("Close", None, "Button")])
    with pytest.raises(DeployError, match="InvokePattern"):
        session.ui_close_owned_window()
    class NoPattern(Node):
        def __init__(self):
            super().__init__("New", None)
    with pytest.raises(DeployError, match="ExpandCollapsePattern"):
        ui._expand_unique(Root([NoPattern()]), "New", "MenuItem")


def test_verify_rejects_foreign_ninjatrader_process():
    p = Probe(); b, s = ready(p); b.replace_source(s)
    p.files[DLL] = (s["version"] + " HEARTBEAT_TICK_SKIPPED reason=batch_in_flight counters_preserved=true HEARTBEAT_POSTED RALPH_NT_WEBHOOK_TOKEN heartbeat-config-").encode("utf-16")
    p.mtimes[DLL] = 2; b._dll_sha = hashlib.sha256(p.files[DLL]).hexdigest(); b._launched = True
    ticks = 621355968000000000 + 20 * 10_000_000
    p.proc = [{"name": "NinjaTrader.exe", "pid": 99, "start_ticks": ticks, "user_sid": s["user_sid"], "session": s["session"]},
              {"name": "NinjaTrader.exe", "pid": 100, "start_ticks": ticks, "user_sid": "S-1-foreign", "session": s["session"]}]
    p.runtime = {"addonVersion": s["version"], "ntPid": 99, "ntStartUnixSeconds": 20, "configured": True}
    with pytest.raises(DeployError): b.verify(s)


def test_verify_accepts_actual_four_field_runtime_receipt():
    p = Probe(); b, s = ready(p); b.replace_source(s); ui = UI()
    p.mtimes[DLL] = 2
    p.files[DLL] = (s["version"] + " HEARTBEAT_TICK_SKIPPED reason=batch_in_flight counters_preserved=true HEARTBEAT_POSTED RALPH_NT_WEBHOOK_TOKEN heartbeat-config-").encode("utf-16")
    b._dll_sha = hashlib.sha256(p.files[DLL]).hexdigest()
    b._launched = True
    ticks = 621355968000000000 + 20 * 10_000_000
    p.proc = [{"name": "NinjaTrader.exe", "pid": 99, "start_ticks": ticks, "user_sid": s["user_sid"], "session": s["session"]}]
    p.runtime = {"addonVersion": s["version"], "ntPid": 99, "ntStartUnixSeconds": 20, "configured": True}
    assert b.verify(s)["verified"] is True
    for key, value in (("ntPid", 98), ("ntStartUnixSeconds", 19), ("addonVersion", "old"), ("configured", 1)):
        p.runtime[key] = value
        with pytest.raises(DeployError): b.verify(s)
        p.runtime[key] = {"ntPid": 99, "ntStartUnixSeconds": 20, "addonVersion": s["version"], "configured": True}[key]


def test_native_atomic_replace_rechecks_bytes_before_any_target_write(tmp_path):
    native = deploy.NativeWindowsProbe.__new__(deploy.NativeWindowsProbe)
    native.bind_effect_fence(lambda: None)
    native.assert_protected_root = lambda path: None
    source, target = tmp_path / "stage", tmp_path / "active"
    source.write_bytes(b"changed-after-preflight"); target.write_bytes(b"old")
    with pytest.raises(DeployError):
        native.atomic_replace(str(source), str(target), expected_sha=hashlib.sha256(b"reviewed").hexdigest())
    assert target.read_bytes() == b"old"
    native.atomic_replace(str(source), str(target), expected_sha=hashlib.sha256(source.read_bytes()).hexdigest())
    assert source.read_bytes() == target.read_bytes() == b"changed-after-preflight"


def test_native_effect_fence_refusal_happens_after_read_before_write(tmp_path):
    native = deploy.NativeWindowsProbe.__new__(deploy.NativeWindowsProbe)
    native.assert_protected_root = lambda path: None
    source, target = tmp_path / "stage", tmp_path / "active"
    source.write_bytes(b"reviewed"); target.write_bytes(b"old")
    native.bind_effect_fence(lambda: (_ for _ in ()).throw(DeployError("lease takeover")))
    with pytest.raises(DeployError, match="lease takeover"):
        native.atomic_replace(str(source), str(target), expected_sha=hashlib.sha256(b"reviewed").hexdigest())
    assert target.read_bytes() == b"old"


def test_protected_directory_requires_inheritable_restricted_acl():
    trusted = [(0, 3, 0x1F01FF, "S-1-5-18"), (0, 3, 0x1F01FF, "S-1-5-21")]
    deploy._validate_storage_acl("S-1-5-21", trusted, "S-1-5-21", directory=True)
    for entries in ([ (0, 0, 0x1F01FF, "S-1-5-21") ],
                    [ (0, 3, 0x1F01FF, "S-1-1-0") ],
                    [ (0, 7, 0x1F01FF, "S-1-5-21") ],
                    [ (0, 3, 0x120089, "S-1-5-21") ]):
        with pytest.raises(DeployError):
            deploy._validate_storage_acl("S-1-5-21", entries, "S-1-5-21", directory=True)
