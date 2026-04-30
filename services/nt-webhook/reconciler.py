"""
nt-executions reconciler — matches unreconciled nt_executions rows to
Ralph live_orders (entry fills) or live_positions (exit/flatten fills).

Runs as a one-shot script; invoked periodically by a systemd timer.

Classification:
  matched_order    — execution matched a Ralph live_orders row (entry fill)
  matched_position — execution matched an open/recently-closed live_positions
                     row (exit/flatten fill)
  mirror           — execution on an account NOT in sim_accounts (e.g. firm
                     mirrors APEX*/MFFU*/TDFYSL*); no Ralph-side action expected
  orphan           — sim_account row that got no Ralph live_orders/positions
                     match after ORPHAN_GRACE_SECONDS. These are genuine misses.
"""
import logging
import os
import sys
from datetime import datetime, timezone

import psycopg2
import psycopg2.extras

DB_DSN = os.environ.get("RALPH_DB_DSN", "dbname=ralph user=ralph password=ralph host=localhost")
ORPHAN_GRACE_SECONDS = int(os.environ.get("RECONCILE_ORPHAN_GRACE_SECONDS", "300"))
MATCH_WINDOW_SECONDS = int(os.environ.get("RECONCILE_MATCH_WINDOW_SECONDS", "60"))
ORPHAN_ALERT_THRESHOLD = int(os.environ.get("RECONCILE_ORPHAN_ALERT_THRESHOLD", "5"))

