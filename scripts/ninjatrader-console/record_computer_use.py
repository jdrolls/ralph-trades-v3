#!/usr/bin/env python3
"""Fail-closed, tamper-evident Computer Use recording controller."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import math
import os
import re
import socket
import subprocess
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Mapping, Optional, Sequence

from nt_ui_lease import AGENT_OWNED, LeaseError, LeaseStore, validate_generation, validate_owner

MIN_RETENTION_DAYS = 90
SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")


class RecordingError(RuntimeError):
    """Recording or scrub evidence failed closed."""


def _safe_id(value: str, name: str) -> str:
    if not isinstance(value, str) or not SAFE_ID.fullmatch(value):
        raise RecordingError(f"{name} must be bounded safe ASCII")
    return value


def _utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat().replace("+00:00", "Z")


def _atomic_json(path: Path, payload: Mapping[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(payload, stream, sort_keys=True, separators=(",", ":"))
            stream.write("\n"); stream.flush(); os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        with contextlib.suppress(FileNotFoundError): os.unlink(temporary)


def scrub_text(texts: Optional[Iterable[str]], *, secrets: Sequence[str], patterns: Sequence[str]) -> dict:
    if texts is None:
        return {"approved": False, "reason": "scrub_input_missing", "matches": []}
    material = "\n".join(str(item) for item in texts)
    if not material.strip():
        return {"approved": False, "reason": "scrub_input_empty", "matches": []}
    matches = []
    for index, secret in enumerate(secrets):
        if not secret:
            return {"approved": False, "reason": "configured_secret_empty", "matches": []}
        if secret in material:
            matches.append(f"secret:{index}")
    for index, pattern in enumerate(patterns):
        if not pattern:
            return {"approved": False, "reason": "configured_pattern_empty", "matches": []}
        try:
            if re.search(pattern, material): matches.append(f"pattern:{index}")
        except re.error:
            return {"approved": False, "reason": f"invalid_pattern:{index}", "matches": []}
    return {"approved": not matches, "reason": "clean" if not matches else "secret_detected", "matches": matches}


@dataclass
class RecordingSession:
    lease_store: LeaseStore
    owner: str
    generation: int
    incident_id: str
    session_id: str
    root: Path
    process: object
    recording_path: Path
    evidence_path: Path
    started_at: float
    clock: Callable[[], float] = time.time
    secrets: Sequence[str] = field(default_factory=tuple)
    patterns: Sequence[str] = field(default_factory=tuple)
    stopped: bool = False

    def assert_safe(self) -> None:
        state = self.lease_store.status()
        if state.get("state") != AGENT_OWNED:
            raise RecordingError("UI lease is no longer agent-owned")
        if state.get("owner") != self.owner or state.get("generation") != self.generation:
            raise RecordingError("UI lease owner or generation changed")
        poll = getattr(self.process, "poll", None)
        if not callable(poll) or poll() is not None:
            raise RecordingError("capture process exited early")

    def finalize(self, *, scrub_input: Optional[Iterable[str]]) -> dict:
        if self.stopped:
            raise RecordingError("recording session already finalized")
        self.stopped = True
        poll = getattr(self.process, "poll", None)
        if not callable(poll) or poll() is not None:
            raise RecordingError("capture process exited before finalization")
        terminate = getattr(self.process, "terminate", None)
        wait = getattr(self.process, "wait", None)
        if callable(terminate): terminate()
        if callable(wait):
            try: wait(timeout=10)
            except TypeError: wait()
            except subprocess.TimeoutExpired:
                kill = getattr(self.process, "kill", None)
                if callable(kill): kill()
                wait(timeout=5)
        ended = float(self.clock())
        size = self.recording_path.stat().st_size if self.recording_path.is_file() else 0
        digest = hashlib.sha256(self.recording_path.read_bytes()).hexdigest() if size else None
        scrub = scrub_text(scrub_input, secrets=self.secrets, patterns=self.patterns)
        evidence = {
            "schema": 1, "incident_id": self.incident_id, "session_id": self.session_id,
            "host": socket.gethostname(), "lease_generation": self.generation,
            "started_at": _utc(self.started_at), "ended_at": _utc(ended),
            "recording_sha256": digest, "recording_bytes": size, "scrub": scrub,
            "approved": bool(size and scrub["approved"]),
        }
        _atomic_json(self.evidence_path, evidence)
        if not size:
            raise RecordingError("capture produced an empty recording")
        if not scrub["approved"]:
            raise RecordingError(f"secret scrub failed: {scrub['reason']}")
        return evidence


def assert_safe(session: RecordingSession) -> None:
    """Required caller checkpoint before every UI action and on a short heartbeat."""
    if not isinstance(session, RecordingSession):
        raise RecordingError("invalid recording session")
    session.assert_safe()


class RecordingController:
    def __init__(self, lease_store: LeaseStore, root: Path, *,
                 capture_factory: Callable[[Path], object], clock: Callable[[], float] = time.time,
                 secrets: Sequence[str] = (), patterns: Sequence[str] = ()):
        self.lease_store = lease_store
        self.root = Path(root)
        self.capture_factory = capture_factory
        self.clock = clock
        self.secrets = tuple(secrets); self.patterns = tuple(patterns)

    def start(self, *, owner: str, generation: int, incident_id: str,
              session_id: Optional[str] = None) -> RecordingSession:
        owner = validate_owner(owner); generation = validate_generation(generation)
        incident_id = _safe_id(incident_id, "incident_id")
        session_id = _safe_id(session_id or str(uuid.uuid4()), "session_id")
        state = self.lease_store.status()
        if state.get("state") != AGENT_OWNED or state.get("owner") != owner or state.get("generation") != generation:
            raise RecordingError("a current matching AGENT_OWNED lease is required")
        recordings = self.root / "recordings"; evidence = self.root / "evidence"
        recordings.mkdir(parents=True, exist_ok=True); evidence.mkdir(parents=True, exist_ok=True)
        path = recordings / f"{incident_id}-{session_id}.mkv"
        process = self.capture_factory(path)
        poll = getattr(process, "poll", None)
        if not callable(poll) or poll() is not None:
            raise RecordingError("capture backend did not remain alive")
        initiated = getattr(process, "output_initiated", None)
        if not callable(initiated) or not initiated():
            terminate = getattr(process, "terminate", None)
            if callable(terminate): terminate()
            raise RecordingError("capture output was not initiated")
        session = RecordingSession(self.lease_store, owner, generation, incident_id,
            session_id, self.root, process, path, evidence / f"{incident_id}-{session_id}.json",
            float(self.clock()), self.clock, self.secrets, self.patterns)
        session.assert_safe()
        return session


def prune_retention(root: Path, *, now: float, retention_days: int = MIN_RETENTION_DAYS) -> list[Path]:
    if isinstance(retention_days, bool) or retention_days < MIN_RETENTION_DAYS:
        raise RecordingError("retention must be at least 90 days")
    if not math.isfinite(float(now)):
        raise RecordingError("now must be finite")
    root = Path(root)
    if root.is_symlink():
        raise RecordingError("retention root cannot be a symlink")
    root = root.resolve(strict=True)
    cutoff = float(now) - retention_days * 86400
    removed = []
    for name in ("recordings", "evidence"):
        directory = root / name
        if not directory.exists(): continue
        if directory.is_symlink() or directory.resolve() != directory:
            raise RecordingError(f"unsafe retention directory: {directory}")
        for item in directory.iterdir():
            if item.is_symlink() or not item.is_file(): continue
            if item.stat().st_mtime < cutoff:
                item.unlink(); removed.append(item)
    return removed


class FFmpegCapture:
    def __init__(self, path: Path):
        self.path = path
        command = ["ffmpeg", "-nostdin", "-y", "-f", "gdigrab", "-framerate", "10",
                   "-i", "desktop", "-c:v", "libx264", "-preset", "veryfast", str(path)]
        self.process = subprocess.Popen(command, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    def poll(self): return self.process.poll()
    def terminate(self): return self.process.terminate()
    def kill(self): return self.process.kill()
    def wait(self, timeout=None): return self.process.wait(timeout=timeout)
    def output_initiated(self) -> bool:
        for _ in range(50):
            if self.poll() is not None: return False
            if self.path.is_file(): return True
            time.sleep(0.1)
        return False


def ffmpeg_capture(path: Path) -> FFmpegCapture:
    return FFmpegCapture(path)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--state-path", type=Path, required=True); parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--owner", required=True); parser.add_argument("--generation", required=True, type=int)
    parser.add_argument("--incident-id", required=True); parser.add_argument("--session-id")
    args = parser.parse_args(argv)
    try:
        controller = RecordingController(LeaseStore(args.state_path), args.root, capture_factory=ffmpeg_capture)
        session = controller.start(owner=args.owner, generation=args.generation,
            incident_id=args.incident_id, session_id=args.session_id)
        print(json.dumps({"session_id": session.session_id, "recording": str(session.recording_path)}))
        return 0
    except (LeaseError, RecordingError, OSError) as exc:
        print(f"ERROR: {exc}", file=os.sys.stderr); return 2


if __name__ == "__main__":
    raise SystemExit(main())
