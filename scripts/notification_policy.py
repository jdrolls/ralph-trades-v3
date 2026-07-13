#!/usr/bin/env python3
"""Central, session-aware notification policy for Ralph (#800).

The helper is deliberately transport- and storage-agnostic so Python jobs can
adopt it without a database migration.  Callers supply whether a warning is a
first detection or reminder; the default market-session probe uses Ralph's
existing CME calendar when available and fails open for WARNING pages.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, time, timezone
from enum import Enum
from typing import Mapping, Optional


class Severity(str, Enum):
    CRITICAL = "CRITICAL"
    WARNING = "WARNING"
    INFO = "INFO"
    DIGEST = "DIGEST"


class DeliveryAction(str, Enum):
    IMMEDIATE = "immediate"
    BATCH = "batch"
    DROP = "drop"


@dataclass(frozen=True)
class PolicyDecision:
    action: DeliveryAction
    reason: str


def coerce_severity(value: Severity | str) -> Severity:
    if isinstance(value, Severity):
        return value
    return Severity(str(value).strip().upper())


def market_session_open(now: Optional[datetime] = None) -> bool:
    """Return whether CME Globex is open, using the executor's canonical gate.

    If the engine package is unavailable, fail open. Suppressing a genuine T2
    page because policy infrastructure could not load is worse than a duplicate.
    """
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    try:
        from src.live.session import cme_globex_open
        from zoneinfo import ZoneInfo

        return bool(cme_globex_open(now.astimezone(ZoneInfo("America/New_York"))))
    except (ImportError, ModuleNotFoundError):
        # Standalone scripts do not always place engine/ on sys.path. Mirror the
        # canonical conservative envelope: weekend close plus daily 16:55-18:05
        # ET maintenance buffer. Holidays intentionally err toward OPEN.
        from zoneinfo import ZoneInfo

        et = now.astimezone(ZoneInfo("America/New_York"))
        wd, wall = et.weekday(), et.time()
        if wd == 5:
            return False
        if wd == 6:
            return wall >= time(18, 0)
        if wd == 4 and wall >= time(17, 0):
            return False
        return not (time(16, 55) <= wall < time(18, 5))


def decide_delivery(
    severity: Severity | str,
    *,
    now: Optional[datetime] = None,
    market_open: Optional[bool] = None,
    first_detection: bool = False,
    reminder: bool = False,
    routine_success: bool = False,
) -> PolicyDecision:
    """Map a notification to immediate, batch, or drop.

    T1 CRITICAL and first T2 detections are always immediate. Persisting T2
    reminders are frozen while the market is closed. INFO/DIGEST are batched;
    routine successful pipeline notices are dropped entirely.
    """
    sev = coerce_severity(severity)
    if sev is Severity.CRITICAL:
        return PolicyDecision(DeliveryAction.IMMEDIATE, "T1 critical alerts are 24/7")
    if routine_success:
        return PolicyDecision(DeliveryAction.DROP, "routine success is log-only")
    if sev in (Severity.INFO, Severity.DIGEST):
        return PolicyDecision(DeliveryAction.BATCH, "informational events belong in the digest")
    if first_detection:
        return PolicyDecision(DeliveryAction.IMMEDIATE, "first T2 detection is actionable")

    is_open = market_session_open(now) if market_open is None else market_open
    if reminder and not is_open:
        return PolicyDecision(DeliveryAction.BATCH, "T2 reminders freeze while market is closed")
    return PolicyDecision(DeliveryAction.IMMEDIATE, "T2 warning during an actionable session")


def _env_key(alert_type: str) -> str:
    normalized = re.sub(r"[^A-Z0-9]+", "_", alert_type.upper()).strip("_")
    return f"RALPH_ALERT_DEDUP_{normalized}_MINUTES"


def dedup_window_minutes(
    alert_type: str,
    default: Optional[int],
    environ: Optional[Mapping[str, str]] = None,
) -> Optional[int]:
    """Resolve a per-alert dedup window without schema changes.

    Precedence: ``RALPH_ALERT_DEDUP_<TYPE>_MINUTES`` then the JSON object in
    ``RALPH_ALERT_DEDUP_WINDOWS`` then ``default``. ``none`` preserves one-shot
    behavior. Invalid/negative values fail safely to the caller's default.
    """
    env = os.environ if environ is None else environ
    raw = env.get(_env_key(alert_type))
    if raw is None:
        try:
            mapping = json.loads(env.get("RALPH_ALERT_DEDUP_WINDOWS", "{}"))
            raw = mapping.get(alert_type)
        except (json.JSONDecodeError, AttributeError, TypeError):
            raw = None
    if raw is None:
        return default
    if str(raw).strip().lower() in {"none", "one-shot", "oneshot"}:
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default
