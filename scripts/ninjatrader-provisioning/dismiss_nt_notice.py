"""Acknowledge NinjaTrader's post-account-change reconnect notice via UI."""
from __future__ import annotations

import time

from pywinauto import Desktop


def main() -> None:
    desktop = Desktop(backend="uia")
    for window in desktop.windows():
        if window.window_text() == "NinjaTrader" and window.is_visible():
            window.child_window(title="OK", control_type="Button").click_input()
            time.sleep(0.5)
            print("NinjaTrader reconnect notice acknowledged")
            return
    # NinjaTrader hosts this notice inside the ControlCenter UIA subtree, so
    # it does not always appear as a separate top-level window.
    for window in desktop.windows():
        if window.element_info.class_name != "ControlCenter" or not window.is_visible():
            continue
        has_notice = any("disconnect and reconnect is required" in c.window_text().lower() for c in window.descendants())
        if has_notice:
            next(c for c in window.descendants() if c.window_text() == "OK" and c.element_info.control_type == "Button" and c.is_visible()).click_input()
            time.sleep(0.5)
            print("NinjaTrader reconnect notice acknowledged")
            return
    raise RuntimeError("NinjaTrader reconnect notice was not visible")


if __name__ == "__main__":
    main()
