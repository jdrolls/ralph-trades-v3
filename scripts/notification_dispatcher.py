#!/usr/bin/env python3
"""
Notification dispatcher — Issue #43.

Polls the live-trading data plane for five critical conditions and fires a
Telegram alert when any of them transitions into a fired state. Maintains a
small JSON state file in `engine/state/notification_state.json` for dedupe so
the same incident doesn't re-alert every poll.

Triggers:
1. Blowout              — prop_farm_accounts.status='blown'
2. Daily-loss-limit hit — live_strategies.daily_pnl <= -daily_loss_limit
3. Engine stopped       — state/status.json running=false OR last_update > 10 min stale
4. Rejection storm      — > 5 live_orders rejections in last 60 minutes (per strategy)
5. Pre-market FAIL      — engine/state/premarket.json status=='FAIL' from current calendar day

Designed to be invoked from a systemd timer (or cron) every 5 minutes. Idempotent:
- Each incident has a stable trigger_id; once fired, won't refire while still active.
- Day-scoped triggers (daily-loss, premarket) refresh on date boundary.

Usage:
    python3 scripts/notification_dispatcher.py            # poll once and exit
    python3 scripts/notification_dispatcher.py --dry-run  # detect but don't send
    python3 scripts/notification_dispatcher.py --test     # force a test alert end-to-end

Env (loaded from engine/.env if present):
    TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
    POSTGRES_HOST, POSTGRES_PORT, POSTGRES_USER, POSTGRES_PASSWORD, POSTGRES_DB
    RALPH_ALERT_DEDUP_<ALERT_TYPE>_MINUTES (per-alert override)
    RALPH_ALERT_DEDUP_WINDOWS (JSON object fallback for per-alert overrides)
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from urllib import parse as urlparse
from urllib import request as urlrequest

from notification_policy import DeliveryAction, Severity, decide_delivery, dedup_window_minutes

REPO_ROOT = Path(__file__).resolve().parent.parent
ENGINE_DIR = REPO_ROOT / "engine"
STATE_DIR = ENGINE_DIR / "state"
STATE_FILE = STATE_DIR / "notification_state.json"
PREMARKET_FILE = STATE_DIR / "premarket.json"
ENGINE_STATUS_FILE = STATE_DIR / "status.json"

ENGINE_STALE_MIN = 10  # status.json older than this → engine considered stopped
REJECTION_WINDOW_MIN = 60
REJECTION_THRESHOLD = 5
DEDUPE_WINDOW_MIN = 60  # engine-stopped/rejection storms refire after this many minutes

log = logging.getLogger("notification_dispatcher")


def load_dotenv(path: Path) -> None:
    """Best-effort .env loader so the script works under cron without pre-export."""
    if not path.exists():
        return
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


@dataclass
class Alert:
    trigger_id: str  # stable id used for dedupe
    title: str
    body: str
    severity: Severity | str = Severity.WARNING
    extra: dict = field(default_factory=dict)


def load_state() -> dict:
    if not STATE_FILE.exists():
        return {"fired": {}}
    try:
        return json.loads(STATE_FILE.read_text())
    except Exception as exc:
        log.warning("notification_state.json unreadable, resetting: %s", exc)
        return {"fired": {}}


def save_state(state: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=2, sort_keys=True, default=str))


def already_fired(state: dict, trigger_id: str, dedupe_minutes: Optional[int]) -> bool:
    """Return True if this trigger has fired recently enough to skip."""
    fired = state.get("fired", {}).get(trigger_id)
    if not fired:
        return False
    if dedupe_minutes is None:
        return True  # one-shot triggers (blowout, premarket-day) never refire
    try:
        fired_at = datetime.fromisoformat(fired)
    except Exception:
        return False
    return (datetime.now(timezone.utc) - fired_at) < timedelta(minutes=dedupe_minutes)


def mark_fired(state: dict, trigger_id: str) -> None:
    state.setdefault("fired", {})[trigger_id] = datetime.now(timezone.utc).isoformat()


def send_telegram(alert: Alert, dry_run: bool = False) -> bool:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "")
    severity = Severity(str(alert.severity).upper()) if not isinstance(alert.severity, Severity) else alert.severity
    icon = {Severity.CRITICAL: "🚨", Severity.WARNING: "⚠️", Severity.INFO: "ℹ️", Severity.DIGEST: "📬"}.get(severity, "•")
    text = f"{icon} <b>{alert.title}</b>\n{alert.body}"

    if dry_run:
        log.info("[dry-run] would send: %s", text.replace("\n", " | "))
        return True

    if not token or not chat_id:
        log.warning("Telegram creds missing — alert NOT sent: %s", alert.trigger_id)
        return False

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = urlparse.urlencode({
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": "true",
    }).encode()
    req = urlrequest.Request(url, data=payload, method="POST")
    try:
        with urlrequest.urlopen(req, timeout=10) as resp:
            ok = 200 <= resp.status < 300
            if not ok:
                log.warning("Telegram HTTP %s for %s", resp.status, alert.trigger_id)
            return ok
    except Exception as exc:
        log.warning("Telegram send failed for %s: %s", alert.trigger_id, exc)
        return False


def db_connect():
    """Return a psycopg2 connection. Imported lazily so the script can be
    inspected/used in --test mode without psycopg2 installed."""
    import psycopg2  # type: ignore

    return psycopg2.connect(
        host=os.environ.get("POSTGRES_HOST", "localhost"),
        port=int(os.environ.get("POSTGRES_PORT", "5432")),
        user=os.environ.get("POSTGRES_USER", "ralph"),
        password=os.environ.get("POSTGRES_PASSWORD", "ralph"),
        dbname=os.environ.get("POSTGRES_DB", "ralph"),
    )


# ─── Detectors ─────────────────────────────────────────────────────────────

def detect_blowouts(conn) -> list[Alert]:
    out: list[Alert] = []
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT id, account_name, firm, account_size
            FROM prop_farm_accounts
            WHERE status = 'blown'
            ORDER BY id
            """
        )
        for row in cur.fetchall():
            pa_id, account_name, firm, size = row
            out.append(Alert(
                trigger_id=f"blowout-{pa_id}",
                title="PROP ACCOUNT BLOWN",
                severity="critical",
                body=(
                    f"Firm: <code>{firm}</code> · ${int(size or 0):,}\n"
                    f"Account: <code>{account_name}</code>\n"
                    f"Action: review last trades, decide reset/close."
                ),
            ))
    return out


