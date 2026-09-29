#!/usr/bin/env python3
"""Attended, read-only inspection of the selected copier tab.

This is a diagnostic observer.  It deliberately cannot establish topology
authority or perform a copier action; the recorder/lease is the caller's
custody boundary.
"""
from __future__ import annotations

import ctypes
import json
import math
import os
from pathlib import Path
import re
import subprocess
import threading

MAX_BYTES = 131072
DEADLINE_SECONDS = 12
POWERSHELL = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
CHILD = Path(__file__).resolve().parent / "ninjatrader-provisioning/Inspect-RalphScopedCopierDiscovery.ps1"
SAFE = re.compile(r"^[A-Za-z_#][A-Za-z0-9_.:#-]{0,127}$")
TOKEN = re.compile(r"^[0-9a-f]{64}$")
STATES = {None, "ON", "OFF"}


class ScopedInspectionError(ValueError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def command(process_id: int, session_id: int, start_ticks: str, window_handle: int) -> list[str]:
    if type(process_id) is not int or not 1 <= process_id <= 2_147_483_647:
        raise ValueError("invalid process identity")
    if type(session_id) is not int or not 1 <= session_id <= 2_147_483_647:
        raise ValueError("invalid session identity")
    if type(window_handle) is not int or not 1 <= window_handle <= 9_223_372_036_854_775_807:
        raise ValueError("invalid window identity")
    if not isinstance(start_ticks, str) or not re.fullmatch(r"[0-9]{16,19}", start_ticks):
        raise ValueError("invalid process start identity")
    return [POWERSHELL, "-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(CHILD),
            "-ExpectedProcessId", str(process_id), "-ExpectedSessionId", str(session_id),
            "-ExpectedStartTicks", start_ticks, "-WindowHandle", str(window_handle)]


def read_child(*identity: object) -> bytes:
    """Run the fixed child without creating a terminal over the recorded UI."""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        child = subprocess.Popen(command(*identity), stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                 shell=False, creationflags=flags)
    except (OSError, ValueError):
        raise ScopedInspectionError("child_start") from None
    data: list[bytes] = []
    def drain() -> None:
        assert child.stdout is not None
        data.append(child.stdout.read(MAX_BYTES + 1))
    reader = threading.Thread(target=drain, daemon=True)
    reader.start()
    try:
        child.wait(timeout=DEADLINE_SECONDS)
    except subprocess.TimeoutExpired:
        child.kill(); child.wait(timeout=3)
        raise ScopedInspectionError("child_timeout") from None
    reader.join(timeout=3)
    if reader.is_alive() or not data or len(data[0]) > MAX_BYTES:
        raise ScopedInspectionError("child_output_bound")
    if child.returncode:
        raise ScopedInspectionError("child_failure")
    return data[0]


def _bounds(value: object) -> None:
    if value is None:
        return
    if (type(value) is not dict or set(value) != {"x", "y", "width", "height"}
            or any(type(value[k]) not in (int, float) or not math.isfinite(value[k]) for k in value)
            or not -10000 <= value["x"] <= 10000 or not -10000 <= value["y"] <= 10000
            or not 1 <= value["width"] <= 10000 or not 1 <= value["height"] <= 10000):
        raise ScopedInspectionError("validation_bounds")


def validate(raw: bytes, process_id: int, session_id: int, start_ticks: str, window_handle: int) -> dict:
    try:
        data = json.loads(raw)
    except (TypeError, ValueError, UnicodeDecodeError):
        raise ScopedInspectionError("validation_schema") from None
    required = {"version", "status", "authoritative_topology", "complete", "process_id",
                "session_id", "process_start_ticks", "window_handle", "selected_tab_class",
                "master_selection_count", "master_selection_token", "instrument_token", "rows", "captured_at"}
    if (type(data) is not dict or set(data) != required or data["version"] != 1
            or data["status"] != "scoped_discovery" or data["authoritative_topology"] is not False
            or data["complete"] is not False or data["process_id"] != process_id
            or data["session_id"] != session_id or data["process_start_ticks"] != start_ticks
            or data["window_handle"] != window_handle or data["selected_tab_class"] != "ApexCopierTab"
            or type(data["master_selection_count"]) is not int or not 0 <= data["master_selection_count"] <= 1):
        raise ScopedInspectionError("validation_identity")
    for key in ("master_selection_token", "instrument_token"):
        if data[key] is not None and (not isinstance(data[key], str) or not TOKEN.fullmatch(data[key])):
            raise ScopedInspectionError("validation_redaction")
    if data["master_selection_count"] == 1 and data["master_selection_token"] is None:
        raise ScopedInspectionError("validation_redaction")
    rows = data["rows"]
    if type(rows) is not list or len(rows) > 96:
        raise ScopedInspectionError("validation_schema")
    allowed_row = {"name_token", "state", "class_name", "automation_id", "value_token", "bounds"}
    for row in rows:
        if type(row) is not dict or not allowed_row.issuperset(row) or "name_token" not in row or "state" not in row:
            raise ScopedInspectionError("validation_schema")
        if not isinstance(row["name_token"], str) or not TOKEN.fullmatch(row["name_token"]):
            raise ScopedInspectionError("validation_redaction")
        if row["state"] not in STATES:
            raise ScopedInspectionError("validation_schema")
        for key in ("class_name", "automation_id"):
            if row.get(key) is not None and (not isinstance(row[key], str) or not SAFE.fullmatch(row[key])):
                raise ScopedInspectionError("validation_redaction")
        if row.get("value_token") is not None and (not isinstance(row["value_token"], str) or not TOKEN.fullmatch(row["value_token"])):
            raise ScopedInspectionError("validation_redaction")
        _bounds(row.get("bounds"))
    return data


def focus_verified_window(window_handle: int, process_id: int) -> None:
    """Focus only the prevalidated root HWND; no child control is addressed."""
    if (os.name != "nt" or type(window_handle) is not int or type(process_id) is not int
            or window_handle < 1 or process_id < 1):
        raise ScopedInspectionError("focus_unavailable")
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
    user32.GetWindowThreadProcessId.restype = ctypes.c_ulong
    user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
    user32.SetForegroundWindow.restype = ctypes.c_bool
    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = ctypes.c_void_p
    owner = ctypes.c_ulong(0)
    thread_id = user32.GetWindowThreadProcessId(
        ctypes.c_void_p(window_handle), ctypes.byref(owner),
    )
    if not thread_id or owner.value != process_id:
        raise ScopedInspectionError("focus_identity")
    if not user32.SetForegroundWindow(ctypes.c_void_p(window_handle)):
        raise ScopedInspectionError("focus_failed")
    if int(user32.GetForegroundWindow() or 0) != window_handle:
        raise ScopedInspectionError("focus_not_custodied")
