#!/usr/bin/env python3
"""One post-market Ralph digest built from read-only authoritative data (#800).

Production database access remains SELECT-only. After a successful Telegram
delivery, production writes a local atomic delivery ledger. ``--fixture``
bypasses the database and network entirely for deterministic local
verification. ``--dry-run`` prints the exact Telegram payload and never sends
it.
"""
from __future__ import annotations

import argparse
import hashlib
import html
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Optional
from urllib import error as urlerror
from urllib import parse as urlparse
from urllib import request as urlrequest
from zoneinfo import ZoneInfo

REPO_ROOT = Path(__file__).resolve().parent.parent
ENGINE_DIR = REPO_ROOT / "engine"
MOUNTAIN = ZoneInfo("America/Denver")
log = logging.getLogger("daily_digest")

# Telegram sendMessage caps `text` at 4096 UTF-16 code units. Leave room for the
# "(i/n)" part header this module prepends when a digest must be split.
TELEGRAM_MAX_UNITS = 4096
TELEGRAM_PART_BUDGET = 3900
TELEGRAM_MAX_PARTS = 4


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


def trading_day_on_or_before(target: date) -> date:
    """Resolve persistent weekend catch-ups to the most recent weekday."""
    while target.weekday() >= 5:
        target -= timedelta(days=1)
    return target


def expected_run_date(_unit: str, target: date) -> date:
    """Every monitored unit must have run on the 18:10 MT digest date."""
    return target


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


def _valid_campaign(payload: Any) -> bool:
    """Keep the campaign API contract authoritative and fail closed on drift."""
    if not isinstance(payload, dict) or payload.get("schema_version") != "evidence-velocity-campaign/v1":
        return False
    required_objects = ("catalog", "targets", "controller", "capacity", "breadth", "slo", "activation_readiness")
    return (isinstance(payload.get("overall"), str)
            and all(isinstance(payload.get(key), dict) for key in required_objects)
            and isinstance(payload.get("next_five_forecasts"), list)
            and isinstance(payload.get("fingerprint_history"), list)
            and isinstance(payload["slo"].get("checks"), list)
            and isinstance(payload["slo"].get("alerts"), list)
            and isinstance(payload["slo"].get("stop_conditions"), list))


def collect_campaign(target: date) -> dict[str, Any]:
    """Read the #1100 projection; this is the only campaign truth for the digest."""
    secret = os.environ.get("RALPH_API_INTERNAL_SECRET")
    if not secret:
        raise RuntimeError("RALPH_API_INTERNAL_SECRET missing for campaign projection")
    base = os.environ.get("RALPH_API_INTERNAL_URL", "http://127.0.0.1:4000").rstrip("/")
    query = urlparse.urlencode({"limit": 50, "offset": 0, "history_date": target.isoformat()})
    request = urlrequest.Request(
        f"{base}/api/forward-test/campaign?{query}",
        headers={"Authorization": f"Bearer {secret}", "Accept": "application/json"},
    )
    with urlrequest.urlopen(request, timeout=10) as response:
        if not 200 <= response.status < 300:
            raise RuntimeError(f"campaign API HTTP {response.status}")
        payload = json.loads(response.read().decode("utf-8"))
    if not _valid_campaign(payload):
        raise RuntimeError("campaign API returned invalid evidence-velocity-campaign/v1 payload")
    return payload


def attach_campaign(data: dict[str, Any], target: date) -> None:
    try:
        data["campaign"] = collect_campaign(target)
    except Exception as exc:
        data["campaign"] = None
        data["campaign_error"] = str(exc)
        data.setdefault("errors", []).append(f"campaign unavailable: {exc}")


def _money(value: Any) -> str:
    return f"${float(value or 0):,.2f}"


