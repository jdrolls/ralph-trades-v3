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


def test_addon_typed_root_binds_exact_window_runtime_handle_pid_session_and_visibility():
    root = Path(__file__).resolve().parents[2]
    source = (root / "services/nt-webhook/RalphCopierNativeObserver.cs").read_text()
    assert 'window.GetType().FullName != ApexWindowTypeName' in source
    assert 'window.GetType().Assembly != apexAssembly' in source
    assert 'window.GetType().Module.ModuleVersionId != ApexAssemblyMvid' in source
    assert 'apexHandle == expectedRoot' in source
    assert 'nativePid == (uint)Process.GetCurrentProcess().Id' in source
    assert 'apex.IsVisible && apex.IsEnabled' in source
    assert 'Process.GetCurrentProcess().SessionId == expectedSessionId' in source
    assert 'matchingRoots == 1 && expectedRootVisibleAndEnabled' in source
    assert 'ApexAssemblyMvid = new Guid("b136c905-d8b2-4f13-8fcd-ffbf3bb8e66a")' in source
    assert 'ApexAssemblySha256 = "21be78bad0a98aa8622db2f3cf0454bd779ec16bf6cb9a9af58d91bc74ba0a47"' in source
    assert 'using ApexWindow =' not in source and 'using ApexTab =' not in source
    assert 'GetField(' not in source and 'MethodInfo' not in source


def test_menu_bridge_uses_fresh_native_root_and_structural_guard_without_title_identity():
    root = Path(__file__).resolve().parents[2]
    source = (root / "scripts/ninjatrader-provisioning/Invoke-RalphCopierNativeObserver.ps1").read_text()
    assert '$root.Current.Name' not in source
    assert 'IsWindowVisible($expectedHwnd)' in source
    assert '$liveRoot.Current.NativeWindowHandle' in source
    assert '$liveRoot.Current.ProcessId -ne $ExpectedProcessId' in source
    assert 'Get-StructuralSignature' in source
    assert "ClassNameProperty,'ApexCopierTab'" in source
    assert '[System.Windows.Automation.ControlType]::TabItem' in source
    assert 'if ($selected.Count -ne 1' in source
    assert 'if ($provenGroups.Count -ne 1)' in source
    assert '$structureBeforeInvoke=Get-StructuralSignature' in source
    assert '$structureBeforeInvoke -cne $structureBefore' in source
    assert 'Assert-FreshRoot $rootRuntimeId' in source
    assert source.index('$null=Assert-FreshRoot $rootRuntimeId', source.index('$structureBeforeInvoke=Get-StructuralSignature')) < source.index('$pattern.Invoke()')
    assert source.count('$pattern.Invoke()') == 1
    assert '.Select()' not in source and '.SetValue(' not in source


def test_menu_bridge_revalidates_exact_nt_process_identity_before_every_root_check():
    source = (Path(__file__).resolve().parents[2] / "scripts/ninjatrader-provisioning/Invoke-RalphCopierNativeObserver.ps1").read_text()
    definition = re.search(r"function Assert-Target\s*\{(?P<body>.*?)\n\s*\}", source, re.S)
    assert definition is not None
    for proof in ("Get-Process -Id $ExpectedProcessId", "ProcessName -cne 'NinjaTrader'",
                  "SessionId -ne $ExpectedSessionId", "StartTime.ToUniversalTime().Ticks.ToString() -cne $ExpectedStartTicks"):
        assert proof in definition.group("body")
    assert source.count("Assert-Target") >= 2
    assert source.index("function Assert-Target") < source.index("function Assert-FreshRoot")


def test_native_observer_exact_selected_tab_binding_supplies_loaded_vendor_assembly():
    source = (Path(__file__).resolve().parents[2] / "services/nt-webhook/RalphCopierNativeObserver.cs").read_text()
    assert "ExactTabContent(tabControls[0].SelectedItem, apexAssembly)" in source
    signature = re.search(r"private static DependencyObject ExactTabContent\(([^)]*)\)", source)
    assert signature is not None
    assert signature.group(1).count("Assembly apexAssembly") == 1


def test_native_observer_assembly_discovery_does_not_shadow_selected_local():
    source = (Path(__file__).resolve().parents[2] / "services/nt-webhook/RalphCopierNativeObserver.cs").read_text()
    assert ".Where(candidate => String.Equals(candidate.GetName().Name, ApexAssemblyName, StringComparison.Ordinal))" in source
    assert "Assembly assembly = matches[0];" in source


def test_observer_response_is_published_only_after_complete_temp_file_flush():
    source = (Path(__file__).resolve().parents[2] / "services/nt-webhook/RalphCopierNativeObserver.cs").read_text()
    assert "ResponseTempPath = @\"C:\\ProgramData\\RalphSharedConsole\\native-observer\\response.json.tmp\"" in source
    assert "new FileStream(ResponseTempPath, FileMode.CreateNew, FileAccess.Write, FileShare.None)" in source
    assert "output.Flush(true);" in source
    assert "File.Move(ResponseTempPath, ResponsePath);" in source
    assert "new FileStream(ResponsePath, FileMode.CreateNew" not in source


def test_powershell_target_guard_runtime_regression_extracts_only_guard_function():
    root = Path(__file__).resolve().parents[2]
    test_source = (root / "scripts/__tests__/Test-NativeObserverTargetGuard.ps1").read_text()
    assert "Parser]::ParseFile($sourcePath" in test_source
    assert "FunctionDefinitionAst" in test_source and "Name -ceq 'Assert-Target'" in test_source
    assert "Invoke-Expression $matches[0].Extent.Text" in test_source
    assert "function Get-Process" in test_source
    assert "observer_guard_accepted_changed_identity" in test_source
