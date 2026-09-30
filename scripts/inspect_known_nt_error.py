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
CANDIDATE_TITLE_FORMS = {"compact", "spaced", "none"}
CANDIDATE_TITLE_BOUNDARIES = {
    "end", "space_dash_space", "space_open_parenthesis", "space", "other", "not_applicable",
}
CANDIDATE_CLASS_KINDS = {"apex_copier_window", "window", "control_center", "other", "unavailable"}


def _candidate_title_length_matches(form, boundary, length):
    if not isinstance(form, str) or not isinstance(boundary, str):
        return False
    prefix_length = {"compact": len("ApexCopierv10.7.3"),
                     "spaced": len("Apex Copier v10.7.3")}.get(form)
    if prefix_length is None:
        return boundary == "not_applicable"
    if boundary == "not_applicable":
        return False
    return length == prefix_length if boundary == "end" else length > prefix_length
KNOWN_MESSAGE = re.compile(
    r"^(?P<account>[A-Za-z0-9][A-Za-z0-9_-]{0,63}), "
    r"Order can be placed by administrators only"
    r"(?:\r\naffected Order: Buy 2 Market)?$"
)
FAILURE_STAGE_CODES = {
    b"known_nt_error_inspection_failed:initial_identity": "child_stage_initial_identity",
    b"known_nt_error_inspection_failed:window_inventory": "child_stage_window_inventory",
    b"known_nt_error_inspection_failed:error_inspection": "child_stage_error_inspection",
    b"known_nt_error_inspection_failed:candidate_native_identity": "child_stage_candidate_native_identity",
    b"known_nt_error_inspection_failed:candidate_uia_identity": "child_stage_candidate_uia_identity",
    b"known_nt_error_inspection_failed:candidate_title_read": "child_stage_candidate_title_read",
    b"known_nt_error_inspection_failed:candidate_class_read": "child_stage_candidate_class_read",
    b"known_nt_error_inspection_failed:candidate_tree": "child_stage_candidate_tree",
    b"known_nt_error_inspection_failed:candidate_tree_text_bound": "child_stage_candidate_tree_text_bound",
    b"known_nt_error_inspection_failed:candidate_parent": "child_stage_candidate_parent",
    b"known_nt_error_inspection_failed:final_identity": "child_stage_final_identity",
    b"known_nt_error_inspection_failed:output": "child_stage_output",
}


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


def command(process_id: int, session_id: int, start_ticks: str, window_handle: int,
            candidate_window_handle: int | None = None) -> list[str]:
    # Reuse the same strict numeric identity grammar as the passive structure
    # inspector; this command has no operation, path, or HWND discovery input.
    import inspect_copier_structure as base
    args = base.command(process_id, session_id, start_ticks, window_handle)
    args[5] = str(CHILD)
    if candidate_window_handle is not None:
        if type(candidate_window_handle) is not int or not 1 <= candidate_window_handle <= 0xFFFFFFFF:
            raise KnownErrorInspectionError("candidate_identity")
        normalized = candidate_window_handle & 0xFFFFFFFF
        if normalized == 0:
            raise KnownErrorInspectionError("candidate_identity")
        args.extend(["-CandidateWindowHandle", str(normalized)])
    return args


def read_child(*identity: object, candidate_window_handle: int | None = None) -> bytes:
    import inspect_copier_structure as base
    args = command(*identity, candidate_window_handle=candidate_window_handle)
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
        stage_code = None
        if child.returncode and not output[0] and error and len(error[0]) <= MAX_DIAGNOSTIC_BYTES:
            stage_code = FAILURE_STAGE_CODES.get(error[0])
        raise KnownErrorInspectionError(stage_code or "child_failure")
    return output[0]


