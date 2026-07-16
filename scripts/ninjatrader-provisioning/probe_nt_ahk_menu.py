"""Open NinjaTrader's New menu with AutoHotkey and capture its real UI state."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from pywinauto import Application, Desktop

STATE = Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "Ralph" / "NtProvisioning"
AHK = Path(r"C:\Program Files\AutoHotkey\v2\AutoHotkey64.exe")


def by_id(root: object, automation_id: str) -> object:
    return next(c for c in root.descendants() if c.element_info.automation_id == automation_id)


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("usage: probe_nt_ahk_menu.py <NinjaTrader pid>")
    app = Application(backend="uia").connect(process=int(sys.argv[1]))
    center = next(w for w in app.windows() if w.element_info.class_name == "ControlCenter" and w.is_visible())
    new = by_id(center, "AccountsGrid")
    point = new.rectangle().mid_point()
    ahk_script = STATE / "open-accounts-context.ahk"
    ahk_script.write_text(f'#Requires AutoHotkey v2.0\nCoordMode "Mouse", "Screen"\nWinActivate "ahk_exe NinjaTrader.exe"\nSleep 300\nClick "Right", {point.x}, {point.y}\nSleep 1000\n', encoding="utf-8")
    subprocess.run([str(AHK), str(ahk_script)], check=True, timeout=10)
    desktop = Desktop(backend="uia")
    matches = []
    for window in desktop.windows():
        for control in [window, *window.descendants()]:
            info = control.element_info
            if info.name in {"New", "Account", "Add Simulation Account..."}:
                matches.append({"name": info.name, "automation_id": info.automation_id, "control_type": info.control_type, "class_name": info.class_name, "rect": str(control.rectangle())})
    screenshot = STATE / "ahk-accounts-context.png"
    center.capture_as_image().save(screenshot)
    payload = {"captured_at": datetime.now(timezone.utc).isoformat(), "new_rect": str(new.rectangle()), "matches": matches, "screenshot": str(screenshot)}
    (STATE / "ahk-menu-probe.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(json.dumps(payload))


if __name__ == "__main__":
    main()
