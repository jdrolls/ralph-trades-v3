#!/usr/bin/env python3
"""Bounded, operator-driven #1631 lease/takeover drill.

This helper never transfers sessions and never performs a UI action.  It only
starts the mandatory recorded Computer Use session, waits for real Windows
input to trip the lease monitor, and proves that ownership remains suspended.
The separate ``recover-ready`` command is intentionally run by the operator
after the console/RDP continuity proof.
"""
from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import os
import pathlib
import re
import sys
import threading
import time
from typing import Callable

from nt_ui_lease import DEFAULT_ROOT, HUMAN_OWNED, LeaseError, LeaseStore, _windows_reparse_point
from record_computer_use import ComputerUseRecorder, RecordingError

try:
    from PIL import ImageGrab
except ImportError:  # pragma: no cover - exercised on an unprovisioned host
    ImageGrab = None


SENSITIVE = re.compile(r"(?i)(password|token|secret|api[_ -]?key|private\s+key)\s*[:=]")
_BUNDLED_CONSOLE_DIR = pathlib.Path(r"C:\ProgramData\RalphSharedConsole\heartbeat-maintenance\bundle\scripts\ninjatrader-console")

def _standalone_cli_allowed():
    try:
        actual = os.path.normcase(os.path.normpath(str(pathlib.Path(__file__).resolve().parent)))
        expected = os.path.normcase(os.path.normpath(str(_BUNDLED_CONSOLE_DIR)))
        return actual != expected
    except OSError:
        return False


class ScreenshotCapture:
    """Small real screenshot backend for ComputerUseRecorder.

    Pillow's ImageGrab is deliberately required on Windows.  There is no
    synthetic/fallback capture path: a missing or unusable desktop capture is
    a failed drill.
    """

    def __init__(self, interval: float = 1.0, stimulus: str = "rustdesk", startup_timeout: float = 10.0):
        if ImageGrab is None:
            raise RecordingError("Pillow is required for the Windows screenshot backend")
        required = ("winrt.windows.foundation", "winrt.windows.foundation.collections",
                    "winrt.windows.globalization", "winrt.windows.media.ocr",
                    "winrt.windows.graphics.imaging")
        try:
            missing = [name for name in required if importlib.util.find_spec(name) is None]
        except (ImportError, ModuleNotFoundError, ValueError) as exc:
            raise RecordingError("Windows OCR projection packages are unavailable") from exc
        if missing:
            raise RecordingError("Windows OCR projection packages are required for text coverage")
        if not 0.1 <= interval <= 5:
            raise RecordingError("capture interval must be 0.1..5 seconds")
        if stimulus not in ("rustdesk", "rdp"):
            raise RecordingError("unsupported takeover stimulus")
        if not 0.1 <= startup_timeout <= 30:
            raise RecordingError("startup timeout must be 0.1..30 seconds")
        self.stimulus = stimulus
        self.interval = interval
        self.startup_timeout = startup_timeout

    def start(self, path: pathlib.Path):
        return _ScreenshotHandle(path, self.interval, self.stimulus, self.startup_timeout)


