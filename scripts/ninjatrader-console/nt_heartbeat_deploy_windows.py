"""Scoped, attended deployment backend for the NinjaTrader tick heartbeat.

This module intentionally contains no shell, SSH, taskkill, or production
client.  A Windows adapter is supplied by the caller.  Every filesystem,
environment, process, and UI mutation goes through that adapter (and every UI
mutation is additionally guarded by ``ComputerUseSession.action``).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, Callable, Mapping, Protocol

HEX = re.compile(r"^[0-9a-fA-F]{64}$")
TOKEN = re.compile(r"^[0-9a-fA-F]{64}$")
AUTH = re.compile(r'private\s+const\s+string\s+AUTH_TOKEN\s*=\s*"([0-9a-fA-F]{64})"')
VERSION = re.compile(r'ADDON_VERSION\s*=\s*"([^"]+)"')

ACTIVE = r"C:\Users\Administrator\Documents\NinjaTrader 8\bin\Custom\AddOns\RalphTickHeartbeatExporter.cs"
STAGED = r"C:\ralph-deploy\RalphTickHeartbeatExporter.cs"
DLL = r"C:\Users\Administrator\Documents\NinjaTrader 8\bin\Custom\NinjaTrader.Custom.dll"
BACKUP = r"C:\ProgramData\Ralph\heartbeat-deploy\backups"
EXE = r"C:\Program Files\NinjaTrader 8\bin\NinjaTrader.exe"
REQUIRED_MARKERS = ("RalphTickHeartbeatExporter", "HEARTBEAT_TICK", "HEARTBEAT_POSTED", "RALPH_NT_WEBHOOK_TOKEN")


class DeployError(RuntimeError):
    pass


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _path(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value or "\x00" in value:
        raise DeployError(f"invalid {name}")
    return value


@dataclass(frozen=True)
class Scope:
    host: str
    machine_hostname: str
    user_sid: str
    pid: int
    session: str
    start_ticks: int
    merged_ref: str
    artifact_sha: str
    version: str
    old_source_sha: str
    fills_sha: str
    all_custom_sha: str
    request_uuid: str

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "Scope":
        if not isinstance(value, Mapping):
            raise DeployError("scope must be a mapping")
        required = {"host", "machine_hostname", "user_sid", "pid", "session", "start_ticks",
                    "merged_ref", "artifact_sha", "version", "old_source_sha", "fills_sha",
                    "all_custom_sha", "request_uuid"}
        if set(value) != required:
            raise DeployError("scope fields must be exact")
        if value["host"] != "nt-windows" or not isinstance(value["pid"], int) or value["pid"] <= 0:
            raise DeployError("invalid host or pid scope")
        if not isinstance(value["start_ticks"], int) or value["start_ticks"] < 0:
            raise DeployError("invalid process start ticks")
        for key in ("artifact_sha", "old_source_sha", "fills_sha", "all_custom_sha"):
            if not isinstance(value[key], str) or not HEX.fullmatch(value[key]):
                raise DeployError(f"invalid {key}")
        for key in ("machine_hostname", "user_sid", "session", "merged_ref", "version", "request_uuid"):
            _path(value[key], key)
        try:
            uuid.UUID(value["request_uuid"])
        except (ValueError, AttributeError, TypeError) as exc:
            raise DeployError("request_uuid must be UUID") from exc
        return cls(**dict(value))


class WindowsProbe(Protocol):
    """Narrow Windows effects used by the backend; implementations are reviewed separately."""
    def inspect_path(self, path: str) -> Mapping[str, Any]: ...
    def read_bytes(self, path: str) -> bytes: ...
    def atomic_replace(self, source: str, target: str) -> None: ...
    def copy_file(self, source: str, target: str) -> None: ...
    def read_user_env(self, name: str) -> str | None: ...
    def set_user_env(self, name: str, value: str) -> None: ...
    def write_receipt(self, path: str, receipt: Mapping[str, Any]) -> None: ...
    def processes(self) -> list[Mapping[str, Any]]: ...
    def launch(self, executable: str, *, user_sid: str, session: str) -> None: ...
    def now(self) -> float: ...
    def sleep(self, seconds: float) -> None: ...
    def runtime_receipt(self, pid: int) -> Mapping[str, Any] | None: ...


class NativeWindowsProbe:
    """Concrete Windows adapter; no shell or process termination capability."""
    def __init__(self):
        if os.name != "nt":
            raise DeployError("native Windows probe unavailable on this host")
        try:
            import psutil  # type: ignore
            self._psutil = psutil
        except ImportError as exc:
            raise DeployError("psutil is required for scoped process identity") from exc

    def inspect_path(self, path: str) -> Mapping[str, Any]:
        p = Path(path)
        ancestors = []
        cur = p
        while True:
            try:
                st = cur.lstat()
                attrs = getattr(st, "st_file_attributes", 0)
                ancestors.append({"path": str(cur), "reparse": bool(attrs & 0x400), "symlink": cur.is_symlink()})
            except FileNotFoundError:
                pass
            parent = cur.parent
            if parent == cur: break
            cur = parent
        result: dict[str, Any] = {"exists": p.exists(), "ancestors": ancestors}
        if p.exists(): result["mtime"] = p.stat().st_mtime
        return result
    def read_bytes(self, path: str) -> bytes: return Path(path).read_bytes()
    def atomic_replace(self, source: str, target: str) -> None: os.replace(source, target)
    def copy_file(self, source: str, target: str) -> None:
        dst = Path(target)
        if dst.exists(): raise DeployError("backup already exists")
        with open(source, "rb") as src, open(dst, "xb") as out: shutil.copyfileobj(src, out)
    def read_user_env(self, name: str) -> str | None:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_READ) as key:
            try: return winreg.QueryValueEx(key, name)[0]
            except FileNotFoundError: return None
    def set_user_env(self, name: str, value: str) -> None:
        import winreg
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)
    def write_receipt(self, path: str, receipt: Mapping[str, Any]) -> None: raise DeployError("receipts are read-only")
    def runtime_receipt(self, pid: int) -> Mapping[str, Any] | None:
        base = os.environ.get("LOCALAPPDATA")
        if not base: raise DeployError("LOCALAPPDATA unavailable")
        path = Path(base) / "Ralph" / "TickHeartbeat" / f"heartbeat-config-{pid}.json"
        _safe_tree(self, str(path))
        try: return json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError: return None
        except (OSError, ValueError) as exc: raise DeployError("runtime receipt unreadable") from exc
    def identity(self) -> Mapping[str, Any]:
        import ctypes
        import ctypes.wintypes
        import socket
        name = socket.gethostname()
        adv, kernel = ctypes.windll.advapi32, ctypes.windll.kernel32
        token = ctypes.wintypes.HANDLE()
        if not adv.OpenProcessToken(kernel.GetCurrentProcess(), 8, ctypes.byref(token)): raise DeployError("user token unavailable")
        size = ctypes.wintypes.DWORD()
        adv.GetTokenInformation(token, 1, None, 0, ctypes.byref(size))
        buf = ctypes.create_string_buffer(size.value)
        if not adv.GetTokenInformation(token, 1, buf, size, ctypes.byref(size)): raise DeployError("user SID unavailable")
        sid_ptr = ctypes.cast(buf, ctypes.POINTER(ctypes.wintypes.LPVOID))[0]
        sid_text = ctypes.wintypes.LPWSTR()
        if not adv.ConvertSidToStringSidW(sid_ptr, ctypes.byref(sid_text)): raise DeployError("SID conversion failed")
        return {"machine_hostname": name, "user_sid": sid_text.value}
    def processes(self) -> list[Mapping[str, Any]]:
        rows = []
        for p in self._psutil.process_iter(["pid", "name", "username", "create_time"]):
            try:
                rows.append({"pid": p.info["pid"], "name": p.info["name"], "user_sid": self._process_sid(p.info["pid"]),
                             "session": str(self._session_id(p.info["pid"])),
                             "start_ticks": self._process_start_ticks(p.info["pid"])})
            except (self._psutil.Error, OSError): continue
        return rows
    @staticmethod
    def _session_id(pid: int) -> int:
        import ctypes
        import ctypes.wintypes
        out = ctypes.wintypes.DWORD()
        if not ctypes.windll.kernel32.ProcessIdToSessionId(pid, ctypes.byref(out)): raise DeployError("session unavailable")
        return out.value
    @staticmethod
    def _process_sid(pid: int) -> str:
        import ctypes
        import ctypes.wintypes
        k, a = ctypes.windll.kernel32, ctypes.windll.advapi32
        handle = k.OpenProcess(0x0400, False, pid)
        token = ctypes.wintypes.HANDLE()
        if not handle or not a.OpenProcessToken(handle, 8, ctypes.byref(token)): raise DeployError("process SID unavailable")
        size = ctypes.wintypes.DWORD(); a.GetTokenInformation(token, 1, None, 0, ctypes.byref(size))
        buf = ctypes.create_string_buffer(size.value)
        if not a.GetTokenInformation(token, 1, buf, size, ctypes.byref(size)): raise DeployError("process SID unavailable")
        sid_ptr = ctypes.cast(buf, ctypes.POINTER(ctypes.wintypes.LPVOID))[0]; text = ctypes.wintypes.LPWSTR()
        if not a.ConvertSidToStringSidW(sid_ptr, ctypes.byref(text)): raise DeployError("process SID conversion failed")
        return text.value
    @staticmethod
    def _process_start_ticks(pid: int) -> int:
        import ctypes
        import ctypes.wintypes
        k = ctypes.windll.kernel32; handle = k.OpenProcess(0x1000, False, pid)
        if not handle: raise DeployError("process time unavailable")
        creation, exit_time, kernel_time, user_time = (ctypes.wintypes.FILETIME() for _ in range(4))
        try:
            if not k.GetProcessTimes(handle, ctypes.byref(creation), ctypes.byref(exit_time), ctypes.byref(kernel_time), ctypes.byref(user_time)):
                raise DeployError("process time unavailable")
            value = (creation.dwHighDateTime << 32) | creation.dwLowDateTime
            return 116444736000000000 + value
        finally: k.CloseHandle(handle)
    def launch(self, executable: str, *, user_sid: str, session: str) -> None:
        if executable != EXE: raise DeployError("fixed NinjaTrader executable required")
        _safe_tree(self, executable)
        actual = self.identity()
        if actual.get("user_sid") != user_sid or str(self._session_id(os.getpid())) != str(session):
            raise DeployError("launch identity/session mismatch")
        if any(str(x.get("name", "")).lower() in {"ninjatrader", "ninjatrader.exe"} for x in self.processes()):
            raise DeployError("NinjaTrader process still present")
        subprocess.Popen([executable], cwd=str(Path(executable).parent), shell=False,
                         close_fds=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
    def now(self) -> float: return time.time()
    def sleep(self, seconds: float) -> None: time.sleep(seconds)
    def input_hashes(self) -> Mapping[str, str]:
        root = Path(ACTIVE).parent
        entries = []
        for p in sorted(root.glob("*.cs"), key=lambda x: x.name.lower()):
            if p.name == Path(ACTIVE).name: continue
            entries.append(p.name.lower().encode() + b"\0" + _digest(p.read_bytes()).encode())
        return {"fills_sha": _digest(Path(root / "RalphFillsExporter.cs").read_bytes()),
                "all_custom_sha": _digest(b"\n".join(entries))}


def _safe_tree(probe: WindowsProbe, path: str) -> None:
    """Reject reparse points anywhere in the target's ancestor chain."""
    info = probe.inspect_path(path)
    if info.get("exists") and (info.get("symlink") or info.get("reparse")):
        raise DeployError("reparse/link path rejected")
    ancestors = info.get("ancestors")
    if not isinstance(ancestors, list):
        raise DeployError("ancestor inspection unavailable")
    for item in ancestors:
        if not isinstance(item, Mapping) or item.get("symlink") or item.get("reparse"):
            raise DeployError("reparse/link ancestor rejected")


