#!/usr/bin/env python3
"""Bounded read-only inspection of an owned NinjaTrader error dialog."""
from __future__ import annotations

import json
import re
import subprocess
import threading
from pathlib import Path

MAX_BYTES = 131072
DEADLINE_SECONDS = 8
MAX_DIAGNOSTIC_BYTES = 128
POWERSHELL = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
CHILD = Path(__file__).resolve().parent / "ninjatrader-provisioning/Inspect-RalphKnownNtError.ps1"
TOKEN = re.compile(r"^[0-9a-f]{64}$")
CLASSIFICATIONS = {"known_administrators_only_order_error", "unknown"}
WINDOW_KINDS = {"apex_copier_v10_7_3", "control_center", "error", "other"}
SCOPE_KINDS = {"apex_copier_v10_7_3", "control_center", "none", "ambiguous"}
ROOT_STATUSES = {"verified", "unsupported", "ambiguous"}
MODAL_STATUSES = {"modal", "nonmodal", "unavailable"}
BUTTON_STATUSES = {"inspected", "not_applicable", "unavailable"}
TITLE_FORMS = {"compact", "spaced", "control_center", "none", "ambiguous"}
KNOWN_MESSAGE = re.compile(
    r"^(?P<account>[A-Za-z0-9][A-Za-z0-9_-]{0,63}), "
    r"Order can be placed by administrators only"
    r"(?:\r\naffected Order: Buy 2 Market)?$"
)


def classify_known_message(message: str) -> tuple[str, str | None]:
    """Return only a fixed classification and matched account for exact text."""
    if not isinstance(message, str) or len(message) > 2048:
        return "unknown", None
    match = KNOWN_MESSAGE.fullmatch(message)
    if not match:
        return "unknown", None
    return "known_administrators_only_order_error", match.group("account")


class KnownErrorInspectionError(ValueError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def command(process_id: int, session_id: int, start_ticks: str, window_handle: int) -> list[str]:
    # Reuse the same strict numeric identity grammar as the passive structure
    # inspector; this command has no operation, path, or HWND discovery input.
    import inspect_copier_structure as base
    args = base.command(process_id, session_id, start_ticks, window_handle)
    args[5] = str(CHILD)
    return args


def read_child(*identity: object) -> bytes:
    import inspect_copier_structure as base
    args = command(*identity)
    try:
        child = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, shell=False,
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, ValueError):
        raise KnownErrorInspectionError("child_start") from None
    output: list[bytes] = []
    error: list[bytes] = []
    def drain(stream, target, limit):
        target.append(stream.read(limit + 1))
    out = threading.Thread(target=drain, args=(child.stdout, output, MAX_BYTES), daemon=True)
    err = threading.Thread(target=drain, args=(child.stderr, error, MAX_DIAGNOSTIC_BYTES), daemon=True)
    out.start(); err.start()
    try:
        child.wait(timeout=DEADLINE_SECONDS)
    except subprocess.TimeoutExpired:
        child.kill(); child.wait(timeout=2)
        raise KnownErrorInspectionError("child_timeout") from None
    out.join(2); err.join(2)
    if out.is_alive() or err.is_alive() or not output or len(output[0]) > MAX_BYTES:
        raise KnownErrorInspectionError("child_output_bound")
    if child.returncode or (error and error[0]):
        raise KnownErrorInspectionError("child_failure")
    return output[0]


