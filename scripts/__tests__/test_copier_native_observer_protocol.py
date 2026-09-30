import json
import sys
from pathlib import Path
import re

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from copier_native_observer_protocol import NativeObserverError, validate_response


NONCE = "0123456789abcdef0123456789abcdef"


def response(**overrides):
    value = {
        "version": 1,
        "nonce": NONCE,
        "status": "target_master_absent",
        "inventory_stable": True,
        "target_master_present": False,
        "window_count": 3,
        "apex_window_count": 1,
        "tab_count": 8,
        "tab_selector_count": 16,
        "root_identity_matches": True,
        "reserved_master_count": 0,
        "expected_source_count": 0,
        "row_count": 0,
        "row_source_set_exact": False,
        "filter_empty": False,
        "instrument_exact": False,
        "target_tab_selected": False,
        "copy_on_count": 0,
        "copy_off_count": 0,
        "cross_on_count": 0,
        "cross_off_count": 0,
        "follower_found": False,
        "follower_ratio_one": False,
        "follower_cross_off": False,
        "follower_copy_on": False,
        "follower_copy_off": False,
        "authoritative_topology": False,
        "complete": False,
    }
    value.update(overrides)
    return json.dumps(value, separators=(",", ":")).encode()


def test_accepts_only_fixed_non_authoritative_stable_absence_inventory():
    parsed = validate_response(response(), NONCE)
    assert parsed["status"] == "target_master_absent"
    assert parsed["inventory_stable"] is True
    assert parsed["authoritative_topology"] is False
    assert parsed["complete"] is False
    assert "master_name" not in parsed


@pytest.mark.parametrize("raw,nonce", [
    (b"{}", NONCE),
    (response(), "f" * 32),
    (response(master_name="SimRalph-Test"), NONCE),
    (response(complete=True), NONCE),
    (response(authoritative_topology=True), NONCE),
    (response(status="target_master_absent", inventory_stable=False), NONCE),
    (response(status="target_master_absent", target_master_present=True), NONCE),
    (response(window_count=True), NONCE),
    (response(tab_selector_count=15), NONCE),
    (response(tab_count=257, tab_selector_count=514), NONCE),
    (b"\xff", NONCE),
    ((response()[:-1] + b',"status":"not_ready"}'), NONCE),
    (b" " * 4097, NONCE),
])
def test_rejects_malformed_unbounded_or_authority_shaped_responses(raw, nonce):
    with pytest.raises(NativeObserverError):
        validate_response(raw, nonce)


def test_present_reserved_master_is_never_a_ready_absence_result():
    raw = response(status="not_ready", target_master_present=True)
    parsed = validate_response(raw, NONCE)
    assert parsed["status"] == "not_ready"
    assert parsed["target_master_present"] is True


def test_candidate_requires_exact_complete_reserved_row_facts_but_stays_non_authoritative():
    raw = response(
        status="reserved_master_candidate", target_master_present=True,
        reserved_master_count=1, expected_source_count=4, row_count=4,
        row_source_set_exact=True, filter_empty=True, instrument_exact=True,
        target_tab_selected=True, copy_on_count=2, copy_off_count=2,
        cross_on_count=0, cross_off_count=4, follower_found=True,
        follower_ratio_one=True, follower_cross_off=True, follower_copy_off=True,
    )
    parsed = validate_response(raw, NONCE)
    assert parsed["status"] == "reserved_master_candidate"
    assert parsed["authoritative_topology"] is False
    assert parsed["complete"] is False


def test_candidate_with_source_count_mismatch_is_rejected():
    raw = response(
        status="reserved_master_candidate", target_master_present=True,
        reserved_master_count=1, expected_source_count=4, row_count=3,
        row_source_set_exact=False, filter_empty=True, instrument_exact=True,
        target_tab_selected=True, copy_on_count=1, copy_off_count=2,
        cross_on_count=0, cross_off_count=3, follower_found=True,
        follower_ratio_one=True, follower_cross_off=True, follower_copy_off=True,
    )
    with pytest.raises(NativeObserverError):
        validate_response(raw, NONCE)


def test_candidate_cannot_claim_follower_both_on_and_off():
    raw = response(
        status="reserved_master_candidate", target_master_present=True,
        reserved_master_count=1, expected_source_count=1, row_count=1,
        row_source_set_exact=True, filter_empty=True, instrument_exact=True,
        target_tab_selected=True, copy_on_count=1, copy_off_count=0,
        cross_on_count=0, cross_off_count=1, follower_found=True,
        follower_ratio_one=True, follower_cross_off=True,
        follower_copy_on=True, follower_copy_off=True,
    )
    with pytest.raises(NativeObserverError):
        validate_response(raw, NONCE)


def test_stable_inventory_without_master_must_use_absence_classification():
    raw = response(status="not_ready")
    with pytest.raises(NativeObserverError, match="unexpected_not_ready"):
        validate_response(raw, NONCE)


def test_native_tree_walk_caps_every_enumerated_child_before_type_filtering():
    source = (Path(__file__).resolve().parents[2] / "services/nt-webhook/RalphCopierNativeObserver.cs").read_text()
    assert "if (++examinedChildren > limit) throw new InvalidOperationException();" in source
    logical = re.search(
        r"foreach \(object logicalChild in LogicalTreeHelper.GetChildren\(node\)\)\s*\{(.*?)\n\s{16}\}",
        source, re.S,
    )
    items = re.search(
        r"foreach \(object item in items.Items\)\s*\{(.*?)\n\s{20}\}",
        source, re.S,
    )
    assert logical and items
    for body, type_check in ((logical.group(1), "if (logicalChild is DependencyObject)"),
                             (items.group(1), "if (item is DependencyObject)")):
        assert body.index("CountChild(ref examinedChildren, limit, deadlineTimestamp);") < body.index(type_check)
