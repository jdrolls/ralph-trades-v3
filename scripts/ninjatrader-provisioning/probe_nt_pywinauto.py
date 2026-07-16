"""Read-only pywinauto probe for the logged-on NinjaTrader Control Center."""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from pywinauto import Application


OUTPUT = Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "Ralph" / "NtProvisioning" / "pywinauto-probe.json"


def main() -> None:
    if len(sys.argv) != 2 or not sys.argv[1].isdigit():
        raise RuntimeError("usage: probe_nt_pywinauto.py <NinjaTrader process id>")
    app = Application(backend="uia").connect(process=int(sys.argv[1]))
    windows = app.windows()
    candidates = []
    target = None
    for window in windows:
        text = window.window_text()
        cls = window.element_info.class_name
        pid = window.process_id()
        entry = {"pid": pid, "title": text, "class_name": cls, "visible": window.is_visible()}
        candidates.append(entry)
        if target is None and window.is_visible():
            target = window
    if target is None:
        raise RuntimeError("NinjaTrader UI window was not found in this interactive session")

    matches = []
    for control in target.descendants():
        info = control.element_info
        name = info.name or ""
        auto_id = info.automation_id or ""
        if any(token in (name + " " + auto_id).lower() for token in ("account", "simulation", "add", "records")):
            matches.append({"name": name, "automation_id": auto_id, "control_type": info.control_type, "class_name": info.class_name})
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(json.dumps({
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "target": {"pid": target.process_id(), "title": target.window_text(), "class_name": target.element_info.class_name},
        "matches": matches,
        "desktop_candidates": candidates,
    }, indent=2), encoding="utf-8")
    print(f"Wrote {OUTPUT} with {len(matches)} matching controls")


if __name__ == "__main__":
    main()
