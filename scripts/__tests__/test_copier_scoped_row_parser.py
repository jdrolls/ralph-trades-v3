"""Pure tests for the future complete-scope semantic Copier row parser."""
from __future__ import annotations

import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from copier_scoped_row_parser import (
    MAX_ROWS,
    RowParseError,
    classify_ratio_text,
    classify_state_text,
    parse_reserved_route_candidate,
)


def node(control_type, patterns=(), *, children=(), name_kind="empty", name_hmac=None,
         ratio_kind=None, ratio_hmac=None, identity_kind=None, identity_hmac=None,
         label_kind=None):
    return {
        "control_type": control_type, "patterns": list(patterns), "children": list(children),
        "name_kind": name_kind, "name_hmac": name_hmac,
        "ratio_kind": ratio_kind, "ratio_hmac": ratio_hmac,
        "identity_kind": identity_kind, "identity_hmac": identity_hmac,
        "label_kind": label_kind,
    }


def row(*, follower="reserved_follower", follower_hmac=None, ratio="ratio_one", ratio_hmac=None,
        cross="space_padded_off", copy="space_padded_on", suffix=1):
    token = f"{suffix:064x}"
    lower_scrollbar = node("ScrollBar", ["RangeValue"])
    upper_scrollbar = node("ScrollBar", ["RangeValue"])
    ratio_view = node("Pane", ["Scroll"], children=[lower_scrollbar, upper_scrollbar])
    ratio_edit = node("Edit", ["Value", "Scroll", "Text"], children=[ratio_view],
                      ratio_kind=ratio, ratio_hmac=ratio_hmac)
    cross_text = node("Text", name_kind=cross if cross != "unknown" else "other",
                      name_hmac=token if cross == "unknown" else None)
    cross_button = node("Button", ["Invoke"], children=[cross_text])
    account_leaf = node("Text", name_kind="other", name_hmac=token,
                        identity_kind=follower, identity_hmac=follower_hmac)
    account_text = node("Text", [ ], children=[account_leaf], name_kind="other", name_hmac=token)
    copy_text = node("Text", name_kind=copy if copy != "unknown" else "other",
                     name_hmac=token if copy == "unknown" else None)
    copy_button = node("Button", ["Invoke"], children=[copy_text])
    flatten_text = node("Text", children=(), name_kind="other", name_hmac=token, label_kind="flatten")
    flatten_button = node("Button", ["Invoke"], children=[flatten_text])
    return {"siblings": [ratio_edit, cross_button, account_text, copy_button, flatten_button]}


def payload(rows=None, **changes):
    rows = rows if rows is not None else [row()]
    value = {
        "version": 3, "status": "semantic_row_candidate",
        "scope": {
            "selected_tab_kind": "ApexCopier", "coverage": "all_rows", "filter_kind": "all",
            "declared_complete": True, "truncated": False, "row_count": len(rows),
        },
        "master_kind": "reserved_master", "master_hmac": None,
        "instrument_kind": "reserved_es_12_26", "instrument_hmac": None,
        "rows": rows,
    }
    value.update(changes)
    return value


def test_parses_exact_reserved_route_without_authenticating_or_authorizing_it():
    result = parse_reserved_route_candidate(payload([row(), row(
        follower="unknown", follower_hmac="a" * 64, ratio="unknown", ratio_hmac="b" * 64,
        cross="unknown", copy="unknown", suffix=2,
    ), row(follower="unknown", follower_hmac="c" * 64, ratio="ratio_one",
           cross="exact_off", copy="space_padded_on", suffix=3)]))
    assert (result.master, result.instrument_root, result.resolved_contract, result.follower) == (
        "SimRalph-Test", "ES", "ES 12-26", "SimRalph-147",
    )
    assert result.ratio == "1" and result.cross_enabled is False and result.copy_enabled is True
    assert result.flatten_present is True and result.declared_complete_scope is True
    assert result.authenticated is False and result.authoritative is False
    assert result.opaque_other_rows[0].identity_hmac == "a" * 64
    assert result.opaque_other_rows[0].ratio_hmac == "b" * 64
    assert result.opaque_other_rows[0].cross_state_hmac == result.opaque_other_rows[0].copy_state_hmac
    assert result.opaque_other_rows[1].ratio_is_one is True
    assert result.opaque_other_rows[1].cross_enabled is False
    assert result.opaque_other_rows[1].copy_enabled is True
    with pytest.raises(TypeError):
        type(result)(master=result.master, instrument_root=result.instrument_root,
                     resolved_contract=result.resolved_contract, follower=result.follower,
                     ratio=result.ratio, cross_enabled=result.cross_enabled,
                     copy_enabled=result.copy_enabled, flatten_present=result.flatten_present,
                     opaque_other_rows=result.opaque_other_rows, authoritative=True)


@pytest.mark.parametrize("value,expected", [
    ("ON", "exact_on"), ("OFF", "exact_off"), (" ON", "space_padded_on"),
    ("OFF ", "space_padded_off"), (" OFF ", "space_padded_off"),
    ("on", None), ("On", None), ("ON OFF", None), ("\tON", None), ("ON\n", None),
    ("ＯＮ", None), ("", None), (None, None),
])
def test_state_grammar_is_uppercase_with_only_optional_ascii_space_padding(value, expected):
    assert classify_state_text(value) == expected


def test_ratio_accepts_only_fixed_numeric_spellings_of_one():
    for value in ("1", "1.0", "1.00"):
        assert classify_ratio_text(value) == "ratio_one"
    for value in (" 1", "1 ", "01", "1.000", "2", "one", None):
        assert classify_ratio_text(value) is None


