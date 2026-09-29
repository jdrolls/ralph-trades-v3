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
    assert scoped.validate(payload(), *IDENTITY)["authoritative_topology"] is False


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


def test_child_is_started_without_a_terminal(monkeypatch):
    calls = {}
    class Child:
        returncode = 0
        def __init__(self): self.stdout = type("Out", (), {"read": lambda self, n: payload()})()
        def wait(self, timeout=None): calls["timeout"] = timeout
        def kill(self): calls["killed"] = True
    def fake_popen(argv, **kwargs):
        calls.update(kwargs)
        return Child()
    monkeypatch.setattr(scoped.subprocess, "Popen", fake_popen)
    assert scoped.read_child(*IDENTITY)
    assert calls["creationflags"] == getattr(scoped.subprocess, "CREATE_NO_WINDOW", 0)
    assert calls["shell"] is False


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
        scoped.ScopedInspectionError("child_timeout")))
    with pytest.raises(inspector.PassiveInspectionError, match="child_timeout"):
        recorded.inspect(IDENTITY)
