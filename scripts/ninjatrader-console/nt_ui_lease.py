#!/usr/bin/env python3
"""Fail-closed single-writer lease for NinjaTrader in the active VPS virtual console."""
import argparse
import contextlib
import ctypes
import json
import math
import os
import pathlib
import re
import sys
import tempfile
import time
from ctypes import wintypes

FREE, AGENT_OWNED, HUMAN_OWNED = "FREE", "AGENT_OWNED", "HUMAN_OWNED"
STATES = {FREE, AGENT_OWNED, HUMAN_OWNED}
DEFAULT_ROOT = pathlib.Path(os.environ.get("PROGRAMDATA", tempfile.gettempdir())) / "RalphSharedConsole"
OWNER_RE = re.compile(r"[A-Za-z0-9_.-]{1,128}\Z")
CONTROL_CENTER_TITLE_RE = re.compile(r"\AControl Center(?:\s+-\s+\S.*)?\Z")
_BUNDLED_CONSOLE_DIR = pathlib.Path(r"C:\ProgramData\RalphSharedConsole\heartbeat-maintenance\bundle\scripts\ninjatrader-console")

def _standalone_cli_allowed():
    try:
        actual = os.path.normcase(os.path.normpath(str(pathlib.Path(__file__).resolve().parent)))
        expected = os.path.normcase(os.path.normpath(str(_BUNDLED_CONSOLE_DIR)))
        return actual != expected
    except OSError:
        return False

class ProbeError(RuntimeError): pass
class LeaseError(RuntimeError): pass


def _is_control_center_window(title, class_name, process_basename):
    """Accept only a real NinjaTrader-owned Control Center window."""
    del class_name  # WPF class names are version-dependent; retain for evidence.
    return (isinstance(process_basename, str)
            and process_basename.casefold() == "ninjatrader.exe"
            and isinstance(title, str)
            and bool(CONTROL_CENTER_TITLE_RE.fullmatch(title)))


def _windows_reparse_point(path):
    """Return whether an existing Windows path is a reparse point without following it."""
    if os.name != "nt": return False
    try: attributes = os.lstat(path).st_file_attributes
    except FileNotFoundError: return False
    except OSError as exc: raise LeaseError("cannot inspect Windows lease root") from exc
    return bool(attributes & 0x400)  # FILE_ATTRIBUTE_REPARSE_POINT


class WindowsProbe:
    """Win32/WTS boundary; this monitor must run in the active VPS virtual console session."""
    def human_input_fresh(self, seconds=2):
        if os.name != "nt": raise ProbeError("GetLastInputInfo is only available on Windows")
        class LASTINPUTINFO(ctypes.Structure):
            _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]
        info = LASTINPUTINFO(ctypes.sizeof(LASTINPUTINFO))
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
            raise ProbeError("GetLastInputInfo failed")
        return ((ctypes.windll.kernel32.GetTickCount() - info.dwTime) & 0xffffffff) <= seconds * 1000

    def _wts_sessions(self):
        if os.name != "nt": raise ProbeError("WTS probes are only available on Windows")
        class WTS_SESSION_INFO(ctypes.Structure):
            _fields_ = [("SessionId", ctypes.c_uint), ("pWinStationName", ctypes.c_wchar_p), ("State", ctypes.c_int)]
        ptr, count = ctypes.POINTER(WTS_SESSION_INFO)(), ctypes.c_uint()
        wts = ctypes.windll.wtsapi32
        if not wts.WTSEnumerateSessionsW(None, 0, 1, ctypes.byref(ptr), ctypes.byref(count)):
            raise ProbeError("WTSEnumerateSessionsW failed")
        try:
            for index in range(count.value): yield ptr[index].SessionId, ptr[index].State
        finally: wts.WTSFreeMemory(ptr)

    def rdp_active(self):
        wts = ctypes.windll.wtsapi32
        for session_id, state in self._wts_sessions():
            if state != 0: continue # WTSActive
            data, size = ctypes.c_void_p(), ctypes.c_uint()
            if not wts.WTSQuerySessionInformationW(None, session_id, 16, ctypes.byref(data), ctypes.byref(size)):
                raise ProbeError("WTSQuerySessionInformationW failed")
            try: protocol = ctypes.cast(data, ctypes.POINTER(ctypes.c_ushort)).contents.value if size.value >= 2 else 0
            finally: wts.WTSFreeMemory(data)
            if protocol == 2: return True
        return False

    @staticmethod
    def _process_basename(kernel, pid):
        """Resolve a process image name without trusting window text/class."""
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
        kernel.QueryFullProcessImageNameW.restype = wintypes.BOOL
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle: return None
        try:
            image = ctypes.create_unicode_buffer(32768)
            length = ctypes.c_uint32(len(image))
            if not kernel.QueryFullProcessImageNameW(handle, 0, image, ctypes.byref(length)):
                return None
            return image.value.rsplit("\\", 1)[-1]
        finally:
            kernel.CloseHandle(handle)

    def console_ready(self):
        """Prove this monitor is in the active VPS virtual console, RDP is inactive, and Control Center shares that session."""
        if os.name != "nt": raise ProbeError("virtual-console readiness probe is only available on Windows")
        kernel, user = ctypes.windll.kernel32, ctypes.windll.user32
        active = ctypes.c_uint(kernel.WTSGetActiveConsoleSessionId()).value
        if active == 0xFFFFFFFF: return False
        monitor_session = ctypes.c_uint()
        if not kernel.ProcessIdToSessionId(kernel.GetCurrentProcessId(), ctypes.byref(monitor_session)) or monitor_session.value != active:
            return False
        if self.rdp_active(): return False
        found = []
        CALLBACK = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
        def visit(hwnd, _):
            if not user.IsWindowVisible(hwnd): return True
            pid, window_session = ctypes.c_uint(), ctypes.c_uint()
            user.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if not kernel.ProcessIdToSessionId(pid.value, ctypes.byref(window_session)) or window_session.value != active: return True
            title, klass = ctypes.create_unicode_buffer(512), ctypes.create_unicode_buffer(256)
            user.GetWindowTextW(hwnd, title, len(title)); user.GetClassNameW(hwnd, klass, len(klass))
            process_basename = self._process_basename(kernel, pid.value)
            if _is_control_center_window(title.value, klass.value, process_basename): found.append(True)
            return True
        if not user.EnumWindows(CALLBACK(visit), None): raise ProbeError("EnumWindows failed")
        return bool(found)