@pytest.mark.parametrize("changes,code", [
    ({"master_kind": "unknown", "master_hmac": "a" * 64}, "master_identity"),
    ({"master_kind": "SimRalph-test"}, "master_identity"),
    ({"instrument_kind": "unknown", "instrument_hmac": "c" * 64}, "instrument_identity"),
    ({"instrument_kind": "ES 12-26"}, "instrument_identity"),
    ({"scope": {"selected_tab_kind": "ApexCopier", "coverage": "all_rows",
                 "filter_kind": "bx", "declared_complete": True, "truncated": False,
                 "row_count": 1}}, "scope_incomplete"),
    ({"scope": {"selected_tab_kind": "ApexCopier", "coverage": "all_rows",
                 "filter_kind": "all", "declared_complete": False, "truncated": False,
                 "row_count": 1}}, "scope_incomplete"),
])
def test_requires_exact_identities_and_declared_unfiltered_complete_scope(changes, code):
    with pytest.raises(RowParseError) as exc:
        parse_reserved_route_candidate(payload(**changes))
    assert exc.value.code == code


@pytest.mark.parametrize("rows,code", [
    ([row(follower="reserved_follower"), row(follower="reserved_follower", suffix=2)], "duplicate_follower"),
    ([row(follower="unknown", follower_hmac="a" * 64, suffix=1),
      row(follower="unknown", follower_hmac="a" * 64, suffix=2), row()], "duplicate_follower"),
    ([row(follower="unknown", suffix=2), row()], "row_identity"),
    ([row(ratio="unknown", ratio_hmac="a" * 64)], "reserved_ratio"),
    ([row(cross="exact_on")], "reserved_cross_state"),
    ([row(cross="unknown")], "reserved_cross_state"),
    ([row(copy="unknown")], "reserved_copy_state"),
])
def test_rejects_duplicate_or_unbound_rows_and_bad_reserved_state(rows, code):
    with pytest.raises(RowParseError) as exc:
        parse_reserved_route_candidate(payload(rows))
    assert exc.value.code == code


def test_rejects_reordered_controls_patterns_missing_nested_text_and_unknown_rows():
    good = row()
    cases = []
    swapped = json.loads(json.dumps(good))
    swapped["siblings"][1], swapped["siblings"][2] = swapped["siblings"][2], swapped["siblings"][1]
    cases.append(swapped)
    extra_pattern = json.loads(json.dumps(good))
    extra_pattern["siblings"][1]["patterns"].append("Toggle")
    cases.append(extra_pattern)
    malformed_ratio_scrollbars = json.loads(json.dumps(good))
    malformed_ratio_scrollbars["siblings"][0]["children"][0]["children"].pop()
    cases.append(malformed_ratio_scrollbars)
    wrong_ratio_pattern = json.loads(json.dumps(good))
    wrong_ratio_pattern["siblings"][0]["children"][0]["children"][0]["patterns"] = ["Value"]
    cases.append(wrong_ratio_pattern)
    no_nested_text = json.loads(json.dumps(good))
    no_nested_text["siblings"][3]["children"] = []
    cases.append(no_nested_text)
    nested_copy_descendant = json.loads(json.dumps(good))
    nested_copy_descendant["siblings"][3]["children"][0]["children"] = [node("Button", ["Invoke"])]
    cases.append(nested_copy_descendant)
    account_name_mismatch = json.loads(json.dumps(good))
    account_name_mismatch["siblings"][2]["name_hmac"] = "f" * 64
    cases.append(account_name_mismatch)
    unknown_sibling = json.loads(json.dumps(good))
    unknown_sibling["siblings"].append(node("Button", ["Invoke"]))
    cases.append(unknown_sibling)
    for bad in cases:
        with pytest.raises(RowParseError):
            parse_reserved_route_candidate(payload([bad]))


def test_all_nested_text_cells_must_be_leaf_nodes():
    for sibling_index in (1, 2, 3, 4):
        malformed = row()
        text_cell = malformed["siblings"][sibling_index]["children"][0]
        text_cell["children"] = [node("Button", ["Invoke"])]
        with pytest.raises(RowParseError) as exc:
            parse_reserved_route_candidate(payload([malformed]))
        assert exc.value.code == "row_text_leaf"


def test_rejects_legacy_filtered_diagnostic_and_extra_authority_claims():
    for legacy in (
        {"version": 1, "status": "scoped_discovery", "complete": False},
        {**payload(), "authenticated": True},
        {**payload(), "authoritative": True},
    ):
        with pytest.raises(RowParseError):
            parse_reserved_route_candidate(legacy)


def test_supports_more_than_old_rawview_limit_but_enforces_parser_cap():
    rows = [row(follower="unknown", follower_hmac=f"{i:064x}", suffix=i + 1)
            for i in range(MAX_ROWS - 1)] + [row(suffix=MAX_ROWS)]
    result = parse_reserved_route_candidate(payload(rows))
    assert len(result.opaque_other_rows) == MAX_ROWS - 1
    with pytest.raises(RowParseError, match="row_count"):
        parse_reserved_route_candidate(payload(rows + [row(follower="unknown",
                                                           follower_hmac=f"{MAX_ROWS:064x}",
                                                           suffix=MAX_ROWS + 1)]))


def test_json_duplicate_keys_fail_closed():
    duplicate = b'{"version":3,"version":3}'
    with pytest.raises(RowParseError, match="payload_duplicate_key"):
        parse_reserved_route_candidate(duplicate)


def test_payload_bytes_are_hard_bounded():
    with pytest.raises(RowParseError, match="payload_bound"):
        parse_reserved_route_candidate(b" " * (2_000_001))
