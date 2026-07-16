"""Capture the active interactive desktop while NinjaTrader is starting."""
from __future__ import annotations

import json
import os
from pathlib import Path

from PIL import ImageGrab
from pywinauto import Desktop

STATE = Path(os.environ.get("ProgramData", r"C:\\ProgramData")) / "Ralph" / "NtProvisioning"


def main() -> None:
    windows = []
    for window in Desktop(backend="uia").windows():
        if window.is_visible():
            windows.append({"title": window.window_text(), "class": window.element_info.class_name, "pid": window.element_info.process_id, "rect": str(window.rectangle())})
            if window.window_text() == "Welcome":
                window.set_focus()
    ImageGrab.grab().save(STATE / "startup-desktop.png")
    (STATE / "startup-desktop.json").write_text(json.dumps(windows, indent=2), encoding="utf-8")
    print(json.dumps(windows))


if __name__ == "__main__":
    main()
