"""Issue #2104: one switch for every money-path Telegram send.

The owner receives ~150 Telegram alerts/day and reads none of them, so delivery is
now OFF by default and controlled by a single env var shared with the
`scripts/notify.{sh,py}` chokepoint:

    RALPH_TELEGRAM_MODE = off | critical | all

* unset / empty / unrecognised -> ``off`` (case-insensitive, whitespace-trimmed)
* ``off``      -> no Telegram HTTP call at all
* ``critical`` -> only alerts whose severity is CRITICAL are sent
* ``all``      -> the pre-#2104 behaviour, byte-for-byte

This gate never changes trading behaviour: it only decides whether an alert path
makes its HTTP call. A suppressed alert is still audited — `suppress_if_gated()`
appends exactly one `alert_fires` row (`delivery_action=drop`, `delivered=False`,
`payload.suppressed_reason=telegram_mode=<mode>`) in place of the row the send
would have produced. Like `record_fire()`, nothing here awaits or raises.

The env var is read on every call (cheap, and lets tests monkeypatch it); a
process logs the mode once, on first use.
"""
from __future__ import annotations

import asyncio
import logging
import os
import threading
import time

from src.live._alert_audit import (
    ACTION_DROP,
    SEVERITY_CRITICAL,
    SOURCE_EXECUTOR,
    record_fire,
)

log = logging.getLogger(__name__)

ENV_VAR = "RALPH_TELEGRAM_MODE"

MODE_OFF = "off"
MODE_CRITICAL = "critical"
MODE_ALL = "all"
_MODES = frozenset({MODE_OFF, MODE_CRITICAL, MODE_ALL})

_announced = False
_announce_lock = threading.Lock()

#: Episode latch for suppressed pages whose callers retry or re-fire until a
#: page is *delivered* (their durable dedup is success-only). Without it a
#: muted page would be re-audited on every tick — the shape of the 174k-row
#: `entry_identity_unresolved_safety` flood. Keyed (alert_type, subject_id) ->
#: monotonic expiry. In-memory only: a restart re-audits an open incident once,
#: and nothing here ever marks an alert as delivered.
SUPPRESSION_LATCH_DAY_SECONDS = 24 * 3600.0
_LATCH_MAX_KEYS = 4096
_latched: dict[tuple[str, str], float] = {}
_latch_lock = threading.Lock()


def _latch_active(key: tuple[str, str], now: float) -> bool:
    with _latch_lock:
        expiry = _latched.get(key)
        if expiry is not None and now < expiry:
            return True
        _latched.pop(key, None)
        return False


def _latch_set(key: tuple[str, str], now: float, seconds: float) -> None:
    with _latch_lock:
        if len(_latched) >= _LATCH_MAX_KEYS:
            for stale in [k for k, exp in _latched.items() if exp <= now]:
                del _latched[stale]
            if len(_latched) >= _LATCH_MAX_KEYS:
                # Still full of live incidents: evict the soonest-expiring one so
                # memory stays bounded; worst case is one extra audit row.
                del _latched[min(_latched, key=_latched.__getitem__)]
        _latched[key] = now + seconds


def reset_suppression_latch() -> None:
    """Test hook / mode-change hook: forget every latched suppression."""
    with _latch_lock:
        _latched.clear()


def telegram_mode() -> str:
    """Return the current mode; anything but a recognised value means ``off``."""
    try:
        raw = os.environ.get(ENV_VAR, "")
        mode = str(raw).strip().lower()
    except Exception:  # pragma: no cover — defensive; env reads do not fail
        return MODE_OFF
    return mode if mode in _MODES else MODE_OFF


def _announce(mode: str) -> None:
    """Log the active mode once per process (never per alert)."""
    global _announced
    if _announced:
        return
    with _announce_lock:
        if _announced:
            return
        _announced = True
    log.info("telegram_mode: %s=%s (issue #2104; unset/unknown => off)", ENV_VAR, mode)


def telegram_allowed(severity: str | None) -> bool:
    """True iff an alert of `severity` may make its Telegram HTTP call."""
    try:
        mode = telegram_mode()
        _announce(mode)
        if mode == MODE_ALL:
            return True
        if mode == MODE_CRITICAL:
            return str(severity or "").strip().upper() == SEVERITY_CRITICAL
        return False
    except Exception:  # pragma: no cover — must never raise into an alert path
        return False


def transport_allows(severity: str | None = None) -> bool:
    """Backstop for a shared transport whose callers already ran `suppress_if_gated`.

    With a known severity this is exactly `telegram_allowed`. Without one, only
    ``off`` blocks: the caller's gate has already applied the critical filter, and
    the transport cannot know the alert's severity to re-apply it.
    """
    if severity is not None:
        return telegram_allowed(severity)
    try:
        mode = telegram_mode()
        _announce(mode)
        return mode != MODE_OFF
    except Exception:  # pragma: no cover — must never raise into an alert path
        return False


def suppress_if_gated(
    alert_type: str,
    subject_id: str,
    *,
    severity: str,
    source: str = SOURCE_EXECUTOR,
    message: str | None = None,
    payload: dict | None = None,
    outcome: str | None = None,
    loop: asyncio.AbstractEventLoop | None = None,
    latch_seconds: float | None = None,
) -> bool:
    """Return True when the send must be skipped; the DROP row is already written.

    Call immediately before the send. On True the caller skips both its HTTP call
    and the `ACTION_IMMEDIATE` row it would have recorded afterwards, so each fire
    still yields exactly one `alert_fires` row. `outcome` is left NULL by default:
    with Telegram off the ledger IS the alert surface, so a suppressed page must
    stay actionable for the downstream routines that read it.

    `latch_seconds` (opt-in) is for callers that re-fire the same incident until
    a page is delivered: the first suppression of an (alert_type, subject_id)
    writes the DROP row, repeats inside the window return True with no row.
    """
    try:
        if telegram_allowed(severity):
            return False
        mode = telegram_mode()
        if latch_seconds:
            key = (str(alert_type), str(subject_id))
            now = time.monotonic()
            if _latch_active(key, now):
                log.debug(
                    "telegram_suppressed_latched: alert_type=%s subject_id=%s",
                    alert_type, subject_id,
                )
                return True
            _latch_set(key, now, float(latch_seconds))
        log.debug(
            "telegram_suppressed_by_mode: alert_type=%s subject_id=%s severity=%s mode=%s",
            alert_type, subject_id, severity, mode,
        )
        merged = dict(payload) if isinstance(payload, dict) else {}
        merged["suppressed_reason"] = f"telegram_mode={mode}"
        record_fire(
            alert_type,
            subject_id,
            severity=severity,
            delivery_action=ACTION_DROP,
            delivered=False,
            outcome=outcome,
            source=source,
            message=message,
            payload=merged,
            loop=loop,
        )
        return True
    except Exception as exc:  # pragma: no cover — fail closed (no send), never raise
        log.debug("telegram_gate_error: %s", exc)
        return True
