"""Select an already-open Add Simulation Account UI menu and create one named sim."""
from __future__ import annotations
import json, os, sys, time
from datetime import datetime, timezone
from pathlib import Path
from pywinauto import Desktop

STATE = Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "Ralph" / "NtProvisioning"

def find_menu() -> object:
    for window in Desktop(backend="uia").windows():
        for control in [window, *window.descendants()]:
            info = control.element_info
            if info.name == "Add Simulation Account..." and info.control_type == "MenuItem" and control.is_visible():
                return control
    raise RuntimeError("Add Simulation Account menu is not open")

def main() -> None:
    name = sys.argv[1].strip().strip('"')
    if not __import__('re').fullmatch(r"SimRalph-[1-9]\d{0,2}", name): raise RuntimeError(f"invalid SimRalph name: {name!r}")
    find_menu().click_input()
    dialog = Desktop(backend="uia").window(title="Account")
    dialog.wait("visible", timeout=5)
    dialog.child_window(auto_id="AccountWrapperPropertyGridEditorName", control_type="Edit").set_edit_text(name)
    dialog.child_window(title="OK", control_type="Button").click_input()
    time.sleep(1)
    for window in Desktop(backend="uia").windows():
        if window.window_text() == "Error" and window.is_visible(): raise RuntimeError(f"NinjaTrader error while creating {name}")
    if dialog.exists(timeout=0.5) and dialog.is_visible(): raise RuntimeError(f"Account dialog did not close for {name}")
    result = {"created": name, "at": datetime.now(timezone.utc).isoformat()}
    (STATE / f"open-menu-create-{name}.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps(result))

if __name__ == "__main__": main()
