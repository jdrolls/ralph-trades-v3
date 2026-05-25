"""
Fill-Parity Check Monitor — issue #352 (PR-A of 2)

Surfaces the silent-bug rate from Ralph's strict entry+exit recovery rule
in `_check_fills_crosstrade` / `_try_nt_execution_recovery`
(`engine/src/live/executor.py:4195-4310`).

Background (Wave 1 / Agent C, 2026-05-25):
- 100% of `live_orders.status='Discarded'` rows with
  `error_message='no_ct_fill_within_60s'` in the last 5 trading days have a
  matching `nt_executions` row (entry fill confirmed by NinjaTrader).
- Root cause: when CrossTrade `/positions` REST cache lags the actual NT
  fill, the 60s timeout fires and the genuine entry-only fill is silently
  discarded — because `_try_nt_execution_recovery` requires BOTH entry AND
  exit fills before opening a position.
- Empirical impact: 63 silently-dropped fills, 2026-05-15 → 2026-05-22.

What this script does:
- Runs a join: discarded orders ↔ matching NT executions in the last 1 day.
- Zero matches → exit 0 silently (no Telegram noise on clean runs).
- N≥1 matches → POST Telegram alert with %{http_code} branching
  (gotcha-style silent-failure prevention), naming the affected winners,
  the first 5 order IDs, and pointing at the canonical executor path.

What this script does NOT do:
- Modify executor.py (Wave 2B / PR-B will ship `_try_nt_entry_only_recovery`).
- Touch live_orders or nt_executions tables (read-only).
- Auto-deploy systemd units.

The 1-day window is intentional: a tight rolling window catches today's
drift without re-alerting on yesterday's already-seen orders. The systemd
timer also fires every 15 min during market hours so a fresh drift surfaces
within ~15 minutes. Per-order dedup via `_alert_should_fire` keeps the same
order_id from re-firing within 24h even if it lingers in the rolling window.

Usage:
    cd ~/live/ralph-trades-v3/engine
    python -m src.jobs.fill_parity_check [--no-telegram]

Refs: #352 (issue), Wave 1 Agent C investigation comment on #352,
gotcha guidance (Telegram %{http_code} branching, TZ-safe NOW()-INTERVAL).
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from typing import Any

import requests
from sqlalchemy import text

from src.database.connection import get_db
from src.live._alert_dedup import should_fire as _alert_should_fire

log = logging.getLogger(__name__)

# Telegram config from environment.
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
TELEGRAM_HTTP_TIMEOUT = 10

# Per-order alert dedup window. The timer fires every 15 min during market
# hours (~32 fires per RTH day), and the 1-day SQL window keeps an order
# in scope for ~96 fires. Without dedup, a single drifted order would
# generate ~96 Telegram lines. 24h window = exactly one alert per order.
PER_ORDER_DEDUP_WINDOW_MIN = 24 * 60

# Bounded sample size in the Telegram payload — keep the alert legible
# even when a multi-strategy fan-out fires 10+ Discarded orders in a burst.
SAMPLE_ORDER_ID_COUNT = 5

# TZ-safe rolling window. NOW() - INTERVAL is wall-clock and safe per
# feedback_postgres_tz_cast_date_trap.md — never use `::date = CURRENT_DATE`
# here (would invisibly skip MT business hours from dora's UTC perspective).
DISCARDED_WITH_NT_FILL_QUERY = text(
    """
    SELECT lo.id            AS order_id,
           ls.winner_id     AS winner_id,
           sa.name          AS sim_account,
           lo.status        AS ralph_status,
           lo.error_message AS error_message,
           ne.price         AS nt_fill_price,
           ne.nt_time       AS nt_time
      FROM live_orders lo
      JOIN live_strategies ls ON lo.live_strategy_id = ls.id
      JOIN sim_accounts sa    ON ls.sim_account_id   = sa.id
      JOIN nt_executions ne   ON ne.matched_order_id = lo.id
                             AND ne.account          = sa.name
     WHERE lo.status = 'Discarded'
       AND lo.created_at >= NOW() - INTERVAL '1 day'
     ORDER BY lo.id
    """
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Detect Ralph-side silent fill drops: live_orders.status='Discarded' "
            "rows that have matching nt_executions entry fills (issue #352)."
        )
    )
    parser.add_argument(
        "--no-telegram",
        action="store_true",
        help="Skip Telegram notifications (script still queries DB and logs).",
    )
    return parser.parse_args()


def send_telegram(message: str, no_telegram: bool) -> None:
    """POST to Telegram with HTTP-code branching.

    feedback_curl_silent_telegram_failure.md — never trust `requests.post()`
    silently. Capture status_code and log loudly on non-200 so a 401/429/5xx
    doesn't masquerade as a clean send.

    Mirrors `eval_threshold_monitor.send_telegram` behavior, including
    deliberate omission of `parse_mode` (a stray `<` in an error_message
    field would otherwise cause Telegram to return 400 and the alert
    would be silently lost).
    """
    if no_telegram:
        log.info("telegram_skipped: --no-telegram set")
        return
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        log.info(
            "telegram_skipped: TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID not configured"
        )
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    try:
        resp = requests.post(
            url,
            json={
                "chat_id": TELEGRAM_CHAT_ID,
                "text": message,
            },
            timeout=TELEGRAM_HTTP_TIMEOUT,
        )
        if resp.status_code != 200:
            log.error(
                "telegram_send_non_200: status=%d body=%s",
                resp.status_code,
                resp.text[:300],
            )
        else:
            log.debug("telegram_send_ok")
    except Exception as exc:
        log.warning("telegram_send_exception: %s", exc)


def should_fire_order_alert(order_id: int) -> bool:
    """Per-order 24h dedup so the same Discarded order doesn't re-alert
    every 15 min for the entire 1-day SQL window.

    Fail-OPEN: any unexpected exception returns True (better duplicate
    Telegram than silently lose the alert — same posture as
    `eval_threshold_monitor.should_send_null_target_warning`).
    """
    try:
        return asyncio.run(
            _alert_should_fire(
                "fill_parity_check_drift",
                f"order:{order_id}",
                window_minutes=PER_ORDER_DEDUP_WINDOW_MIN,
            )
        )
    except Exception as exc:  # noqa: BLE001 — fail-OPEN per alert_dedup contract
        log.warning(
            "alert_dedup_check_failed: order_id=%s err=%s — failing OPEN",
            order_id,
            exc,
        )
        return True


def fetch_drifted_orders(session) -> list[dict[str, Any]]:
    result = session.execute(DISCARDED_WITH_NT_FILL_QUERY)
    return [dict(row._mapping) for row in result.fetchall()]


def format_alert(rows_to_alert: list[dict[str, Any]]) -> str:
    """Build the Telegram payload. Operator-friendly: actionable, names
    the responsible code path, points at the issue."""
    winner_counts: dict[str, int] = {}
    for row in rows_to_alert:
        wid = str(row.get("winner_id"))
        winner_counts[wid] = winner_counts.get(wid, 0) + 1

    winners_summary = ", ".join(
        f"{wid[:8]}…={count}" for wid, count in sorted(winner_counts.items())
    )
    sample_ids = ", ".join(
        str(row["order_id"])
        for row in rows_to_alert[:SAMPLE_ORDER_ID_COUNT]
    )

    return (
        f"🚨 fill-parity drift: {len(rows_to_alert)} orders Discarded with matching NT fills.\n"
        f"   winners affected: {winners_summary}\n"
        f"   sample order_ids: {sample_ids}\n"
        f"   action: investigate _check_fills_crosstrade / _try_nt_execution_recovery (issue #352)"
    )


def run(args: argparse.Namespace) -> int:
    log.info(
        "fill_parity_check_starting: no_telegram=%s",
        args.no_telegram,
    )

    try:
        with get_db() as session:
            rows = fetch_drifted_orders(session)
    except Exception as exc:
        # PG-connection / query failure is the ONE case that exits non-zero
        # so systemd marks the unit as failed and the operator gets a
        # journalctl signal. Telegram on a fatal so the operator hears it
        # even if the journal hasn't been checked.
        log.exception("fill_parity_check_query_failed: %s", exc)
        send_telegram(
            f"⚠️ fill_parity_check FAILED at fetch: {type(exc).__name__}: {exc}",
            args.no_telegram,
        )
        return 1

    if not rows:
        # Clean run — exit silently. This is the expected steady-state once
        # PR-B (executor fix) lands. No Telegram noise.
        log.info("fill_parity_check_clean: no drifted orders in last 1 day")
        return 0

    # Per-order dedup so a multi-fire timer doesn't spam.
    rows_to_alert = [r for r in rows if should_fire_order_alert(int(r["order_id"]))]

    log.warning(
        "fill_parity_check_drift: total_drifted=%d new_alerts=%d (deduped=%d)",
        len(rows),
        len(rows_to_alert),
        len(rows) - len(rows_to_alert),
    )

    if not rows_to_alert:
        # All drifted orders already alerted within last 24h — log loudly
        # but skip Telegram. The drift signal is preserved in journalctl.
        log.info(
            "fill_parity_check_all_dedup_suppressed: %d total drifted, 0 new",
            len(rows),
        )
        return 0

    msg = format_alert(rows_to_alert)
    log.warning("[ALERT] %s", msg.replace("\n", " | "))
    send_telegram(msg, args.no_telegram)

    return 0


def main() -> int:
    args = parse_args()
    return run(args)


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )
    sys.exit(main())