def detect_daily_loss_limit(conn) -> list[Alert]:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    out: list[Alert] = []
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT ls.id, ls.daily_pnl, ls.daily_loss_limit, sa.name AS account
            FROM live_strategies ls
            LEFT JOIN sim_accounts sa ON sa.id = ls.sim_account_id
            WHERE ls.is_enabled = true
              AND ls.daily_loss_limit IS NOT NULL
              AND ls.daily_loss_limit > 0  -- #565: NULL/0 = limit disabled; 0 would alert on any daily_pnl <= 0
              AND ls.daily_pnl IS NOT NULL
              AND ls.daily_pnl <= -1 * ls.daily_loss_limit
            """
        )
        for row in cur.fetchall():
            ls_id, daily_pnl, daily_limit, account = row
            out.append(Alert(
                trigger_id=f"daily-loss-limit-{ls_id}-{today}",
                title="DAILY LOSS LIMIT HIT",
                severity="critical",
                body=(
                    f"Strategy <code>#{ls_id}</code> on <code>{account}</code>\n"
                    f"Daily P&L: <b>${float(daily_pnl):.2f}</b> (limit ${float(daily_limit):.0f})\n"
                    f"Strategy is locked out for the rest of the session."
                ),
            ))
    return out


def detect_engine_stopped() -> list[Alert]:
    out: list[Alert] = []
    if not ENGINE_STATUS_FILE.exists():
        out.append(Alert(
            trigger_id=f"engine-stopped-no-status-{datetime.now(timezone.utc):%Y%m%d-%H}",
            title="ENGINE STATUS FILE MISSING",
            severity="warning",
            body=f"<code>{ENGINE_STATUS_FILE}</code> not found.",
        ))
        return out

    try:
        data = json.loads(ENGINE_STATUS_FILE.read_text())
    except Exception as exc:
        log.warning("status.json unreadable: %s", exc)
        return out

    last_update_str = data.get("last_update")
    running = bool(data.get("running", True))
    age_min: Optional[float] = None
    if last_update_str:
        try:
            last = datetime.fromisoformat(last_update_str.replace("Z", "+00:00"))
            if last.tzinfo is None:
                last = last.replace(tzinfo=timezone.utc)
            age_min = (datetime.now(timezone.utc) - last).total_seconds() / 60.0
        except Exception:
            pass

    is_stale = age_min is not None and age_min > ENGINE_STALE_MIN
    if not running or is_stale:
        # Stable incident key: the policy's tunable dedup window owns reminders.
        reason = "stopped" if not running else f"stale ({age_min:.0f} min old)"
        out.append(Alert(
            trigger_id="engine-stopped",
            title="DISCOVERY ENGINE NOT RUNNING",
            severity=Severity.CRITICAL,
            body=(
                f"status.json reports: {reason}\n"
                f"Last task: <code>{data.get('current_task') or 'unknown'}</code>"
            ),
        ))
    return out


def detect_rejection_storm(conn) -> list[Alert]:
    out: list[Alert] = []
    with conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT lo.live_strategy_id, COUNT(*) AS rejections, sa.name AS account
            FROM live_orders lo
            LEFT JOIN live_strategies ls ON ls.id = lo.live_strategy_id
            LEFT JOIN sim_accounts sa ON sa.id = ls.sim_account_id
            WHERE lo.status = 'Rejected'
              AND lo.created_at > NOW() - INTERVAL '{REJECTION_WINDOW_MIN} minutes'
            GROUP BY lo.live_strategy_id, sa.name
            HAVING COUNT(*) > {REJECTION_THRESHOLD}
            """
        )
        for row in cur.fetchall():
            strat_id, count, account = row
            out.append(Alert(
                trigger_id=f"rejection-storm-{strat_id}",
                title="REJECTION STORM",
                severity="warning",
                body=(
                    f"Strategy <code>#{strat_id}</code> on <code>{account}</code>\n"
                    f"<b>{count}</b> rejections in last {REJECTION_WINDOW_MIN} min.\n"
                    f"Likely contract roll, account lockout, or data feed issue."
                ),
            ))
    return out


