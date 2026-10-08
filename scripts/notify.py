#!/usr/bin/env python3
"""Telegram notification chokepoint with best-effort append-only audit rows."""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any
from urllib import parse as urlparse
from urllib import request as urlrequest

SCRIPTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPTS_DIR.parent
ENGINE_DIR = REPO_ROOT / "engine"

# Self-bootstrapping import: engine jobs and services/ modules import this chokepoint
# by absolute path without scripts/ already on sys.path.
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from alert_envelope import (  # noqa: E402
    build_alert_envelope,
    parse_alert_envelope,
    serialize_alert_envelope,  # noqa: F401 - re-exported for callers and tests
)
from notification_policy import DeliveryAction, Severity, decide_delivery  # noqa: E402

# Outcome taxonomy (issue #1781). The sibling module is canonical; the literal
# fallback keeps this chokepoint importable when it is distributed as a lone
# script (systemd units and stub harnesses copy it without scripts/).
try:
    from alert_outcome import OUTCOME_ACTIONABLE, OUTCOME_CHOICES  # noqa: E402
except ImportError:  # pragma: no cover - canonical module owned by #1781
    OUTCOME_ACTIONABLE = "actionable"
    OUTCOME_CHOICES = (
        "actionable",
        "lifecycle_start",
        "lifecycle_progress",
        "lifecycle_success",
        "lifecycle_resolved",
        "expected_suppressed",
        "benign_close_lag",
    )

DEFAULT_OUTCOME = OUTCOME_ACTIONABLE

log = logging.getLogger("notify")


def load_dotenv(path: Path) -> None:
    """Best-effort .env loader so cron callers work without a pre-export.

    Deliberately duplicated from `notification_dispatcher.load_dotenv` rather than
    imported: the dispatcher is itself a `notify()` caller (#1310 wave 3), so a
    top-level import here would be circular.
    """
    if not path.exists():
        return
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def db_connect():
    """Return a psycopg2 connection. Imported lazily so delivery stays stdlib-only."""
    import psycopg2  # type: ignore

    return psycopg2.connect(
        host=os.environ.get("POSTGRES_HOST", "localhost"),
        port=int(os.environ.get("POSTGRES_PORT", "5432")),
        user=os.environ.get("POSTGRES_USER", "ralph"),
        password=os.environ.get("POSTGRES_PASSWORD", "ralph"),
        dbname=os.environ.get("POSTGRES_DB", "ralph"),
    )


def describe_db_target() -> str:
    """Identify the DB the audit writer targeted, for failure diagnostics (#1370).

    Distinguishes "cannot log" (driver missing, server down, auth) from "wrong
    database" (connected fine, but `alert_fires` is absent — the shape the stale
    Mac-local `ralph` copy produces). Best-effort and never raises.
    """
    host = os.environ.get("POSTGRES_HOST", "localhost")
    try:
        with db_connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT current_database(), inet_server_port(), "
                    "to_regclass('public.alert_fires') IS NOT NULL"
                )
                database, port, alert_fires_present = cur.fetchone()
        status = "alert_fires present"
        if not alert_fires_present:
            status = "alert_fires ABSENT: this is NOT the prod ralph DB"
        return f"host={host} database={database} port={port} — {status}"
    except Exception as exc:
        port = os.environ.get("POSTGRES_PORT", "5432")
        return f"host={host} port={port} — could not identify target: {exc}"


def _severity_text(severity: Severity | str) -> str:
    return severity.value if isinstance(severity, Severity) else str(severity).strip().upper()


def validate_outcome(outcome: str) -> str:
    """Reject anything outside the storable taxonomy — fail loud, not silent.

    A misclassified lifecycle notification would either page R1/R2 as an
    unresolved failure (defeating #1781) or, worse, a typo'd failure outcome
    would silently suppress a real incident.
    """
    normalized = (outcome or "").strip()
    if normalized not in OUTCOME_CHOICES:
        raise ValueError(
            f"invalid alert outcome {outcome!r}: expected one of {', '.join(OUTCOME_CHOICES)}"
        )
    return normalized


