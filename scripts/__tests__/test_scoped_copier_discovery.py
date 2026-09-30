import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import inspect_scoped_copier_discovery as scoped

IDENTITY = (1860, 3, "639244691397021942", 525154)


def payload(**changes):
    value = {
        "version": 1, "status": "scoped_discovery", "authoritative_topology": False,
        "complete": False, "process_id": IDENTITY[0], "session_id": IDENTITY[1],
        "process_start_ticks": IDENTITY[2], "window_handle": IDENTITY[3],
        "selected_tab_class": "ApexCopierTab", "master_selection_count": 1,
        "master_selection_token": "a" * 64, "instrument_token": "b" * 64,
        "reserved_route_diagnostic": {
            "version": 1, "status": "bounded_diagnostic_only",
            "authoritative_route": False, "complete": False,
            "reserved_master_selected": True, "es_instrument_selected": True,
            "reserved_follower_label_count": 1, "on_state_count": 1, "off_state_count": 0,
        },
        "rows": [{"name_token": "c" * 64, "state": "ON", "class_name": "Text",
                   "automation_id": None, "value_token": None, "bounds": None}],
        "captured_at": "2026-09-08T22:00:00+00:00",
    }
    value.update(changes)
    return json.dumps(value).encode()


def test_command_is_fixed_to_scoped_child_and_identity_bound():
    argv = scoped.command(*IDENTITY)
    assert argv[0] == scoped.POWERSHELL
    assert argv[argv.index("-File") + 1].endswith("Inspect-RalphScopedCopierDiscovery.ps1")
    assert str(IDENTITY[0]) in argv and str(IDENTITY[3]) in argv


def test_valid_scoped_result_is_always_non_authoritative():
    data = scoped.validate(payload(), *IDENTITY)
    assert data["authoritative_topology"] is False
    assert scoped._validate_route_diagnostic(data["reserved_route_diagnostic"]) == scoped.ReservedRouteDiagnostic(
        reserved_master_selected=True, es_instrument_selected=True,
        reserved_follower_label_count=1, on_state_count=1, off_state_count=0,
    )


@pytest.mark.parametrize("changes", [
    {"authoritative_route": True}, {"complete": True},
    {"reserved_master_selected": "SimRalph-test"},
    {"reserved_follower_label_count": -1}, {"on_state_count": True},
    {"unexpected": "private copier value"},
])
def test_route_diagnostic_is_typed_bounded_and_never_authoritative(changes):
    value = json.loads(payload())
    value["reserved_route_diagnostic"].update(changes)
    with pytest.raises(scoped.ScopedInspectionError, match="validation_route_diagnostic"):
        scoped.validate(json.dumps(value).encode(), *IDENTITY)


@pytest.mark.parametrize("field,value", [
    ("authoritative_topology", True), ("complete", True),
    ("master_selection_token", "account-name"),
    ("instrument_token", "ES"),
])
def test_rejects_authority_or_raw_ui_values(field, value):
    with pytest.raises(scoped.ScopedInspectionError):
        scoped.validate(payload(**{field: value}), *IDENTITY)


def test_rejects_unsupported_state_and_bad_geometry():
    with pytest.raises(scoped.ScopedInspectionError, match="validation"):
        scoped.validate(payload(rows=[{"name_token": "c" * 64, "state": "UNKNOWN",
                                      "class_name": "Text", "automation_id": None,
                                      "value_token": None, "bounds": None}]), *IDENTITY)
    with pytest.raises(scoped.ScopedInspectionError, match="validation_bounds"):
        scoped.validate(payload(rows=[{"name_token": "c" * 64, "state": None,
                                      "class_name": "Text", "automation_id": None,
                                      "value_token": None,
                                      "bounds": {"x": 0, "y": 0, "width": 0, "height": 2}}]), *IDENTITY)
    fractional = payload(rows=[{"name_token": "c" * 64, "state": None,
                                "class_name": None, "automation_id": None,
                                "value_token": None,
                                "bounds": {"x": 0.5, "y": -1.25, "width": 0.5, "height": 2.25}}])
    assert scoped.validate(fractional, *IDENTITY)["rows"][0]["bounds"]["width"] == 0.5


