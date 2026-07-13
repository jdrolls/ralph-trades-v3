#!/usr/bin/env python3
"""One post-market Ralph digest built from read-only authoritative data (#800).

Production mode performs SELECTs only. ``--fixture`` bypasses the database and
network entirely for deterministic local verification. ``--dry-run`` prints the
exact Telegram payload and never sends it.
"""
from __future__ import annotations

import argparse
import html
import json
import logging
import os
import re
import subprocess
import sys
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Optional
from urllib import parse as urlparse
from urllib import request as urlrequest
from zoneinfo import ZoneInfo

REPO_ROOT = Path(__file__).resolve().parent.parent
ENGINE_DIR = REPO_ROOT / "engine"
MOUNTAIN = ZoneInfo("America/Denver")
log = logging.getLogger("daily_digest")


def load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def day_bounds(target: date) -> tuple[datetime, datetime]:
    start = datetime.combine(target, time.min, tzinfo=MOUNTAIN)
    end = start + timedelta(days=1)
    # live_positions.closed_at is TIMESTAMP WITHOUT TIME ZONE and executor
    # timestamps are UTC-naive. Convert the Mountain day boundary explicitly,
    # then strip tzinfo so the DB session timezone cannot shift the window.
    return (
        start.astimezone(timezone.utc).replace(tzinfo=None),
        end.astimezone(timezone.utc).replace(tzinfo=None),
    )


LIVE_UNITS = (
    "ralph-db-backup.service",
    "ralph-daily-ibkr-backfill.service",
    "ralph-prop-farm-balance.service",
)
DISCOVERY_UNITS = (
    "ralph-edge-validate.service",
    "ralph-nightly-batch.service",
    "ralph-winner-refresh.service",
)
AFTER_DIGEST_UNITS = {
    "ralph-daily-ibkr-backfill.service",
    "ralph-edge-validate.service",
}


def previous_weekday(target: date) -> date:
    candidate = target - timedelta(days=1)
    while candidate.weekday() >= 5:
        candidate -= timedelta(days=1)
    return candidate


def expected_run_date(unit: str, target: date) -> date:
    """The latest scheduled run that should exist by the 14:30 MT digest."""
    return previous_weekday(target) if unit in AFTER_DIGEST_UNITS else target


def collect_overnight_health(target: date) -> Optional[dict[str, Any]]:
    """Read fresh systemd oneshot results; never call a stale success green."""
    records: list[dict[str, str]] = []
    units = [(unit, None) for unit in LIVE_UNITS]
    discovery_host = os.environ.get("RALPH_DISCOVERY_SSH_HOST", "ralph-discovery")
    units.extend((unit, discovery_host) for unit in DISCOVERY_UNITS)
    for unit, remote_host in units:
        command = []
        if remote_host:
            command = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", remote_host]
        command.extend(
            ["systemctl", "--user", "show", unit, "--property=Id",
             "--property=LoadState", "--property=Result", "--property=ExecMainStatus",
             "--property=ExecMainStartTimestamp", "--property=ActiveState",
             "--property=SubState"]
        )
        try:
            proc = subprocess.run(
                command,
                text=True, capture_output=True, timeout=5, check=False,
            )
        except (FileNotFoundError, OSError, subprocess.TimeoutExpired):
            records.append({"Id": unit, "LoadState": "unavailable"})
            continue
        record = dict(line.split("=", 1) for line in proc.stdout.splitlines() if "=" in line)
        if proc.returncode == 0 and record.get("LoadState") == "loaded" and record.get("Result"):
            records.append(record)
        else:
            records.append({"Id": unit, "LoadState": "unavailable"})
    failed = [r["Id"] for r in records if r.get("Result") not in {"success", ""} or r.get("ExecMainStatus", "0") != "0"]
    stale: list[str] = []
    statuses: dict[str, str] = {}
    for record in records:
        unit = record["Id"]
        if record.get("LoadState") != "loaded":
            stale.append(unit)
            statuses[unit] = "unavailable"
            continue
        if record.get("ActiveState") in {"active", "activating", "reloading"}:
            stale.append(unit)
            statuses[unit] = "in-progress"
            continue
        match = re.search(r"\b\d{4}-\d{2}-\d{2}\b", record.get("ExecMainStartTimestamp", ""))
        expected = expected_run_date(unit, target).isoformat()
        if not match or match.group(0) != expected:
            stale.append(unit)
            statuses[unit] = "stale/unrun"
        elif unit in failed:
            statuses[unit] = "failed"
        else:
            statuses[unit] = "success"
    return {"checked": len(records), "failed": failed, "stale": stale, "statuses": statuses}


