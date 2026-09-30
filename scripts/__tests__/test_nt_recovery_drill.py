import pathlib
import sys
from itertools import repeat
from types import SimpleNamespace
import time
import threading

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parents[1] / "ninjatrader-console"))
from nt_recovery_drill import assert_reacquisition_refused, wait_for_human_takeover
from nt_ui_lease import HUMAN_OWNED, LeaseError
import nt_recovery_drill
import nt_ui_lease


def test_bundled_recovery_cli_cannot_run_standalone(monkeypatch, capsys):
    monkeypatch.setattr(nt_recovery_drill, "_standalone_cli_allowed", lambda: False)
    assert nt_recovery_drill.main(["recover-ready"]) == 2
    assert "not an authorized maintenance entrypoint" in capsys.readouterr().err


def test_bundled_lease_cli_cannot_run_standalone(monkeypatch, capsys):
    monkeypatch.setattr(nt_ui_lease, "_standalone_cli_allowed", lambda: False)
    assert nt_ui_lease.main(["recover-ready"]) == 2
    assert "not an authorized maintenance entrypoint" in capsys.readouterr().err


def test_bundle_cli_binding_is_case_insensitive(monkeypatch, tmp_path):
    bundle_dir = tmp_path / "Bundle" / "Scripts" / "NinjaTrader-Console"
    bundle_dir.mkdir(parents=True)
    monkeypatch.setattr(nt_ui_lease, "__file__", str(bundle_dir / "nt_ui_lease.py"))
    monkeypatch.setattr(nt_ui_lease, "_BUNDLED_CONSOLE_DIR", pathlib.Path(str(bundle_dir).swapcase()))
    monkeypatch.setattr(nt_ui_lease.os.path, "normcase", lambda value: str(value).casefold())
    assert nt_ui_lease._standalone_cli_allowed() is False

    monkeypatch.setattr(nt_recovery_drill, "__file__", str(bundle_dir / "nt_recovery_drill.py"))
    monkeypatch.setattr(nt_recovery_drill, "_BUNDLED_CONSOLE_DIR", pathlib.Path(str(bundle_dir).swapcase()))
    assert nt_recovery_drill._standalone_cli_allowed() is False


def native_capture_test_stubs(monkeypatch, text="NinjaTrader Control Center"):
    monkeypatch.setattr(nt_recovery_drill.importlib.util, "find_spec", lambda _name: object())
    monkeypatch.setattr(nt_recovery_drill._ScreenshotHandle, "_capture_ui_text", lambda _self, _image: text + "\n")
    ocr = SimpleNamespace(try_create_from_user_profile_languages=lambda: object())
    for name, module in (("winrt", SimpleNamespace()), ("winrt.windows", SimpleNamespace()),
                         ("winrt.windows.media", SimpleNamespace()),
                         ("winrt.windows.media.ocr", SimpleNamespace(OcrEngine=ocr))):
        monkeypatch.setitem(sys.modules, name, module)


class FakeLease:
    def __init__(self, states):
        self.states = iter(states)
        self.probe = SimpleNamespace(human_input_fresh=lambda: True, rdp_active=lambda: False)

    def status(self):
        return next(self.states)



class RefusingRecorder:
    def session(self, *_args, **_kwargs):
        class Session:
            def __enter__(self):
                raise LeaseError("console is not available for agent control")
            def __exit__(self, *_args):
                return False
        return Session()


def test_wait_requires_persisted_human_state():
    lease = FakeLease([{"state": "AGENT_OWNED"}, {"state": HUMAN_OWNED}, {"state": HUMAN_OWNED}])
    assert wait_for_human_takeover(lease, 1, sleep=lambda _: None)["state"] == HUMAN_OWNED


def test_wait_times_out_without_human_state():
    lease = FakeLease(repeat({"state": "AGENT_OWNED"}))
    with pytest.raises(LeaseError, match="timed out"):
        wait_for_human_takeover(lease, 1, sleep=lambda _: None)


