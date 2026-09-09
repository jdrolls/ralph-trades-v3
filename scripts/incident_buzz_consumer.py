#!/usr/bin/env python3
"""Bounded, fail-closed trusted Buzz reader for the #1584 responder.

This module has no database capability.  Its caller supplies the two narrowly
scoped callbacks consumed by ``intake_trusted_buzz_event``; therefore Buzz
messages cannot become operational actions.
"""
from __future__ import annotations

import json
import os
import stat
import subprocess
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from incident_buzz_intake import BuzzIntakeResult, intake_trusted_buzz_event

MAX_PAGE_SIZE = 100
MAX_PAGES = 5
MAX_RESPONSE_BYTES = 1_000_000
REQUEST_TIMEOUT_SECONDS = 5
WINDOW_SECONDS = 120
_REQUIRED_CONFIG = frozenset({
    "RALPH_RESPONDER_BUZZ_BIN",
    "RALPH_RESPONDER_BUZZ_RELAY_URL",
    "RALPH_RESPONDER_BUZZ_CHANNEL",
    "RALPH_RESPONDER_BUZZ_KEY_FILE",
    "RALPH_RESPONDER_BUZZ_TRUSTED_AUTHOR",
})
# These are the only legacy/shared values whose presence could replace the
# responder's dedicated file, binary, relay, channel, or private key.  Do not
# reject unrelated ``BUZZ_*`` process metadata: it cannot affect this reader
# and makes the dedicated-contract check non-deterministic.
_SHARED_BUZZ_ENVIRONMENT = frozenset({
    "RALPH_BUZZ_ALERT_ENV",
    "RALPH_BUZZ_ALERT_ETC",
    "RALPH_BUZZ_BIN",
    "ALERT_BUZZ_BIN",
    "ALERT_RELAY_URL",
    "ALERT_CHANNEL",
    "ALERT_KEY_FILE",
    "BUZZ_RELAY_URL",
    "BUZZ_PRIVATE_KEY",
})


class BuzzConsumerConfigurationError(ValueError):
    """The responder-only reader credential contract is not safe to use."""


class BuzzConsumerTransportError(RuntimeError):
    """The bounded Buzz read failed or returned an untrusted response shape."""


class BuzzRelayUnavailableError(BuzzConsumerTransportError):
    """The relay read itself failed (unreachable, timeout, or unusable page).

    This is the degradation case: a relay outage must not fail the monitoring
    unit, so the control plane catches exactly this subclass and continues the
    cycle.  Durable-correlation anomalies deliberately stay on the base class
    and keep failing loud.
    """


@dataclass(frozen=True)
class BuzzConsumerConfig:
    buzz_bin: str
    relay_url: str
    channel: str
    private_key: str
    trusted_author: str


@dataclass(frozen=True)
class BuzzConsumerReport:
    accepted_count: int = 0
    rejected_count: int = 0
    pages: int = 0
    events_seen: int = 0
    activation_mode: str = "monitoring_only"
    would_execute: bool = False
    # "ok" for a consumed cycle, "disabled" when intake is retired for this
    # host (no RALPH_RESPONDER_BUZZ_ENV), "unavailable" when the relay read
    # failed and the cycle degraded instead of failing the monitoring unit.
    state: str = "ok"


