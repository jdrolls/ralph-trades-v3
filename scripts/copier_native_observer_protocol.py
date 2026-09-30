"""Strict parser for the non-authoritative in-process copier inventory response."""
from __future__ import annotations

import json
import re


class NativeObserverError(ValueError):
    """The AddOn response was malformed, stale, or outside its fixed schema."""


_FIELDS = {
    "version", "nonce", "status", "inventory_stable", "target_master_present",
    "window_count", "apex_window_count", "tab_count", "tab_selector_count", "root_identity_matches",
    "reserved_master_count", "expected_source_count", "row_count", "row_source_set_exact",
    "filter_empty", "instrument_exact", "target_tab_selected", "copy_on_count",
    "copy_off_count", "cross_on_count", "cross_off_count", "follower_found",
    "follower_ratio_one", "follower_cross_off", "follower_copy_on", "follower_copy_off",
    "authoritative_topology", "complete",
}
_NONCE = re.compile(r"[0-9a-f]{32}\Z")
_STATUSES = {"target_master_absent", "reserved_master_candidate", "not_ready"}
_MAX_WINDOWS, _MAX_APEX_WINDOWS, _MAX_TABS = 64, 64, 256
_MAX_ROWS = 1024


def validate_response(raw: bytes, expected_nonce: str) -> dict:
    """Accept only fixed sanitized fields; never return any UI supplied strings."""
    if not isinstance(raw, bytes) or len(raw) > 4096:
        raise NativeObserverError("response_size")
    if not isinstance(expected_nonce, str) or not _NONCE.fullmatch(expected_nonce):
        raise NativeObserverError("request_nonce")
    try:
        def unique_object(pairs):
            obj = {}
            for key, item in pairs:
                if key in obj:
                    raise NativeObserverError("response_duplicate_key")
                obj[key] = item
            return obj
        value = json.loads(raw.decode("utf-8", errors="strict"), object_pairs_hook=unique_object)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise NativeObserverError("response_json") from None
    if not isinstance(value, dict) or set(value) != _FIELDS:
        raise NativeObserverError("response_schema")
    if (type(value["version"]) is not int or value["version"] != 1
            or value["nonce"] != expected_nonce or not _NONCE.fullmatch(value["nonce"])):
        raise NativeObserverError("response_identity")
    if not isinstance(value["status"], str) or value["status"] not in _STATUSES:
        raise NativeObserverError("response_status")
    for key in ("inventory_stable", "root_identity_matches", "target_master_present", "row_source_set_exact", "filter_empty",
                "instrument_exact", "target_tab_selected", "follower_found", "follower_ratio_one",
                "follower_cross_off", "follower_copy_on", "follower_copy_off",
                "authoritative_topology", "complete"):
        if type(value[key]) is not bool:
            raise NativeObserverError("response_boolean")
    count_fields = ("window_count", "apex_window_count", "tab_count", "tab_selector_count",
                    "reserved_master_count", "expected_source_count", "row_count", "copy_on_count",
                    "copy_off_count", "cross_on_count", "cross_off_count")
    for key in count_fields:
        if type(value[key]) is not int or value[key] < 0:
            raise NativeObserverError("response_count")
    if (value["window_count"] > _MAX_WINDOWS or value["apex_window_count"] > value["window_count"]
            or value["apex_window_count"] > _MAX_APEX_WINDOWS or value["tab_count"] > _MAX_TABS
            or value["tab_selector_count"] > value["tab_count"] * 2
            or value["reserved_master_count"] > value["tab_count"]
            or value["expected_source_count"] > _MAX_ROWS or value["row_count"] > _MAX_ROWS
            or value["row_count"] > value["expected_source_count"]
            or value["copy_on_count"] + value["copy_off_count"] != value["row_count"]
            or value["cross_on_count"] + value["cross_off_count"] != value["row_count"]):
        raise NativeObserverError("response_bounds")
    # This candidate has no typed row binder or provenance-to-authority binding.
    if value["authoritative_topology"] is not False or value["complete"] is not False:
        raise NativeObserverError("response_authority")
    if value["status"] == "target_master_absent":
        if (not value["inventory_stable"] or not value["root_identity_matches"] or value["target_master_present"]
                or value["apex_window_count"] < 1 or value["tab_count"] < 1
                or value["tab_selector_count"] != value["tab_count"] * 2
                or value["reserved_master_count"] != 0 or value["row_count"] != 0):
            raise NativeObserverError("absence_not_proven")
    elif value["status"] == "reserved_master_candidate":
        if (not value["inventory_stable"] or not value["root_identity_matches"] or not value["target_master_present"]
                or value["reserved_master_count"] != 1 or not value["target_tab_selected"]
                or not value["filter_empty"] or not value["instrument_exact"]
                or not value["row_source_set_exact"] or value["row_count"] != value["expected_source_count"]
                or not value["follower_found"] or not value["follower_ratio_one"]
                or not value["follower_cross_off"] or not value["follower_copy_off"]
                or value["follower_copy_on"]):
            raise NativeObserverError("candidate_scope_not_proven")
    elif value["inventory_stable"] and not value["target_master_present"]:
        raise NativeObserverError("unexpected_not_ready")
    # Rebuild, never forward arbitrary JSON members or text.
    return {key: value[key] for key in sorted(_FIELDS)}
