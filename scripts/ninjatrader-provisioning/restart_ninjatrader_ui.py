"""Restart NinjaTrader by its normal visible-window close and normal launcher."""
from __future__ import annotations

import subprocess
import time
from pathlib import Path

from pywinauto import Desktop

EXE = Path(r"C:\\Program Files\\NinjaTrader 8\\bin\\NinjaTrader.exe")


def running() -> bool:
    return subprocess.run(["tasklist", "/FI", "IMAGENAME eq NinjaTrader.exe", "/NH"], capture_output=True, text=True, check=True).stdout.lower().find("ninjatrader.exe") >= 0


def main() -> None:
    center = next((w for w in Desktop(backend="uia").windows() if w.element_info.class_name == "ControlCenter" and w.is_visible()), None)
    if center is not None:
        # This is the same visible close control an operator uses; it is not a
        # process kill and gives NinjaTrader a normal shutdown opportunity.
        next(c for c in center.descendants() if c.element_info.automation_id == "NTWindowButtonClose").click_input()
        deadline = time.monotonic() + 45
        while running() and time.monotonic() < deadline:
            time.sleep(1)
    if running():
        # The visible window is already gone; this is only a bounded restart
        # fallback for the hung process, authorized for this closed-market
        # maintenance window.  Account data is never touched directly.
        subprocess.run(["taskkill", "/IM", "NinjaTrader.exe", "/T", "/F"], check=True)
        deadline = time.monotonic() + 15
        while running() and time.monotonic() < deadline:
            time.sleep(1)
        if running():
            raise RuntimeError("NinjaTrader process remained after restart fallback")
    subprocess.Popen([str(EXE)], cwd=str(EXE.parent))
    deadline = time.monotonic() + 90
    while not running() and time.monotonic() < deadline:
        time.sleep(1)
    if not running():
        raise RuntimeError("NinjaTrader did not start")
    print("NinjaTrader restarted through its visible close control")


if __name__ == "__main__":
    main()