def _load_telegram_environment() -> None:
    """Mirror the dispatcher dotenv fallback without replacing exported values.

    Never under pytest (issue #1549). This fallback is what turns a test into a
    real notification: a test that patches only the *module attribute* its own
    caller reads (``patch.object(etm, "TELEGRAM_BOT_TOKEN", "xxx")``) leaves
    ``os.environ`` empty, and ``setdefault`` then loads the box's production bot
    token straight out of ``engine/.env`` — verified on ralph-discovery, where a
    bare shell exports no credentials and this call yields a live 46-character
    token. The alert then reaches a phone while the ``alert_fires`` row is
    correctly refused by the #1335 DB guard, which is half of the telegram=0
    accounting #1549 was filed on.

    A test that genuinely wants credentials still sets them itself — ``setdefault``
    already preserves anything exported, including ``monkeypatch.setenv``. The
    escape hatch is for a suite that deliberately exercises the dotenv fallback.
    """
    if os.environ.get("PYTEST_CURRENT_TEST") and (
        os.environ.get("RALPH_NOTIFY_ALLOW_PYTEST_DOTENV") != "1"
    ):
        log.debug("dotenv credential fallback skipped: running under pytest")
        return
    load_dotenv(ENGINE_DIR / ".env")
    load_dotenv(REPO_ROOT / ".env")


def should_fire(alert_type: str, subject_id: str, window_minutes: int) -> bool:
    """Synchronously apply the alert_dedup CTE, failing open on every error."""
    sql = """
        INSERT INTO alert_dedup (alert_type, subject_id, first_fired, last_fired)
        VALUES (%s, %s, NOW(), NOW())
        ON CONFLICT (alert_type, subject_id) DO UPDATE
          SET last_fired = NOW(),
              first_fired = CASE
                  WHEN NOW() - alert_dedup.first_fired
                       >= make_interval(mins => %s)
                  THEN NOW()
                  ELSE alert_dedup.first_fired
              END
        RETURNING (xmax = 0 OR first_fired = last_fired) AS should_fire
    """
    try:
        with db_connect() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, (alert_type, subject_id, window_minutes))
                row = cur.fetchone()
        if row is None:
            log.warning(
                "alert_dedup_no_returning_row: alert_type=%s subject_id=%s",
                alert_type,
                subject_id,
            )
            return True
        return bool(row[0])
    except Exception as exc:
        log.warning(
            "alert_dedup_should_fire_error: alert_type=%s subject_id=%s error=%s",
            alert_type,
            subject_id,
            exc,
        )
        return True


TELEGRAM_MODE_ENV = "RALPH_TELEGRAM_MODE"
TELEGRAM_MODES = ("off", "critical", "all")


def telegram_mode() -> str:
    """Return the Telegram delivery mode (issue #2104).

    ``RALPH_TELEGRAM_MODE`` = ``off`` | ``critical`` | ``all``, case-insensitive
    and whitespace-trimmed. Unset, empty, or unrecognized means ``off``: the
    owner does not read Telegram, so silence is the default and a typo fails
    quiet rather than re-enabling the firehose.
    """
    raw = os.environ.get(TELEGRAM_MODE_ENV, "").strip().lower()
    return raw if raw in TELEGRAM_MODES else "off"


def telegram_allowed(severity: Severity | str) -> bool:
    """True when the current mode permits a Telegram send at ``severity``."""
    mode = telegram_mode()
    if mode == "all":
        return True
    if mode == "critical":
        return _severity_text(severity) == Severity.CRITICAL.value
    return False


def send_telegram(
    message: str,
    *,
    parse_mode: str | None = "HTML",
    disable_web_page_preview: bool = False,
    timeout: int = 15,
) -> bool:
    """Send one Telegram message, returning false for every transport failure.

    This low-level transport has no severity, so it honors only the binary part
    of the #2104 switch: it refuses to send under ``RALPH_TELEGRAM_MODE=off``.
    ``notify()`` applies the severity-aware ``critical`` gate before calling it.
    """
    if telegram_mode() == "off":
        log.info("Telegram delivery off by RALPH_TELEGRAM_MODE — alert NOT sent")
        return False
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "")
    if not token or not chat_id:
        log.warning("Telegram creds missing — alert NOT sent")
        return False

    payload: dict[str, str] = {"chat_id": chat_id, "text": message}
    if parse_mode is not None:
        payload["parse_mode"] = parse_mode
    if disable_web_page_preview:
        payload["disable_web_page_preview"] = "true"
    encoded = urlparse.urlencode(payload).encode()
    req = urlrequest.Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=encoded,
        method="POST",
    )
    try:
        with urlrequest.urlopen(req, timeout=timeout) as response:
            status = getattr(response, "status", response.getcode())
            if not 200 <= status < 300:
                log.warning("Telegram HTTP %s", status)
                return False
            return True
    except Exception as exc:
        log.warning("Telegram send failed: %s", exc)
        return False