def test_reacquisition_is_required_to_fail():
    assert_reacquisition_refused(RefusingRecorder(), "incident", "retry")


def test_unexpected_reacquisition_is_a_failure():
    class SuccessfulRecorder:
        def session(self, *_args, **_kwargs):
            class Session:
                def __enter__(self): return self
                def __exit__(self, *_args): return False
            return Session()
    with pytest.raises(LeaseError, match="unexpectedly succeeded"):
        assert_reacquisition_refused(SuccessfulRecorder(), "incident", "retry")


def test_reacquisition_probe_error_is_not_ownership_refusal():
    class BrokenRecorder:
        def session(self, *_args, **_kwargs):
            class Session:
                def __enter__(self):
                    raise LeaseError("platform safety probe failed; control suspended")
                def __exit__(self, *_args):
                    return False
            return Session()
    with pytest.raises(LeaseError, match="platform safety probe"):
        assert_reacquisition_refused(BrokenRecorder(), "incident", "retry")


def test_capture_is_continuous_and_liveness_tracks_capture_thread(tmp_path, monkeypatch):
    native_capture_test_stubs(monkeypatch)
    class Image:
        def save(self, path, format=None):
            pathlib.Path(path).write_bytes(b"real-frame")
    class Window:
        def is_visible(self): return True
        def window_text(self): return "NinjaTrader Control Center"
        def descendants(self): return []
    monkeypatch.setattr(nt_recovery_drill, "ImageGrab", SimpleNamespace(grab=lambda **_: Image()))
    monkeypatch.setitem(sys.modules, "pywinauto", SimpleNamespace(Desktop=lambda backend: SimpleNamespace(windows=lambda: [Window()])))
    monkeypatch.setitem(sys.modules, "comtypes", SimpleNamespace(CoInitialize=lambda: None, CoUninitialize=lambda: None))
    (tmp_path / "recordings").mkdir()
    handle = nt_recovery_drill.ScreenshotCapture(interval=.1).start(tmp_path / "recordings" / "capture.capture")
    time.sleep(.18)
    assert handle.is_alive() and len(handle.frames) >= 2
    handle.stop()
    assert not handle.is_alive()


def test_capture_fails_closed_on_raw_sensitive_ui_text(tmp_path, monkeypatch):
    native_capture_test_stubs(monkeypatch, "password: leaked")
    class Image:
        def save(self, path, format=None): pathlib.Path(path).write_bytes(b"real-frame")
    class Window:
        def is_visible(self): return True
        def window_text(self): return "password: leaked"
        def descendants(self): return []
    monkeypatch.setattr(nt_recovery_drill, "ImageGrab", SimpleNamespace(grab=lambda **_: Image()))
    monkeypatch.setitem(sys.modules, "pywinauto", SimpleNamespace(Desktop=lambda backend: SimpleNamespace(windows=lambda: [Window()])))
    monkeypatch.setitem(sys.modules, "comtypes", SimpleNamespace(CoInitialize=lambda: None, CoUninitialize=lambda: None))
    (tmp_path / "recordings").mkdir()
    with pytest.raises(Exception, match="desktop screenshot capture failed"):
        nt_recovery_drill.ScreenshotCapture(interval=.1).start(tmp_path / "recordings" / "capture.capture")


def test_native_ocr_empty_output_fails_closed(monkeypatch):
    handle = nt_recovery_drill._ScreenshotHandle.__new__(nt_recovery_drill._ScreenshotHandle)
    handle._ocr_loop = SimpleNamespace(run_until_complete=lambda _awaitable: "")
    handle.startup_timeout = 1
    handle._ocr_frame = lambda _image: None
    monkeypatch.setattr(nt_recovery_drill.asyncio, "wait_for", lambda *_args, **_kwargs: None)
    with pytest.raises(nt_recovery_drill.RecordingError, match="empty"):
        handle._capture_ui_text(object())