class _ScreenshotHandle:
    def __init__(self, path: pathlib.Path, interval: float, stimulus: str = "rustdesk", startup_timeout: float = 10.0):
        self.path, self.interval = path, interval
        self.startup_timeout = startup_timeout
        self._alive = True
        self._error: Exception | None = None
        self.frames_dir = path.with_name(path.stem + ".frames")
        if self.frames_dir.exists() or self.frames_dir.is_symlink():
            raise RecordingError("capture frame directory already exists")
        self.frames_dir.mkdir()
        self.frames: list[pathlib.Path] = []
        artifacts_root = path.parent.parent / "artifacts"
        artifact_root = artifacts_root / path.stem
        for directory in (artifacts_root, artifact_root):
            if _windows_reparse_point(directory) or directory.is_symlink():
                raise RecordingError("artifact directory is unsafe")
        artifacts_root.mkdir(exist_ok=True)
        if artifact_root.exists():
            raise RecordingError("artifact session directory already exists")
        artifact_root.mkdir()
        self.metadata_path = artifact_root / "metadata.json"
        self.logs_path = artifact_root / "lease.log"
        self.text_path = artifact_root / "ui-text.txt"
        self.metadata_path.write_text(json.dumps({"drill": "1631", "session_id": path.stem, "stimulus": stimulus}, sort_keys=True), encoding="utf-8")
        self.logs_path.write_text("awaiting authenticated input; no UI action issued\n", encoding="utf-8")
        self.text_path.touch()
        self._frame_lock = threading.Lock()
        self._last_success = time.monotonic()
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._ocr_engine = None
        self._ocr_loop = None
        self._thread: threading.Thread | None = None
        self._frame_count = 0
        self._thread = threading.Thread(target=self._capture_loop, name="console-drill-capture", daemon=True)
        self._thread.start()
        if not self._ready.wait(self.startup_timeout):
            self._stop.set()
            self._alive = False
            self._thread.join(timeout=self.startup_timeout)
            raise RecordingError("desktop screenshot startup timed out")
        if self._error is not None:
            self._alive = False
            raise RecordingError("desktop screenshot capture failed") from self._error

    def _write(self):
        if self._stop.is_set():
            raise RecordingError("desktop capture cancelled")
        image = ImageGrab.grab(all_screens=True)
        if self._stop.is_set():
            raise RecordingError("desktop capture cancelled")
        with self._frame_lock:
            frame_number = self._frame_count
        text = self._capture_ui_text(image)
        if SENSITIVE.search(text):
            raise RecordingError("UI text secret detector matched raw desktop text")
        if self._stop.is_set():
            raise RecordingError("desktop capture cancelled")
        frame = self.frames_dir / (f"{frame_number:06d}.png")
        temporary = self.frames_dir / (f".{frame_number:06d}.tmp")
        image.save(temporary, format="PNG")
        os.replace(temporary, frame)
        # The .capture file is a bounded, append-only frame archive.  Each
        # record is length-prefixed so the evidence consumer can enumerate
        # every genuine frame without treating a concatenated PNG as one file.
        payload = frame.read_bytes()
        with self.path.open("ab") as archive:
            archive.write(len(payload).to_bytes(8, "big"))
            archive.write(payload)
        with self._frame_lock:
            with self.text_path.open("a", encoding="utf-8") as text_file:
                text_file.write(text)
                text_file.flush()
            self.frames.append(frame)
            self._frame_count += 1
            self._last_success = time.monotonic()

    async def _ocr_frame(self, image) -> str:
        from winrt.windows.graphics.imaging import BitmapPixelFormat, SoftwareBitmap
        max_dimension = getattr(self._ocr_engine, "max_image_dimension", 0)
        if image.width <= 0 or image.height <= 0 or image.width * image.height > 40_000_000:
            raise RecordingError("desktop frame dimensions are unsafe")
        if max_dimension and max(image.width, image.height) > max_dimension:
            raise RecordingError("desktop frame exceeds Windows OCR dimension limit")
        bitmap = SoftwareBitmap.create_copy_from_buffer(
            image.convert("RGBA").tobytes(), BitmapPixelFormat.RGBA8, image.width, image.height
        )
        try:
            result = await self._ocr_engine.recognize_async(bitmap)
            return result.text
        finally:
            bitmap.close()

    def _capture_ui_text(self, image) -> str:
        # Windows OCR runs on the exact pixels committed for this sample.
        # The projection and OCR engine are created only in the capture worker.
        try:
            text = self._ocr_loop.run_until_complete(
                asyncio.wait_for(self._ocr_frame(image), timeout=self.startup_timeout)
            )
        except asyncio.TimeoutError as exc:
            raise RecordingError("Windows OCR timed out") from exc
        except RecordingError:
            raise
        except Exception as exc:
            raise RecordingError("Windows OCR failed") from exc
        if not isinstance(text, str) or not text.strip():
            raise RecordingError("Windows OCR coverage is empty")
        return text.strip() + "\n"

    def _capture_loop(self):
        try:
            from winrt.windows.media.ocr import OcrEngine
            self._ocr_engine = OcrEngine.try_create_from_user_profile_languages()
            if self._ocr_engine is None:
                raise RecordingError("Windows OCR engine unavailable")
            self._ocr_loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self._ocr_loop)
            self._write()
            self._ready.set()
            while not self._stop.wait(self.interval):
                self._write()
        except Exception as exc:
            # A requested stop may interrupt capture before a frame is
            # committed. It is normal shutdown, not a failed capture.
            cancelled = (self._stop.is_set() and isinstance(exc, RecordingError)
                         and str(exc) == "desktop capture cancelled")
            if not cancelled:
                self._error = exc
                self._alive = False
            self._ready.set()
        finally:
            if self._ocr_loop is not None:
                self._ocr_loop.close()
            self._ocr_loop = None
            self._ocr_engine = None

    def is_alive(self):
        with self._frame_lock:
            fresh = time.monotonic() - self._last_success <= max(1.0, self.interval * 3)
            frame_count = len(self.frames)
        if not fresh:
            self._error = RecordingError("desktop capture freshness expired")
            self._alive = False
        return bool(self._alive and self._error is None and self._thread is not None and self._thread.is_alive()
                    and fresh and frame_count and self.path.is_file() and self.path.stat().st_size > 0)

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=max(1.0, self.interval * 2))
            if self._thread.is_alive():
                self._alive = False
                raise RecordingError("desktop capture worker did not stop")
        failure = self._error
        self._alive = False
        if failure is not None:
            raise RecordingError("desktop capture worker failed") from failure