def _source(probe: WindowsProbe, path: str) -> tuple[bytes, str]:
    _safe_tree(probe, path)
    data = probe.read_bytes(path)
    return data, _digest(data)


def _input_hashes(probe: WindowsProbe, scope: Scope) -> None:
    """Pin the fills source and complete Custom tree when the adapter exposes them."""
    getter = getattr(probe, "input_hashes", None)
    if getter is None:
        raise DeployError("compile input hash probe unavailable")
    values = getter()
    if not isinstance(values, Mapping) or values.get("fills_sha") != scope.fills_sha or values.get("all_custom_sha") != scope.all_custom_sha:
        raise DeployError("compile inputs changed or unavailable")


class Backend:
    def __init__(self, probe: WindowsProbe, *, clock: Callable[[], float] | None = None,
                 timeout: float = 30.0) -> None:
        self.p, self.clock, self.timeout = probe, clock or probe.now, timeout
        if timeout <= 0: raise DeployError("timeout must be positive")
        self._scope: Scope | None = None
        self._receipt: dict[str, Any] = {}
        self._dll_sha: str | None = None

    def _require(self, scope: Scope) -> None:
        if self._scope is not None and scope != self._scope: raise DeployError("scope changed")

    def _guard(self, scope: Scope, *, process: bool = True) -> None:
        self._require(scope)
        ident = getattr(self.p, "identity", None)
        if ident is not None:
            actual = ident()
            if actual.get("machine_hostname") != scope.machine_hostname or actual.get("user_sid") != scope.user_sid:
                raise DeployError("Windows host/user identity changed")
        if not process: return
        rows = self.p.processes()
        owned = [x for x in rows if x.get("pid") == scope.pid and x.get("start_ticks") == scope.start_ticks]
        if len(owned) != 1:
            raise DeployError("scoped NinjaTrader process identity unavailable")
        if owned[0].get("session") != scope.session or owned[0].get("user_sid") != scope.user_sid:
            raise DeployError("NinjaTrader process identity changed")

    def preflight(self, scope: Mapping[str, Any]) -> Mapping[str, Any]:
        s = Scope.from_mapping(scope); self._scope = s
        self._guard(s)
        for path in (STAGED, ACTIVE, DLL, BACKUP, EXE): _safe_tree(self.p, path)
        staged, staged_sha = _source(self.p, STAGED)
        active, active_sha = _source(self.p, ACTIVE)
        _input_hashes(self.p, s)
        if staged_sha != s.artifact_sha: raise DeployError("staged artifact hash mismatch")
        if active_sha != s.old_source_sha: raise DeployError("active source hash mismatch")
        if VERSION.search(staged.decode("utf-8")) is None or VERSION.search(staged.decode("utf-8")).group(1) != s.version:
            raise DeployError("artifact version mismatch")
        return MappingProxyType({"staged_sha": staged_sha, "active_sha": active_sha,
                                 "fills_sha": s.fills_sha, "all_custom_sha": s.all_custom_sha})

    def backup(self, scope: Mapping[str, Any]) -> Mapping[str, Any]:
        s = Scope.from_mapping(scope); self._guard(s)
        _, sha = _source(self.p, ACTIVE)
        if sha != s.old_source_sha: raise DeployError("active source changed before backup")
        target = BACKUP + "\\" + s.request_uuid + ".cs"
        _safe_tree(self.p, target); self.p.copy_file(ACTIVE, target)
        self._receipt["backup"] = target
        return MappingProxyType({"path": target, "sha256": sha, "request_uuid": s.request_uuid})

    def migrate_auth(self, scope: Mapping[str, Any]) -> Mapping[str, Any]:
        s = Scope.from_mapping(scope); self._guard(s)
        old, sha = _source(self.p, ACTIVE)
        if sha != s.old_source_sha: raise DeployError("source changed before credential migration")
        match = AUTH.search(old.decode("utf-8"))
        if not match: raise DeployError("legacy heartbeat token unavailable")
        token = match.group(1)
        existing = self.p.read_user_env("RALPH_NT_WEBHOOK_TOKEN")
        if existing is not None and (not TOKEN.fullmatch(existing) or existing.lower() != token.lower()):
            raise DeployError("existing User token mismatch")
        if existing is None: self.p.set_user_env("RALPH_NT_WEBHOOK_TOKEN", token)
        if self.p.read_user_env("RALPH_NT_WEBHOOK_TOKEN") != token:
            raise DeployError("User token verification failed")
        return MappingProxyType({"migrated": existing is None, "configured": True})

    def replace_source(self, scope: Mapping[str, Any]) -> Mapping[str, Any]:
        s = Scope.from_mapping(scope); self._guard(s)
        staged, staged_sha = _source(self.p, STAGED)
        active, active_sha = _source(self.p, ACTIVE)
        if staged_sha != s.artifact_sha or active_sha != s.old_source_sha: raise DeployError("source pin changed")
        if VERSION.search(staged.decode("utf-8")).group(1) != s.version: raise DeployError("version changed")
        self.p.atomic_replace(STAGED, ACTIVE)
        _, result = _source(self.p, ACTIVE)
        if result != s.artifact_sha: raise DeployError("atomic source replacement verification failed")
        return MappingProxyType({"sha256": result})

    def compile(self, scope: Mapping[str, Any], session: Any) -> Mapping[str, Any]:
        s = Scope.from_mapping(scope); self._guard(s)
        # Every individual UI action is one callback.  pywinauto is imported by
        # the supplied session/adapter only when this method is actually used.
        before = self.p.inspect_path(DLL).get("mtime")
        for action in ("open_editor", "open_ninjascript_editor", "focus_heartbeat_source", "compile_f5"):
            result = session.action(lambda name=action: session.ui_action(name))
            if result is False: raise DeployError(f"UI action failed: {action}")
        deadline = self.clock() + self.timeout
        while self.clock() < deadline:
            info = self.p.inspect_path(DLL)
            if info.get("mtime") != before: break
            self.p.sleep(.1)
        else: raise DeployError("compile DLL mtime did not change")
        dll = self.p.read_bytes(DLL)
        text = dll.decode("utf-16", "ignore") + dll.decode("utf-8", "ignore")
        if any(marker not in text for marker in REQUIRED_MARKERS): raise DeployError("compiled DLL markers missing")
        if s.version not in text: raise DeployError("compiled DLL version missing")
        errors = self.p.inspect_path(DLL).get("compile_errors", [])
        if errors: raise DeployError("compile errors present")
        staged, sh = _source(self.p, STAGED); active, ah = _source(self.p, ACTIVE)
        _input_hashes(self.p, s)
        if sh != s.artifact_sha or ah != s.artifact_sha: raise DeployError("compile source pins changed")
        self._dll_sha = _digest(dll)
        return MappingProxyType({"dll_sha256": self._dll_sha, "mtime": self.p.inspect_path(DLL).get("mtime")})

    def close(self, scope: Mapping[str, Any], session: Any) -> Mapping[str, Any]:
        s = Scope.from_mapping(scope); self._guard(s)
        if not session.action(lambda: session.ui_close_owned_window()): raise DeployError("graceful close failed")
        deadline = self.clock() + self.timeout
        while self.clock() < deadline:
            if not any(x.get("pid") == s.pid and x.get("start_ticks") == s.start_ticks for x in self.p.processes()):
                return MappingProxyType({"closed": True})
            self.p.sleep(.1)
        raise DeployError("old NinjaTrader process did not exit")

    def launch(self, scope: Mapping[str, Any]) -> Mapping[str, Any]:
        s = Scope.from_mapping(scope); self._guard(s, process=False); self.p.launch(EXE, user_sid=s.user_sid, session=s.session)
        return MappingProxyType({"launched": True})

    def verify(self, scope: Mapping[str, Any]) -> Mapping[str, Any]:
        s = Scope.from_mapping(scope); self._guard(s, process=False)
        _, source_sha = _source(self.p, ACTIVE); dll = self.p.read_bytes(DLL)
        text = dll.decode("utf-16", "ignore") + dll.decode("utf-8", "ignore")
        if source_sha != s.artifact_sha or s.version not in text or (self._dll_sha is not None and _digest(dll) != self._dll_sha): raise DeployError("post-launch artifact mismatch")
        candidates = [x for x in self.p.processes() if str(x.get("name", "")).lower() in {"ninjatrader", "ninjatrader.exe"} and x.get("user_sid") == s.user_sid and str(x.get("session")) == str(s.session)]
        dll_mtime = self.p.inspect_path(DLL).get("mtime", -1)
        if len(candidates) != 1 or candidates[0].get("start_ticks", -1) <= dll_mtime * 10_000_000 + 621355968000000000:
            raise DeployError("new scoped process is not proven fresh")
        proc = candidates[0]; receipt = self.p.runtime_receipt(proc["pid"])
        expected_seconds = (proc["start_ticks"] - 621355968000000000) // 10_000_000
        if (not isinstance(receipt, Mapping) or set(receipt) != {"addonVersion", "ntPid", "ntStartUnixSeconds", "configured"}
                or type(receipt.get("ntPid")) is not int or receipt.get("ntPid") != proc["pid"]
                or type(receipt.get("ntStartUnixSeconds")) is not int or receipt.get("ntStartUnixSeconds") != expected_seconds
                or receipt.get("addonVersion") != s.version or type(receipt.get("configured")) is not bool or receipt.get("configured") is not True):
            raise DeployError("runtime heartbeat receipt missing or stale")
        _input_hashes(self.p, s)
        return MappingProxyType({"verified": True, "pid": proc["pid"], "version": s.version})


