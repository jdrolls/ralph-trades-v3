#!/usr/bin/env python3
"""Authenticated wire contract for the manually started attended NT worker.

The transport key is NOT the capability issuer key. Only the trusted coordinator,
following a successful PostgreSQL execution fence, may sign a dispatch permit.
This module has no signing CLI and never treats a UUID as authority by itself.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import uuid
from datetime import datetime

PROTOCOL = "ralph-attended-nt-v1"
OPERATIONS = frozenset({"ninjatrader_close", "ninjatrader_terminate", "ninjatrader_launch"})
MAX_PACKET_BYTES = 16384
MAX_PERMIT_SECONDS = 10
MAX_ATTENDANCE_SECONDS = 2
# Separate read-only recording phase. Never accepted as a dispatch extension.
MAX_RECORDING_FINISH_SECONDS = 45


def validate_recording_phase(report, permit_expires, now):
    """Bind the worker's no-more-dispatch phase to the original effect deadline."""
    if (type(report) is not dict or not _number(permit_expires) or not _number(now)
            or report.get("recording_phase") != "dispatch_closed"
            or type(report.get("recording_finish_deadline")) not in (int, float)
            or report["recording_finish_deadline"] != permit_expires + MAX_RECORDING_FINISH_SECONDS
            or type(report.get("reported_at")) not in (int, float)
            or not report["reported_at"] <= now < report["recording_finish_deadline"]):
        raise TransportError("invalid or expired read-only recording phase")
    return report["recording_finish_deadline"]


class TransportError(RuntimeError):
    pass


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _key(key):
    if type(key) is not bytes or len(key) != 32:
        raise TransportError("a dedicated 32-byte transport key is required")
    return key


def seal(payload, key, *, purpose):
    """Trusted issuer utility. Call only after the relevant durable authority check."""
    body = {"protocol": PROTOCOL, "purpose": purpose, "payload": payload}
    return {**body, "mac": hmac.new(_key(key), canonical(body), hashlib.sha256).hexdigest()}


def open_packet(raw, key, *, purpose):
    if type(raw) is not bytes or len(raw) > MAX_PACKET_BYTES:
        raise TransportError("invalid packet size")
    def unique(pairs):
        result = {}
        for k, v in pairs:
            if k in result:
                raise TransportError("duplicate packet key")
            result[k] = v
        return result
    try:
        packet = json.loads(raw, object_pairs_hook=unique, parse_constant=lambda _: (_ for _ in ()).throw(TransportError("nonfinite packet number")))
        if type(packet) is not dict or set(packet) != {"protocol", "purpose", "payload", "mac"}:
            raise TransportError("invalid packet envelope")
        signature = packet.pop("mac")
        if packet["protocol"] != PROTOCOL or packet["purpose"] != purpose or type(signature) is not str:
            raise TransportError("packet purpose mismatch")
        expected = hmac.new(_key(key), canonical(packet), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature, expected):
            raise TransportError("packet authentication failed")
        if type(packet["payload"]) is not dict:
            raise TransportError("invalid packet payload")
        return packet["payload"]
    except (ValueError, TypeError, UnicodeError) as exc:
        raise TransportError("invalid packet encoding") from exc


def _number(value):
    return type(value) in {int, float} and math.isfinite(value)


def _uuid(value):
    try:
        return type(value) is str and str(uuid.UUID(value)) == value
    except (ValueError, TypeError):
        return False


def _fresh(payload, now, maximum):
    issued, expires = payload.get("issued_at"), payload.get("expires_at")
    if (not all(_number(v) for v in (now, issued, expires))
            or not issued <= now < expires or not 0 < expires - issued <= maximum):
        raise TransportError("expired or invalid authority window")


def validate_challenge(payload, now):
    if set(payload) != {"nonce", "session_id", "worker_pid", "issued_at", "expires_at", "host", "mode"}:
        raise TransportError("invalid challenge shape")
    _fresh(payload, now, 120)
    if (payload["host"] != "nt-windows" or payload["mode"] != "attended_console"
            or type(payload["nonce"]) is not str or not re.fullmatch(r"[0-9]{32}", payload["nonce"])
            or any(type(payload[name]) is not int or payload[name] <= 0 for name in ("session_id", "worker_pid"))):
        raise TransportError("invalid challenge binding")
    return payload