def wait_for_human_takeover(
    lease: LeaseStore,
    timeout: float,
    poll_interval: float = 0.1,
    stimulus: str = "rustdesk",
    sleep: Callable[[float], None] = time.sleep,
):
    """Wait only for the monitor/real input probe to persist HUMAN_OWNED."""
    if not 1 <= timeout <= 300:
        raise ValueError("timeout must be 1..300 seconds")
    if not 0.05 <= poll_interval <= 5:
        raise ValueError("poll interval must be 0.05..5 seconds")
    if stimulus not in ("rustdesk", "rdp"):
        raise ValueError("unsupported takeover stimulus")
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        state = lease.status()
        try:
            fresh_input = bool(lease.probe.human_input_fresh())
            rdp_active = bool(lease.probe.rdp_active())
        except Exception as exc:
            raise LeaseError("input takeover probe failed") from exc
        valid_stimulus = (fresh_input and not rdp_active) if stimulus == "rustdesk" else (rdp_active and state.get("rdp_latched") is True)
        if state.get("state") == HUMAN_OWNED and valid_stimulus:
            # A second read proves the persisted state, rather than a single
            # transient probe result from the caller.
            persisted = lease.status()
            try:
                second_fresh = bool(lease.probe.human_input_fresh())
                second_rdp = bool(lease.probe.rdp_active())
            except Exception as exc:
                raise LeaseError("input takeover probe failed") from exc
            second_valid = (second_fresh and not second_rdp) if stimulus == "rustdesk" else (second_rdp and persisted.get("rdp_latched") is True)
            if persisted.get("state") == HUMAN_OWNED and second_valid:
                return persisted
        sleep(poll_interval)
    raise LeaseError("timed out waiting for the expected takeover stimulus")


