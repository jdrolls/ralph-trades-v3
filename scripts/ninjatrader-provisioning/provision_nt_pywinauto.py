"""Bounded UI-only NinjaTrader simulation-account provisioner."""
from __future__ import annotations

import argparse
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


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def write(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    temp.replace(path)


def find_error() -> object | None:
    for window in Desktop(backend="uia").windows():
        if window.window_text() == "Error" and window.is_visible():
            return window
    return None


def dismiss_reconnect_notice() -> bool:
    """Acknowledge NinjaTrader's own post-save reconnect notice, if shown."""
    for window in Desktop(backend="uia").windows():
        if window.window_text() == "NinjaTrader" and window.is_visible():
            try:
                window.child_window(title="OK", control_type="Button").click_input()
                time.sleep(0.3)
                return True
            except Exception:
                pass
    return False


def control_by_id(root: object, automation_id: str) -> object:
    for control in root.descendants():
        if control.element_info.automation_id == automation_id:
            return control
    raise RuntimeError(f"required UI control was not found: {automation_id}")


def wait_control_by_id(root: object, automation_id: str, timeout: float = 8.0) -> object:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            return control_by_id(root, automation_id)
        except RuntimeError:
            time.sleep(0.2)
    return control_by_id(root, automation_id)


def desktop_menu_item(title: str) -> object:
    for window in Desktop(backend="uia").windows():
        for control in [window, *window.descendants()]:
            info = control.element_info
            if info.name == title and info.control_type == "MenuItem" and control.is_visible():
                return control
    raise RuntimeError(f"visible menu item was not found: {title}")


def visible_control_center() -> object:
    for window in Desktop(backend="uia").windows():
        if window.element_info.class_name == "ControlCenter" and window.is_visible():
            return window
    raise RuntimeError("visible NinjaTrader ControlCenter not found")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--pid", required=True, type=int)
    parser.add_argument("--from", dest="start", required=True, type=int)
    parser.add_argument("--to", dest="end", required=True, type=int)
    args = parser.parse_args()
    if args.start < 1 or args.end > 600 or args.start > args.end:
        raise SystemExit("invalid bounded SimRalph range")

    checkpoint = STATE / "pywinauto-checkpoint.json"
    result_path = STATE / f"pywinauto-result-{datetime.now():%Y%m%d-%H%M%S}.json"
    result = {"schema_version": 1, "started_at": now(), "range": [args.start, args.end], "created": [], "status": "running"}

    app = Application(backend="uia").connect(process=args.pid)
    center = next((w for w in app.windows() if w.element_info.class_name == "ControlCenter" and w.is_visible()), None)
    if center is None:
        raise RuntimeError("visible NinjaTrader ControlCenter not found")
    accounts = control_by_id(center, "AccountsGridTabItem")
    accounts.click_input()
    grid = control_by_id(center, "AccountsGrid")
    point = grid.rectangle().mid_point()

    try:
        for number in range(args.start, args.end + 1):
            name = f"SimRalph-{number}"
            # NinjaTrader renders simulation accounts with its own ``Sim``
            # prefix.  The Name editor therefore expects the suffix (for
            # example, ``Ralph-53``), while every manifest and safety check
            # continues to use the canonical visible account name
            # ``SimRalph-53``.  Supplying the full visible name creates an
            # unintended ``SimSimRalph-53`` account.
            form_name = name.removeprefix("Sim")
            # This bridge has one purpose: emit the normal visible UI gesture
            # that opens the AccountGrid context menu and clicks its verified
            # first item, Add Simulation Account.... All dialog work remains
            # pywinauto-controlled and checked below.
            bridge = STATE / "open-add-simulation-account.ahk"
            bridge.write_text(
                f'#Requires AutoHotkey v2.0\nCoordMode "Mouse", "Screen"\n'
                f'WinActivate "ahk_exe NinjaTrader.exe"\nSleep 300\n'
                f'Click "Right", {point.x}, {point.y}\nSleep 1000\n',
                encoding="utf-8",
            )
            # The context menu is an owner-drawn transient child of the
            # ControlCenter, so it is not consistently exposed to the UIA
            # tree from the same process.  Its first item is the normal,
            # verified "Add Simulation Account..." command.  Select it by
            # the visible screen position while the AHK process remains in
            # the interactive Administrator session.  (No NinjaTrader
            # internal API or database is involved.)
            bridge.write_text(
                f'#Requires AutoHotkey v2.0\nCoordMode "Mouse", "Screen"\n'
                f'WinActivate "ahk_exe NinjaTrader.exe"\nSleep 500\n'
                f'Click "Right", {point.x}, {point.y}\nSleep 1200\n'
                f'Click "Left", {point.x + 100}, {point.y + 22}\nSleep 1200\n',
                encoding="utf-8",
            )
            subprocess.run([str(AHK), str(bridge)], check=True, timeout=10)
            # NinjaTrader exposes the Account window as a transient subtree
            # of ControlCenter (its top-level title is empty), not as a
            # separately addressable UIA window.
            # Opening the dialog rebuilds NinjaTrader's UIA subtree.  Reacquire
            # the ControlCenter rather than traversing the now-stale wrapper.
            dialog_root = visible_control_center()
            name_edit = wait_control_by_id(dialog_root, "AccountWrapperPropertyGridEditorName")
            name_edit.set_edit_text(form_name)
            control_by_id(dialog_root, "btnOk").click_input()
            time.sleep(1)
            error = find_error()
            if error is not None:
                raise RuntimeError(f"NinjaTrader rejected {name}: {error.child_window(control_type='Text').window_text()}")
            try:
                control_by_id(visible_control_center(), "AccountWrapperPropertyGridEditorName")
                raise RuntimeError(f"NinjaTrader did not close the Account dialog after {name}")
            except RuntimeError as exc:
                if "required UI control" not in str(exc):
                    raise
            dismiss_reconnect_notice()
            result["created"].append({"name": name, "at": now()})
            write(checkpoint, result)
        result["status"] = "complete"
        result["completed_at"] = now()
        write(checkpoint, result)
        write(result_path, result)
        print(f"COMPLETE result={result_path} checkpoint={checkpoint}")
    except Exception as exc:
        result["status"] = "failed"
        result["failure"] = {"message": str(exc), "at": now()}
        write(result_path, result)
        raise


if __name__ == "__main__":
    main()