logging.basicConfig(
    level=os.environ.get("RECONCILER_LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger("nt-reconciler")


def base_symbol(instrument: str) -> str:
    return instrument.split(" ", 1)[0].strip()


# Micro/standard alias map — kept for reference only; NOT used for instr_like.
# The executor stores the actual traded instrument in live_orders/live_positions
# (e.g., "MES.v.0" for a contract_size=0.5 ES strategy), so instr_like must use
# base_symbol() directly (= "MES") not the standard alias (= "ES").
INSTRUMENT_ALIASES: dict[str, str] = {
    "MYM": "YM",
    "MES": "ES",
    "MNQ": "NQ",
    "M2K": "RTY",
    "MCL": "CL",
    "MGC": "GC",
    "M6A": "6A",
    "M6E": "6E",
}


def side_to_action(side: str) -> str:
    if side == "Long":
        return "Buy"
    if side == "Short":
        return "Sell"
    return ""


def is_known_sim_account(cur, account: str) -> bool:
    cur.execute(
        "SELECT 1 FROM sim_accounts "
        "WHERE LOWER(name) = LOWER(%s) OR LOWER(broker_account_name) = LOWER(%s) "
        "LIMIT 1",
        (account, account),
    )
    return bool(cur.fetchone())


# V4.1.18: quantity changed from exact-match (=) to allow partial fills (>=).
# NT sometimes splits a qty=2 order into two qty=1 tickets ms apart. The old
# exact-match excluded the order after the first partial was linked; the
# qty-sum exclusion keeps the order eligible until all quantity is accounted for.
ORDER_MATCH_SQL = """
SELECT o.id, o.created_at, o.quantity AS order_quantity
  FROM live_orders o
  JOIN live_strategies ls ON ls.id = o.live_strategy_id
  JOIN sim_accounts   sa ON sa.id = ls.sim_account_id
 WHERE (LOWER(sa.name) = LOWER(%(account)s) OR LOWER(sa.broker_account_name) = LOWER(%(account)s))
   AND o.contract_symbol LIKE %(instr_like)s
   AND o.action = %(action)s
   AND o.quantity >= %(quantity)s
   AND ABS(EXTRACT(EPOCH FROM (o.created_at - (%(nt_time)s AT TIME ZONE 'UTC')))) <= %(window)s
   AND o.id NOT IN (
       SELECT ne.matched_order_id
         FROM nt_executions ne
         JOIN live_orders lo ON lo.id = ne.matched_order_id
        WHERE ne.matched_order_id IS NOT NULL
        GROUP BY ne.matched_order_id, lo.quantity
       HAVING SUM(ne.quantity) >= lo.quantity
   )
 ORDER BY ABS(EXTRACT(EPOCH FROM (o.created_at - (%(nt_time)s AT TIME ZONE 'UTC')))) ASC
 LIMIT 1
"""

# V4.1.22: Unified remaining-capacity position match (fixes #106, #108, #110).
#
# Two regressions introduced in V4.1.19-V4.1.20 are corrected here:
#   #110 (instrument mismatch): normalize_instrument() mapped "MES"→"ES" for instr_like,
#     but live_orders/positions store the micro name ("MES.v.0"/"MES"), so LIKE 'ES%'
#     always failed. Fix: instr_like uses base_symbol() (= "MES"), not the standard alias.
#   #110 (Short-position remaining capacity): p.quantity is negative for Short positions.
#     The old `p.quantity - already_matched` gave a negative result that never satisfied
#     `>= fill_qty`. Fix: ABS(p.quantity) in both the filter and ORDER BY.
POSITION_MATCH_SQL = """
SELECT p.id, p.opened_at, p.closed_at,
       COALESCE(agg.matched_qty, 0) AS already_matched
  FROM live_positions p
  JOIN live_strategies ls ON ls.id = p.live_strategy_id
  JOIN sim_accounts   sa ON sa.id = ls.sim_account_id
  LEFT JOIN (
      SELECT matched_position_id, SUM(quantity) AS matched_qty
        FROM nt_executions
       WHERE matched_position_id IS NOT NULL
       GROUP BY matched_position_id
  ) agg ON agg.matched_position_id = p.id
 WHERE (LOWER(sa.name) = LOWER(%(account)s) OR LOWER(sa.broker_account_name) = LOWER(%(account)s))
   AND p.contract_symbol LIKE %(instr_like)s
   AND p.opened_at <= ((%(nt_time)s AT TIME ZONE 'UTC') + make_interval(secs => %(window)s))
   AND (
       p.closed_at IS NULL
       OR ABS(EXTRACT(EPOCH FROM (p.closed_at - (%(nt_time)s AT TIME ZONE 'UTC')))) <= %(window)s
   )
   AND (ABS(p.quantity) - COALESCE(agg.matched_qty, 0)) >= %(quantity)s
 ORDER BY
   ABS((ABS(p.quantity) - COALESCE(agg.matched_qty, 0)) - %(quantity)s) ASC,
   ABS(EXTRACT(EPOCH FROM (COALESCE(p.closed_at, p.opened_at) - (%(nt_time)s AT TIME ZONE 'UTC')))) ASC
 LIMIT 1
"""


def try_match_to_order(cur, exec_row):
    """Returns (order_id, order_quantity) tuple, or None if no match."""
    action = side_to_action(exec_row["side"])
    if not action:
        return None
    cur.execute(
        ORDER_MATCH_SQL,
        {
            "account": exec_row["account"],
            "instr_like": base_symbol(exec_row["instrument"]) + "%",
            "action": action,
            "quantity": exec_row["quantity"],
            "nt_time": exec_row["nt_time"],
            "window": MATCH_WINDOW_SECONDS,
        },
    )
    r = cur.fetchone()
    if r is None:
        return None
    return r["id"], r["order_quantity"]


def try_match_to_position(cur, exec_row):
    """Returns (position_id, match_type) or (None, None).

    match_type="exact"     — fill qty fills all remaining capacity (already_matched == 0 and
                             remaining == fill qty, or partially-matched position completed exactly)
    match_type="aggregate" — fill is part of a split exit; position had prior fills
    """
    cur.execute(
        POSITION_MATCH_SQL,
        {
            "account": exec_row["account"],
            "instr_like": base_symbol(exec_row["instrument"]) + "%",
            "nt_time": exec_row["nt_time"],
            "window": MATCH_WINDOW_SECONDS,
            "quantity": exec_row["quantity"],
        },
    )
    r = cur.fetchone()
    if r is None:
        return None, None
    match_type = "aggregate" if r["already_matched"] > 0 else "exact"
    return r["id"], match_type


def reconcile_once():
    stats = {
        "examined": 0,
        "matched_order": 0,
        "matched_position": 0,
        "mirror": 0,
        "orphan": 0,
        "still_pending": 0,
    }
    conn = psycopg2.connect(DB_DSN)
    conn.autocommit = False
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "SELECT id, execution_id, order_id, account, instrument, side, "
                "       price, quantity, nt_time, received_at "
                "  FROM nt_executions "
                " WHERE reconciled_at IS NULL "
                " ORDER BY nt_time ASC"
            )
            rows = cur.fetchall()
            now_utc = datetime.now(timezone.utc)

            for row in rows:
                stats["examined"] += 1

                # Mirror — account not in sim_accounts (e.g. firm-side fill)
                if not is_known_sim_account(cur, row["account"]):
                    cur.execute(
                        "UPDATE nt_executions SET reconciled_at = NOW() WHERE id = %s",
                        (row["id"],),
                    )
                    log.info(
                        "mirror_fill: id=%d account=%s instrument=%s side=%s qty=%d px=%s",
                        row["id"],
                        row["account"],
                        row["instrument"],
                        row["side"],
                        row["quantity"],
                        row["price"],
                    )
                    stats["mirror"] += 1
                    conn.commit()
                    continue

                # Try entry-fill match against live_orders
                order_match = try_match_to_order(cur, row)
                if order_match is not None:
                    order_id, order_quantity = order_match
                    is_partial = row["quantity"] < order_quantity
                    cur.execute(
                        "UPDATE nt_executions SET matched_order_id = %s, "
                        "reconciled_at = NOW() WHERE id = %s",
                        (order_id, row["id"]),
                    )
                    if is_partial:
                        log.info(
                            "partial_fill_match: exec_id=%d -> order_id=%d "
                            "exec_qty=%d order_qty=%d account=%s instrument=%s",
                            row["id"], order_id, row["quantity"], order_quantity,
                            row["account"], row["instrument"],
                        )
                    else:
                        log.info(
                            "matched_order: exec_id=%d -> order_id=%d account=%s instrument=%s",
                            row["id"], order_id, row["account"], row["instrument"],
                        )
                    stats["matched_order"] += 1
                    conn.commit()
                    continue

                # Try exit-fill match against live_positions
                position_id, match_type = try_match_to_position(cur, row)
                if position_id is not None:
                    cur.execute(
                        "UPDATE nt_executions SET matched_position_id = %s, "
                        "reconciled_at = NOW() WHERE id = %s",
                        (position_id, row["id"]),
                    )
                    log.info(
                        "matched_position: exec_id=%d -> position_id=%d match_type=%s account=%s instrument=%s",
                        row["id"],
                        position_id,
                        match_type,
                        row["account"],
                        row["instrument"],
                    )
                    stats["matched_position"] += 1
                    conn.commit()
                    continue

                # Past grace window with no match → orphan
                received_at = row["received_at"]
                if received_at.tzinfo is None:
                    received_at = received_at.replace(tzinfo=timezone.utc)
                age_seconds = (now_utc - received_at).total_seconds()
                if age_seconds >= ORPHAN_GRACE_SECONDS:
                    cur.execute(
                        "UPDATE nt_executions SET reconciled_at = NOW() WHERE id = %s",
                        (row["id"],),
                    )
                    log.warning(
                        "orphan_fill: id=%d account=%s instrument=%s side=%s qty=%d px=%s "
                        "age_s=%.0f — NT saw this fill but Ralph has no matching order/position",
                        row["id"],
                        row["account"],
                        row["instrument"],
                        row["side"],
                        row["quantity"],
                        row["price"],
                        age_seconds,
                    )
                    stats["orphan"] += 1
                    conn.commit()
                else:
                    stats["still_pending"] += 1

            log.info("reconciler_done: %s", stats)
    finally:
        conn.close()

    # V4.1.18: Alert when orphan count exceeds threshold — indicates systematic
    # fill-miss that warrants manual review via post_market_audit.
    # V4.1.19: Skip alert before 14:30 UTC (9:30 ET session open) — pre-market
    # test fills from PreMarketCheck arrive in nt_executions with no live_orders
    # match and are guaranteed orphans, but they are not real misses.
    _now_utc = datetime.now(timezone.utc)
    _pre_session = _now_utc.hour * 60 + _now_utc.minute < 14 * 60 + 30
    if stats["orphan"] > ORPHAN_ALERT_THRESHOLD and not _pre_session:
        _notify_orphan_alert(stats["orphan"])


def _notify_orphan_alert(orphan_count: int) -> None:
    """V4.1.18: Send Telegram alert when daily orphan count exceeds threshold.

    Reads TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID from env. Skips silently
    if either is missing. Uses urllib (no extra deps).
    """
    import json as _json
    import urllib.request

    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "")
    if not token or not chat_id:
        log.debug("orphan_alert_skipped: TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID not set")
        return

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    msg = (
        "⚠️ <b>Ralph Fill-Miss Alert</b>\n\n"
        f"Date: {today}\n"
        f"Orphaned NT executions: {orphan_count} (threshold: {ORPHAN_ALERT_THRESHOLD})\n"
        f"NT fills with no matching Ralph order/position — check post_market_audit.py for details.\n"
        f"Root cause is likely fast-SL race or partial-fill split."
    )
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = _json.dumps({"chat_id": chat_id, "text": msg, "parse_mode": "HTML"}).encode()
    try:
        req = urllib.request.Request(
            url, data=payload, headers={"Content-Type": "application/json"}, method="POST",
        )
        with urllib.request.urlopen(req, timeout=10):
            pass
        log.info("orphan_alert_sent: count=%d", orphan_count)
    except Exception as e:
        log.warning("orphan_alert_failed: %s", str(e))


if __name__ == "__main__":
    reconcile_once()
