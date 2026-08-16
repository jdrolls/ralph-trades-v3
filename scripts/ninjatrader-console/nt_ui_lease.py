#!/usr/bin/env python3
"""Fail-closed ownership lease for NinjaTrader's interactive Windows desktop."""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import json
import math
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Callable, Iterator, Mapping, Optional

FREE = "FREE"
AGENT_OWNED = "AGENT_OWNED"
HUMAN_OWNED = "HUMAN_OWNED"
STATES = frozenset((FREE, AGENT_OWNED, HUMAN_OWNED))
MAX_OWNER_LENGTH = 128
MAX_FUTURE_SKEW_SECONDS = 5.0
DEFAULT_STALE_SECONDS = 30.0
NO_CONSOLE_SESSION = 0xFFFFFFFF
SAFE_OWNER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@/+-]{0,127}$")


class LeaseError(RuntimeError):
    """A safety invariant prevented lease use."""


def _number(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise LeaseError(f"{name} must be a finite number")
    result = float(value)
    if not math.isfinite(result):
        raise LeaseError(f"{name} must be a finite number")
    return result


def validate_owner(owner: object) -> str:
    if not isinstance(owner, str) or not SAFE_OWNER.fullmatch(owner):
        raise LeaseError("owner must be bounded safe ASCII")
    return owner


def validate_generation(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise LeaseError("generation must be a nonnegative integer")
    return value


def validate_state(raw: Mapping[str, object], now: float, stale_seconds: float) -> dict:
    if not isinstance(raw, Mapping):
        raise LeaseError("lease state must be an object")
    state = raw.get("state")
    if state not in STATES:
        raise LeaseError("unknown lease state")
    generation = validate_generation(raw.get("generation"))
    updated_at = _number(raw.get("updated_at"), "updated_at")
    observed_at = _number(raw.get("observed_at"), "observed_at")
    if updated_at > now + MAX_FUTURE_SKEW_SECONDS or observed_at > now + MAX_FUTURE_SKEW_SECONDS:
        raise LeaseError("lease timestamp is in the future")
    if observed_at < updated_at:
        raise LeaseError("lease clock regressed")
    owner = raw.get("owner")
    if state == AGENT_OWNED:
        validate_owner(owner)
        if now - observed_at > stale_seconds:
            raise LeaseError("agent lease is stale")
    elif owner is not None:
        raise LeaseError("non-agent state cannot carry an owner")
    return dict(raw, state=state, generation=generation, updated_at=updated_at,
                observed_at=observed_at, owner=owner)


def default_state(now: float = 0.0) -> dict:
    return {"state": FREE, "owner": None, "generation": 0,
            "updated_at": float(now), "observed_at": float(now), "reason": "initialized"}


def default_state_path() -> Path:
    root = Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData"))
    return root / "Ralph" / "SharedConsole" / "lease.json"


@contextlib.contextmanager
def _file_lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+b")
    try:
        if os.name == "nt":
            import msvcrt
            if handle.seek(0, os.SEEK_END) == 0:
                handle.write(b"\0"); handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()


class LeaseStore:
    """Locked, atomic JSON store with injectable clock and desktop probes."""

    def __init__(self, path: Optional[Path] = None, *, clock: Callable[[], float] = time.time,
                 stale_seconds: float = DEFAULT_STALE_SECONDS,
                 human_input_active: Optional[Callable[[], bool]] = None,
                 rdp_active: Optional[Callable[[], bool]] = None,
                 console_ready: Optional[Callable[[], bool]] = None):
        self.path = Path(path or default_state_path())
        self.lock_path = self.path.with_suffix(self.path.suffix + ".lock")
        self.clock = clock
        self.stale_seconds = _number(stale_seconds, "stale_seconds")
        if self.stale_seconds <= 0:
            raise LeaseError("stale_seconds must be positive")
        self.human_input_active = human_input_active or windows_human_input_active
        self.rdp_active = rdp_active or windows_rdp_active
        self.console_ready = console_ready or windows_console_ready

    def _read_unlocked(self, now: float) -> dict:
        if not self.path.exists():
            return default_state(now)
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise LeaseError(f"malformed lease state: {exc}") from exc
        return validate_state(raw, now, self.stale_seconds)

    def _write_unlocked(self, state: Mapping[str, object]) -> dict:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(dict(state), sort_keys=True, separators=(",", ":")) + "\n"
        fd, temporary = tempfile.mkstemp(prefix=self.path.name + ".", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temporary)
        return dict(state)

    def status(self) -> dict:
        with _file_lock(self.lock_path):
            return self._read_unlocked(self.clock())

    def _transition(self, state: dict, target: str, reason: str, *, owner: Optional[str] = None) -> dict:
        now = _number(self.clock(), "clock")
        return self._write_unlocked({"state": target, "owner": owner,
            "generation": state["generation"] + 1, "updated_at": now,
            "observed_at": now, "reason": reason})

    def _latch_human_unlocked(self, state: dict, reason: str) -> dict:
        if state["state"] == HUMAN_OWNED and state.get("reason") == reason:
            return state
        return self._transition(state, HUMAN_OWNED, reason)

    def acquire(self, owner: str) -> dict:
        owner = validate_owner(owner)
        with _file_lock(self.lock_path):
            now = self.clock()
            state = self._read_unlocked(now)
            try:
                if self.rdp_active():
                    self._latch_human_unlocked(state, "active_rdp")
                    raise LeaseError("active RDP session blocks acquisition")
                if self.human_input_active():
                    self._latch_human_unlocked(state, "recent_human_input")
                    raise LeaseError("recent human input blocks acquisition")
            except LeaseError:
                raise
            except Exception as exc:
                self._latch_human_unlocked(state, "probe_error")
                raise LeaseError(f"desktop probe failed: {exc}") from exc
            if state["state"] != FREE:
                raise LeaseError(f"lease is {state['state']}")
            return self._transition(state, AGENT_OWNED, "agent_acquire", owner=owner)

    def heartbeat(self, owner: str, generation: int) -> dict:
        owner, generation = validate_owner(owner), validate_generation(generation)
        with _file_lock(self.lock_path):
            state = self._read_unlocked(self.clock())
            if state["state"] != AGENT_OWNED or state["owner"] != owner or state["generation"] != generation:
                raise LeaseError("lease owner or generation mismatch")
            now = _number(self.clock(), "clock")
            state["observed_at"] = now
            return self._write_unlocked(state)

    def release(self, owner: str, generation: int) -> dict:
        owner, generation = validate_owner(owner), validate_generation(generation)
        with _file_lock(self.lock_path):
            state = self._read_unlocked(self.clock())
            if state["state"] != AGENT_OWNED or state["owner"] != owner or state["generation"] != generation:
                raise LeaseError("lease owner or generation mismatch")
            return self._transition(state, FREE, "agent_release")

    def monitor_once(self) -> dict:
        with _file_lock(self.lock_path):
            state = self._read_unlocked(self.clock())
            if state["state"] != AGENT_OWNED:
                return state
            try:
                if self.rdp_active():
                    return self._latch_human_unlocked(state, "active_rdp")
                if self.human_input_active():
                    return self._latch_human_unlocked(state, "recent_human_input")
            except Exception as exc:
                self._latch_human_unlocked(state, "probe_error")
                raise LeaseError(f"desktop probe failed: {exc}") from exc
            state["observed_at"] = _number(self.clock(), "clock")
            return self._write_unlocked(state)

    def suspend_for_rdp(self) -> dict:
        with _file_lock(self.lock_path):
            state = self._read_unlocked(self.clock())
            return self._latch_human_unlocked(state, "rdp_suspended")

    def recover_console(self) -> dict:
        with _file_lock(self.lock_path):
            state = self._read_unlocked(self.clock())
            try:
                if self.rdp_active():
                    raise LeaseError("RDP remains active")
                if not self.console_ready():
                    raise LeaseError("interactive NinjaTrader console is not ready")
            except LeaseError:
                raise
            except Exception as exc:
                raise LeaseError(f"console readiness probe failed: {exc}") from exc
            return self._transition(state, FREE, "explicit_console_recovery")


def windows_human_input_active(max_idle_seconds: float = 1.0) -> bool:
    if os.name != "nt":
        raise LeaseError("GetLastInputInfo is only available on Windows")
    class LASTINPUTINFO(ctypes.Structure):
        _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]
    info = LASTINPUTINFO(ctypes.sizeof(LASTINPUTINFO), 0)
    if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
        raise LeaseError("GetLastInputInfo failed")
    elapsed_ms = (ctypes.windll.kernel32.GetTickCount() - info.dwTime) & 0xFFFFFFFF
    return elapsed_ms <= max_idle_seconds * 1000


def windows_rdp_active() -> bool:
    if os.name != "nt":
        raise LeaseError("RDP probe is only available on Windows")
    class WTS_SESSION_INFO(ctypes.Structure):
        _fields_ = [("SessionId", ctypes.c_uint), ("pWinStationName", ctypes.c_wchar_p), ("State", ctypes.c_int)]
    sessions = ctypes.POINTER(WTS_SESSION_INFO)()
    count = ctypes.c_uint()
    wts = ctypes.windll.wtsapi32
    if not wts.WTSEnumerateSessionsW(0, 0, 1, ctypes.byref(sessions), ctypes.byref(count)):
        raise LeaseError("WTSEnumerateSessions failed")
    try:
        for index in range(count.value):
            item = sessions[index]
            if item.State != 0:  # WTSActive
                continue
            buffer = ctypes.c_void_p(); size = ctypes.c_uint()
            if not wts.WTSQuerySessionInformationW(0, item.SessionId, 16, ctypes.byref(buffer), ctypes.byref(size)):
                raise LeaseError("WTSClientProtocolType probe failed")
            try:
                protocol = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ushort)).contents.value
                if protocol != 0:  # zero is the physical console; nonzero is remote
                    return True
            finally:
                wts.WTSFreeMemory(buffer)
        return False
    finally:
        wts.WTSFreeMemory(sessions)