def validate(raw: bytes, process_id: int, session_id: int, start_ticks: str, window_handle: int) -> dict:
    try:
        value = json.loads(raw)
    except (TypeError, ValueError, UnicodeDecodeError):
        raise KnownErrorInspectionError("validation_schema") from None
    required = {"version", "status", "authoritative", "complete", "process_id", "session_id",
                "process_start_ticks", "window_handle", "root_kind", "root_status", "scope_root_kind",
                "scope_root_verified", "root_is_verified", "scope_root_hwnd", "scope_root_title_kind",
                "scope_root_title_form",
                "root_enabled", "window_count", "windows", "captured_at"}
    if (type(value) is not dict or set(value) != required or type(value["version"]) is not int or value["version"] != 1
            or value["status"] != "bounded_read_only_inspection" or value["authoritative"] is not False
            or value["complete"] is not False or value["process_id"] != process_id
            or value["session_id"] != session_id or value["process_start_ticks"] != start_ticks
            or value["window_handle"] != (window_handle & 0xFFFFFFFF)
            or not isinstance(value["root_kind"], str) or value["root_kind"] not in WINDOW_KINDS
            or not isinstance(value["root_status"], str) or value["root_status"] not in ROOT_STATUSES
            or not isinstance(value["scope_root_kind"], str) or value["scope_root_kind"] not in SCOPE_KINDS
            or not isinstance(value["scope_root_title_form"], str)
            or value["scope_root_title_form"] not in TITLE_FORMS
            or type(value["scope_root_verified"]) is not bool
            or type(value["root_is_verified"]) is not bool
            or value["root_is_verified"] != (value["root_status"] == "verified")
            or (value["scope_root_verified"] != (value["scope_root_kind"] in
                {"apex_copier_v10_7_3", "control_center"}))
            or (value["scope_root_verified"] != (type(value["scope_root_hwnd"]) is int))
            or (value["scope_root_hwnd"] is not None and
                (type(value["scope_root_hwnd"]) is not int or not 0 < value["scope_root_hwnd"] <= 0xFFFFFFFF))
            or (value["scope_root_title_kind"] != value["scope_root_kind"])
            or (value["scope_root_verified"] and value["scope_root_kind"] == "apex_copier_v10_7_3"
                and value["scope_root_title_form"] not in {"compact", "spaced"})
            or (value["scope_root_verified"] and value["scope_root_kind"] == "control_center"
                and value["scope_root_title_form"] != "control_center")
            or (not value["scope_root_verified"] and value["scope_root_title_form"] not in {"none", "ambiguous"})
            or (value["scope_root_kind"] == "ambiguous" and value["scope_root_title_form"] != "ambiguous")
            or type(value["root_enabled"]) is not bool
            or type(value["window_count"]) is not int or not 1 <= value["window_count"] <= 256
            or type(value["windows"]) is not list or len(value["windows"]) != value["window_count"]):
        raise KnownErrorInspectionError("validation_identity")
    fields = {"window_kind", "is_passed_window", "is_scope_root", "is_visible", "window_enabled",
              "window_metadata_available", "window_token", "title_is_fixed_error", "modal_status",
              "owner_chain_proven", "button_probe_status", "ok_button_present", "ok_button_enabled",
              "classification", "account_token", "message_token"}
    passed = 0
    scope_roots = 0
    for window in value["windows"]:
        if (type(window) is not dict or set(window) != fields
                or not isinstance(window["window_kind"], str) or window["window_kind"] not in WINDOW_KINDS
                or any(type(window[k]) is not bool for k in ("is_passed_window", "is_scope_root", "is_visible",
                    "window_enabled", "window_metadata_available", "title_is_fixed_error",
                    "owner_chain_proven", "ok_button_present", "ok_button_enabled"))
                or not window["is_visible"]
                or not isinstance(window["modal_status"], str) or window["modal_status"] not in MODAL_STATUSES
                or not isinstance(window["button_probe_status"], str) or window["button_probe_status"] not in BUTTON_STATUSES
                or not isinstance(window["classification"], str)
                or window["classification"] not in CLASSIFICATIONS
                or (window["classification"] == "known_administrators_only_order_error" and
                    (not window["title_is_fixed_error"] or window["account_token"] is None or
                     window["message_token"] is None))
                or (window["ok_button_enabled"] and not window["ok_button_present"])
                or (window["window_token"] is not None and
                    (not isinstance(window["window_token"], str) or not TOKEN.fullmatch(window["window_token"])) )
                or (window["message_token"] is not None and
                    (not isinstance(window["message_token"], str) or not TOKEN.fullmatch(window["message_token"])) )
                or (window["account_token"] is not None and
                    (not isinstance(window["account_token"], str) or not TOKEN.fullmatch(window["account_token"])) )
                or (window["title_is_fixed_error"] != (window["window_kind"] == "error"))
                or (window["window_metadata_available"] and window["window_token"] is None)
                or (not window["window_metadata_available"] and window["window_token"] is not None)
                or (window["button_probe_status"] == "not_applicable" and
                    (window["ok_button_present"] or window["ok_button_enabled"] or window["message_token"] is not None))
                or (window["button_probe_status"] == "inspected" and not window["title_is_fixed_error"])
                or (window["title_is_fixed_error"] and window["button_probe_status"] == "not_applicable")
                or (window["account_token"] is not None and window["message_token"] is None)):
            raise KnownErrorInspectionError("validation_dialog")
        passed += int(window["is_passed_window"])
        scope_roots += int(window["is_scope_root"])
    passed_windows = [w for w in value["windows"] if w["is_passed_window"]]
    scope_windows = [w for w in value["windows"] if w["is_scope_root"]]
    if (passed != 1 or scope_roots != int(value["scope_root_verified"])
            or passed_windows[0]["window_kind"] != value["root_kind"]
            or bool(scope_windows) != value["scope_root_verified"]
            or (scope_windows and scope_windows[0]["window_kind"] != value["scope_root_kind"])
            or value["root_is_verified"] != bool(scope_windows and passed_windows[0] is scope_windows[0])):
        raise KnownErrorInspectionError("validation_owner")
    return value
