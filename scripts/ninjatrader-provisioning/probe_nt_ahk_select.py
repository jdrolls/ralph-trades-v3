"""Exercise the visible Accounts context-menu command and capture the result."""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

from pywinauto import Application, Desktop

STATE = Path(os.environ.get("ProgramData", r"C:\\ProgramData")) / "Ralph" / "NtProvisioning"
AHK = Path(r"C:\\Program Files\\AutoHotkey\\v2\\AutoHotkey64.exe")


def main() -> None:
    app = Application(backend="uia").connect(process=int(sys.argv[1]))
    center = next(w for w in app.windows() if w.element_info.class_name == "ControlCenter" and w.is_visible())
    grid = next(c for c in center.descendants() if c.element_info.automation_id == "AccountsGrid")
    point = grid.rectangle().mid_point()
    script = STATE / "select-add-sim.ahk"
    script.write_text(
        f'#Requires AutoHotkey v2.0\nCoordMode "Mouse", "Screen"\n'
        f'WinActivate "ahk_exe NinjaTrader.exe"\nSleep 500\n'
        f'Click "Right", {point.x}, {point.y}\nSleep 1200\n'
        f'Click {point.x + 100}, {point.y + 22}\nSleep 1200\n',
        encoding="utf-8",
    )
    subprocess.run([str(AHK), str(script)], check=True, timeout=10)
    center.capture_as_image().save(STATE / "ahk-select-add-sim.png")
    windows = []
    for window in Desktop(backend="uia").windows():
        if not window.is_visible():
            continue
        controls = []
        for control in [window, *window.descendants()]:
            info = control.element_info
            if info.automation_id or info.name in {"OK", "Cancel", "Name"}:
                controls.append({"name": info.name, "id": info.automation_id, "type": info.control_type, "rect": str(control.rectangle())})
        windows.append({"title": window.window_text(), "class": window.element_info.class_name, "controls": controls})
    (STATE / "ahk-select-add-sim.txt").write_text(repr({"point": (point.x, point.y), "windows": windows}), encoding="utf-8")
    print((STATE / "ahk-select-add-sim.txt").read_text(encoding="utf-8"))


if __name__ == "__main__":
    main()