def _rows(cur) -> list[dict[str, Any]]:
    names = [d[0] for d in cur.description]
    return [dict(zip(names, row)) for row in cur.fetchall()]


def collect_from_db(conn, target: date) -> dict[str, Any]:
    """Read digest evidence. Each optional section degrades to unavailable."""
    start, end = day_bounds(target)
    result: dict[str, Any] = {"date": target.isoformat(), "errors": []}
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT ls.id AS strategy_id,
                       COALESCE(sa.name, 'seat-' || ls.sim_account_id::text) AS seat,
                       COALESCE(w.name, w.strategy_type_id || ' ' || w.instrument_id,
                                'strategy-' || ls.id::text) AS strategy,
                       COUNT(*)::int AS trades,
                       COALESCE(SUM(lp.realized_pnl), 0)::double precision AS net_pnl
                  FROM live_positions lp
                  JOIN live_strategies ls ON ls.id = lp.live_strategy_id
             LEFT JOIN sim_accounts sa ON sa.id = ls.sim_account_id
             LEFT JOIN winners w ON w.id = ls.winner_id
                 WHERE lp.closed_at >= %s AND lp.closed_at < %s
                   AND lp.closed_at IS NOT NULL
              GROUP BY 1, 2, 3 ORDER BY 2, 3
                """,
                (start, end),
            )
            result["trades"] = _rows(cur)
    except Exception as exc:
        result["trades"] = None
        result["errors"].append(f"trades unavailable: {exc}")

    try:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT execution_status, COUNT(*)::int AS count
                       FROM live_strategies
                      WHERE role IN ('bench', 'live') AND is_enabled = true
                   GROUP BY execution_status ORDER BY execution_status"""
            )
            result["ft_funnel"] = _rows(cur)
    except Exception as exc:
        result["ft_funnel"] = None
        result["errors"].append(f"FT funnel unavailable: {exc}")

    try:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT account_name, firm, status,
                          current_balance::double precision AS current_balance,
                          balance_updated_at
                     FROM prop_farm_accounts ORDER BY firm, account_name"""
            )
            result["prop_balances"] = _rows(cur)
    except Exception as exc:
        result["prop_balances"] = None
        result["errors"].append(f"prop balances unavailable: {exc}")

    try:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT subject_id, first_fired, last_fired
                     FROM alert_dedup
                    WHERE alert_type = 'follower_propagation_heartbeat'
                      AND ack_at IS NULL ORDER BY subject_id"""
            )
            result["divergences"] = _rows(cur)
    except Exception as exc:
        result["divergences"] = None
        result["errors"].append(f"divergences unavailable: {exc}")

    try:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT COUNT(*) FILTER (
                              WHERE fresh_score_at >= %s AND fresh_score_at < %s
                          )::int AS refreshed,
                          MAX(fresh_score_at) AS latest_refresh,
                          COUNT(*) FILTER (WHERE fresh_score_at IS NULL)::int AS never_scored
                     FROM winners
                    WHERE status <> 'archived'""",
                (start, end),
            )
            rows = _rows(cur)
            result["winner_refresh"] = rows[0] if rows else None
    except Exception as exc:
        result["winner_refresh"] = None
        result["errors"].append(f"winner refresh unavailable: {exc}")
    result["overnight_health"] = collect_overnight_health(target)
    return result


def _money(value: Any) -> str:
    return f"${float(value or 0):,.2f}"


def render_digest(data: dict[str, Any]) -> str:
    target = html.escape(str(data.get("date") or "unknown date"))
    lines = [f"📬 <b>Ralph Daily Digest — {target}</b>"]

    trades = data.get("trades")
    if trades is None:
        lines.append("\n<b>Trading</b>: unavailable")
    else:
        trade_count = sum(int(r.get("trades") or 0) for r in trades)
        strategies = {str(r.get("strategy_id", r.get("strategy"))) for r in trades}
        net = sum(float(r.get("net_pnl") or 0) for r in trades)
        lines.append(f"\n<b>Trading</b>: {trade_count} trades · {len(strategies)} strategies · net sim P&amp;L {_money(net)}")
        for row in trades:
            lines.append(
                f" • {html.escape(str(row.get('seat')))} / {html.escape(str(row.get('strategy')))}: "
                f"{int(row.get('trades') or 0)} · {_money(row.get('net_pnl'))}"
            )

    funnel = data.get("ft_funnel")
    if funnel is None:
        lines.append("\n<b>FT funnel</b>: unavailable")
    else:
        counts = {str(r.get("execution_status") or "unknown"): int(r.get("count") or 0) for r in funnel}
        lines.append("\n<b>FT funnel</b>: " + (" · ".join(f"{html.escape(k)} {v}" for k, v in counts.items()) or "no enabled seats"))

    balances = data.get("prop_balances")
    if balances is None:
        lines.append("\n<b>Prop balances</b>: unavailable")
    else:
        lines.append(f"\n<b>Prop balances</b>: {len(balances)} accounts")
        for row in balances:
            balance = row.get("current_balance")
            balance_text = "unavailable" if balance is None else _money(balance)
            lines.append(
                f" • {html.escape(str(row.get('account_name')))} ({html.escape(str(row.get('firm')))}): "
                f"{balance_text} · {html.escape(str(row.get('status') or 'unknown'))}"
            )

    overnight = data.get("overnight_health")
    if overnight is None:
        lines.append("\n<b>Overnight jobs</b>: unavailable")
    else:
        failed = list(overnight.get("failed") or [])
        stale = list(overnight.get("stale") or [])
        if failed or stale:
            parts = []
            if failed:
                parts.append(f"{len(failed)} failed — " + html.escape(", ".join(map(str, failed))))
            if stale:
                parts.append(f"{len(stale)} stale/unrun — " + html.escape(", ".join(map(str, stale))))
            lines.append("\n<b>Overnight jobs</b>: " + " · ".join(parts))
        else:
            lines.append(f"\n<b>Overnight jobs</b>: all green ({int(overnight.get('checked') or 0)} checked)")

    winner_refresh = data.get("winner_refresh")
    if winner_refresh is None:
        lines.append("\n<b>Weekly winner refresh</b>: unavailable")
    elif isinstance(winner_refresh, dict):
        lines.append(
            "\n<b>Weekly winner refresh</b>: "
            f"{int(winner_refresh.get('refreshed') or 0)} scored today · "
            f"{int(winner_refresh.get('never_scored') or 0)} never scored · latest "
            f"{html.escape(str(winner_refresh.get('latest_refresh') or 'none'))}"
        )
    else:
        lines.append("\n<b>Weekly winner refresh</b>: " + html.escape(str(winner_refresh)))

    divergences = data.get("divergences")
    if divergences is None:
        lines.append("\n<b>Open divergences</b>: unavailable")
    elif not divergences:
        lines.append("\n<b>Open divergences</b>: none")
    else:
        lines.append(f"\n<b>Open divergences</b>: {len(divergences)}")
        for row in divergences:
            lines.append(f" • {html.escape(str(row.get('subject_id')))}")
    return "\n".join(lines)


def db_connect():
    import psycopg2  # type: ignore
    return psycopg2.connect(
        host=os.environ.get("POSTGRES_HOST", "localhost"),
        port=int(os.environ.get("POSTGRES_PORT", "5432")),
        user=os.environ.get("POSTGRES_USER", "ralph"),
        password=os.environ.get("POSTGRES_PASSWORD", "ralph"),
        dbname=os.environ.get("POSTGRES_DB", "ralph"),
    )


def send_telegram(text: str) -> None:
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        raise RuntimeError("TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID missing")
    payload = urlparse.urlencode({"chat_id": chat, "text": text, "parse_mode": "HTML", "disable_web_page_preview": "true"}).encode()
    with urlrequest.urlopen(urlrequest.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=payload, method="POST"), timeout=15) as response:
        if not 200 <= response.status < 300:
            raise RuntimeError(f"Telegram HTTP {response.status}")


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Ralph post-market daily digest")
    parser.add_argument("--date", type=date.fromisoformat, help="Mountain calendar date (default: today)")
    parser.add_argument("--fixture", type=Path, help="JSON evidence fixture; bypasses DB")
    parser.add_argument("--dry-run", action="store_true", help="print exact payload; never send")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    load_dotenv(ENGINE_DIR / ".env")
    target = args.date or datetime.now(MOUNTAIN).date()
    try:
        if args.fixture:
            data = json.loads(args.fixture.read_text())
            data.setdefault("date", target.isoformat())
        else:
            with db_connect() as conn:
                conn.set_session(readonly=True, autocommit=True)
                data = collect_from_db(conn, target)
        message = render_digest(data)
        if args.dry_run:
            print(message)
        else:
            send_telegram(message)
        return 0
    except Exception as exc:
        # Digest failures must stay loud so systemd marks the oneshot failed.
        log.exception("daily digest failed: %s", exc)
        if not args.dry_run:
            try:
                send_telegram(f"🚨 <b>Ralph Daily Digest FAILED</b>\n{html.escape(str(exc))}")
            except Exception as notify_exc:
                log.error("digest failure alert also failed: %s", notify_exc)
        return 1


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    sys.exit(main())