def _mountain_event_date(value: Any) -> Optional[date]:
    """Return a parseable, timezone-aware event timestamp's Mountain date."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(MOUNTAIN).date()


def render_campaign(campaign: Any, target: Optional[date], error: Any = None) -> list[str]:
    if not isinstance(campaign, dict):
        return [f"\n<b>Evidence campaign</b>: unavailable — {html.escape(str(error or 'no API response'))}"]
    catalog = campaign.get("catalog") if isinstance(campaign.get("catalog"), dict) else {}
    controller = campaign.get("controller") if isinstance(campaign.get("controller"), dict) else {}
    slo = campaign.get("slo") if isinstance(campaign.get("slo"), dict) else {}
    status = html.escape(str(campaign.get("overall") or "invalid"))
    certified = int(catalog.get("certified_unique_keys") or 0)
    current = int(catalog.get("current") or 0)
    history = campaign.get("fingerprint_history") if isinstance(campaign.get("fingerprint_history"), list) else []
    today = [event for event in history if isinstance(event, dict) and _mountain_event_date(event.get("created_at")) == target]
    recertified = sum(1 for event in today if event.get("event_type") == "recertified")
    reopened = sum(1 for event in today if event.get("event_type") == "reopened")
    lines = [f"\n<b>Evidence campaign</b>: {status} · certified {certified}/{current} · {recertified} recertified · {reopened} reopened"]
    latest = controller.get("latest") if isinstance(controller.get("latest"), dict) else None
    if latest is None:
        lines.append(" • WARNING: no controller plan available")
    else:
        lines.append(
            f" • controller {html.escape(str(latest.get('mode') or 'unknown'))} · "
            f"seat changes {int(controller.get('planned_count') or 0)} planned / {int(controller.get('applied_count') or 0)} applied"
        )
    forecasts = campaign.get("next_five_forecasts") if isinstance(campaign.get("next_five_forecasts"), list) else []
    if forecasts:
        rendered = []
        for target in forecasts[:5]:
            if not isinstance(target, dict):
                continue
            forecast = target.get("forecast") if isinstance(target.get("forecast"), dict) else {}
            days = forecast.get("projected_days")
            rendered.append(f"{html.escape(str(target.get('key') or target.get('target_id') or 'unknown'))}: {days if days is not None else 'no forecast'}d")
        lines.append(" • next five: " + ("; ".join(rendered) if rendered else "unavailable"))
    alerts = [str(alert) for alert in slo.get("alerts", [])]
    stops = [str(stop) for stop in slo.get("stop_conditions", [])]
    if alerts or stops:
        lines.append(" • WARNING: " + html.escape(", ".join(stops or alerts)))
    return lines


def render_digest(data: dict[str, Any]) -> str:
    target = html.escape(str(data.get("date") or "unknown date"))
    try:
        target_date: Optional[date] = date.fromisoformat(str(data.get("date")))
    except (TypeError, ValueError):
        target_date = None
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
    lines.extend(render_campaign(data.get("campaign"), target_date, data.get("campaign_error")))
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


def telegram_length(text: str) -> int:
    """Telegram measures `text` in UTF-16 code units, not Python characters."""
    return sum(2 if ord(ch) > 0xFFFF else 1 for ch in text)


def split_for_telegram(
    text: str,
    budget: int = TELEGRAM_PART_BUDGET,
    max_parts: int = TELEGRAM_MAX_PARTS,
) -> list[str]:
    """Split a rendered digest into Telegram-sized parts on line boundaries.

    Every `<b>` tag this module emits opens and closes inside a single line, so
    splitting on newlines can never strand an unbalanced tag. Overflow past
    `max_parts` is reported loudly in-band rather than dropped silently.
    """
    if telegram_length(text) <= budget:
        return [text]
    if budget <= 0 or max_parts <= 0:
        raise ValueError("Telegram split budget and part count must be positive")

    lines = text.split("\n")
    header_reserve = telegram_length(f"({max_parts}/{max_parts})\n")

    def pack(limit: int) -> list[tuple[str, set[int]]]:
        chunks: list[tuple[str, set[int]]] = []
        current = ""
        current_lines: set[int] = set()
        started: bool = False

        def append_current() -> None:
            nonlocal current, current_lines, started
            if started:
                chunks.append((current, current_lines))
            current = ""
            current_lines = set()
            started = False

        for line_number, line in enumerate(lines):
            line_units = telegram_length(line)
            if line_units > limit:
                append_current()
                piece = ""
                piece_units = 0
                for character in line:
                    character_units = 2 if ord(character) > 0xFFFF else 1
                    if piece and piece_units + character_units > limit:
                        chunks.append((piece, {line_number}))
                        piece = ""
                        piece_units = 0
                    piece += character
                    piece_units += character_units
                if piece:
                    chunks.append((piece, {line_number}))
                continue

            candidate = line if not started else f"\n{line}"
            if started and telegram_length(current) + telegram_length(candidate) > limit:
                append_current()
                current = line
                current_lines = {line_number}
                started = True
            else:
                current += candidate
                current_lines.add(line_number)
                started = True
        append_current()
        return chunks

    content_limit = min(budget, TELEGRAM_MAX_UNITS - header_reserve)
    chunks = pack(content_limit)
    if len(chunks) > max_parts:
        marker_reserve = telegram_length(
            f"\n\n⚠️ <b>TRUNCATED</b>: {len(lines)} more lines omitted "
            f"(digest exceeded {max_parts} Telegram parts)"
        )
        chunks = pack(min(content_limit, TELEGRAM_MAX_UNITS - header_reserve - marker_reserve))
        omitted_lines = set().union(*(line_numbers for _, line_numbers in chunks[max_parts:]))
        marker = (
            f"\n\n⚠️ <b>TRUNCATED</b>: {len(omitted_lines)} more lines omitted "
            f"(digest exceeded {max_parts} Telegram parts)"
        )
        chunks = chunks[:max_parts]
        chunks[-1] = (chunks[-1][0] + marker, chunks[-1][1])

    total = len(chunks)
    if total == 1:
        return [chunks[0][0]]
    return [f"({index}/{total})\n{chunk}" for index, (chunk, _) in enumerate(chunks, start=1)]


def send_telegram(text: str) -> int:
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        raise RuntimeError("TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID missing")
    parts = split_for_telegram(text)
    total = len(parts)
    for index, part in enumerate(parts, start=1):
        payload = urlparse.urlencode({"chat_id": chat, "text": part, "parse_mode": "HTML", "disable_web_page_preview": "true"}).encode()
        try:
            with urlrequest.urlopen(urlrequest.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=payload, method="POST"), timeout=15) as response:
                if not 200 <= response.status < 300:
                    raise RuntimeError(f"Telegram HTTP {response.status}")
        except urlerror.HTTPError as exc:
            try:
                raw_body = exc.read().decode("utf-8", errors="replace")
            except OSError:
                raw_body = ""
            try:
                error_payload = json.loads(raw_body)
                description = error_payload.get("description") if isinstance(error_payload, dict) else None
            except json.JSONDecodeError:
                description = None
            detail = description if isinstance(description, str) and description else raw_body[:200] or str(exc)
            raise RuntimeError(f"Telegram HTTP {exc.code} on part {index}/{total}: {detail}") from exc
    return len(parts)


def default_state_path() -> Path:
    return Path(os.environ.get("RALPH_DAILY_DIGEST_STATE_PATH", ENGINE_DIR / "state" / "daily_digest_delivery.json"))


def delivery_fingerprint(message: str) -> str:
    return hashlib.sha256(message.encode("utf-8")).hexdigest()


def already_delivered(state_path: Path, target: date, fingerprint: str) -> bool:
    try:
        payload = json.loads(state_path.read_text())
    except FileNotFoundError:
        return False
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"delivery ledger unreadable: {exc}") from exc
    deliveries = payload.get("deliveries") if isinstance(payload, dict) else None
    return isinstance(deliveries, dict) and deliveries.get(target.isoformat()) == fingerprint


def acknowledge_delivery(state_path: Path, target: date, fingerprint: str) -> None:
    """Atomically persist only a confirmed Telegram delivery."""
    deliveries: dict[str, str] = {}
    if state_path.exists():
        try:
            existing = json.loads(state_path.read_text())
            if isinstance(existing, dict) and isinstance(existing.get("deliveries"), dict):
                deliveries = {str(key): str(value) for key, value in existing["deliveries"].items()}
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"delivery ledger unreadable: {exc}") from exc
    deliveries[target.isoformat()] = fingerprint
    state_path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temp_name = tempfile.mkstemp(prefix=f".{state_path.name}.", dir=state_path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump({"version": 1, "deliveries": deliveries}, handle, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, state_path)
        directory_fd = os.open(state_path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def record_delivery_receipt(conn, target: date, fingerprint: str, part_count: int) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO daily_digest_deliveries (trading_date, fingerprint, part_count)
            VALUES (%s, %s, %s)
            ON CONFLICT (trading_date)
            DO UPDATE SET fingerprint = EXCLUDED.fingerprint,
                          part_count = EXCLUDED.part_count,
                          delivered_at = clock_timestamp()
            """,
            (target, fingerprint, part_count),
        )


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Ralph post-market daily digest")
    parser.add_argument("--date", type=date.fromisoformat, help="Mountain calendar date (default: today)")
    parser.add_argument("--fixture", type=Path, help="JSON evidence fixture; bypasses DB")
    parser.add_argument("--dry-run", action="store_true", help="print exact payload; never send")
    parser.add_argument("--state-path", type=Path, help="delivery ledger path (default: engine/state/daily_digest_delivery.json)")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    load_dotenv(ENGINE_DIR / ".env")
    target = args.date or trading_day_on_or_before(datetime.now(MOUNTAIN).date())
    try:
        if args.fixture:
            data = json.loads(args.fixture.read_text())
            data.setdefault("date", target.isoformat())
        elif args.dry_run:
            # A dry run is deliberately offline. Use --fixture for a meaningful
            # payload without contacting DB, SSH health checks, campaign API, or Telegram.
            data = {"date": target.isoformat(), "campaign_error": "dry-run without fixture is offline"}
        else:
            with db_connect() as conn:
                conn.set_session(readonly=True, autocommit=True)
                data = collect_from_db(conn, target)
            attach_campaign(data, target)
        message = render_digest(data)
        if args.dry_run or args.fixture:
            print(message)
        else:
            state_path = args.state_path or default_state_path()
            fingerprint = delivery_fingerprint(message)
            if already_delivered(state_path, target, fingerprint):
                log.info("daily digest already delivered for %s; identical fingerprint skipped", target.isoformat())
                return 0
            part_count = send_telegram(message)
            acknowledge_delivery(state_path, target, fingerprint)
            try:
                with db_connect() as receipt_conn:
                    record_delivery_receipt(receipt_conn, target, fingerprint, part_count)
                    receipt_conn.commit()
            except Exception as exc:
                # The message IS delivered and the ledger IS acknowledged — a receipt
                # failure must stay loud (systemd fails the oneshot, and the campaign
                # reverse check goes red) without implying the digest was lost.
                log.exception("delivery receipt write failed: %s", exc)
                return 1
        return 0
    except Exception as exc:
        # Digest failures must stay loud so systemd marks the oneshot failed.
        log.exception("daily digest failed: %s", exc)
        if not args.dry_run and not args.fixture:
            try:
                send_telegram(f"🚨 <b>Ralph Daily Digest FAILED</b>\n{html.escape(str(exc))}")
            except Exception as notify_exc:
                log.error("digest failure alert also failed: %s", notify_exc)
        return 1


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    sys.exit(main())