class LeaseStore:
    def __init__(self, root=DEFAULT_ROOT, probe=None, stale_seconds=30, clock=time.time):
        self.root, self.probe, self.stale_seconds, self.clock = pathlib.Path(root), probe or WindowsProbe(), stale_seconds, clock
        self.path, self.lock_path = self.root / "ui-lease.json", self.root / "ui-lease.lock"

    def _default(self): return {"state": FREE, "generation": 0, "updated_at": self.clock(), "rdp_latched": False, "owner": None}
    @staticmethod
    def _number(value): return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)

    def _open_lock_file(self):
        """Open the stable lock byte without append semantics on Windows."""
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        return os.fdopen(fd, "r+b")

    def _assert_real_root(self):
        if _windows_reparse_point(self.root): raise LeaseError("lease root must not be a Windows reparse point")

    @contextlib.contextmanager
    def _locked(self):
        self._assert_real_root()
        self.root.mkdir(parents=True, exist_ok=True)
        self._assert_real_root()
        with self._open_lock_file() as handle:
            if os.name == "nt":
                import msvcrt
                # msvcrt.locking locks from the current file position.  The
                # sentinel byte and both operations must therefore be offset 0.
                # Acquire before reading: another process may hold the byte,
                # and Windows can reject an unlocked read of that sharing mode.
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                try:
                    handle.seek(0)
                    if handle.read(1) != b"0":
                        handle.seek(0); handle.write(b"0"); handle.truncate(1); handle.flush()
                    yield
                finally:
                    handle.seek(0); msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                try: yield
                finally: fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def _read(self):
        if not self.path.exists(): return self._default()
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
            valid = (isinstance(value, dict) and value.get("state") in STATES and isinstance(value.get("generation"), int)
                and not isinstance(value["generation"], bool) and value["generation"] >= 0 and self._number(value.get("updated_at"))
                and isinstance(value.get("rdp_latched"), bool) and (value.get("owner") is None or (isinstance(value["owner"], str) and OWNER_RE.fullmatch(value["owner"]))))
            if not valid: raise ValueError("invalid schema")
            return value
        except (OSError, ValueError, json.JSONDecodeError) as exc: raise LeaseError("lease state is malformed; refusing control") from exc

    def _write(self, value):
        value["updated_at"] = self.clock(); fd, name = tempfile.mkstemp(prefix=".ui-lease-", dir=self.root)
        try:
            os.close(fd); os.chmod(name, 0o600); pathlib.Path(name).write_text(json.dumps(value, sort_keys=True), encoding="utf-8"); os.replace(name, self.path)
        finally:
            if os.path.exists(name): os.unlink(name)

    def _suspend_if_needed(self, value):
        now = self.clock()
        if not self._number(now) or now < value["updated_at"]: raise LeaseError("clock regression is unsafe; refusing control")
        try: human, rdp = self.probe.human_input_fresh(), self.probe.rdp_active()
        except Exception as exc:
            if value["state"] == AGENT_OWNED:
                value.update(state=HUMAN_OWNED, owner=None); self._write(value)
            raise LeaseError("platform safety probe failed; control suspended") from exc
        stale = value["state"] == AGENT_OWNED and now - value["updated_at"] > self.stale_seconds
        if human or rdp or stale:
            value.update(state=HUMAN_OWNED, owner=None, rdp_latched=value["rdp_latched"] or rdp); self._write(value)
        return value

    def status(self):
        with self._locked():
            value = self._read()
            if not self.path.exists(): self._write(value)
            return self._suspend_if_needed(value)
    def acquire(self, owner="agent"):
        if not isinstance(owner, str) or not OWNER_RE.fullmatch(owner): raise LeaseError("owner must be bounded safe ASCII")
        with self._locked():
            value = self._suspend_if_needed(self._read())
            if value["state"] != FREE or value["rdp_latched"]: raise LeaseError("console is not available for agent control")
            value.update(state=AGENT_OWNED, owner=owner, generation=value["generation"] + 1); self._write(value); return value
    def heartbeat(self, generation):
        if not isinstance(generation, int) or isinstance(generation, bool) or generation < 0: raise LeaseError("generation must be a non-negative integer")
        with self._locked():
            value = self._suspend_if_needed(self._read())
            if value["state"] != AGENT_OWNED or value["generation"] != generation: raise LeaseError("lease is not owned by this agent")
            self._write(value); return value
    def release(self, generation):
        if not isinstance(generation, int) or isinstance(generation, bool) or generation < 0: raise LeaseError("generation must be a non-negative integer")
        with self._locked():
            # A release must never overwrite a contemporaneous human/RDP
            # takeover or a failed safety probe with FREE.
            value = self._suspend_if_needed(self._read())
            if value["state"] != AGENT_OWNED or value["generation"] != generation: raise LeaseError("lease is not owned by this agent")
            value.update(state=FREE, owner=None); self._write(value); return value
    def rdp_suspend(self):
        with self._locked():
            value = self._read(); value.update(state=HUMAN_OWNED, owner=None, rdp_latched=True); self._write(value); return value
    def recover_ready(self):
        with self._locked():
            value = self._read()
            try:
                if self.probe.rdp_active():
                    value.update(state=HUMAN_OWNED, owner=None, rdp_latched=True); self._write(value)
                    raise LeaseError("RDP remains active or the active VPS virtual-console monitor/Control Center is not ready")
                if not self.probe.console_ready(): raise LeaseError("RDP remains active or the active VPS virtual-console monitor/Control Center is not ready")
                if self.probe.human_input_fresh(): raise LeaseError("fresh human input requires human ownership")
            except LeaseError: raise
            except Exception as exc: raise LeaseError("readiness probes failed") from exc
            value.update(state=FREE, owner=None, rdp_latched=False); self._write(value); return value

