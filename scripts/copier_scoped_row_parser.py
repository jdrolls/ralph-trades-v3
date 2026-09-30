"""Pure, fail-closed parser for a future complete scoped Copier row observer.

This module accepts only a fixed semantic payload produced by a reviewed
read-only observer. It does not authenticate that payload and never grants
authority. The existing recorder receipt and CopierObservationProvenance
HMAC verifier remain separate mandatory gates.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

MAX_PAYLOAD_BYTES = 2_000_000
MAX_ROWS = 1024
TOKEN = re.compile(r"^[0-9a-f]{64}$")

NAME_KINDS = frozenset({"empty", "other", "exact_on", "exact_off", "space_padded_on", "space_padded_off"})


class RowParseError(ValueError):
    """Fixed parser failure code; never includes UI strings or exception text."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class OpaqueFollowerRow:
    """A structurally valid non-target row retained by stable HMACs only."""

    identity_hmac: str
    ratio_is_one: bool | None
    ratio_hmac: str | None
    cross_enabled: bool | None
    cross_state_hmac: str | None
    copy_enabled: bool | None
    copy_state_hmac: str | None


@dataclass(frozen=True)
class ReservedRouteObservationCandidate:
    """Semantic observation candidate, explicitly unauthenticated/non-authoritative."""

    master: str
    instrument_root: str
    resolved_contract: str
    follower: str
    ratio: str
    cross_enabled: bool
    copy_enabled: bool
    flatten_present: bool
    opaque_other_rows: tuple[OpaqueFollowerRow, ...]
    declared_complete_scope: bool = True
    authenticated: bool = field(default=False, init=False)
    authoritative: bool = field(default=False, init=False)


def classify_state_text(value: object) -> str | None:
    """Classify only uppercase ON/OFF with optional ASCII space padding.

    This is semantic normalization for parsing; it does not confer observation
    provenance or authority. Tabs, newlines, alternate case, labels, and mixed
    text are rejected as states.
    """
    if type(value) is not str:
        return None
    if value == "ON":
        return "exact_on"
    if value == "OFF":
        return "exact_off"
    if re.fullmatch(r" *ON *", value) and value != "ON":
        return "space_padded_on"
    if re.fullmatch(r" *OFF *", value) and value != "OFF":
        return "space_padded_off"
    return None


def classify_ratio_text(value: object) -> str | None:
    """Classify only the observed fixed numeric spellings of a ratio of one."""
    return "ratio_one" if type(value) is str and value in {"1", "1.0", "1.00"} else None


def _require(condition: bool, code: str) -> None:
    if not condition:
        raise RowParseError(code)


def _token(value: object) -> bool:
    return isinstance(value, str) and TOKEN.fullmatch(value) is not None


def _exact_keys(value: object, keys: set[str], code: str) -> dict[str, Any]:
    _require(type(value) is dict and set(value) == keys, code)
    return value


def _validate_marker(kind: object, token: object, allowed: frozenset[str], code: str) -> None:
    if kind is None:
        _require(token is None, code)
        return
    if kind == "unknown":
        _require(_token(token), code)
    else:
        _require(isinstance(kind, str) and kind in allowed and token is None, code)


def _validate_unknown(value_kind: object, digest: object, allowed: frozenset[str], code: str) -> None:
    if value_kind is None:
        _require(digest is None, code)
        return
    if value_kind == "unknown":
        _require(_token(digest), code)
    else:
        _require(isinstance(value_kind, str) and value_kind in allowed and digest is None, code)


def _validate_node(node: object, *, depth: int = 0) -> dict[str, Any]:
    _require(depth <= 3, "row_nesting")
    keys = {"control_type", "patterns", "children", "name_kind", "name_hmac",
            "ratio_kind", "ratio_hmac", "identity_kind", "identity_hmac", "label_kind"}
    value = _exact_keys(node, keys, "row_node_schema")
    _require(isinstance(value["control_type"], str)
             and value["control_type"] in {"Edit", "Button", "Text", "Pane", "ScrollBar"}, "row_control_type")
    patterns = value["patterns"]
    _require(type(patterns) is list and len(patterns) <= 8
             and all(type(item) is str and len(item) <= 32 for item in patterns)
             and len(patterns) == len(set(patterns)), "row_patterns")
    _require(type(value["children"]) is list and len(value["children"]) <= 2, "row_nesting")
    name_kind = value["name_kind"]
    if name_kind == "other":
        _require(_token(value["name_hmac"]), "row_name")
    else:
        _require(isinstance(name_kind, str) and name_kind in NAME_KINDS
                 and value["name_hmac"] is None, "row_name")
    _validate_unknown(value["ratio_kind"], value["ratio_hmac"], frozenset({"ratio_one"}), "row_ratio")
    _validate_marker(value["identity_kind"], value["identity_hmac"],
                     frozenset({"reserved_follower"}), "row_identity")
    label = value["label_kind"]
    _require(label is None or label == "flatten", "row_label")
    children = [_validate_node(child, depth=depth + 1) for child in value["children"]]
    result = dict(value)
    result["children"] = children
    return result


