"""Open NinjaTrader's visible Connections menu and capture it for UI routing."""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

from pywinauto import Application

STATE = Path(os.environ.get("ProgramData", r"C:\\ProgramData")) / "Ralph" / "NtProvisioning"
AHK = Path(r"C:\\Program Files\\AutoHotkey\\v2\\AutoHotkey64.exe")


def main() -> None:
    app = Application(backend="uia").connect(process=int(sys.argv[1]))
    center = next(w for w in app.windows() if w.element_info.class_name == "ControlCenter" and w.is_visible())
    item = next(c for c in center.descendants() if c.element_info.automation_id == "ControlCenterMenuItemConnections")
    point = item.rectangle().mid_point()
    script = STATE / "open-connections.ahk"
    script.write_text(f'#Requires AutoHotkey v2.0\nCoordMode "Mouse", "Screen"\nWinActivate "ahk_exe NinjaTrader.exe"\nSleep 400\nClick {point.x}, {point.y}\nSleep 1000\n', encoding="utf-8")
    subprocess.run([str(AHK), str(script)], check=True, timeout=10)
    center.capture_as_image().save(STATE / "connections-menu.png")
    print(f"connections menu at {point.x},{point.y}")


if __name__ == "__main__":
    main()