def detect_premarket_fail() -> list[Alert]:
    """Looks at engine/state/premarket.json (written by the pre-market check skill)
    for a FAIL status from the current calendar day."""
    if not PREMARKET_FILE.exists():
        return []
    try:
        data = json.loads(PREMARKET_FILE.read_text())
    except Exception:
        return []

    status = (data.get("status") or "").upper()
    run_at_str = data.get("run_at") or ""
    if status != "FAIL" or not run_at_str:
        return []

    try:
        run_at = datetime.fromisoformat(run_at_str.replace("Z", "+00:00"))
    except Exception:
        return []
    if run_at.tzinfo is None:
        run_at = run_at.replace(tzinfo=timezone.utc)

    # Only alert on today's FAIL (yesterday's stale flag should not refire).
    today_utc = datetime.now(timezone.utc).date()
    if run_at.date() != today_utc:
        return []

    return [Alert(
        trigger_id=f"premarket-fail-{today_utc.isoformat()}",
        title="PRE-MARKET CHECK FAILED",
        severity="critical",
        body=(
            f"Run: {run_at.isoformat()}\n"
            f"Failures: <code>{data.get('failures') or 'see report'}</code>\n"
            f"Resolve before market open."
        ),
    )]


# ─── Driver ────────────────────────────────────────────────────────────────

ONE_SHOT_PREFIXES = ("blowout-", "daily-loss-limit-", "premarket-fail-")


def alert_type_for(trigger_id: str) -> str:
    for prefix in ONE_SHOT_PREFIXES:
        if trigger_id.startswith(prefix):
            return prefix.rstrip("-")
    if trigger_id == "engine-stopped" or trigger_id.startswith("engine-stopped-"):
        return "engine-stopped"
    if trigger_id.startswith("rejection-storm-"):
        return "rejection-storm"
    return trigger_id.split("-", 1)[0]


def dedupe_minutes_for(trigger_id: str) -> Optional[int]:
    """Returns None for one-shot triggers (never refire while still active),
    DEDUPE_WINDOW_MIN otherwise (engine-stopped, rejection-storm)."""
    default = None if trigger_id.startswith(ONE_SHOT_PREFIXES) else DEDUPE_WINDOW_MIN
    return dedup_window_minutes(alert_type_for(trigger_id), default)