def _single_child(node: dict[str, Any], control_type: str, patterns: set[str]) -> dict[str, Any]:
    children = node["children"]
    _require(len(children) == 1, "row_nested_shape")
    child = children[0]
    _require(child["control_type"] == control_type and set(child["patterns"]) == patterns,
             "row_nested_shape")
    return child


def _only_expected_semantic(node: dict[str, Any], *, ratio: bool = False,
                            identity: bool = False, label: bool = False) -> None:
    if not ratio:
        _require(node["ratio_kind"] is None and node["ratio_hmac"] is None, "row_semantic_placement")
    if not identity:
        _require(node["identity_kind"] is None and node["identity_hmac"] is None, "row_semantic_placement")
    if not label:
        _require(node["label_kind"] is None, "row_semantic_placement")


def _state(node: dict[str, Any]) -> tuple[bool | None, str | None]:
    kind, digest = node["name_kind"], node["name_hmac"]
    if kind in {"exact_on", "space_padded_on"}:
        return True, None
    if kind in {"exact_off", "space_padded_off"}:
        return False, None
    return None, digest


def _parse_row(row: object) -> tuple[str, str | None, str | None, str | None, str | None, str | None, bool | None, bool | None]:
    row_value = _exact_keys(row, {"siblings"}, "row_schema")
    siblings_raw = row_value["siblings"]
    _require(type(siblings_raw) is list and len(siblings_raw) == 5, "row_sibling_count")
    siblings = [_validate_node(node) for node in siblings_raw]
    expected = [
        ("Edit", {"Scroll", "Text", "Value"}),
        ("Button", {"Invoke"}),
        ("Text", set()),
        ("Button", {"Invoke"}),
        ("Button", {"Invoke"}),
    ]
    _require([(node["control_type"], set(node["patterns"])) for node in siblings] == expected,
             "row_sibling_sequence")
    _only_expected_semantic(siblings[0], ratio=True)
    for sibling in siblings[1:]:
        _only_expected_semantic(sibling)

    # RawView shows Edit → Pane → two RangeValue ScrollBars. The ratio itself
    # comes from the Edit ValuePattern, never from invented nested Text.
    edit_pane = _single_child(siblings[0], "Pane", {"Scroll"})
    _only_expected_semantic(edit_pane)
    _require(len(edit_pane["children"]) == 2, "row_nested_shape")
    for scrollbar in edit_pane["children"]:
        _require(scrollbar["control_type"] == "ScrollBar"
                 and set(scrollbar["patterns"]) == {"RangeValue"}
                 and not scrollbar["children"], "row_nested_shape")
        _only_expected_semantic(scrollbar)
    ratio_kind, ratio_hash = siblings[0]["ratio_kind"], siblings[0]["ratio_hmac"]
    _validate_unknown(ratio_kind, ratio_hash, frozenset({"ratio_one"}), "row_ratio")

    cross_text = _single_child(siblings[1], "Text", set())
    follower_text = _single_child(siblings[2], "Text", set())
    copy_text = _single_child(siblings[3], "Text", set())
    flatten_text = _single_child(siblings[4], "Text", set())
    _require(all(not item["children"] for item in
                 (cross_text, follower_text, copy_text, flatten_text)), "row_text_leaf")
    _require(siblings[2]["name_kind"] == follower_text["name_kind"]
             and siblings[2]["name_hmac"] == follower_text["name_hmac"],
             "row_account_name_mismatch")
    for item in (cross_text, copy_text):
        _only_expected_semantic(item)
    _only_expected_semantic(follower_text, identity=True)
    _only_expected_semantic(flatten_text, label=True)
    _validate_marker(follower_text["identity_kind"], follower_text["identity_hmac"],
                     frozenset({"reserved_follower"}), "row_identity")
    _require(flatten_text["label_kind"] == "flatten", "row_flatten_label")
    cross_state, cross_hash = _state(cross_text)
    copy_state, copy_hash = _state(copy_text)
    return (follower_text["identity_kind"], follower_text["identity_hmac"],
            ratio_kind, ratio_hash, cross_hash, copy_hash, cross_state, copy_state)


