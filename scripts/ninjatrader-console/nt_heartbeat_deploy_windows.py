"""Scoped, attended deployment backend for the NinjaTrader tick heartbeat.

This module intentionally contains no shell, SSH, taskkill, or production
client.  A Windows adapter is supplied by the caller.  Every filesystem,
environment, process, and UI mutation goes through that adapter (and every UI
mutation is additionally guarded by ``ComputerUseSession.action``).
"""
from __future__ import annotations

import hashlib
import json
import ntpath
import os
import re
import shutil
import stat
import subprocess
import time
import uuid
import tempfile
import math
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
MAINTENANCE_ROOT = r"C:\ProgramData\RalphSharedConsole\heartbeat-maintenance"
BACKUP = MAINTENANCE_ROOT + r"\backups"
EXE = r"C:\Program Files\NinjaTrader 8\bin\NinjaTrader.exe"
REQUIRED_MARKERS = ("HEARTBEAT_TICK_SKIPPED reason=batch_in_flight counters_preserved=true", "HEARTBEAT_POSTED", "RALPH_NT_WEBHOOK_TOKEN", "heartbeat-config-")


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
        if value["host"] != "nt-windows" or type(value["pid"]) is not int or value["pid"] <= 0:
            raise DeployError("invalid host or pid scope")
        if type(value["start_ticks"]) is not int or value["start_ticks"] < 0:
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
    def atomic_replace(self, source: str, target: str, *, expected_sha: str) -> None: ...
    def copy_file(self, source: str, target: str) -> None: ...
    def read_user_env(self, name: str) -> str | None: ...
    def set_user_env(self, name: str, value: str) -> None: ...
    def write_receipt(self, path: str, receipt: Mapping[str, Any]) -> None: ...
    def processes(self) -> list[Mapping[str, Any]]: ...
    def launch(self, executable: str, *, user_sid: str, session: str, final_authorize: Callable[[], None]) -> None: ...
    def now(self) -> float: ...
    def sleep(self, seconds: float) -> None: ...
    def runtime_receipt(self, pid: int) -> Mapping[str, Any] | None: ...


def _validate_storage_acl(owner, entries, user_sid, *, directory):
    allowed = {"S-1-5-18", "S-1-5-32-544", user_sid}
    if owner not in allowed or not entries: raise DeployError("storage owner or ACL unavailable")
    for ace_type, flags, mask, sid in entries:
        if ace_type != 0 or sid not in allowed:
            raise DeployError("storage ACL grants an untrusted principal")
        if directory and ((flags & 3) != 3 or flags & 12 or (mask & 0x1F01FF) != 0x1F01FF):
            raise DeployError("storage directory must inherit restricted full-control ACLs")


