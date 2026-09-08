#!/usr/bin/env python3
"""Fixed packet relay endpoint; data files only, never an operational dispatcher.

Install beside the attended worker/observer. Windows accepts only permit and
attendance packets; Mac accepts only challenges and bounded observer-stop data.
No argument selects a host, arbitrary path, key, shell command, or executable.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import uuid

from ninjatrader_recovery_transport import MAX_PACKET_BYTES, TransportError, read_fixed, safe_root, write_fixed


def root():
    if os.name == "nt":
        return Path(r"C:\ProgramData\RalphAttendedRecovery")
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "RalphAttendedRecovery"
    raise TransportError("packet endpoint requires the fixed Windows or macOS host")


def endpoint(action, packet, *, run_id=None, incoming=None):
    directory = root()
    windows = os.name == "nt"
    allowed_read = {"challenge", "dispatch-report", "startup-report", "recording-report"} if windows else {"attendance", "manifest"}
    allowed_write = {"permit", "attendance", "recording-finish"} if windows else {"challenge", "observer-stop"}
    if action == "write" and packet in allowed_write:
        if type(incoming) is not bytes or not 0 < len(incoming) <= MAX_PACKET_BYTES:
            raise TransportError("packet size invalid")
        # Structural parsing only. The destination worker/observer is the sole
        # signature and authority verifier; this endpoint cannot mint authority.
        value = json.loads(incoming)
        if type(value) is not dict:
            raise TransportError("packet must be an object")
        write_fixed(directory, packet + ".json", incoming)
        return b'{"stored":true}'
    if action == "read" and packet in allowed_read:
        if packet == "manifest":
            if type(run_id) is not str or str(uuid.UUID(run_id)) != run_id:
                raise TransportError("exact observer run required")
            directory = safe_root(directory) / ("capture-" + run_id)
        elif run_id is not None:
            raise TransportError("run ID is only valid for manifest reads")
        return read_fixed(directory, packet + ".json")
    raise TransportError("packet route is not allowed")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("read", "write"))
    parser.add_argument("packet", choices=("challenge", "permit", "attendance", "dispatch-report", "startup-report", "recording-report", "recording-finish", "manifest", "observer-stop"))
    parser.add_argument("--run-id")
    args = parser.parse_args(argv)
    try:
        incoming = sys.stdin.buffer.read(MAX_PACKET_BYTES + 1) if args.action == "write" else None
        sys.stdout.buffer.write(endpoint(args.action, args.packet, run_id=args.run_id, incoming=incoming))
        return 0
    except Exception:
        print('{"error":"packet_unavailable"}')
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
