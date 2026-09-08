#!/usr/bin/env python3
"""One attended macOS observation session; no UI input or Windows actions.

Run locally inside the already authorized macOS desktop session. The compiled
fixed Swift helper obtains real foreground/input/capture/OCR evidence. Signed
short-lived acknowledgements authorize custody only, never broker/process risk.
A fresh run is required after any input, foreground or session change.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
import uuid

from ninjatrader_recovery_transport import (
    MAX_ATTENDANCE_SECONDS, TransportError, canonical, open_packet,
    read_fixed, safe_root, seal, validate_challenge, write_fixed,
)

ROOT = Path.home() / "Library" / "Application Support" / "RalphAttendedRecovery"
HELPER = Path(__file__).resolve().parent / "ninjatrader-console" / "Observe-RalphRecovery"


def validate_frame(frame, *, started, now, baseline):
    if (type(frame) is not dict
            or set(frame) != {"started_at", "finished_at", "foreground_pid", "foreground_bundle", "input_counters", "ocr_sha256", "foreground_window_id", "window_title_sha256"}
            or frame["foreground_bundle"] != "com.carriez.rustdesk"
            or type(frame["foreground_pid"]) is not int or frame["foreground_pid"] <= 0
            or type(frame["foreground_window_id"]) is not int or frame["foreground_window_id"] <= 0
            or any(type(frame[name]) is not str or not re.fullmatch(r"[0-9a-f]{64}", frame[name]) for name in ("ocr_sha256", "window_title_sha256"))
            or type(frame["input_counters"]) is not list or len(frame["input_counters"]) != 9
            or any(type(value) is not int or not 0 <= value < 2**32 for value in frame["input_counters"])):
        raise TransportError("malformed native observation")
    if (type(frame["started_at"]) not in {int, float} or type(frame["finished_at"]) not in {int, float}
            or not started <= frame["started_at"] <= frame["finished_at"] <= now
            or now - frame["started_at"] >= MAX_ATTENDANCE_SECONDS):
        raise TransportError("native observation is stale")
    identity = (frame["foreground_pid"], frame["foreground_window_id"], frame["window_title_sha256"], tuple(frame["input_counters"]))
    if baseline is not None and identity != baseline:
        raise TransportError("desktop custody changed")
    return identity


def observe(*, root, claim_id, duration=60):
    if sys.platform != "darwin":
        raise TransportError("observer must run in the attended macOS session")
    if str(uuid.UUID(claim_id)) != claim_id or not 1 <= duration <= 120:
        raise TransportError("invalid observer scope")
    root = safe_root(root)
    if root.stat().st_uid != os.geteuid() or root.stat().st_mode & 0o077:
        raise TransportError("observer root must be private to its owner")
    for name in ("challenge.key", "observer.key", "secret-patterns.json", "rustdesk-peer-title.txt"):
        path = root / name
        read_fixed(root, name)
        if path.stat().st_uid != os.geteuid() or path.stat().st_mode & 0o077:
            raise TransportError("observer trust material must be private to its owner")
    # Protected deployment owns these three fixed files; no key or regex is
    # accepted from an operational request or printed in evidence.
    challenge_key = read_fixed(root, "challenge.key")
    observer_key = read_fixed(root, "observer.key")
    if challenge_key == observer_key:
        raise TransportError("observer and challenge keys must be distinct")
    expected_title = read_fixed(root, "rustdesk-peer-title.txt").decode("utf-8").rstrip("\r\n")
    if not expected_title:
        raise TransportError("expected RustDesk window title required")
    patterns_raw = json.loads(read_fixed(root, "secret-patterns.json"))
    if type(patterns_raw) is not list or not patterns_raw or any(type(p) is not str or not p.strip() for p in patterns_raw):
        raise TransportError("nonempty secret detectors required")
    patterns = tuple(re.compile(p, re.IGNORECASE) for p in patterns_raw)
    challenge = validate_challenge(open_packet(read_fixed(root, "challenge.json"), challenge_key, purpose="challenge"), time.time())
    run_id = str(uuid.uuid4())
    records = root / ("capture-" + run_id)
    records.mkdir(mode=0o700)
    baseline = None
    entries = []
    clean = False
    begin = time.monotonic()
    try:
        while time.monotonic() - begin < duration:
            try:
                stop = json.loads(read_fixed(root, "observer-stop.json"))
            except FileNotFoundError:
                stop = None
            if type(stop) is dict and set(stop) == {"observer_run_id"} and stop["observer_run_id"] == run_id:
                break
            validate_challenge(challenge, time.time())
            capture = records / (f"{len(entries):04d}.png")
            started = time.time()
            child = subprocess.Popen([str(HELPER), str(capture), challenge["nonce"]], stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
            try:
                output, _ = child.communicate(timeout=3)
            except subprocess.TimeoutExpired:
                os.killpg(child.pid, signal.SIGKILL)
                child.communicate()
                raise TransportError("native capture deadline exceeded")
            if child.returncode != 0:
                raise TransportError("native capture or desktop custody check failed")
            frame = json.loads(output)
            now = time.time()
            baseline = validate_frame(frame, started=started, now=now, baseline=baseline)
            if frame["window_title_sha256"] != hashlib.sha256(expected_title.encode()).hexdigest():
                raise TransportError("native window title binding mismatch")
            # A compromised/replaced helper is outside the trust boundary;
            # still validate the exact challenge in collected text here too.
            coverage_path = records / (capture.stem + ".ocr.txt")
            if coverage_path.is_symlink() or not coverage_path.is_file():
                raise TransportError("scrubbed native OCR coverage missing")
            coverage = coverage_path.read_bytes()
            if hashlib.sha256(coverage).hexdigest() != frame["ocr_sha256"]:
                raise TransportError("native OCR coverage digest mismatch")
            ocr_text = coverage.decode("utf-8")
            expected = "RALPHRECOVERY" + challenge["nonce"]
            if not any(line.replace(" ", "") == expected for line in ocr_text.splitlines()):
                raise TransportError("worker challenge missing from actual capture")
            if any(pattern.search(ocr_text) for pattern in patterns):
                raise TransportError("captured evidence did not pass secret scrub")
            if capture.is_symlink() or not capture.is_file() or not capture.stat().st_size:
                raise TransportError("capture file unavailable")
            digest = hashlib.sha256(capture.read_bytes()).hexdigest()
            # Store OCR coverage only after scrub. Unscrubbed screenshots remain
            # protected local artifacts marked not_clean on any failure.
            entries.append({"capture": capture.name, "sha256": digest, "observed_at": frame["started_at"], "foreground_pid": frame["foreground_pid"], "foreground_window_id": frame["foreground_window_id"], "window_title_sha256": frame["window_title_sha256"], "ocr_sha256": frame["ocr_sha256"]})
            ack = {"nonce": challenge["nonce"], "session_id": challenge["session_id"], "worker_pid": challenge["worker_pid"],
                   "claim_id": claim_id, "issued_at": frame["started_at"], "expires_at": frame["started_at"] + MAX_ATTENDANCE_SECONDS,
                   "capture_sha256": digest, "observer_run_id": run_id, "foreground_pid": frame["foreground_pid"], "foreground_window_id": frame["foreground_window_id"], "window_title_sha256": frame["window_title_sha256"], "mode": "attended_console"}
            write_fixed(root, "attendance.json", canonical(seal(ack, observer_key, purpose="attendance")))
            time.sleep(0.1)
        clean = bool(entries)
    finally:
        # Revoke the current acknowledgement on every exit. Already relayed
        # copies expire within two seconds and cannot authorize another claim.
        write_fixed(root, "attendance.json", canonical(seal({"revoked": True, "observer_run_id": run_id}, observer_key, purpose="attendance")))
        frames = canonical(entries)
        (records / "frames.json").write_bytes(frames)
        # The signed manifest stays bounded even for long capture sequences;
        # its digest binds the complete private frame/OCR coverage index.
        manifest = {"observer_run_id": run_id, "claim_id": claim_id, "mode": "attended_console", "scrub_verdict": "clean" if clean else "not_clean", "frame_count": len(entries), "frames_sha256": hashlib.sha256(frames).hexdigest()}
        (records / "manifest.json").write_bytes(canonical(seal(manifest, observer_key, purpose="capture_manifest")))
    return {"observer_run_id": run_id, "scrub_verdict": "clean" if clean else "not_clean", "frame_count": len(entries)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--claim-id", required=True)
    args = parser.parse_args()
    try:
        print(json.dumps(observe(root=ROOT, claim_id=args.claim_id), sort_keys=True))
        return 0
    except Exception:
        print('{"verdict":"blocked","reason":"attendance_unproven"}')
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
