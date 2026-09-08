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
import json
import os
import pathlib
import re
import sys
import threading
import time
from typing import Callable

from nt_ui_lease import HUMAN_OWNED, LeaseError, LeaseStore
from record_computer_use import ComputerUseRecorder, RecordingError

try:
    from PIL import ImageGrab
except ImportError:  # pragma: no cover - exercised on an unprovisioned host
    ImageGrab = None


SENSITIVE = re.compile(r"(?i)(password|token|secret|api[_ -]?key|private\s+key)\s*[:=]")


class ScreenshotCapture:
    """Small real screenshot backend for ComputerUseRecorder.

    Pillow's ImageGrab is deliberately required on Windows.  There is no
    synthetic/fallback capture path: a missing or unusable desktop capture is
    a failed drill.
    """

    def __init__(self, interval: float = 1.0):
        if ImageGrab is None:
            raise RecordingError("Pillow is required for the Windows screenshot backend")
        try:
            import pywinauto  # noqa: F401 - dependency/readiness check
        except ImportError as exc:
            raise RecordingError("pywinauto is required for Windows UI text coverage") from exc
        if not 0.1 <= interval <= 5:
            raise RecordingError("capture interval must be 0.1..5 seconds")
        self.interval = interval

    def start(self, path: pathlib.Path):
        return _ScreenshotHandle(path, self.interval)


class _ScreenshotHandle:
    def __init__(self, path: pathlib.Path, interval: float):
        self.path, self.interval = path, interval
        self._alive = True
        self._error: Exception | None = None
        self.frames_dir = path.with_name(path.stem + ".frames")
        if self.frames_dir.exists() or self.frames_dir.is_symlink():
            raise RecordingError("capture frame directory already exists")
        self.frames_dir.mkdir()
        self.frames: list[pathlib.Path] = []
        self.text_frames: list[str] = []
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._frame_count = 0
        try:
            self._write()
            self._thread = threading.Thread(target=self._capture_loop, name="console-drill-capture", daemon=True)
            self._thread.start()
        except Exception as exc:
            self._alive, self._error = False, exc
            raise RecordingError("desktop screenshot capture failed") from exc

    def _write(self):
        image = ImageGrab.grab(all_screens=True)
        text = self._capture_ui_text()
        if SENSITIVE.search(text):
            raise RecordingError("UI text secret detector matched raw desktop text")
        frame = self.frames_dir / (f"{self._frame_count:06d}.png")
        temporary = self.frames_dir / (f".{self._frame_count:06d}.tmp")
        image.save(temporary, format="PNG")
        os.replace(temporary, frame)
        # The .capture file is a bounded, append-only frame archive.  Each
        # record is length-prefixed so the evidence consumer can enumerate
        # every genuine frame without treating a concatenated PNG as one file.
        payload = frame.read_bytes()
        with self.path.open("ab") as archive:
            archive.write(len(payload).to_bytes(8, "big"))
            archive.write(payload)
        self.frames.append(frame)
        self.text_frames.append(text)
        self._frame_count += 1

    @staticmethod
    def _capture_ui_text() -> str:
        # UI Automation is the provisioned Windows-native text backend.  It
        # reports actual visible controls; there is no placeholder text path.
        from pywinauto import Desktop
        values = []
        for window in Desktop(backend="uia").windows():
            if not window.is_visible():
                continue
            values.append(window.window_text())
            for child in window.descendants():
                if child.is_visible():
                    values.append(child.window_text())
        text = "\n".join(value.strip() for value in values if isinstance(value, str) and value.strip())
        if not text.strip():
            raise RecordingError("Windows UI text coverage is empty")
        return text + "\n"

    def _capture_loop(self):
        while not self._stop.wait(self.interval):
            try:
                self._write()
            except Exception as exc:
                self._error = exc
                self._alive = False
                return

    def is_alive(self):
        return bool(self._alive and self._thread is not None and self._thread.is_alive()
                    and self.frames and self.path.is_file() and self.path.stat().st_size > 0)

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=max(1.0, self.interval * 2))
            if self._thread.is_alive():
                self._alive = False
        self._alive = False


def wait_for_human_takeover(
    lease: LeaseStore,
    timeout: float,
    poll_interval: float = 0.1,
    sleep: Callable[[float], None] = time.sleep,
):
    """Wait only for the monitor/real input probe to persist HUMAN_OWNED."""
    if not 1 <= timeout <= 300:
        raise ValueError("timeout must be 1..300 seconds")
    if not 0.05 <= poll_interval <= 5:
        raise ValueError("poll interval must be 0.05..5 seconds")
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        state = lease.status()
        if state.get("state") == HUMAN_OWNED:
            # A second read proves the persisted state, rather than a single
            # transient probe result from the caller.
            persisted = lease.status()
            if persisted.get("state") == HUMAN_OWNED:
                return persisted
        sleep(poll_interval)
    raise LeaseError("timed out waiting for authenticated RustDesk input takeover")


