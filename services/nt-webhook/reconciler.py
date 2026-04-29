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

logging.basicConfig(
    level=os.environ.get("RECONCILER_LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger("nt-reconciler")


def base_symbol(instrument: str) -> str:
    return instrument.split(" ", 1)[0].strip()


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


ORDER_MATCH_SQL = """
SELECT o.id, o.created_at
  FROM live_orders o
  JOIN live_strategies ls ON ls.id = o.live_strategy_id
  JOIN sim_accounts   sa ON sa.id = ls.sim_account_id
 WHERE (LOWER(sa.name) = LOWER(%(account)s) OR LOWER(sa.broker_account_name) = LOWER(%(account)s))
   AND o.contract_symbol LIKE %(instr_like)s
   AND o.action = %(action)s
   AND o.quantity = %(quantity)s
   AND ABS(EXTRACT(EPOCH FROM (o.created_at - (%(nt_time)s AT TIME ZONE 'UTC')))) <= %(window)s
   AND o.id NOT IN (
       SELECT matched_order_id FROM nt_executions WHERE matched_order_id IS NOT NULL
   )
 ORDER BY ABS(EXTRACT(EPOCH FROM (o.created_at - (%(nt_time)s AT TIME ZONE 'UTC')))) ASC
 LIMIT 1
"""

POSITION_MATCH_SQL = """
SELECT p.id, p.opened_at, p.closed_at
  FROM live_positions p
  JOIN live_strategies ls ON ls.id = p.live_strategy_id
  JOIN sim_accounts   sa ON sa.id = ls.sim_account_id
 WHERE (LOWER(sa.name) = LOWER(%(account)s) OR LOWER(sa.broker_account_name) = LOWER(%(account)s))
   AND p.contract_symbol LIKE %(instr_like)s
   AND p.opened_at <= ((%(nt_time)s AT TIME ZONE 'UTC') + make_interval(secs => %(window)s))
   AND (
       p.closed_at IS NULL
       OR ABS(EXTRACT(EPOCH FROM (p.closed_at - (%(nt_time)s AT TIME ZONE 'UTC')))) <= %(window)s
   )
   AND p.id NOT IN (
       SELECT matched_position_id FROM nt_executions WHERE matched_position_id IS NOT NULL
   )
 ORDER BY ABS(EXTRACT(EPOCH FROM (COALESCE(p.closed_at, p.opened_at) - (%(nt_time)s AT TIME ZONE 'UTC')))) ASC
 LIMIT 1
"""


def try_match_to_order(cur, exec_row):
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
    return r["id"]


def try_match_to_position(cur, exec_row):
    cur.execute(
        POSITION_MATCH_SQL,
        {
            "account": exec_row["account"],
            "instr_like": base_symbol(exec_row["instrument"]) + "%",
            "nt_time": exec_row["nt_time"],
            "window": MATCH_WINDOW_SECONDS,
        },
    )
    r = cur.fetchone()
    if r is None:
        return None
    return r["id"]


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
                order_id = try_match_to_order(cur, row)
                if order_id is not None:
                    cur.execute(
                        "UPDATE nt_executions SET matched_order_id = %s, "
                        "reconciled_at = NOW() WHERE id = %s",
                        (order_id, row["id"]),
                    )
                    log.info(
                        "matched_order: exec_id=%d -> order_id=%d account=%s instrument=%s",
                        row["id"],
                        order_id,
                        row["account"],
                        row["instrument"],
                    )
                    stats["matched_order"] += 1
                    conn.commit()
                    continue

                # Try exit-fill match against live_positions
                position_id = try_match_to_position(cur, row)
                if position_id is not None:
                    cur.execute(
                        "UPDATE nt_executions SET matched_position_id = %s, "
                        "reconciled_at = NOW() WHERE id = %s",
                        (position_id, row["id"]),
                    )
                    log.info(
                        "matched_position: exec_id=%d -> position_id=%d account=%s instrument=%s",
                        row["id"],
                        position_id,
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


if __name__ == "__main__":
    reconcile_once()