def clear_resolved_incidents(
    state: dict,
    active_ids: set[str],
    clearable_types: set[str],
) -> list[Alert]:
    """Acknowledge recovered repeating incidents and emit one clear edge.

    Only detector classes that completed successfully are passed in
    ``clearable_types``; a DB outage must never manufacture a resolution for a
    rejection storm that could not be observed. Clearing the durable key makes
    a later recurrence a first detection again, including while Globex is
    closed.
    """
    fired = state.setdefault("fired", {})
    resolved: list[Alert] = []
    for trigger_id in list(fired):
        alert_type = alert_type_for(trigger_id)
        if alert_type not in clearable_types or trigger_id in active_ids:
            continue
        fired.pop(trigger_id, None)
        if alert_type == "rejection-storm":
            strategy_id = trigger_id.removeprefix("rejection-storm-")
            resolved.append(Alert(
                trigger_id=f"resolved-rejection-storm-{strategy_id}",
                title="REJECTION STORM RESOLVED",
                severity=Severity.WARNING,
                body=f"strategy_id={strategy_id} is below the rejection-storm threshold.",
            ))
        log.info("incident resolved: %s", trigger_id)
    return resolved


def run(dry_run: bool = False, test: bool = False) -> int:
    state = load_state()
    alerts: list[Alert] = []

    db_detectors_complete = False
    if test:
        alerts.append(Alert(
            trigger_id=f"test-{datetime.now(timezone.utc).isoformat()}",
            title="Notification dispatcher: end-to-end test",
            severity=Severity.CRITICAL,
            body="If you can read this, Telegram delivery works for issue #43.",
        ))
    else:
        # Engine + premarket are file-based and don't need DB.
        alerts.extend(detect_engine_stopped())
        alerts.extend(detect_premarket_fail())

        # DB-backed detectors. If psycopg2/DB unreachable, log + continue.
        try:
            with db_connect() as conn:
                alerts.extend(detect_blowouts(conn))
                alerts.extend(detect_daily_loss_limit(conn))
                alerts.extend(detect_rejection_storm(conn))
                db_detectors_complete = True
        except ModuleNotFoundError:
            log.warning("psycopg2 not installed — DB-backed triggers skipped")
        except Exception as exc:
            log.warning("DB connection failed, DB-backed triggers skipped: %s", exc)

        active_ids = {alert.trigger_id for alert in alerts}
        clearable_types = {"engine-stopped"}
        if db_detectors_complete:
            clearable_types.add("rejection-storm")
        alerts.extend(clear_resolved_incidents(state, active_ids, clearable_types))

    fired_count = 0
    send_failures = 0
    for alert in alerts:
        dedupe = dedupe_minutes_for(alert.trigger_id)
        fired_before = not test and bool(state.get("fired", {}).get(alert.trigger_id))
        inside_window = not test and already_fired(state, alert.trigger_id, dedupe)
        decision = decide_delivery(
            alert.severity,
            first_detection=not fired_before,
            reminder=fired_before,
        )
        if decision.action is not DeliveryAction.IMMEDIATE:
            log.info("policy %s %s: %s", decision.action.value, alert.trigger_id, decision.reason)
            continue
        if inside_window:
            continue
        if send_telegram(alert, dry_run=dry_run):
            mark_fired(state, alert.trigger_id)
            fired_count += 1
            log.info("fired %s (severity=%s)", alert.trigger_id, alert.severity)
        else:
            send_failures += 1

    if not dry_run:
        save_state(state)

    log.info("dispatcher run complete — %d alerts fired (of %d candidates)",
             fired_count, len(alerts))
    return 0 if send_failures == 0 else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Ralph notification dispatcher")
    parser.add_argument("--dry-run", action="store_true",
                        help="Detect alerts but do not send to Telegram")
    parser.add_argument("--test", action="store_true",
                        help="Force a single test alert end-to-end")
    parser.add_argument("--verbose", "-v", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )

    load_dotenv(ENGINE_DIR / ".env")
    return run(dry_run=args.dry_run, test=args.test)


if __name__ == "__main__":
    sys.exit(main())