def test_native_ocr_timeout_and_backend_errors_are_controlled(monkeypatch):
    for failure, message in ((nt_recovery_drill.asyncio.TimeoutError(), "timed out"), (RuntimeError("boom"), "failed")):
        handle = nt_recovery_drill._ScreenshotHandle.__new__(nt_recovery_drill._ScreenshotHandle)
        handle._ocr_loop = SimpleNamespace(run_until_complete=lambda _awaitable, failure=failure: (_ for _ in ()).throw(failure))
        handle.startup_timeout = 1
        handle._ocr_frame = lambda _image: None
        monkeypatch.setattr(nt_recovery_drill.asyncio, "wait_for", lambda *_args, **_kwargs: None)
        with pytest.raises(nt_recovery_drill.RecordingError, match=message):
            handle._capture_ui_text(object())


def test_blocked_first_frame_times_out_and_cannot_write_late(tmp_path, monkeypatch):
    native_capture_test_stubs(monkeypatch)
    entered = threading.Event()
    release = threading.Event()
    class Image:
        def save(self, path, format=None): pathlib.Path(path).write_bytes(b"late-frame")
    def blocked_grab(**_):
        entered.set()
        release.wait(2)
        return Image()
    class Window:
        def is_visible(self): return True
        def window_text(self): return "NinjaTrader Control Center"
        def descendants(self): return []
    monkeypatch.setattr(nt_recovery_drill, "ImageGrab", SimpleNamespace(grab=blocked_grab))
    monkeypatch.setitem(sys.modules, "pywinauto", SimpleNamespace(Desktop=lambda backend: SimpleNamespace(windows=lambda: [Window()])))
    monkeypatch.setitem(sys.modules, "comtypes", SimpleNamespace(CoInitialize=lambda: None, CoUninitialize=lambda: None))
    (tmp_path / "recordings").mkdir()
    path = tmp_path / "recordings" / "blocked.capture"
    with pytest.raises(Exception, match="startup timed out"):
        nt_recovery_drill.ScreenshotCapture(interval=.1, startup_timeout=.1).start(path)
    assert entered.wait(.2)
    release.set()
    time.sleep(.1)
    assert not path.exists() or path.stat().st_size == 0
    assert not list((tmp_path / "recordings" / "blocked.frames").glob("*.png"))


def test_requested_stop_during_next_frame_is_not_capture_failure(tmp_path, monkeypatch):
    native_capture_test_stubs(monkeypatch)
    entered, release = threading.Event(), threading.Event()
    calls = []
    class Image:
        def save(self, path, format=None): pathlib.Path(path).write_bytes(b"frame")
    def grab(**_):
        calls.append(True)
        if len(calls) > 1:
            entered.set()
            release.wait(2)
        return Image()
    class Window:
        def is_visible(self): return True
        def window_text(self): return "Control Center - Accounts"
        def descendants(self): return []
    monkeypatch.setattr(nt_recovery_drill, "ImageGrab", SimpleNamespace(grab=grab))
    monkeypatch.setitem(sys.modules, "pywinauto", SimpleNamespace(Desktop=lambda backend: SimpleNamespace(windows=lambda: [Window()])))
    monkeypatch.setitem(sys.modules, "comtypes", SimpleNamespace(CoInitialize=lambda: None, CoUninitialize=lambda: None))
    (tmp_path / "recordings").mkdir()
    handle = nt_recovery_drill.ScreenshotCapture(interval=.1).start(tmp_path / "recordings" / "stop.capture")
    try:
        assert entered.wait(1)
        # Exercise stop while the worker is inside the next grab call.
        handle._stop.set()
        release.set()
        handle.stop()
        assert handle._error is None
        assert len(handle.frames) == 1
        assert not handle.is_alive()
    finally:
        release.set()
        handle.stop()