def test_rejects_nonstructural_clear_identifiers():
    with pytest.raises(scoped.ScopedInspectionError, match="validation_redaction"):
        scoped.validate(payload(rows=[{"name_token": "c" * 64, "state": None,
                                      "class_name": "account-name", "automation_id": None,
                                      "value_token": None, "bounds": None}]), *IDENTITY)


def test_normalizes_signed_or_wide_hwnd_to_native_low_32_bits():
    assert scoped._normalized_hwnd(0x100000001) == 1
    assert scoped.command(IDENTITY[0], IDENTITY[1], IDENTITY[2], 0x100000001)[-1] == "1"
    assert scoped.validate(payload(window_handle=1), IDENTITY[0], IDENTITY[1], IDENTITY[2], 0x100000001)["window_handle"] == 1


def test_scoped_powershell_normalizes_empty_identifiers_and_walks_nested_controls():
    source = (Path(__file__).resolve().parents[1]
              / "ninjatrader-provisioning/Inspect-RalphScopedCopierDiscovery.ps1").read_text()
    assert "Optional-Id" in source
    assert "Walk-Bounded" in source
    assert "scrollMatches.Count -ne 1" in source
    assert "accountMatches.Count -ne 1" in source
    assert "instrumentMatches.Count -ne 1" in source
    assert "foreach ($account in $accountMatches)" not in source
    assert "foreach ($instrumentNode in $instrumentMatches)" not in source
    assert "TreeScope]::Descendants" in source
    assert "ControlTypeProperty" in source
    assert "Walk-Bounded $root" not in source
    assert "if ($copierTabs.Count -ne 1)" in source
    assert "tabItems.Count -gt 128" in source
    assert "ClassNameProperty" in source
    assert "Walk-Bounded $candidate" not in source
    assert "Walk-Bounded $apex[0] 64" not in source
    assert "scrollCondition" in source
    assert "candidateSelected" in source
    assert "candidate.Current.ClassName" in source
    assert "nestedApex" in source
    assert "allowedClasses" in source
    assert "reserved_route_diagnostic" in source
    assert "authoritative_route=$false" in source
    assert "-ceq 'SimRalph-test'" in source
    assert "^ES(?:[ -].*)?$" in source
    assert "reserved_follower_label_count" in source
    assert "SimRalph-147" in source
    assert not any(token in source for token in ("Invoke()", "Toggle()", "SetValue(", "Scroll("))


def test_child_is_started_without_a_terminal(monkeypatch):
    calls = {}
    class Child:
        returncode = 0
        def __init__(self):
            self.stdout = type("Out", (), {"read": lambda self, n: payload()})()
            self.stderr = type("Err", (), {"read": lambda self, n: b""})()
        def wait(self, timeout=None): calls["timeout"] = timeout
        def kill(self): calls["killed"] = True
    def fake_popen(argv, **kwargs):
        calls.update(kwargs)
        return Child()
    monkeypatch.setattr(scoped.subprocess, "Popen", fake_popen)
    assert scoped.read_child(*IDENTITY)
    assert calls["creationflags"] == getattr(scoped.subprocess, "CREATE_NO_WINDOW", 0)
    assert calls["shell"] is False


@pytest.mark.parametrize("raw,expected", [
    (b"scoped_copier_failure:account_selector", "child_account_selector"),
    (b"scoped_copier_failure:row_capture", "child_row_capture"),
    (b"scoped_copier_failure:account-name", "child_failure"),
    (b"scoped_copier_failure:account_selector\nsecret", "child_failure"),
    (b"exception: private account data", "child_failure"),
    (b"scoped_copier_failure:window_fromhandle_error", "child_window_fromhandle_error"),
    (b"scoped_copier_failure:window_root_missing", "child_window_root_missing"),
    (b"scoped_copier_failure:window_provider_read_error", "child_window_provider_read_error"),
    (b"scoped_copier_failure:window_process_mismatch", "child_window_process_mismatch"),
    (b"scoped_copier_failure:window_control_type_pane", "child_window_control_type_pane"),
    (b"scoped_copier_failure:window_control_type_custom", "child_window_control_type_custom"),
    (b"scoped_copier_failure:window_control_type_other", "child_window_control_type_other"),
])
def test_child_failure_diagnostic_parser_is_fixed_allowlist(raw, expected):
    assert scoped._failure_code(raw) == expected