def main(argv=None):
    if not _standalone_cli_allowed():
        print("ERROR: bundled lease CLI is not an authorized maintenance entrypoint", file=sys.stderr)
        return 2
    parser = argparse.ArgumentParser(); parser.add_argument("--root", default=str(DEFAULT_ROOT))
    # Agent ownership is intentionally unavailable over this standalone CLI.
    # The mandatory recording broker acquires, heartbeats, and releases in one
    # process so a caller cannot obtain an automation lease without capture.
    parser.add_argument("command", choices=["status", "monitor-once", "monitor", "rdp-suspend", "recover-ready"])
    parser.add_argument("--interval", type=float, default=0.1)
    args = parser.parse_args(argv); store = LeaseStore(args.root)
    try:
        if args.command == "monitor":
            if not math.isfinite(args.interval) or not 0.05 <= args.interval <= 60: raise LeaseError("monitor interval must be 0.05..60 seconds")
            while True: store.status(); time.sleep(args.interval)
        methods = {"status": store.status, "monitor-once": store.status, "rdp-suspend": store.rdp_suspend, "recover-ready": store.recover_ready}
        print(json.dumps(methods[args.command](), sort_keys=True)); return 0
    except (LeaseError, TypeError, ValueError) as exc:
        print("ERROR: " + str(exc), file=sys.stderr); return 2
if __name__ == "__main__": raise SystemExit(main())
