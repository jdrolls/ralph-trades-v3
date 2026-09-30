#!/usr/bin/env python3
"""Attended, read-only inspection of the selected copier tab.

This is a diagnostic observer.  It deliberately cannot establish topology
authority or perform a copier action; the recorder/lease is the caller's
custody boundary.
"""
from __future__ import annotations

import json
import math
from pathlib import Path
import re
import subprocess
import threading
from dataclasses import dataclass

MAX_BYTES = 131072
DEADLINE_SECONDS = 12
MAX_DIAGNOSTIC_BYTES = 128
POWERSHELL = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
CHILD = Path(__file__).resolve().parent / "ninjatrader-provisioning/Inspect-RalphScopedCopierDiscovery.ps1"
SAFE = re.compile(r"^[A-Za-z_#][A-Za-z0-9_.:#-]{0,127}$")
TOKEN = re.compile(r"^[0-9a-f]{64}$")
STATES = {None, "ON", "OFF"}
ALLOWED_CLASSES = frozenset({
    "ApexCopierTab", "ScrollViewer", "Text", "Grid", "TabItem", "Tab",
    "DataGrid", "DataGridRow", "Button", "ComboBox", "ListView", "ListBox",
    "ContentPresenter", "Border",
})
ALLOWED_AUTOMATION_IDS = frozenset({"accountSelector", "InstrumentSelector"})
HWND_MASK = 0xFFFFFFFF
FAILURE_STAGES = frozenset({
    "identity", "identity_revalidation", "automation_init", "window_binding",
    "window_fromhandle_error", "window_root_missing", "window_provider_read_error",
    "window_process_mismatch", "window_control_type_pane", "window_control_type_custom",
    "window_control_type_other", "tab_discovery",
    "scope_discovery", "account_selector", "instrument_selector",
    "row_capture", "serialization",
})


class ScopedInspectionError(ValueError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class ReservedRouteDiagnostic:
    """Typed bounded UI facts for the reserved simulation route.

    These facts are deliberately insufficient to establish copier topology:
    the scoped tree is partial and the label/state counts are not row-bound.
    """

    reserved_master_selected: bool
    es_instrument_selected: bool
    reserved_follower_label_count: int
    on_state_count: int
    off_state_count: int
    authoritative_route: bool = False
    complete: bool = False


def _validate_route_diagnostic(value: object) -> ReservedRouteDiagnostic:
    required = {"version", "status", "authoritative_route", "complete",
                "reserved_master_selected", "es_instrument_selected",
                "reserved_follower_label_count", "on_state_count", "off_state_count"}
    if (type(value) is not dict or set(value) != required or value["version"] != 1
            or value["status"] != "bounded_diagnostic_only"
            or value["authoritative_route"] is not False or value["complete"] is not False
            or type(value["reserved_master_selected"]) is not bool
            or type(value["es_instrument_selected"]) is not bool):
        raise ScopedInspectionError("validation_route_diagnostic")
    counts = ("reserved_follower_label_count", "on_state_count", "off_state_count")
    if any(type(value[key]) is not int or not 0 <= value[key] <= 96 for key in counts):
        raise ScopedInspectionError("validation_route_diagnostic")
    return ReservedRouteDiagnostic(
        reserved_master_selected=value["reserved_master_selected"],
        es_instrument_selected=value["es_instrument_selected"],
        reserved_follower_label_count=value["reserved_follower_label_count"],
        on_state_count=value["on_state_count"],
        off_state_count=value["off_state_count"],
    )


def _normalized_hwnd(value: int) -> int:
    return value & HWND_MASK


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
            "-ExpectedStartTicks", start_ticks, "-WindowHandle", str(_normalized_hwnd(window_handle))]