def build_backend(probe: WindowsProbe, **kwargs: Any) -> Backend:
    return Backend(probe, **kwargs)


class NativeNinjaTraderSession:
    """Lazy pywinauto adapter with bounded native selectors.

    Construction is safe on non-Windows hosts.  Import and window discovery
    happen only when an attended operation is actually requested.
    """
    def __init__(self, pid: int, session: str):
        self.pid, self.session = pid, session
        self._window = None
        self._control = None

    def _editor(self):
        if self._window is None:
            from pywinauto import Desktop  # lazy, explicit dependency
            windows = Desktop(backend="uia").windows(process=self.pid, visible_only=True)
            matches = [w for w in windows if "NinjaScript Editor" in (w.window_text() or "")]
            if len(matches) != 1: raise DeployError("owned NinjaScript Editor window not unique")
            self._window = matches[0]
        return self._window

    def _control_center(self):
        if self._control is None:
            from pywinauto import Desktop
            windows = Desktop(backend="uia").windows(process=self.pid, visible_only=True)
            matches = [w for w in windows if w.window_text() == "NinjaTrader"]
            if len(matches) != 1: raise DeployError("owned NinjaTrader Control Center not unique")
            self._control = matches[0]
        return self._control

    def ui_action(self, name: str) -> bool:
        if name == "open_editor":
            control = self._control_center()
            control.child_window(title="New", control_type="MenuItem").invoke()
        elif name == "open_ninjascript_editor":
            self._control_center().child_window(title="NinjaScript Editor", control_type="MenuItem").invoke()
        else:
            editor = self._editor()
            if name == "focus_heartbeat_source":
                editor.child_window(title_re=r".*RalphTickHeartbeatExporter\.cs.*", control_type="TabItem").select()
            elif name == "compile_f5":
                editor.child_window(title="Compile", control_type="MenuItem").invoke()
            else: raise DeployError("unsupported UI action")
        return True

    def ui_close_owned_window(self) -> bool:
        self._control_center().child_window(title="Close", control_type="Button").invoke()
        return True


def preflight(backend: Backend, scope: Mapping[str, Any]): return backend.preflight(scope)
def backup(backend: Backend, scope: Mapping[str, Any]): return backend.backup(scope)
def migrate_auth(backend: Backend, scope: Mapping[str, Any]): return backend.migrate_auth(scope)
def replace_source(backend: Backend, scope: Mapping[str, Any]): return backend.replace_source(scope)
def compile(backend: Backend, scope: Mapping[str, Any], session: Any): return backend.compile(scope, session)
def close(backend: Backend, scope: Mapping[str, Any], session: Any): return backend.close(scope, session)
def launch(backend: Backend, scope: Mapping[str, Any]): return backend.launch(scope)
def verify(backend: Backend, scope: Mapping[str, Any]): return backend.verify(scope)