def windows_console_ready() -> bool:
    if os.name != "nt":
        raise LeaseError("console probe is only available on Windows")
    active = ctypes.windll.kernel32.WTSGetActiveConsoleSessionId()
    process = ctypes.c_uint()
    if active == NO_CONSOLE_SESSION or not ctypes.windll.kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(process)):
        return False
    if process.value != active:
        return False
    found = []
    callback_type = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def inspect(hwnd, _):
        if not ctypes.windll.user32.IsWindowVisible(hwnd):
            return True
        title = ctypes.create_unicode_buffer(512)
        klass = ctypes.create_unicode_buffer(256)
        ctypes.windll.user32.GetWindowTextW(hwnd, title, len(title))
        ctypes.windll.user32.GetClassNameW(hwnd, klass, len(klass))
        if "ninjatrader" in title.value.lower() and "control center" in title.value.lower() and klass.value:
            found.append(True)
            return False
        return True
    ctypes.windll.user32.EnumWindows(callback_type(inspect), 0)
    return bool(found)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    parser.add_argument("--state-path", type=Path, default=default_state_path())
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status")
    acquire = sub.add_parser("acquire"); acquire.add_argument("--owner", required=True)
    for name in ("heartbeat", "release"):
        item = sub.add_parser(name); item.add_argument("--owner", required=True); item.add_argument("--generation", required=True, type=int)
    sub.add_parser("monitor-once")
    monitor = sub.add_parser("monitor"); monitor.add_argument("--interval", type=float, default=0.1)
    sub.add_parser("rdp-suspend")
    sub.add_parser("recover-console")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = _parser().parse_args(argv)
    store = LeaseStore(args.state_path)
    try:
        if args.command == "status": result = store.status()
        elif args.command == "acquire": result = store.acquire(args.owner)
        elif args.command == "heartbeat": result = store.heartbeat(args.owner, args.generation)
        elif args.command == "release": result = store.release(args.owner, args.generation)
        elif args.command == "monitor-once": result = store.monitor_once()
        elif args.command == "rdp-suspend": result = store.suspend_for_rdp()
        elif args.command == "recover-console": result = store.recover_console()
        else:
            if args.interval < 0.05 or args.interval > 5.0 or not math.isfinite(args.interval):
                raise LeaseError("monitor interval must be between 0.05 and 5 seconds")
            while True:
                store.monitor_once()
                time.sleep(args.interval)
        print(json.dumps(result, sort_keys=True))
        return 0
    except (LeaseError, OSError) as exc:
        print(f"ERROR: {exc}", file=os.sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