def write_alert_fire(
    *,
    alert_type: str,
    subject_id: str,
    severity: str,
    delivery_action: str,
    delivered: bool,
    source: str,
    message_hash: str,
    payload: dict | None,
    outcome: str = DEFAULT_OUTCOME,
) -> bool:
    """Append an audit row; this must never affect notification delivery.

    psycopg2 is deliberately imported here so delivery remains stdlib-only and
    logging failures, including an unavailable driver or table, are swallowed.
    """
    try:
        with db_connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO alert_fires
                        (alert_type, subject_id, severity, delivery_action, delivered,
                         source, message_hash, payload, outcome)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s)
                    """,
                    (
                        alert_type,
                        subject_id,
                        severity,
                        delivery_action,
                        delivered,
                        source,
                        message_hash,
                        json.dumps(payload) if payload is not None else None,
                        outcome,
                    ),
                )
        return True
    except Exception as exc:
        log.error("alert_fires_write_failed: %s | target: %s", exc, describe_db_target())
        return False


def _append_alert_fire(**row: Any) -> bool:
    """Defend delivery even if the best-effort writer is monkeypatched/broken."""
    try:
        return write_alert_fire(**row)
    except Exception as exc:
        log.error("alert_fires_write_failed: %s | target: %s", exc, describe_db_target())
        return False


def notify(
    alert_type: str,
    subject_id: str,
    severity,
    message: str,
    *,
    source: str,
    dedup_minutes: int | None = None,
    payload: dict | None = None,
    parse_mode: str | None = "HTML",
    disable_web_page_preview: bool = False,
    timeout: int = 15,
    enforce_policy: bool = False,
    first_detection: bool = False,
    reminder: bool = False,
    routine_success: bool = False,
    decision=None,
    outcome: str = DEFAULT_OUTCOME,
    dry_run: bool = False,
    suppress_telegram: bool = False,
) -> bool:
    """Apply policy/dedup, attempt transport, then append one audit row.

    ``suppress_telegram`` is for explicit no-push operation modes that still
    need a durable undelivered audit row for critical retry workflows.
    """
    outcome = validate_outcome(outcome)
    policy_decision = decision or decide_delivery(
        severity,
        first_detection=first_detection,
        reminder=reminder,
        routine_success=routine_success,
    )
    effective_action = (
        policy_decision.action if enforce_policy else DeliveryAction.IMMEDIATE
    )
    effective_payload = dict(payload) if payload is not None else None
    if not enforce_policy:
        if effective_payload is None:
            effective_payload = {}
        effective_payload["policy_advice"] = {
            "action": policy_decision.action.value,
            "reason": policy_decision.reason,
        }

    severity_text = _severity_text(severity)
    envelope = build_alert_envelope(
        alert_type=alert_type,
        subject_id=subject_id,
        severity=severity_text,
        source=source,
        details=effective_payload,
    )
    # The envelope is the persisted alert_fires payload, so the classification
    # rides with it (#1781).
    envelope["outcome"] = outcome
    delivered = False
    # Switch-suppressed sends report success to the caller (see below).
    mode_suppressed = False
    # Dedup applies to immediate alerts only, as before.
    fire_now = True
    if effective_action is DeliveryAction.IMMEDIATE:
        if dedup_minutes is not None:
            fire_now = should_fire(alert_type, subject_id, dedup_minutes)
        if not fire_now and not telegram_allowed(severity_text):
            # Issue #2104: a dedup rejection keeps its pre-#2104 return value
            # (False / CLI exit 1, in every mode), but when the mode would have
            # suppressed this alert anyway nothing was ever going to be sent, so
            # the audit row records a drop rather than an immediate attempt.
            envelope["telegram_suppressed"] = f"mode={telegram_mode()}"
            effective_action = DeliveryAction.DROP
        if fire_now and not dry_run:
            if not telegram_allowed(severity_text):
                # Issue #2104: the owner-level delivery switch. Still audited —
                # delivered=false, action=drop, reason in the payload — and
                # reported as success so callers that raise/exit on an
                # undelivered alert do not start failing because Telegram is muted.
                mode = telegram_mode()
                log.info("Telegram delivery off by RALPH_TELEGRAM_MODE=%s: %s", mode, alert_type)
                envelope["telegram_suppressed"] = f"mode={mode}"
                effective_action = DeliveryAction.DROP
                mode_suppressed = True
            elif suppress_telegram:
                log.warning("Telegram delivery explicitly suppressed: %s", alert_type)
            else:
                _load_telegram_environment()
                if not os.environ.get("TELEGRAM_BOT_TOKEN") or not os.environ.get(
                    "TELEGRAM_CHAT_ID"
                ):
                    log.warning("Telegram creds missing — alert NOT sent: %s", alert_type)
                else:
                    delivered = send_telegram(
                        message,
                        parse_mode=parse_mode,
                        disable_web_page_preview=disable_web_page_preview,
                        timeout=timeout,
                    )

    _append_alert_fire(
        alert_type=alert_type,
        subject_id=subject_id,
        severity=severity_text,
        delivery_action=effective_action.value,
        delivered=delivered,
        source=source,
        message_hash=hashlib.sha256(message.encode()).hexdigest(),
        payload=envelope,
        outcome=outcome,
    )
    return delivered or mode_suppressed


def _parse_payload(raw: str | None) -> dict | None:
    if raw is None:
        return None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise argparse.ArgumentTypeError(f"invalid JSON payload: {exc.msg}") from exc
    if not isinstance(parsed, dict):
        raise argparse.ArgumentTypeError("payload must be a JSON object")
    return parsed


def _parse_bool(raw: str) -> bool:
    value = raw.strip().lower()
    if value == "true":
        return True
    if value == "false":
        return False
    raise argparse.ArgumentTypeError("expected true or false")


def _message_from_args(args: argparse.Namespace) -> str:
    if args.message is not None:
        return args.message
    if args.message_file is not None:
        return Path(args.message_file).read_text()
    if args.message_stdin:
        return sys.stdin.read()
    return ""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Send or log a Telegram notification")
    parser.add_argument("--type", required=True, dest="alert_type")
    parser.add_argument("--subject", required=True, dest="subject_id")
    parser.add_argument(
        "--severity", required=True, choices=[severity.value for severity in Severity]
    )
    parser.add_argument("--source", required=True)
    message_group = parser.add_mutually_exclusive_group()
    message_group.add_argument("--message")
    message_group.add_argument("--message-file")
    message_group.add_argument("--message-stdin", action="store_true")
    parser.add_argument("--dedup-minutes", type=int)
    # `Markdown` is Telegram's legacy mode, NOT interchangeable with MarkdownV2
    # (different escaping rules) — callers that used it must keep it for parity.
    parser.add_argument(
        "--parse-mode", choices=["HTML", "Markdown", "MarkdownV2", "none"], default="HTML"
    )
    parser.add_argument("--disable-preview", action="store_true")
    parser.add_argument("--timeout", type=int, default=15)
    parser.add_argument("--payload", type=_parse_payload)
    parser.add_argument("--envelope")
    parser.add_argument("--enforce-policy", action="store_true")
    parser.add_argument("--first-detection", action="store_true")
    parser.add_argument("--reminder", action="store_true")
    parser.add_argument("--routine-success", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--log-only", action="store_true")
    parser.add_argument("--delivered", type=_parse_bool)
    parser.add_argument(
        "--telegram-suppressed",
        help="--log-only: reason Telegram was suppressed by RALPH_TELEGRAM_MODE (#2104)",
    )
    parser.add_argument(
        "--delivery-action",
        choices=[action.value for action in DeliveryAction],
    )
    parser.add_argument(
        "--outcome",
        choices=list(OUTCOME_CHOICES),
        default=DEFAULT_OUTCOME,
        help="Triage classification stored on the alert_fires row (issue #1781)",
    )
    args = parser.parse_args(argv)
    message = _message_from_args(args)

    if args.log_only:
        if args.delivered is None or args.delivery_action is None:
            parser.error("--log-only requires --delivered and --delivery-action")
        if args.envelope:
            try:
                envelope = parse_alert_envelope(args.envelope)
            except (json.JSONDecodeError, ValueError) as exc:
                parser.error(str(exc))
        else:
            envelope = build_alert_envelope(
                alert_type=args.alert_type,
                subject_id=args.subject_id,
                severity=args.severity,
                source=args.source,
                details=args.payload,
            )
        envelope["outcome"] = args.outcome
        if args.telegram_suppressed:
            envelope["telegram_suppressed"] = args.telegram_suppressed
        written = _append_alert_fire(
            alert_type=args.alert_type,
            subject_id=args.subject_id,
            severity=args.severity,
            delivery_action=args.delivery_action,
            delivered=args.delivered,
            source=args.source,
            message_hash=hashlib.sha256(message.encode()).hexdigest(),
            payload=envelope,
            outcome=args.outcome,
        )
        # #1370: exit 3 means the audit row was not written.
        return 0 if written else 3

    delivered = notify(
        args.alert_type,
        args.subject_id,
        args.severity,
        message,
        source=args.source,
        dedup_minutes=args.dedup_minutes,
        payload=args.payload,
        parse_mode=None if args.parse_mode == "none" else args.parse_mode,
        disable_web_page_preview=args.disable_preview,
        timeout=args.timeout,
        enforce_policy=args.enforce_policy,
        first_detection=args.first_detection,
        reminder=args.reminder,
        routine_success=args.routine_success,
        outcome=args.outcome,
        dry_run=args.dry_run,
    )
    return 0 if delivered or args.dry_run else 1


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    sys.exit(main())