def parse_reserved_route_candidate(raw: bytes | dict[str, Any]) -> ReservedRouteObservationCandidate:
    """Parse a declared complete semantic row payload without authenticating it.

    The current v1 bounded/filtered diagnostic deliberately cannot satisfy this
    schema. A future observer may provide this shape only after enumerating all
    rows on the selected Copier tab. External receipt verification remains a
    distinct mandatory step.
    """
    if isinstance(raw, bytes):
        if len(raw) > MAX_PAYLOAD_BYTES:
            raise RowParseError("payload_bound")
        try:
            payload = json.loads(raw, object_pairs_hook=_reject_duplicate_pairs)
        except RowParseError:
            raise
        except (TypeError, ValueError, UnicodeDecodeError):
            raise RowParseError("payload_schema") from None
    else:
        payload = raw
    keys = {"version", "status", "scope", "master_kind", "master_hmac",
            "instrument_kind", "instrument_hmac", "rows"}
    payload = _exact_keys(payload, keys, "payload_schema")
    _require(type(payload["version"]) is int and payload["version"] == 3
             and payload["status"] == "semantic_row_candidate", "payload_version")
    scope = _exact_keys(payload["scope"], {
        "selected_tab_kind", "coverage", "filter_kind", "declared_complete", "truncated", "row_count",
    }, "scope_schema")
    _require(scope["selected_tab_kind"] == "ApexCopier"
             and scope["coverage"] == "all_rows"
             and scope["filter_kind"] == "all"
             and scope["declared_complete"] is True
             and scope["truncated"] is False, "scope_incomplete")
    _validate_marker(payload["master_kind"], payload["master_hmac"],
                     frozenset({"reserved_master"}), "master_identity")
    _require(payload["master_kind"] == "reserved_master", "master_identity")
    _validate_marker(payload["instrument_kind"], payload["instrument_hmac"],
                     frozenset({"reserved_es_12_26"}), "instrument_identity")
    _require(payload["instrument_kind"] == "reserved_es_12_26", "instrument_identity")
    rows = payload["rows"]
    _require(type(rows) is list and 1 <= len(rows) <= MAX_ROWS
             and type(scope["row_count"]) is int and scope["row_count"] == len(rows), "row_count")

    follower_ids: set[str] = set()
    opaque: list[OpaqueFollowerRow] = []
    reserved: list[tuple[bool, bool]] = []
    for row in rows:
        (identity_kind, identity_hmac, ratio_kind, ratio_hash, cross_hash, copy_hash,
         cross_on, copy_on) = _parse_row(row)
        if identity_kind == "reserved_follower":
            _require(identity_hmac is None, "row_identity")
            # Duplicate reserved labels fail even when the rows otherwise match.
            _require("reserved_follower" not in follower_ids, "duplicate_follower")
            follower_ids.add("reserved_follower")
            _require(ratio_kind == "ratio_one" and ratio_hash is None, "reserved_ratio")
            reserved.append((cross_on, copy_on))
        else:
            _require(_token(identity_hmac), "row_identity")
            _require(identity_hmac not in follower_ids, "duplicate_follower")
            follower_ids.add(identity_hmac)
            opaque.append(OpaqueFollowerRow(
                identity_hmac=identity_hmac,
                ratio_is_one=(ratio_kind == "ratio_one") if ratio_kind != "unknown" else None,
                ratio_hmac=ratio_hash,
                cross_enabled=cross_on,
                cross_state_hmac=cross_hash,
                copy_enabled=copy_on,
                copy_state_hmac=copy_hash,
            ))
    _require(len(reserved) == 1, "reserved_follower_count")
    cross_on, copy_on = reserved[0]
    _require(cross_on is False, "reserved_cross_state")
    _require(type(copy_on) is bool, "reserved_copy_state")
    return ReservedRouteObservationCandidate(
        master="SimRalph-Test", instrument_root="ES", resolved_contract="ES 12-26",
        follower="SimRalph-147", ratio="1", cross_enabled=False,
        copy_enabled=copy_on, flatten_present=True, opaque_other_rows=tuple(opaque),
    )


def _reject_duplicate_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise RowParseError("payload_duplicate_key")
        result[key] = value
    return result
