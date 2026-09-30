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
    "row_capture", "raw_view_capture", "serialization",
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
    raw_reserved_master_label_count: int
    raw_reserved_follower_label_count: int
    raw_es_instrument_label_count: int
    raw_on_state_count: int
    raw_off_state_count: int
    authoritative_route: bool = False
    complete: bool = False


def _validate_route_diagnostic(value: object) -> ReservedRouteDiagnostic:
    required = {"version", "status", "authoritative_route", "complete",
                "reserved_master_selected", "es_instrument_selected",
                "reserved_follower_label_count", "on_state_count", "off_state_count",
                "raw_reserved_master_label_count", "raw_reserved_follower_label_count",
                "raw_es_instrument_label_count", "raw_on_state_count", "raw_off_state_count"}
    if (type(value) is not dict or set(value) != required or value["version"] != 1
            or value["status"] != "bounded_diagnostic_only"
            or value["authoritative_route"] is not False or value["complete"] is not False
            or type(value["reserved_master_selected"]) is not bool
            or type(value["es_instrument_selected"]) is not bool):
        raise ScopedInspectionError("validation_route_diagnostic")
    counts = ("reserved_follower_label_count", "on_state_count", "off_state_count")
    raw_counts = ("raw_reserved_master_label_count", "raw_reserved_follower_label_count",
                  "raw_es_instrument_label_count", "raw_on_state_count", "raw_off_state_count")
    if (any(type(value[key]) is not int or not 0 <= value[key] <= 96 for key in counts)
            or any(type(value[key]) is not int or not 0 <= value[key] <= 256 for key in raw_counts)):
        raise ScopedInspectionError("validation_route_diagnostic")
    return ReservedRouteDiagnostic(
        reserved_master_selected=value["reserved_master_selected"],
        es_instrument_selected=value["es_instrument_selected"],
        reserved_follower_label_count=value["reserved_follower_label_count"],
        on_state_count=value["on_state_count"],
        off_state_count=value["off_state_count"],
        raw_reserved_master_label_count=value["raw_reserved_master_label_count"],
        raw_reserved_follower_label_count=value["raw_reserved_follower_label_count"],
        raw_es_instrument_label_count=value["raw_es_instrument_label_count"],
        raw_on_state_count=value["raw_on_state_count"],
        raw_off_state_count=value["raw_off_state_count"],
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
                "reserved_route_diagnostic", "raw_view", "tab_inventory", "captured_at"}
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
    _validate_raw_view(data["raw_view"])
    _validate_tab_inventory(data["tab_inventory"])
    _validate_route_diagnostic(data["reserved_route_diagnostic"])
    return data


RAW_CONTROL_TYPES = frozenset({
    "Window", "Pane", "Custom", "Button", "CheckBox", "RadioButton", "Text", "Edit",
    "ComboBox", "Tab", "TabItem", "Group", "DataGrid", "DataItem", "Row", "Table",
    "Header", "HeaderItem", "List", "ListItem", "Tree", "TreeItem", "Menu", "MenuItem",
    "ToolBar", "ScrollBar", "Separator", "Image", "Hyperlink", "Document", "Other",
})
RAW_PATTERNS = frozenset({
    "Invoke", "Toggle", "Selection", "SelectionItem", "Value", "RangeValue", "Text",
    "LegacyIAccessible", "ExpandCollapse", "Grid", "GridItem", "Table", "TableItem",
    "Scroll", "ScrollItem", "Window",
})
RAW_MARKERS = {None, "reserved_master", "reserved_follower", "es_instrument"}
SAFE_NAME_KINDS = frozenset({
    "empty", "whitespace_only", "exact_on", "exact_off", "space_padded_on", "space_padded_off", "other",
})