def _artifacts(root: pathlib.Path, capture: _ScreenshotHandle, session_id: str):
    artifact_root = root / "artifacts" / session_id
    artifact_root.mkdir(parents=True, exist_ok=True)
    metadata = artifact_root / "metadata.json"
    logs = artifact_root / "lease.log"
    ocr = artifact_root / "ocr.txt"
    metadata.write_text(json.dumps({"drill": "1631", "session_id": session_id}, sort_keys=True), encoding="utf-8")
    logs.write_text("awaiting authenticated human input; no UI action issued\n", encoding="utf-8")
    if not capture.frames or len(capture.frames) != len(capture.text_frames):
        raise RecordingError("capture/text coverage frame counts do not match")
    ocr_text = "".join(capture.text_frames)
    if not ocr_text.strip():
        raise RecordingError("OCR produced empty coverage")
    ocr.write_text(ocr_text, encoding="utf-8")
    return {"metadata": [metadata], "logs": [logs], "ocr_text": [ocr]}


def assert_console_ready(lease: LeaseStore):
    try:
        if lease.probe.rdp_active() or not lease.probe.console_ready():
            raise LeaseError("console readiness gate failed")
    except LeaseError:
        raise
    except Exception as exc:
        raise LeaseError("console readiness gate failed") from exc


def assert_reacquisition_refused(recorder: ComputerUseRecorder, incident_id: str, session_id: str):
    """Attempt reacquisition through the mandatory recorder broker."""
    acquired = False
    try:
        with recorder.session(incident_id, session_id, {}, False, heartbeat_interval=0.5):
            acquired = True
    except LeaseError:
        return
    except RecordingError:
        if acquired:
            raise LeaseError("lease reacquisition unexpectedly succeeded")
        raise
    raise LeaseError("lease reacquisition unexpectedly succeeded")


def run(args) -> int:
    if sys.platform != "win32":
        raise RecordingError("the live drill must run in the active Windows console session")
    root = pathlib.Path(args.evidence_root)
    lease = LeaseStore(args.lease_root)
    time.sleep(args.settle)
    assert_console_ready(lease)
    current = lease.status()
    if current.get("state") != "FREE" or current.get("rdp_latched"):
        raise LeaseError("lease is not free after console readiness gate")
    capture_backend = ScreenshotCapture(args.capture_interval)
    recorder = ComputerUseRecorder(root, lease, capture_backend, secret_patterns=[SENSITIVE.pattern])
    capture_handle: list[_ScreenshotHandle] = []
    def artifacts():
        if not capture_handle:
            raise RecordingError("capture handle unavailable")
        return _artifacts(root, capture_handle[0], args.session_id)
    session = recorder.session(args.incident_id, args.session_id, artifacts, True, heartbeat_interval=args.heartbeat)
    session.__enter__()
    capture_handle.append(session._session["handle"])
    print(json.dumps({"phase": "AGENT_OWNED_WAIT", "session_id": args.session_id}, sort_keys=True), flush=True)
    takeover = wait_for_human_takeover(lease, args.timeout, args.poll_interval)
    # Make the observed takeover part of the broker's final verdict even if
    # the heartbeat thread has not yet reached its next tick.
    session._remember_failure(LeaseError("human takeover detected"))
    print(json.dumps({"phase": "HUMAN_OWNED", "generation": takeover["generation"]}, sort_keys=True), flush=True)
    assert_reacquisition_refused(recorder, args.incident_id, args.session_id + "-reacquire")
    print(json.dumps({"phase": "REACQUIRE_REFUSED"}, sort_keys=True), flush=True)
    try:
        session.finish()
    except RecordingError:
        # A lease takeover is the expected negative result.  Any artifact,
        # capture, or scrub failure remains a hard failure.
        evidence = session.evidence or {}
        if not (session._failure is not None and evidence.get("scrub_verdict") == "not_clean"
                and evidence.get("capture_verified") is True
                and evidence.get("recording_nonempty") is True
                and evidence.get("scrub_coverage_supplied") is True):
            raise
    return 0


def recover(args) -> int:
    if sys.platform != "win32":
        raise RecordingError("recover-ready must run in the active Windows console session")
    if not 0.1 <= args.settle <= 30:
        raise ValueError("settle must be 0.1..30 seconds")
    time.sleep(args.settle)
    state = LeaseStore(args.lease_root).recover_ready()
    print(json.dumps({"phase": "RECOVER_READY", "generation": state["generation"], "state": state["state"]}, sort_keys=True))
    return 0


def preflight(args) -> int:
    if sys.platform != "win32":
        raise RecordingError("preflight must run in the active Windows console session")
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
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["preflight", "takeover", "recover-ready"])
    parser.add_argument("--lease-root", default=None)
    parser.add_argument("--evidence-root", default=None)
    parser.add_argument("--incident-id", default="issue-1631")
    parser.add_argument("--session-id", default="console-takeover")
    parser.add_argument("--timeout", type=float, default=120)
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