def _artifacts(_root: pathlib.Path, capture: _ScreenshotHandle, _session_id: str):
    paths = (capture.metadata_path, capture.logs_path, capture.text_path)
    if any(_windows_reparse_point(path) or path.is_symlink() or not path.is_file() for path in paths):
        raise RecordingError("immutable evidence artifact is unsafe or missing")
    if not capture.frames or not capture.text_path.read_text(encoding="utf-8").strip():
        raise RecordingError("capture produced empty text coverage")
    return {"metadata": [capture.metadata_path], "logs": [capture.logs_path], "ocr_text": [capture.text_path]}


def assert_console_ready(lease: LeaseStore):
    try:
        if lease.probe.rdp_active() or not lease.probe.console_ready():
            raise LeaseError("console readiness gate failed")
    except LeaseError:
        raise
    except Exception as exc:
        raise LeaseError("console readiness gate failed") from exc


def assert_protected_root(args):
    expected_raw = pathlib.Path(DEFAULT_ROOT)
    candidates = (expected_raw, pathlib.Path(args.lease_root), pathlib.Path(args.evidence_root))
    for candidate in candidates:
        current = candidate
        while True:
            if _windows_reparse_point(current) or current.is_symlink():
                raise RecordingError("provisioned RalphSharedConsole root is unsafe")
            if current == current.parent:
                break
            current = current.parent
    expected = pathlib.Path(os.path.abspath(expected_raw))
    if any(pathlib.Path(os.path.abspath(candidate)) != expected for candidate in candidates[1:]):
        raise RecordingError("drill roots must be the provisioned RalphSharedConsole root")
    if not expected.is_dir():
        raise RecordingError("provisioned RalphSharedConsole root is unavailable or unsafe")


def assert_reacquisition_refused(recorder: ComputerUseRecorder, incident_id: str, session_id: str):
    """Attempt reacquisition through the mandatory recorder broker."""
    acquired = False
    try:
        with recorder.session(incident_id, session_id, {}, False, heartbeat_interval=0.5):
            acquired = True
    except LeaseError as exc:
        if not acquired and str(exc) == "console is not available for agent control":
            return
        raise
    except RecordingError:
        if acquired:
            raise LeaseError("lease reacquisition unexpectedly succeeded")
        raise
    raise LeaseError("lease reacquisition unexpectedly succeeded")


def assert_takeover_action_denied(session):
    try:
        session.action(lambda: None)
    except RecordingError:
        return
    raise LeaseError("broker allowed an action after human takeover")


def run(args) -> int:
    if sys.platform != "win32":
        raise RecordingError("the live drill must run in the active Windows console session")
    assert_protected_root(args)
    if not 0.1 <= args.settle <= 30:
        raise ValueError("settle must be 0.1..30 seconds")
    root = pathlib.Path(args.evidence_root)
    lease = LeaseStore(args.lease_root)
    time.sleep(args.settle)
    assert_console_ready(lease)
    current = lease.status()
    if current.get("state") != "FREE" or current.get("rdp_latched"):
        raise LeaseError("lease is not free after console readiness gate")
    capture_backend = ScreenshotCapture(args.capture_interval, args.stimulus)
    recorder = ComputerUseRecorder(root, lease, capture_backend, secret_patterns=[SENSITIVE.pattern])
    capture_handle: list[_ScreenshotHandle] = []
    def artifacts():
        if not capture_handle:
            raise RecordingError("capture handle unavailable")
        return _artifacts(root, capture_handle[0], args.session_id)
    session = recorder.session(args.incident_id, args.session_id, artifacts, True, heartbeat_interval=args.heartbeat)
    body_error = finish_error = None
    expected_takeover = denied = False
    try:
        session.__enter__()
        capture_handle.append(session._session["handle"])
        print(json.dumps({"phase": "AGENT_OWNED_WAIT", "session_id": args.session_id}, sort_keys=True), flush=True)
        takeover = wait_for_human_takeover(lease, args.timeout, args.poll_interval, args.stimulus)
        expected_takeover = True
        print(json.dumps({"phase": "HUMAN_OWNED", "generation": takeover["generation"]}, sort_keys=True), flush=True)
        assert_takeover_action_denied(session)
        denied = True
        assert_reacquisition_refused(recorder, args.incident_id, args.session_id + "-reacquire")
        print(json.dumps({"phase": "REACQUIRE_REFUSED"}, sort_keys=True), flush=True)
    except BaseException as exc:
        body_error = exc
    finally:
        if getattr(session, "_session", None) is not None and not session._finished:
            try:
                session.finish()
            except BaseException as exc:
                finish_error = exc
    if body_error is not None:
        raise body_error
    if finish_error is not None:
        if not isinstance(finish_error, RecordingError):
            raise finish_error
        evidence = session.evidence or {}
        capture_stopped = bool(capture_handle and not capture_handle[0]._thread.is_alive())
        valid_expected = (expected_takeover and denied and evidence.get("scrub_verdict") == "not_clean"
                          and evidence.get("capture_verified") is True
                          and evidence.get("recording_nonempty") is True
                          and evidence.get("scrub_coverage_supplied") is True
                          and evidence.get("capture_stopped") is True
                          and evidence.get("artifacts_verified") is True
                          and evidence.get("artifact_count", 0) >= 3 and capture_stopped
                          and capture_handle[0]._error is None)
        if not valid_expected:
            raise finish_error
    elif not expected_takeover or not denied:
        raise LeaseError("takeover denial evidence was incomplete")
    return 0