def _validate_raw_view(value: object) -> None:
    if type(value) is not list or not 1 <= len(value) <= 256:
        raise ScopedInspectionError("validation_raw_view")
    required = {"parent_index", "depth", "control_type", "class_name", "class_token",
                "automation_id", "automation_id_token", "name_token", "value_token",
                "known_marker", "safe_name_kind", "state", "patterns"}
    depths: list[int] = []
    for index, node in enumerate(value):
        if type(node) is not dict or set(node) != required:
            raise ScopedInspectionError("validation_raw_view")
        parent, depth = node["parent_index"], node["depth"]
        if (type(depth) is not int or not 0 <= depth < 256
                or (index == 0 and (parent is not None or depth != 0))
                or (index > 0 and (type(parent) is not int or not 0 <= parent < index
                                   or depth != depths[parent] + 1))):
            raise ScopedInspectionError("validation_raw_view")
        depths.append(depth)
        if not isinstance(node["control_type"], str) or node["control_type"] not in RAW_CONTROL_TYPES:
            raise ScopedInspectionError("validation_raw_view")
        if not isinstance(node["name_token"], str) or not TOKEN.fullmatch(node["name_token"]):
            raise ScopedInspectionError("validation_redaction")
        if node["value_token"] is not None and (not isinstance(node["value_token"], str)
                                                 or not TOKEN.fullmatch(node["value_token"])):
            raise ScopedInspectionError("validation_redaction")
        for label_key, token_key, allowed in (
            ("class_name", "class_token", ALLOWED_CLASSES),
            ("automation_id", "automation_id_token", ALLOWED_AUTOMATION_IDS),
        ):
            label, token = node[label_key], node[token_key]
            if label is not None and (not isinstance(label, str) or label not in allowed or token is not None):
                raise ScopedInspectionError("validation_redaction")
            if token is not None and (label is not None or not isinstance(token, str) or not TOKEN.fullmatch(token)):
                raise ScopedInspectionError("validation_redaction")
        if ((node["known_marker"] is not None
             and (not isinstance(node["known_marker"], str) or node["known_marker"] not in RAW_MARKERS))
                or (node["state"] is not None
                    and (not isinstance(node["state"], str) or node["state"] not in ("ON", "OFF")))
                or not isinstance(node["safe_name_kind"], str)
                or node["safe_name_kind"] not in SAFE_NAME_KINDS):
            raise ScopedInspectionError("validation_raw_view")
        patterns = node["patterns"]
        if (type(patterns) is not list or len(patterns) > len(RAW_PATTERNS)
                or any(not isinstance(pattern, str) or pattern not in RAW_PATTERNS for pattern in patterns)
                or len(set(patterns)) != len(patterns)):
            raise ScopedInspectionError("validation_raw_view")


def _validate_tab_inventory(value: object) -> None:
    if type(value) is not list or len(value) > 128:
        raise ScopedInspectionError("validation_tab_inventory")
    required = {"name_token", "control_type", "class_name", "class_token", "automation_id",
                "automation_id_token", "selection_pattern_available", "selected", "patterns"}
    for item in value:
        if type(item) is not dict or set(item) != required:
            raise ScopedInspectionError("validation_tab_inventory")
        if not isinstance(item["name_token"], str) or not TOKEN.fullmatch(item["name_token"]):
            raise ScopedInspectionError("validation_redaction")
        if not isinstance(item["control_type"], str) or item["control_type"] not in RAW_CONTROL_TYPES:
            raise ScopedInspectionError("validation_tab_inventory")
        for label_key, token_key, allowed in (
            ("class_name", "class_token", ALLOWED_CLASSES),
            ("automation_id", "automation_id_token", ALLOWED_AUTOMATION_IDS),
        ):
            label, token = item[label_key], item[token_key]
            if label is not None and (not isinstance(label, str) or label not in allowed or token is not None):
                raise ScopedInspectionError("validation_redaction")
            if token is not None and (label is not None or not isinstance(token, str) or not TOKEN.fullmatch(token)):
                raise ScopedInspectionError("validation_redaction")
        available, selected = item["selection_pattern_available"], item["selected"]
        if (type(available) is not bool or (available and type(selected) is not bool)
                or (not available and selected is not None)):
            raise ScopedInspectionError("validation_tab_inventory")
        patterns = item["patterns"]
        if (type(patterns) is not list or any(not isinstance(p, str) or p not in RAW_PATTERNS for p in patterns)
                or len(set(patterns)) != len(patterns)):
            raise ScopedInspectionError("validation_tab_inventory")