def validate(raw: bytes, process_id: int, session_id: int, start_ticks: str, window_handle: int,
             candidate_window_handle: int | None = None) -> dict:
    try:
        value = json.loads(raw)
    except (TypeError, ValueError, UnicodeDecodeError):
        raise KnownErrorInspectionError("validation_schema") from None
    required = {"version", "status", "authoritative", "complete", "process_id", "session_id",
                "process_start_ticks", "window_handle", "root_kind", "root_status", "scope_root_kind",
                "scope_root_verified", "root_is_verified", "scope_root_hwnd", "scope_root_title_kind",
                "scope_root_title_form",
                "root_enabled", "window_count", "windows", "candidate_metadata", "captured_at"}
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
    candidate = value["candidate_metadata"]
    normalized_candidate = None
    if candidate_window_handle is not None:
        if type(candidate_window_handle) is not int or not 1 <= candidate_window_handle <= 0xFFFFFFFF:
            raise KnownErrorInspectionError("candidate_identity")
        normalized_candidate = candidate_window_handle & 0xFFFFFFFF
        if normalized_candidate == 0:
            raise KnownErrorInspectionError("candidate_identity")
    if candidate is None:
        if normalized_candidate is not None:
            raise KnownErrorInspectionError("candidate_schema")
    else:
        if type(candidate) is not dict:
            raise KnownErrorInspectionError("candidate_schema")
        candidate_fields = {
            "window_handle", "native_visible", "native_process_matches", "native_owner_present",
            "native_owner_same_process", "uia_metadata_available", "uia_process_matches",
            "uia_window_type_matches", "uia_hwnd_matches", "uia_name_empty", "uia_name_length",
            "native_title_length", "native_title_form", "native_title_boundary",
            "uia_name_title_form", "uia_name_title_boundary",
            "native_class_kind", "native_class_token",
            "uia_class_kind", "uia_class_token", "apex_copier_tab_count",
            "apex_copier_tab_with_owning_tab_item_count", "compact_title_text_match_count",
            "spaced_title_text_match_count", "traversed_node_count", "tree_probe_status",
            "tree_failure", "tree_counts_scope",
        }
        bool_fields = {"native_visible", "native_process_matches", "native_owner_present",
                       "native_owner_same_process", "uia_metadata_available", "uia_process_matches",
                       "uia_window_type_matches", "uia_hwnd_matches", "uia_name_empty"}
        tree_counts = ("apex_copier_tab_count", "apex_copier_tab_with_owning_tab_item_count",
                       "compact_title_text_match_count", "spaced_title_text_match_count",
                       "traversed_node_count")
        tree_status = candidate.get("tree_probe_status")
        tree_failure = candidate.get("tree_failure")
        tree_scope = candidate.get("tree_counts_scope")
        if tree_status == "unavailable":
            tree_values_valid = (tree_failure in {"repeated_runtime_id", "foreign_process", "invalid_parent", "provider_error"}
                                 and tree_scope == "none"
                                 and all(candidate.get(key) is None for key in tree_counts))
        elif tree_status == "bounded_prefix":
            tree_values_valid = (tree_failure in {"time_bound", "node_bound"}
                                 and tree_scope == "processed_prefix"
                                 and all(type(candidate.get(key)) is int for key in tree_counts))
        elif tree_status == "complete":
            tree_values_valid = (tree_failure == "none" and tree_scope == "complete_tree"
                                 and all(type(candidate.get(key)) is int for key in tree_counts))
        else:
            tree_values_valid = False
        if (normalized_candidate is None or type(candidate) is not dict or set(candidate) != candidate_fields
                or type(candidate["window_handle"]) is not int
                or candidate["window_handle"] != normalized_candidate
                or any(type(candidate[key]) is not bool for key in bool_fields)
                or not candidate["native_visible"] or not candidate["native_process_matches"]
                or not candidate["uia_metadata_available"] or not candidate["uia_process_matches"]
                or not candidate["uia_window_type_matches"] or not candidate["uia_hwnd_matches"]
                or (not candidate["native_owner_present"] and candidate["native_owner_same_process"])
                or type(candidate["native_title_length"]) is not int
                or type(candidate["uia_name_length"]) is not int
                or not 0 <= candidate["native_title_length"] <= 256
                or not tree_values_valid
                or not 0 <= candidate["uia_name_length"] <= 256
                or candidate["uia_name_empty"] != (candidate["uia_name_length"] == 0)
                or not isinstance(candidate["native_title_boundary"], str)
                or candidate["native_title_boundary"] not in CANDIDATE_TITLE_BOUNDARIES
                or not isinstance(candidate["uia_name_title_boundary"], str)
                or candidate["uia_name_title_boundary"] not in CANDIDATE_TITLE_BOUNDARIES
                or not _candidate_title_length_matches(candidate["native_title_form"], candidate["native_title_boundary"], candidate["native_title_length"])
                or not _candidate_title_length_matches(candidate["uia_name_title_form"], candidate["uia_name_title_boundary"], candidate["uia_name_length"])
                or (tree_status != "unavailable" and
                    (not 0 <= candidate["apex_copier_tab_count"] <= 128
                     or not 0 <= candidate["apex_copier_tab_with_owning_tab_item_count"] <= candidate["apex_copier_tab_count"]
                     or not 0 <= candidate["compact_title_text_match_count"] <= candidate["traversed_node_count"]
                     or not 0 <= candidate["spaced_title_text_match_count"] <= candidate["traversed_node_count"]
                     or candidate["compact_title_text_match_count"] + candidate["spaced_title_text_match_count"] > candidate["traversed_node_count"]
                     or not (0 if tree_status == "bounded_prefix" else 1) <= candidate["traversed_node_count"] <= 256))
                or not isinstance(candidate["native_title_form"], str)
                or candidate["native_title_form"] not in CANDIDATE_TITLE_FORMS
                or not isinstance(candidate["uia_name_title_form"], str)
                or candidate["uia_name_title_form"] not in CANDIDATE_TITLE_FORMS
                or not isinstance(candidate["native_class_kind"], str)
                or candidate["native_class_kind"] not in CANDIDATE_CLASS_KINDS
                or not isinstance(candidate["uia_class_kind"], str)
                or candidate["uia_class_kind"] not in CANDIDATE_CLASS_KINDS):
            raise KnownErrorInspectionError("candidate_schema")
        for kind_key, token_key in (("native_class_kind", "native_class_token"),
                                    ("uia_class_kind", "uia_class_token")):
            token = candidate[token_key]
            if candidate[kind_key] == "other":
                if not isinstance(token, str) or not TOKEN.fullmatch(token):
                    raise KnownErrorInspectionError("candidate_redaction")
            elif token is not None:
                raise KnownErrorInspectionError("candidate_redaction")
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