class NativeWindowsProbe:
    """Concrete Windows adapter; no shell or process termination capability."""
    def __init__(self):
        if os.name != "nt":
            raise DeployError("native Windows probe unavailable on this host")
        try:
            import psutil, win32api, win32security, win32con, pywinauto  # lazy native dependencies
            self._psutil = psutil
        except ImportError as exc:
            raise DeployError("native maintenance dependencies unavailable") from exc
        self._effect_fence = None

    def bind_effect_fence(self, callback: Callable[[], None]) -> None:
        if not callable(callback): raise DeployError("effect fence must be callable")
        self._effect_fence = callback

    def _effect(self, operation: Callable[[], Any]) -> Any:
        if not callable(getattr(self, "_effect_fence", None)): raise DeployError("effect fence unavailable")
        self._effect_fence()
        return operation()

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
    @staticmethod
    def _personal_folder() -> str:
        import ctypes
        buffer = ctypes.create_unicode_buffer(32768)
        # CSIDL_PERSONAL: the current user's Documents folder.
        if ctypes.windll.shell32.SHGetFolderPathW(None, 0x0005, None, 0, buffer) != 0:
            raise DeployError("current-user Documents profile unavailable")
        return buffer.value
    def assert_profile(self) -> None:
        expected = ntpath.normcase(ntpath.normpath(r"C:\Users\Administrator\Documents"))
        actual = ntpath.normcase(ntpath.normpath(self._personal_folder()))
        if actual != expected:
            raise DeployError("Windows profile is not the approved Administrator Documents profile")
    def read_bytes(self, path: str) -> bytes: return Path(path).read_bytes()
    def atomic_replace(self, source: str, target: str, *, expected_sha: str) -> None:
        data = self.read_bytes(source)
        if _digest(data) != expected_sha: raise DeployError("source changed before atomic replacement")
        self.assert_protected_root(str(Path(target).parent))
        fd, temporary = tempfile.mkstemp(prefix=".heartbeat-", dir=Path(target).parent)
        try:
            with os.fdopen(fd, "wb") as out:
                self.assert_protected_root(temporary)
                self._effect(lambda: out.write(data)); out.flush(); os.fsync(out.fileno())
            self._effect(lambda: os.replace(temporary, target))
        finally:
            if os.path.exists(temporary): os.unlink(temporary)
    def copy_file(self, source: str, target: str) -> None:
        self.assert_protected_root(MAINTENANCE_ROOT)
        dst = Path(target)
        dst.parent.mkdir(exist_ok=True)
        self.assert_protected_root(str(dst.parent))
        with open(source, "rb") as src, open(dst, "xb") as out:
            self.assert_protected_root(str(dst))  # empty-file ACL before secret bytes
            data = src.read()
            self._effect(lambda: out.write(data)); out.flush(); os.fsync(out.fileno())
        self.assert_protected_root(str(dst))

    def assert_protected_root(self, path: str) -> None:
        _safe_tree(self, path)
        try:
            import win32security
            sd = win32security.GetNamedSecurityInfo(path, win32security.SE_FILE_OBJECT,
                win32security.OWNER_SECURITY_INFORMATION | win32security.DACL_SECURITY_INFORMATION)
            owner = win32security.ConvertSidToStringSid(sd.GetSecurityDescriptorOwner())
            dacl = sd.GetSecurityDescriptorDacl()
            if dacl is None: raise DeployError("storage ACL unavailable")
            entries = []
            for index in range(dacl.GetAceCount()):
                ace = dacl.GetAce(index)
                entries.append((ace[0][0], ace[0][1], ace[1], win32security.ConvertSidToStringSid(ace[-1])))
            _validate_storage_acl(owner, entries, self.identity()["user_sid"], directory=Path(path).is_dir())
        except DeployError: raise
        except Exception: raise DeployError("protected storage verification unavailable") from None
    def read_user_env(self, name: str) -> str | None:
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_READ) as key:
                return winreg.QueryValueEx(key, name)[0]
        except FileNotFoundError: return None
    def set_user_env(self, name: str, value: str) -> None:
        import winreg
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_SET_VALUE) as key:
            self._effect(lambda: winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value))
    def write_receipt(self, path: str, receipt: Mapping[str, Any]) -> None: raise DeployError("receipts are read-only")
    def runtime_receipt(self, pid: int) -> Mapping[str, Any] | None:
        import ctypes
        buffer = ctypes.create_unicode_buffer(32768)
        if ctypes.windll.shell32.SHGetFolderPathW(None, 0x1C, None, 0, buffer) != 0:
            raise DeployError("LocalApplicationData unavailable")
        base = buffer.value
        path = Path(base) / "Ralph" / "TickHeartbeat" / f"heartbeat-config-{pid}.json"
        _safe_tree(self, str(path))
        try: return json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError: return None
        except (OSError, ValueError) as exc: raise DeployError("runtime receipt unreadable") from exc
    def identity(self) -> Mapping[str, Any]:
        import socket
        return {"machine_hostname": socket.gethostname(), "user_sid": self._process_sid(os.getpid())}

    def processes(self) -> list[Mapping[str, Any]]:
        rows = []
        for process in self._psutil.process_iter(["pid", "name"]):
            try:
                if str(process.info["name"]).casefold() != "ninjatrader.exe": continue
                pid = process.info["pid"]
                if os.path.normcase(process.exe()) != os.path.normcase(EXE):
                    raise DeployError("NinjaTrader executable identity mismatch")
                rows.append({"pid": pid, "name": "NinjaTrader", "user_sid": self._process_sid(pid),
                             "session": str(self._session_id(pid)), "start_ticks": self._process_start_ticks(pid)})
            except self._psutil.NoSuchProcess: continue
            except Exception: raise DeployError("NinjaTrader inventory unavailable") from None
        return rows

    @staticmethod
    def _session_id(pid: int) -> int:
        import ctypes
        from ctypes import wintypes
        out = wintypes.DWORD()
        call = ctypes.WinDLL("kernel32", use_last_error=True).ProcessIdToSessionId
        call.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]; call.restype = wintypes.BOOL
        if not call(pid, ctypes.byref(out)): raise DeployError("session unavailable")
        return out.value

    @staticmethod
    def _process_sid(pid: int) -> str:
        import win32api, win32security, win32con
        handle = token = None
        try:
            handle = win32api.OpenProcess(0x1000, False, pid)
            token = win32security.OpenProcessToken(handle, win32con.TOKEN_QUERY)
            sid, _ = win32security.GetTokenInformation(token, win32security.TokenUser)
            return win32security.ConvertSidToStringSid(sid)
        finally:
            if token is not None: token.Close()
            if handle is not None: handle.Close()

    @staticmethod
    def _process_start_ticks(pid: int) -> int:
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]; kernel.CloseHandle.restype = wintypes.BOOL
        kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
        kernel.GetProcessTimes.restype = wintypes.BOOL
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle: raise DeployError("process time unavailable")
        times = [wintypes.FILETIME() for _ in range(4)]
        try:
            if not kernel.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
                raise DeployError("process time unavailable")
            return 504911232000000000 + (times[0].dwHighDateTime << 32) + times[0].dwLowDateTime
        finally: kernel.CloseHandle(handle)
    def launch(self, executable: str, *, user_sid: str, session: str, final_authorize: Callable[[], None]) -> None:
        if not callable(final_authorize): raise DeployError("final launch authorization required")
        if executable != EXE: raise DeployError("fixed NinjaTrader executable required")
        _safe_tree(self, executable)
        actual = self.identity()
        if actual.get("user_sid") != user_sid or str(self._session_id(os.getpid())) != str(session):
            raise DeployError("launch identity/session mismatch")
        if any(str(x.get("name", "")).lower() in {"ninjatrader", "ninjatrader.exe"} for x in self.processes()):
            raise DeployError("NinjaTrader process still present")
        allowed_environment = {
            "SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "PROGRAMDATA", "PROGRAMFILES",
            "PROGRAMFILES(X86)", "PROGRAMW6432", "APPDATA", "LOCALAPPDATA", "USERPROFILE",
            "HOMEDRIVE", "HOMEPATH", "USERNAME", "USERDOMAIN", "TEMP", "TMP", "PATH",
            "PATHEXT", "COMSPEC", "OS", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE",
        }
        environment = {key.upper(): value for key, value in os.environ.items() if key.upper() in allowed_environment}
        token = self.read_user_env("RALPH_NT_WEBHOOK_TOKEN")
        if type(token) is not str or not TOKEN.fullmatch(token):
            raise DeployError("User heartbeat configuration unavailable at launch")
        environment["RALPH_NT_WEBHOOK_TOKEN"] = token
        final_authorize()
        subprocess.Popen([executable], env=environment, cwd=str(Path(executable).parent), shell=False,
                         close_fds=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
    def now(self) -> float: return time.time()
    def sleep(self, seconds: float) -> None: time.sleep(seconds)
    def input_hashes(self) -> Mapping[str, str]:
        root = Path(ACTIVE).parent.parent
        _safe_tree(self, str(root))
        entries = []
        for directory, children, files in os.walk(root, followlinks=False, onerror=lambda error: (_ for _ in ()).throw(error)):
            for child in children: _safe_tree(self, str(Path(directory) / child))
            for name in files:
                path = Path(directory) / name
                if path.suffix.casefold() != ".cs" or path == Path(ACTIVE): continue
                _safe_tree(self, str(path))
                entries.append(path.relative_to(root).as_posix().casefold().encode() + b"\0" + _digest(path.read_bytes()).encode())
        entries.sort()
        fills = Path(ACTIVE).parent / "RalphFillsExporter.cs"
        _safe_tree(self, str(fills))
        return {"fills_sha": _digest(fills.read_bytes()), "all_custom_sha": _digest(b"\n".join(entries))}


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
                 timeout: float = 120.0) -> None:
        self.p, self.clock, self.timeout = probe, clock or probe.now, timeout
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 120: raise DeployError("timeout must be positive")
        self._scope: Scope | None = None
        self._receipt: dict[str, Any] = {}
        self._closed = False
        self._launched = False
        self.ui = None
        self._dll_sha: str | None = None
        self._effect_fence = None

    def bind_effect_fence(self, callback: Callable[[], None]) -> None:
        if not callable(callback): raise DeployError("effect fence must be callable")
        self._effect_fence = callback
        binder = getattr(self.p, "bind_effect_fence", None)
        if not callable(binder): raise DeployError("probe effect fence unavailable")
        binder(callback)
        if self.ui is not None and hasattr(self.ui, "bind_effect_fence"): self.ui.bind_effect_fence(callback)

    def _require(self, scope: Scope) -> None:
        if self._scope is None or scope != self._scope: raise DeployError("scope changed")

    def _guard(self, scope: Scope, *, process: bool = True) -> None:
        self._require(scope)
        ident = getattr(self.p, "identity", None)
        if ident is None: raise DeployError("Windows identity probe unavailable")
        actual = ident()
        if actual.get("machine_hostname") != scope.machine_hostname or actual.get("user_sid") != scope.user_sid:
            raise DeployError("Windows host/user identity changed")
        if not process: return
        rows = self.p.processes()
        owned = [x for x in rows if x.get("pid") == scope.pid and x.get("start_ticks") == scope.start_ticks]
        if len(rows) != 1 or len(owned) != 1:
            raise DeployError("scoped NinjaTrader process identity unavailable")
        if owned[0].get("session") != scope.session or owned[0].get("user_sid") != scope.user_sid:
            raise DeployError("NinjaTrader process identity changed")

    def preflight(self, scope: Mapping[str, Any]) -> Mapping[str, Any]:
        s = Scope.from_mapping(scope); self._scope = s
        profile = getattr(self.p, "assert_profile", None)
        if profile is None: raise DeployError("Windows profile probe unavailable")
        profile()
        self._guard(s)
        for path in (STAGED, ACTIVE, DLL, BACKUP, EXE): _safe_tree(self.p, path)
        staged, staged_sha = _source(self.p, STAGED)
        active, active_sha = _source(self.p, ACTIVE)
        _input_hashes(self.p, s)
        if staged_sha != s.artifact_sha: raise DeployError("staged artifact hash mismatch")
        if active_sha != s.old_source_sha: raise DeployError("active source hash mismatch")
        if VERSION.search(staged.decode("utf-8")) is None or VERSION.search(staged.decode("utf-8")).group(1) != s.version:
            raise DeployError("artifact version mismatch")
        self.ui = NativeNinjaTraderSession(s.pid, s.session) if self.ui is None else self.ui
        if self._effect_fence is not None and hasattr(self.ui, "bind_effect_fence"): self.ui.bind_effect_fence(self._effect_fence)
        self.ui.prepare_actions()  # reject existing/unsaved editor before any effect
        return MappingProxyType({"staged_sha": staged_sha, "active_sha": active_sha,
                                 "fills_sha": s.fills_sha, "all_custom_sha": s.all_custom_sha})

    def backup(self, scope: Mapping[str, Any]) -> Mapping[str, Any]:
        s = Scope.from_mapping(scope); self._guard(s)
        _input_hashes(self.p, s)
        _, sha = _source(self.p, ACTIVE)
        if sha != s.old_source_sha: raise DeployError("active source changed before backup")
        target = BACKUP + "\\" + s.request_uuid + ".cs"
        _safe_tree(self.p, target); self.p.copy_file(ACTIVE, target)
        self._receipt["backup"] = target
        return MappingProxyType({"path": target, "sha256": sha, "request_uuid": s.request_uuid})

    def migrate_auth(self, scope: Mapping[str, Any]) -> Mapping[str, Any]:
        s = Scope.from_mapping(scope); self._guard(s)
        _input_hashes(self.p, s)
        old, sha = _source(self.p, ACTIVE)
        if sha != s.old_source_sha: raise DeployError("source changed before credential migration")
        match = AUTH.search(old.decode("utf-8"))
        if not match: raise DeployError("legacy heartbeat token unavailable")
        token = match.group(1)
        existing = self.p.read_user_env("RALPH_NT_WEBHOOK_TOKEN")
        if existing is not None and (not TOKEN.fullmatch(existing) or existing != token):
            raise DeployError("existing User token mismatch")
        if existing is None: self.p.set_user_env("RALPH_NT_WEBHOOK_TOKEN", token)
        if self.p.read_user_env("RALPH_NT_WEBHOOK_TOKEN") != token:
            raise DeployError("User token verification failed")
        return MappingProxyType({"migrated": existing is None, "configured": True})

    def replace_source(self, scope: Mapping[str, Any]) -> Mapping[str, Any]:
        s = Scope.from_mapping(scope); self._guard(s)
        _input_hashes(self.p, s)
        staged, staged_sha = _source(self.p, STAGED)
        active, active_sha = _source(self.p, ACTIVE)
        if staged_sha != s.artifact_sha or active_sha != s.old_source_sha: raise DeployError("source pin changed")
        if VERSION.search(staged.decode("utf-8")).group(1) != s.version: raise DeployError("version changed")
        self.p.atomic_replace(STAGED, ACTIVE, expected_sha=s.artifact_sha)
        _, result = _source(self.p, ACTIVE)
        if result != s.artifact_sha: raise DeployError("atomic source replacement verification failed")
        return MappingProxyType({"sha256": result})

    def assert_identity(self, scope):
        self._guard(Scope.from_mapping(scope))

    def assert_closed(self, scope):
        self._guard(Scope.from_mapping(scope), process=False)
        if not self._closed or self.p.processes(): raise DeployError("NinjaTrader closure is not proven")

    def restore_old_source(self, scope):
        s = Scope.from_mapping(scope); self._guard(s)
        path = BACKUP + "\\" + s.request_uuid + ".cs"
        _, backup_sha = _source(self.p, path)
        _, active_sha = _source(self.p, ACTIVE)
        if backup_sha != s.old_source_sha or active_sha not in {s.old_source_sha, s.artifact_sha}:
            raise DeployError("rollback source pins invalid")
        self.p.atomic_replace(path, ACTIVE, expected_sha=s.old_source_sha)
        if _source(self.p, ACTIVE)[1] != s.old_source_sha: raise DeployError("rollback verification failed")

    def compile(self, scope: Mapping[str, Any], session: Any) -> Mapping[str, Any]:
        s = Scope.from_mapping(scope); self._guard(s)
        before = self.p.inspect_path(DLL).get("mtime")
        old_dll_sha = _digest(self.p.read_bytes(DLL))
        if type(before) not in (int, float) or not math.isfinite(before): raise DeployError("DLL mtime unavailable")
        actions = self.ui.prepare_actions()
        for action in actions:
            def invoke(name=action):
                self._guard(s); _input_hashes(self.p, s)
                if _source(self.p, ACTIVE)[1] != s.artifact_sha: raise DeployError("compile source changed")
                return session.ui_action(name)
            session.action(invoke)
        deadline = self.clock() + self.timeout
        while self.clock() < deadline:
            mtime = self.p.inspect_path(DLL).get("mtime")
            dll = self.p.read_bytes(DLL)
            text = dll.decode("utf-16le", "ignore") + dll[1:].decode("utf-16le", "ignore") + dll.decode("utf-8", "ignore")
            if (type(mtime) in (int, float) and mtime > before and _digest(dll) != old_dll_sha and
                    s.version in text and all(marker in text for marker in REQUIRED_MARKERS)):
                self.ui.assert_compile_clean()
                self._guard(s); _input_hashes(self.p, s)
                if _source(self.p, ACTIVE)[1] != s.artifact_sha: raise DeployError("compile source changed")
                self._dll_sha = _digest(dll)
                return {"dll_sha256": self._dll_sha, "mtime": mtime}
            self.p.sleep(.1)
        raise DeployError("new compiled artifact not verified")

    def _assert_compiled(self, s):
        _input_hashes(self.p, s)
        if (_source(self.p, ACTIVE)[1] != s.artifact_sha or self._dll_sha is None
                or _digest(self.p.read_bytes(DLL)) != self._dll_sha):
            raise DeployError("compiled artifact changed")

    def close(self, scope: Mapping[str, Any], session: Any) -> Mapping[str, Any]:
        s = Scope.from_mapping(scope); self._guard(s)
        self._assert_compiled(s)
        if not session.action(lambda: session.ui_close_owned_window()): raise DeployError("graceful close failed")
        deadline = self.clock() + min(self.timeout, 30.0)
        while self.clock() < deadline:
            if not any(x.get("pid") == s.pid and x.get("start_ticks") == s.start_ticks for x in self.p.processes()):
                if self.p.processes(): raise DeployError("unexpected NinjaTrader instance after close")
                self._closed = True
                return MappingProxyType({"closed": True})
            self.p.sleep(.1)
        raise DeployError("old NinjaTrader process did not exit")

    def launch(self, scope: Mapping[str, Any], *, final_authorize: Callable[[], None] | None = None) -> Mapping[str, Any]:
        s = Scope.from_mapping(scope); self.assert_closed(scope)
        if not callable(final_authorize): raise DeployError("final launch authorization required")
        if self._dll_sha is None or self._launched: raise DeployError("launch sequence invalid")
        self._assert_compiled(s)
        self.p.launch(EXE, user_sid=s.user_sid, session=s.session, final_authorize=final_authorize)
        self._launched = True
        return MappingProxyType({"launched": True})

    def verify(self, scope: Mapping[str, Any]) -> Mapping[str, Any]:
        s = Scope.from_mapping(scope); self._guard(s, process=False)
        if not self._launched or self._dll_sha is None: raise DeployError("restart sequence not verified")
        deadline = self.clock() + min(self.timeout, 60.0)
        while self.clock() < deadline:
            try: return self._verify_once(scope)
            except DeployError: self.p.sleep(.2)
        raise DeployError("new heartbeat runtime not verified")

    def _verify_once(self, scope: Mapping[str, Any]) -> Mapping[str, Any]:
        s = Scope.from_mapping(scope); self._guard(s, process=False)
        _, source_sha = _source(self.p, ACTIVE); dll = self.p.read_bytes(DLL)
        text = dll.decode("utf-16le", "ignore") + dll[1:].decode("utf-16le", "ignore") + dll.decode("utf-8", "ignore")
        if source_sha != s.artifact_sha or s.version not in text or (self._dll_sha is not None and _digest(dll) != self._dll_sha): raise DeployError("post-launch artifact mismatch")
        processes = self.p.processes()
        if len(processes) != 1: raise DeployError("unexpected NinjaTrader instance after launch")
        candidates = [x for x in processes if str(x.get("name", "")).lower() in {"ninjatrader", "ninjatrader.exe"} and x.get("user_sid") == s.user_sid and str(x.get("session")) == str(s.session)]
        dll_mtime = max(self.p.inspect_path(DLL).get("mtime", -1), self.p.inspect_path(ACTIVE).get("mtime", -1))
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
        return {"verified": True, "pid": proc["pid"], "version": s.version}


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
        self._effect_fence = None

    def bind_effect_fence(self, callback: Callable[[], None]) -> None:
        if not callable(callback): raise DeployError("effect fence must be callable")
        self._effect_fence = callback

    def _effect(self, operation: Callable[[], Any]) -> Any:
        if not callable(self._effect_fence): raise DeployError("effect fence unavailable")
        self._effect_fence()
        return operation()

    def _editor(self):
        if self._window is None:
            from pywinauto import Desktop  # lazy, explicit dependency
            windows = Desktop(backend="uia").windows(process=self.pid, visible_only=True)
            matches = [w for w in windows if (w.window_text() or "") == "NinjaScript Editor"]
            if len(matches) != 1: raise DeployError("owned NinjaScript Editor window not unique")
            self._window = matches[0]
        return self._window

    def _control_center(self):
        if self._control is None:
            from pywinauto import Desktop
            windows = Desktop(backend="uia").windows(process=self.pid, visible_only=True)
            matches = [w for w in windows if re.fullmatch(r"Control Center(?: - .*)?", w.window_text() or "")]
            if len(matches) != 1: raise DeployError("owned NinjaTrader Control Center not unique")
            self._control = matches[0]
        return self._control

    def prepare_actions(self):
        from pywinauto import Desktop
        editors = [w for w in Desktop(backend="uia").windows(process=self.pid, visible_only=True)
                   if "NinjaScript Editor" in (w.window_text() or "")]
        if editors: raise DeployError("existing NinjaScript Editor must be closed before deployment")
        return ["open_new", "open_editor", "compile"]

    @staticmethod
    def _find_unique(root, title, kind):
        matches = [n for n in root.descendants(control_type=kind)
                   if n.window_text() == title and n.is_visible() and n.is_enabled()]
        if len(matches) != 1: raise DeployError("native action selector unavailable or ambiguous")
        return matches[0]

    def _invoke_unique(self, root, title, kind):
        pattern = getattr(self._find_unique(root, title, kind), "iface_invoke", None)
        if pattern is None or not callable(getattr(pattern, "Invoke", None)):
            raise DeployError("InvokePattern unavailable")
        self._effect(pattern.Invoke)

    def _expand_unique(self, root, title, kind):
        pattern = getattr(self._find_unique(root, title, kind), "iface_expand_collapse", None)
        if pattern is None or not callable(getattr(pattern, "Expand", None)):
            raise DeployError("ExpandCollapsePattern unavailable")
        self._effect(pattern.Expand)

    def ui_action(self, name: str) -> bool:
        if name == "open_new": self._expand_unique(self._control_center(), "New", "MenuItem")
        elif name == "open_editor": self._invoke_unique(self._control_center(), "NinjaScript Editor", "MenuItem")
        elif name == "compile":
            editor = self._editor()
            # Only the semantic Compile command is supported; keyboard/mouse
            # injection would self-trigger the real-human lease monitor.
            buttons = [n for n in editor.descendants() if n.window_text() == "Compile" and n.is_visible() and n.is_enabled()
                       and n.element_info.control_type in {"MenuItem", "Button"}]
            if len(buttons) != 1: raise DeployError("Compile command unavailable or ambiguous")
            pattern = getattr(buttons[0], "iface_invoke", None)
            if pattern is None or not callable(getattr(pattern, "Invoke", None)):
                raise DeployError("InvokePattern unavailable")
            self._effect(pattern.Invoke)
        else: raise DeployError("unsupported native UI action")
        return True

    def assert_compile_clean(self):
        from pywinauto import Desktop
        editor = self._editor()
        for row in editor.descendants(control_type="DataItem"):
            if re.search(r"\bCS[0-9]{4}\b|compile error", row.window_text() or "", re.I):
                raise DeployError("compiler reports errors")
        for window in Desktop(backend="uia").windows(process=self.pid, visible_only=True):
            # Any modal needs separately authorized reconciliation, including
            # unsaved-file and compile-result dialogs. There is no auto-dismiss.
            if window.element_info.handle not in {editor.element_info.handle, self._control_center().element_info.handle}:
                if bool(window.iface_window.CurrentIsModal) or re.search(r"error|warning|save", window.window_text() or "", re.I):
                    raise DeployError("unknown NinjaTrader modal")

    def ui_close_owned_window(self) -> bool:
        center = self._control_center()
        buttons = [n for n in center.descendants(control_type="Button")
                   if n.element_info.automation_id == "NTWindowButtonClose" and n.is_visible() and n.is_enabled()]
        if len(buttons) != 1: raise DeployError("Control Center close control unavailable or ambiguous")
        pattern = getattr(buttons[0], "iface_invoke", None)
        if pattern is None or not callable(getattr(pattern, "Invoke", None)):
            raise DeployError("InvokePattern unavailable")
        self._effect(pattern.Invoke)
        return True