def test_read_child_maps_only_allowlisted_stage_from_stderr(monkeypatch):
    class Child:
        returncode = 1
        def __init__(self):
            self.stdout = type("Out", (), {"read": lambda self, n: b""})()
            self.stderr = type("Err", (), {"read": lambda self, n: b"scoped_copier_failure:account_selector"})()
        def wait(self, timeout=None): pass
    monkeypatch.setattr(scoped.subprocess, "Popen", lambda *a, **kw: Child())
    with pytest.raises(scoped.ScopedInspectionError) as exc:
        scoped.read_child(*IDENTITY)
    assert exc.value.code == "child_account_selector"


def test_window_binding_failure_stages_are_fixed_and_passive_allowlisted():
    source = (Path(__file__).resolve().parents[1]
              / "ninjatrader-provisioning/Inspect-RalphScopedCopierDiscovery.ps1").read_text()
    import inspect_copier_structure as inspector
    for stage in (
        "window_fromhandle_error", "window_root_missing", "window_provider_read_error",
        "window_process_mismatch", "window_control_type_pane",
        "window_control_type_custom", "window_control_type_other",
    ):
        code = f"child_{stage}"
        assert stage in source
        assert inspector.PassiveInspectionError(code).code == code
    assert "ControlType]::Window" in source
    assert "ControlType]::Pane" in source
    assert "ControlType]::Custom" in source


def test_rejects_unknown_row_keys():
    with pytest.raises(scoped.ScopedInspectionError, match="validation_schema"):
        scoped.validate(payload(rows=[{"name_token": "c" * 64, "state": "ON",
                                       "class_name": "Text", "automation_id": None,
                                       "value_token": None, "bounds": None,
                                       "patterns": ["Invoke"]}]), *IDENTITY)


def test_recorded_inspect_maps_scoped_failures_onto_passive_codes(monkeypatch):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ninjatrader-console"))
    import collect_scoped_copier_discovery as recorded
    import inspect_copier_structure as inspector
    monkeypatch.setattr(scoped, "read_child", lambda *a: (_ for _ in ()).throw(
        scoped.ScopedInspectionError("child_account_selector")))
    with pytest.raises(inspector.PassiveInspectionError, match="child_account_selector"):
        recorded.inspect(IDENTITY)


def test_reserved_route_diagnostic_uses_recorder_and_stays_non_authoritative(monkeypatch):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ninjatrader-console"))
    import collect_scoped_copier_discovery as recorded
    calls = {}
    def fake_collect(identity, **kwargs):
        calls.update(identity=identity, **kwargs)
        return {"session_id": "opaque-session", "structure_sha256": "a" * 64,
                "evidence_hmac_sha256": "b" * 64}
    monkeypatch.setattr(recorded.recorder, "collect", fake_collect)
    result = recorded.collect_reserved_test_route_diagnostic(IDENTITY)
    assert calls["identity"] == IDENTITY
    assert calls["result_kind"] == "reserved_route_diagnostic"
    assert calls["coverage"] == "bounded_scope"
    assert calls["inspect_fn"] is recorded.inspect
    assert calls["extra_source_files"] == recorded.EXTRA_SOURCE_FILES
    assert result["verdict"] == "recorded_reserved_test_route_diagnostic"
    assert result["authoritative_route"] is False
    assert result["authoritative_topology"] is False
    assert "SimRalph-test" not in json.dumps(result)
    assert "SimRalph-147" not in json.dumps(result)