def validate_permit(payload, challenge, now):
    required = {"claim_id", "intent_id", "grant_id", "lease_id", "operation", "host", "process_id", "process_started_at", "session_id", "nonce", "gate_evidence_id", "observer_run_id", "issued_at", "expires_at"}
    if set(payload) != required:
        raise TransportError("invalid permit shape")
    _fresh(payload, now, MAX_PERMIT_SECONDS)
    if (any(not _uuid(payload[name]) for name in ("claim_id", "intent_id", "grant_id", "lease_id", "observer_run_id"))
            or payload["operation"] not in OPERATIONS or payload["host"] != "nt-windows"
            or payload["nonce"] != challenge["nonce"] or type(payload["session_id"]) is not int or payload["session_id"] != challenge["session_id"]
            or type(payload["gate_evidence_id"]) is not str or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,256}", payload["gate_evidence_id"])):
        raise TransportError("permit scope mismatch")
    if payload["operation"] == "ninjatrader_launch":
        if payload["process_id"] is not None or payload["process_started_at"] is not None:
            raise TransportError("launch must bind process absence")
    else:
        try:
            started = datetime.fromisoformat(payload["process_started_at"])
        except (TypeError, ValueError):
            raise TransportError("exact process start identity is required")
        if (type(payload["process_id"]) is not int or payload["process_id"] <= 0
                or started.tzinfo is None or started.timestamp() > now):
            raise TransportError("exact process identity is required")
    return payload


def validate_attendance(payload, challenge, permit, now):
    required = {"nonce", "session_id", "worker_pid", "claim_id", "issued_at", "expires_at", "capture_sha256", "observer_run_id", "foreground_pid", "foreground_window_id", "window_title_sha256", "mode"}
    if set(payload) != required:
        raise TransportError("invalid attendance shape")
    _fresh(payload, now, MAX_ATTENDANCE_SECONDS)
    if (payload["mode"] != "attended_console" or any(payload[name] != challenge[name] for name in ("nonce", "session_id", "worker_pid"))
            or payload["claim_id"] != permit["claim_id"]
            or any(type(payload[name]) is not int for name in ("session_id", "worker_pid"))
            or payload["observer_run_id"] != permit["observer_run_id"] or not _uuid(payload["observer_run_id"])
            or any(type(payload[name]) is not int or payload[name] <= 0 for name in ("foreground_pid", "foreground_window_id"))
            or type(payload["window_title_sha256"]) is not str or not re.fullmatch(r"[0-9a-f]{64}", payload["window_title_sha256"])
            or type(payload["capture_sha256"]) is not str or not re.fullmatch(r"[0-9a-f]{64}", payload["capture_sha256"])):
        raise TransportError("attendance custody mismatch")
    return payload


def safe_root(root):
    root = Path(root)
    # Provisioning must create the root with protected ACLs; worker never creates
    # or repairs a trust root while consuming an operational request.
    for path in (root, *root.parents):
        info = path.lstat()
        if path.is_symlink() or getattr(info, "st_file_attributes", 0) & 0x400:
            raise TransportError("reparse/link in trusted path")
    if not root.is_dir():
        raise TransportError("trusted root is unavailable")
    return root


def read_fixed(root, name):
    path = safe_root(root) / name
    info = path.lstat()
    if path.is_symlink() or getattr(info, "st_file_attributes", 0) & 0x400 or not path.is_file() or info.st_size > MAX_PACKET_BYTES:
        raise TransportError("unsafe protocol file")
    return path.read_bytes()


def write_fixed(root, name, raw):
    root = safe_root(root)
    if type(raw) is not bytes or len(raw) > MAX_PACKET_BYTES:
        raise TransportError("invalid output packet")
    target = root / name
    if target.exists() or target.is_symlink():
        read_fixed(root, name)
    temp = root / (".packet-" + uuid.uuid4().hex)
    fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, target)
    finally:
        if temp.exists(): temp.unlink()


class ClaimJournal:
    """Local durable one-shot guard; PostgreSQL remains the authority source.

    A consumed claim is never retried automatically, including after a crash.
    The coordinator must reconcile the unknown effect through the SQL boundary.
    """
    def __init__(self, root):
        self.path = safe_root(root) / "claims.sqlite3"
        if self.path.exists() or self.path.is_symlink():
            info = self.path.lstat()
            if self.path.is_symlink() or getattr(info, "st_file_attributes", 0) & 0x400 or not self.path.is_file():
                raise TransportError("unsafe claim journal")
        with sqlite3.connect(self.path) as db:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("CREATE TABLE IF NOT EXISTS claims (claim_id TEXT PRIMARY KEY, intent_id TEXT UNIQUE NOT NULL, packet_digest TEXT NOT NULL, consumed_at REAL NOT NULL)")

    def consume(self, permit, now):
        try:
            with sqlite3.connect(self.path, timeout=1) as db:
                db.execute("PRAGMA synchronous=FULL")
                db.execute("INSERT INTO claims VALUES (?, ?, ?, ?)", (permit["claim_id"], permit["intent_id"], hashlib.sha256(canonical(permit)).hexdigest(), now))
        except sqlite3.Error as exc:
            raise TransportError("claim already consumed or durable journal unavailable") from exc