def recover(args) -> int:
    if sys.platform != "win32":
        raise RecordingError("recover-ready must run in the active Windows console session")
    assert_protected_root(args)
    if not 0.1 <= args.settle <= 30:
        raise ValueError("settle must be 0.1..30 seconds")
    time.sleep(args.settle)
    state = LeaseStore(args.lease_root).recover_ready()
    print(json.dumps({"phase": "RECOVER_READY", "generation": state["generation"], "state": state["state"]}, sort_keys=True))
    return 0


def preflight(args) -> int:
    if sys.platform != "win32":
        raise RecordingError("preflight must run in the active Windows console session")
    assert_protected_root(args)
    lease = LeaseStore(args.lease_root)
    rdp_active = console_ready = False
    try:
        rdp_active = bool(lease.probe.rdp_active())
        console_ready = bool(lease.probe.console_ready())
        state = lease.status()
        lease_free = state.get("state") == "FREE" and state.get("rdp_latched") is False
    except Exception:
        lease_free = False
    print(json.dumps({"console_ready": console_ready, "lease_free": lease_free, "rdp_active": rdp_active}, sort_keys=True))
    return 0 if console_ready and lease_free and not rdp_active else 2


def main(argv=None):
    if not _standalone_cli_allowed():
        print("ERROR: bundled recovery CLI is not an authorized maintenance entrypoint", file=sys.stderr)
        return 2
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["preflight", "takeover", "recover-ready"])
    parser.add_argument("--lease-root", default=None)
    parser.add_argument("--evidence-root", default=None)
    parser.add_argument("--incident-id", default="issue-1631")
    parser.add_argument("--session-id", default="console-takeover")
    parser.add_argument("--timeout", type=float, default=120)
    parser.add_argument("--stimulus", choices=["rustdesk", "rdp"], default="rustdesk")
    parser.add_argument("--poll-interval", type=float, default=0.1)
    parser.add_argument("--heartbeat", type=float, default=0.5)
    parser.add_argument("--capture-interval", type=float, default=1.0)
    parser.add_argument("--settle", type=float, default=3.0)
    args = parser.parse_args(argv)
    if args.lease_root is None:
        args.lease_root = str(LeaseStore().root)
    if args.evidence_root is None:
        args.evidence_root = args.lease_root
    try:
        if args.command == "preflight":
            return preflight(args)
        return run(args) if args.command == "takeover" else recover(args)
    except (LeaseError, RecordingError, OSError, ValueError):
        print("ERROR: DRILL_FAILED", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