def read_child(*identity: object) -> bytes:
    """Run the fixed child without creating a terminal over the recorded UI."""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        child = subprocess.Popen(command(*identity), stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 shell=False, creationflags=flags)
    except (OSError, ValueError):
        raise ScopedInspectionError("child_start") from None
    data: list[bytes] = []
    diagnostic: list[bytes] = []
    def drain(stream: object, target: list[bytes], limit: int) -> None:
        assert hasattr(stream, "read")
        target.append(stream.read(limit + 1))
    out_reader = threading.Thread(target=drain, args=(child.stdout, data, MAX_BYTES), daemon=True)
    err_reader = threading.Thread(target=drain, args=(child.stderr, diagnostic, MAX_DIAGNOSTIC_BYTES), daemon=True)
    out_reader.start(); err_reader.start()
    try:
        child.wait(timeout=DEADLINE_SECONDS)
    except subprocess.TimeoutExpired:
        child.kill(); child.wait(timeout=3)
        raise ScopedInspectionError("child_timeout") from None
    out_reader.join(timeout=3); err_reader.join(timeout=3)
    if out_reader.is_alive() or err_reader.is_alive() or not data or len(data[0]) > MAX_BYTES:
        raise ScopedInspectionError("child_output_bound")
    if child.returncode:
        code = _failure_code(diagnostic[0] if diagnostic else b"")
        raise ScopedInspectionError(code)
    if diagnostic and diagnostic[0]:
        raise ScopedInspectionError("child_failure")
    return data[0]


def _failure_code(raw: bytes) -> str:
    """Accept only the child's fixed stage vocabulary; discard all other diagnostics."""
    prefix = b"scoped_copier_failure:"
    if len(raw) <= MAX_DIAGNOSTIC_BYTES and raw.startswith(prefix):
        suffix = raw[len(prefix):]
        for stage in FAILURE_STAGES:
            if suffix == stage.encode("ascii"):
                return f"child_{stage}"
    return "child_failure"


def _bounds(value: object) -> None:
    if value is None:
        return
    if (type(value) is not dict or set(value) != {"x", "y", "width", "height"}
            or any(type(value[k]) not in (int, float) or not math.isfinite(value[k]) for k in value)
            or not -10000 <= value["x"] <= 10000 or not -10000 <= value["y"] <= 10000
            or not 0 < value["width"] <= 10000 or not 0 < value["height"] <= 10000):
        raise ScopedInspectionError("validation_bounds")


def validate(raw: bytes, process_id: int, session_id: int, start_ticks: str, window_handle: int) -> dict:
    try:
        data = json.loads(raw)
    except (TypeError, ValueError, UnicodeDecodeError):
        raise ScopedInspectionError("validation_schema") from None
    required = {"version", "status", "authoritative_topology", "complete", "process_id",
                "session_id", "process_start_ticks", "window_handle", "selected_tab_class",
                "master_selection_count", "master_selection_token", "instrument_token", "rows",
                "reserved_route_diagnostic", "captured_at"}
    if (type(data) is not dict or set(data) != required or data["version"] != 1
            or data["status"] != "scoped_discovery" or data["authoritative_topology"] is not False
            or data["complete"] is not False or data["process_id"] != process_id
            or data["session_id"] != session_id or data["process_start_ticks"] != start_ticks
            or data["window_handle"] != _normalized_hwnd(window_handle) or data["selected_tab_class"] != "ApexCopierTab"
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
            if key == "class_name" and row.get(key) is not None and row[key] not in ALLOWED_CLASSES:
                raise ScopedInspectionError("validation_redaction")
            if key == "automation_id" and row.get(key) is not None and row[key] not in ALLOWED_AUTOMATION_IDS:
                raise ScopedInspectionError("validation_redaction")
        if row.get("value_token") is not None and (not isinstance(row["value_token"], str) or not TOKEN.fullmatch(row["value_token"])):
            raise ScopedInspectionError("validation_redaction")
        _bounds(row.get("bounds"))
    _validate_route_diagnostic(data["reserved_route_diagnostic"])
    return data
