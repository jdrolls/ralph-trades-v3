"""Disconnect then reconnect the visible Tradify Tradovate UI menu item."""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

from pywinauto import Application

STATE = Path(os.environ.get("ProgramData", r"C:\\ProgramData")) / "Ralph" / "NtProvisioning"
AHK = Path(r"C:\\Program Files\\AutoHotkey\\v2\\AutoHotkey64.exe")


def run(script: str) -> None:
    path = STATE / "reconnect-tradify.ahk"
    path.write_text('#Requires AutoHotkey v2.0\nCoordMode "Mouse", "Screen"\n' + script, encoding="utf-8")
    subprocess.run([str(AHK), str(path)], check=True, timeout=15)


def main() -> None:
    app = Application(backend="uia").connect(process=int(sys.argv[1]))
    center = next(w for w in app.windows() if w.element_info.class_name == "ControlCenter" and w.is_visible())
    menu = next(c for c in center.descendants() if c.element_info.automation_id == "ControlCenterMenuItemConnections")
    pt = menu.rectangle().mid_point()
    # The native menu presents Tradify Tradovate's status action on its row.
    # Coordinates are derived from that visible menu (not an internal API).
    # Dismiss the informational Auto Rollover notification that overlaps the
    # account grid but is unrelated to this maintenance operation.
    close_x, close_y = center.rectangle().left + 835, center.rectangle().top + 132
    action_x, action_y = pt.x + 177, pt.y + 208
    run(f'WinActivate "ahk_exe NinjaTrader.exe"\nSleep 400\nClick {close_x}, {close_y}\nSleep 400\nClick {pt.x}, {pt.y}\nSleep 700\nClick {action_x}, {action_y}\nSleep 3000\n')
    run(f'WinActivate "ahk_exe NinjaTrader.exe"\nSleep 400\nClick {pt.x}, {pt.y}\nSleep 700\nClick {action_x}, {action_y}\nSleep 5000\n')
    center.capture_as_image().save(STATE / "tradify-reconnected.png")
    print("requested visible Tradify disconnect/reconnect")


if __name__ == "__main__":
    main()
