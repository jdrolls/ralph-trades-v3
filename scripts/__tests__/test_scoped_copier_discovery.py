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


def test_scoped_powershell_normalizes_empty_identifiers_and_walks_nested_controls():
    source = (Path(__file__).resolve().parents[1]
              / "ninjatrader-provisioning/Inspect-RalphScopedCopierDiscovery.ps1").read_text()
    assert "Optional-Id" in source
    assert "Walk-Bounded" in source
    assert "scrolls.Count -ne 1" in source
    assert "TreeScope]::Descendants" in source
    assert "ControlTypeProperty" in source
    assert "Walk-Bounded $root" not in source
    assert "if ($copierTabs.Count -ne 1)" in source
    assert "tabItems.Count -gt 128" in source
    assert "ClassNameProperty" in source
    assert "Walk-Bounded $candidate" not in source
    assert "Walk-Bounded $apex[0] 64" in source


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


def test_focus_rejects_non_windows_without_touching_a_window(monkeypatch):
    monkeypatch.setattr(scoped.os, "name", "posix")
    with pytest.raises(scoped.ScopedInspectionError, match="focus_unavailable"):
        scoped.focus_verified_window(IDENTITY[3], IDENTITY[0])


def test_focus_rejects_mismatched_window_owner_before_foreground_call(monkeypatch):
    calls = {"foreground": 0}

    class Api:
        def __init__(self, callback):
            self.callback = callback
            self.argtypes = None
            self.restype = None

        def __call__(self, *args):
            return self.callback(*args)

    class User32:
        def __init__(self):
            self.GetWindowThreadProcessId = Api(self._get_window_thread_process_id)
            self.SetForegroundWindow = Api(self._set_foreground_window)
            self.GetForegroundWindow = Api(self._get_foreground_window)

        def _get_window_thread_process_id(self, _window, owner):
            owner._obj.value = IDENTITY[0] + 1
            return 42

        def _set_foreground_window(self, _window):
            calls["foreground"] += 1
            return True

        def _get_foreground_window(self):
            return IDENTITY[3]

    monkeypatch.setattr(scoped.os, "name", "nt")
    monkeypatch.setattr(scoped.ctypes, "WinDLL", lambda *a, **k: User32(), raising=False)
    with pytest.raises(scoped.ScopedInspectionError, match="focus_identity"):
        scoped.focus_verified_window(IDENTITY[3], IDENTITY[0])
    assert calls["foreground"] == 0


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