def _read_private_file(path: str, *, maximum: int) -> str:
    """Read an owner-only regular file without following a symlink."""
    if not os.path.isabs(path):
        raise BuzzConsumerConfigurationError("responder Buzz path must be absolute")
    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError as exc:
        raise BuzzConsumerConfigurationError("responder Buzz file is unreadable") from exc
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.geteuid() or stat.S_IMODE(metadata.st_mode) & 0o077:
            raise BuzzConsumerConfigurationError("responder Buzz file must be owner-only regular file")
        chunks: list[bytes] = []
        remaining = maximum + 1
        while remaining:
            chunk = os.read(descriptor, min(8192, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
    finally:
        os.close(descriptor)
    if not raw or len(raw) > maximum:
        raise BuzzConsumerConfigurationError("responder Buzz file is empty or exceeds bound")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise BuzzConsumerConfigurationError("responder Buzz file is not UTF-8") from exc


def load_responder_buzz_config(environ: Mapping[str, str] | None = None) -> BuzzConsumerConfig | None:
    """Load dedicated credentials; absent RALPH_RESPONDER_BUZZ_ENV retires intake.

    An absent environment variable is the explicit retirement signal (Buzz is
    decommissioned), so this returns ``None`` and the caller skips intake.  A
    variable that is set but invalid still fails loud — misconfiguration is
    not retirement.
    """
    environment = os.environ if environ is None else environ
    if _SHARED_BUZZ_ENVIRONMENT.intersection(environment):
        raise BuzzConsumerConfigurationError("shared Buzz environment is forbidden")
    config_path = environment.get("RALPH_RESPONDER_BUZZ_ENV", "")
    if not isinstance(config_path, str) or not config_path.strip():
        return None
    config: dict[str, str] = {}
    for raw_line in _read_private_file(config_path, maximum=16_384).splitlines():
        if not raw_line or raw_line.startswith("#"):
            continue
        if "=" not in raw_line:
            raise BuzzConsumerConfigurationError("responder Buzz config is malformed")
        key, value = raw_line.split("=", 1)
        # Unknown and duplicate keys make this an over-permissive contract;
        # preserve a separate category for syntactically malformed/blank data.
        if key not in _REQUIRED_CONFIG or key in config:
            raise BuzzConsumerConfigurationError("responder Buzz config is incomplete or over-permissive")
        if not value.strip():
            raise BuzzConsumerConfigurationError("responder Buzz config is malformed")
        config[key] = value.strip()
    if set(config) != _REQUIRED_CONFIG:
        raise BuzzConsumerConfigurationError("responder Buzz config is incomplete or over-permissive")
    buzz_bin = config["RALPH_RESPONDER_BUZZ_BIN"]
    key_file = config["RALPH_RESPONDER_BUZZ_KEY_FILE"]
    author = config["RALPH_RESPONDER_BUZZ_TRUSTED_AUTHOR"]
    if not os.path.isabs(buzz_bin) or not os.access(buzz_bin, os.X_OK):
        raise BuzzConsumerConfigurationError("responder Buzz binary is unavailable")
    channel = config["RALPH_RESPONDER_BUZZ_CHANNEL"]
    try:
        parsed_channel = uuid.UUID(channel)
    except ValueError as exc:
        raise BuzzConsumerConfigurationError("responder Buzz channel is invalid") from exc
    if str(parsed_channel) != channel:
        raise BuzzConsumerConfigurationError("responder Buzz channel is invalid")
    if len(author) != 64 or any(character not in "0123456789abcdef" for character in author):
        raise BuzzConsumerConfigurationError("responder Buzz trusted author is invalid")
    private_key = _read_private_file(key_file, maximum=16_384).strip()
    if not private_key:
        raise BuzzConsumerConfigurationError("responder Buzz key is empty")
    return BuzzConsumerConfig(buzz_bin, config["RALPH_RESPONDER_BUZZ_RELAY_URL"], channel, private_key, author)


def _page(config: BuzzConsumerConfig, *, since: int, before: int) -> list[dict[str, Any]]:
    command = [config.buzz_bin, "messages", "get", "--channel", config.channel, "--limit", str(MAX_PAGE_SIZE), "--since", str(since), "--before", str(before)]
    try:
        completed = subprocess.run(
            command, check=False, capture_output=True, text=False,
            timeout=REQUEST_TIMEOUT_SECONDS,
            env={"PATH": "/usr/bin:/bin", "BUZZ_RELAY_URL": config.relay_url, "BUZZ_PRIVATE_KEY": config.private_key},
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BuzzRelayUnavailableError("bounded Buzz read failed") from exc
    if completed.returncode or len(completed.stdout) > MAX_RESPONSE_BYTES:
        raise BuzzRelayUnavailableError("bounded Buzz read failed")
    try:
        value = json.loads(completed.stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BuzzRelayUnavailableError("Buzz response is malformed") from exc
    if not isinstance(value, list) or len(value) > MAX_PAGE_SIZE or any(not isinstance(event, dict) for event in value):
        raise BuzzRelayUnavailableError("Buzz response has invalid page shape")
    return value


def consume_trusted_buzz(
    config: BuzzConsumerConfig,
    *,
    lookup_fire: Callable[[str], Any],
    intake_immediately: Callable[[Any], Any],
    now: Callable[[], float] = time.time,
) -> BuzzConsumerReport:
    """Read at most five pages and admit only events in the current window."""
    end = int(now())
    start = end - WINDOW_SECONDS
    before = end + 1
    seen: set[str] = set()
    accepted = rejected = events_seen = 0
    for page_number in range(MAX_PAGES):
        page = _page(config, since=start, before=before)
        if not page:
            return BuzzConsumerReport(accepted, rejected, page_number + 1, events_seen)
        oldest = before
        for event in page:
            event_id = event.get("id")
            created_at = event.get("created_at")
            if not isinstance(event_id, str) or isinstance(created_at, bool) or not isinstance(created_at, int):
                # A malformed individual delivery is untrusted input, not a
                # reason to turn a channel containing human messages into a
                # mutation path.
                rejected += 1
                continue
            oldest = min(oldest, created_at)
            if event_id in seen or not start <= created_at <= end:
                rejected += 1
                continue
            seen.add(event_id)
            events_seen += 1
            result: BuzzIntakeResult = intake_trusted_buzz_event(
                event, trusted_authors=(config.trusted_author,), lookup_fire=lookup_fire,
                intake_immediately=intake_immediately,
            )
            if result.status == "accepted":
                accepted += 1
            else:
                rejected += 1
                if result.reason in {"missing_durable_fire", "invalid_durable_fire", "invalid_durable_payload", "durable_event_id_mismatch", "durable_envelope_mismatch"}:
                    raise BuzzConsumerTransportError("trusted Buzz event failed durable correlation")
        if len(page) < MAX_PAGE_SIZE or oldest <= start or oldest >= before:
            return BuzzConsumerReport(accepted, rejected, page_number + 1, events_seen)
        before = oldest
    raise BuzzConsumerTransportError("Buzz page bound reached before window boundary")
