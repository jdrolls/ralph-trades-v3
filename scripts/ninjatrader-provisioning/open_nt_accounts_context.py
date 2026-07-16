"""Open the NinjaTrader Accounts context menu and intentionally leave it open."""
from __future__ import annotations
import os, subprocess, sys
from pathlib import Path
from pywinauto import Application

STATE = Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "Ralph" / "NtProvisioning"
AHK = Path(r"C:\Program Files\AutoHotkey\v2\AutoHotkey64.exe")

def main() -> None:
    app = Application(backend="uia").connect(process=int(sys.argv[1]))
    center = next(w for w in app.windows() if w.element_info.class_name == "ControlCenter" and w.is_visible())
    grid = next(c for c in center.descendants() if c.element_info.automation_id == "AccountsGrid")
    p = grid.rectangle().mid_point()
    script = STATE / "open-accounts-context.ahk"
    script.write_text(f'#Requires AutoHotkey v2.0\nCoordMode "Mouse", "Screen"\nWinActivate "ahk_exe NinjaTrader.exe"\nSleep 500\nClick "Right", {p.x}, {p.y}\nSleep 500\n', encoding="utf-8")
    subprocess.run([str(AHK), str(script)], check=True, timeout=10)
    print("Accounts context menu opened")

if __name__ == "__main__": main()
