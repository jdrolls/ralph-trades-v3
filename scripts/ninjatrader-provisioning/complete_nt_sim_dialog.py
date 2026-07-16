"""Complete a visible NinjaTrader Add Simulation Account dialog through UIA."""
from __future__ import annotations

import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from pywinauto import Desktop

STATE = Path(os.environ.get("ProgramData", r"C:\\ProgramData")) / "Ralph" / "NtProvisioning"


def error_text() -> str | None:
    for window in Desktop(backend="uia").windows():
        if window.window_text() == "Error" and window.is_visible():
            return " ".join(t.window_text() for t in window.descendants(control_type="Text") if t.window_text())
    return None


def main() -> None:
    name = sys.argv[1].strip().strip('"')
    if not re.fullmatch(r"SimRalph-[1-9]\d{0,2}", name):
        raise RuntimeError(f"invalid account name: {name!r}")
    desktop = Desktop(backend="uia")
    dialog = desktop.window(title="Account")
    dialog.wait("visible", timeout=8)
    edit = dialog.child_window(auto_id="AccountWrapperPropertyGridEditorName", control_type="Edit")
    edit.set_edit_text(name)
    dialog.child_window(title="OK", control_type="Button").click_input()
    time.sleep(1)
    rejection = error_text()
    if rejection:
        raise RuntimeError(f"NinjaTrader rejected {name}: {rejection}")
    if dialog.exists(timeout=0.5) and dialog.is_visible():
        raise RuntimeError(f"NinjaTrader kept the Account dialog open after {name}")
    payload = {"name": name, "completed_at": datetime.now(timezone.utc).isoformat(), "status": "created"}
    (STATE / f"ui-create-{name}.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(json.dumps(payload))


if __name__ == "__main__":
    main()
