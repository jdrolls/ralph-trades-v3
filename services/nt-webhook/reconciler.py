"""
nt-executions reconciler — matches unreconciled nt_executions rows to
Ralph live_orders (entry fills) or live_positions (exit/flatten fills).

Runs as a one-shot script; invoked periodically by a systemd timer.

Classification:
  matched_order      — execution matched a Ralph live_orders row (entry fill)
  matched_position   — execution matched an open/recently-closed live_positions
                       row (exit/flatten fill); includes order_id-direct matches
                       for bracket SL/TP exits (V4.1.23) and sibling-detected
                       partial fills (V4.1.26)
  mirror             — execution on an account NOT in sim_accounts (e.g. firm
                       mirrors APEX*/MFFU*/TDFYSL*); no Ralph-side action expected
  pre_session_test   — sim_account fill whose nt_time is before 14:30 UTC (09:30 ET
                       session open) with no Ralph match. NinjaTrader fires round-trip
                       connectivity test trades on all accounts before each session;
                       these are not Ralph misses. Excluded from orphan alert (V4.1.24).
                       Never applied when Ralph sent a source order on the same
                       account/root in the preceding 30 minutes (#2069): orphan.
  possibly_external  — sim_account fill whose NT order_id is non-NULL and does
                       NOT match any Ralph bracket position on this account.
                       Indicates a separate NT strategy trading alongside Ralph,
                       not a Ralph fill-miss. Excluded from orphan alert (V4.1.23).
  partial_fill       — exit fill that is a secondary partial of a bracket exit already
                       matched via a sibling fill (same account/instrument/side within
                       PARTIAL_FILL_WINDOW_SECONDS). Linked to the same position_id as
                       the sibling. Excluded from orphan alert (V4.1.26).
  orphan             — sim_account row that got no Ralph live_orders/positions
                       match after ORPHAN_GRACE_SECONDS. These are genuine misses.
"""
import importlib.util
import logging
import math
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import psycopg2
import psycopg2.extras

DB_DSN = os.environ.get("RALPH_DB_DSN", "dbname=ralph user=ralph password=ralph host=localhost")
ORPHAN_GRACE_SECONDS = int(os.environ.get("RECONCILE_ORPHAN_GRACE_SECONDS", "300"))
MATCH_WINDOW_SECONDS = int(os.environ.get("RECONCILE_MATCH_WINDOW_SECONDS", "60"))
ORPHAN_ALERT_THRESHOLD = int(os.environ.get("RECONCILE_ORPHAN_ALERT_THRESHOLD", "5"))
# V4.1.26: NT sometimes splits a bracket SL/TP exit into multiple partial fills that
# arrive milliseconds apart. Fills within this window with a matched sibling are linked
# to the same position rather than classified as orphans.
PARTIAL_FILL_WINDOW_SECONDS = int(os.environ.get("RECONCILE_PARTIAL_FILL_WINDOW_SECONDS", "2"))
# Issue #2097: a `Filled` nt_order_events row with no nt_executions row means the
# addon's /fills POST was lost (e.g. shed 503 by the webhook). The executor then
# sees broker_flat_without_native_exit forever and quarantines the seat.
FILL_GAP_GRACE_SECONDS = int(os.environ.get("RECONCILE_FILL_GAP_GRACE_SECONDS", "60"))
FILL_GAP_LOOKBACK_HOURS = int(os.environ.get("RECONCILE_FILL_GAP_LOOKBACK_HOURS", "48"))
# More gaps than this in one pass = the webhook (not one fill) is down: one
# CRITICAL summary instead of a page per order.
FILL_GAP_INDIVIDUAL_MAX = int(os.environ.get("RECONCILE_FILL_GAP_INDIVIDUAL_MAX", "10"))
# #2113: bounded native-rejection linker pass. Only accepted, not-yet-terminal
# source entries inside the lookback are examined, newest first (plus the #2069
# bounded historical lane for already-Uncertain unlinked rows, below).
NATIVE_REJECTION_LINK_BATCH_SIZE = min(
    1_000, max(1, int(os.environ.get("RECONCILE_NATIVE_REJECTION_LINK_BATCH_SIZE", "100")))
)
NATIVE_REJECTION_LINK_LOOKBACK_HOURS = min(
    24 * 30, max(1, int(os.environ.get("RECONCILE_NATIVE_REJECTION_LINK_LOOKBACK_HOURS", "72")))
)
# #2069: a source entry that finality already persisted as Uncertain before it
# could be linked (e.g. it predates the #2113 linker, or the linker was down)
# must not be stranded once it ages past the lookback. Such rows are revisited
# in a small, separately-bounded, per-minute-rotated lane under exactly the same
# identity guards; the lookback lane can never starve it and vice versa.
NATIVE_REJECTION_LINK_HISTORICAL_BATCH_SIZE = min(
    100, max(1, int(os.environ.get("RECONCILE_NATIVE_REJECTION_LINK_HISTORICAL_BATCH_SIZE", "10")))
)

logging.basicConfig(
    level=os.environ.get("RECONCILER_LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger("nt-reconciler")


def base_symbol(instrument: str) -> str:
    return instrument.split(" ", 1)[0].strip()


def _normalized_instrument(instrument: str) -> str:
    return " ".join(str(instrument or "").split()).upper()


def _normalized_action(action: str) -> str:
    return str(action or "").replace("_", "").replace(" ", "").strip().casefold()


def _normalized_account(account: str) -> str:
    """Normalize account values consistently with SQL BTRIM (ASCII spaces only)."""
    return str(account or "").strip(" ").casefold()


def _has_non_sql_account_whitespace(account: str) -> bool:
    """Reject tabs/newlines that PostgreSQL BTRIM does not normalize."""
    return any(char.isspace() and char != " " for char in str(account or ""))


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


def _utc_naive(value):
    """Normalize timestamp values for comparison to UTC-naive created_at."""
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


# Issue #2174: a position's linked fills include its ENTRY leg — stamped by
# link_entry_fill_positions() and, before that, by the nightly linker's
# `matched_position_backfill` rows. Exit capacity and exit-exclusive ownership
# must leave out ONLY the position's PROVEN ORIGINATING entry legs. Every other
# linked fill keeps counting and blocking exactly as on origin/main.
#
# _proven_entry_order_sql(p) is a scalar subquery: the ONE live_order that
# provably opened THAT trip of position p, else NULL. All must hold:
#   * every nt_executions row carrying matched_order_id = O is linked to P
#     (none unlinked, none on another position), with no NULL columns;
#   * those fills: quantity > 0, one side (the side that opens P's sign), one
#     account (= P.effective_account, which must be non-empty), one instrument
#     root (= P's root); SUM(qty) = |P.quantity|; MIN(nt_time) AT TIME ZONE
#     'UTC' = P.opened_at exactly; VWAP = P.avg_entry_price (float epsilon);
#   * O: same live_strategy_id as P, O.quantity = |P.quantity|, O.action opens
#     P's sign, O.effective_account = that account, O's contract root = P's;
#   * exactly ONE order qualifies for P (two qualifying orders exempt neither).
# Only a fill linked to p whose matched_order_id equals that order is exempt.
# It is evaluated per position (correlated), so a reader only pays for the
# positions it already selected. All three exit readers (capacity, competitor
# ownership, partial-exit sibling) use this one expression, so they agree.
def _root_sql(expr: str) -> str:
    return f"split_part(split_part(UPPER(BTRIM({expr})), '.', 1), ' ', 1)"


def _proven_entry_order_sql(p: str) -> str:
    """Scalar SQL: id of position ``p``'s proven originating live_order, else NULL."""
    return f"""(
        SELECT CASE WHEN COUNT(*) = 1 THEN MIN(pe_c.id) END
          FROM (
            SELECT pe_o.id
              FROM (
                -- Candidates come only from orders already linked to p (scanned
                -- first; OFFSET 0 keeps the planner from flattening this fence).
                SELECT DISTINCT x.matched_order_id AS id
                  FROM nt_executions x
                 WHERE x.matched_position_id = {p}.id
                   AND x.matched_order_id IS NOT NULL
                OFFSET 0
              ) pe_k
              JOIN live_orders pe_o ON pe_o.id = pe_k.id
              CROSS JOIN LATERAL (
                SELECT COUNT(*) AS n_fills,
                       COUNT(*) FILTER (WHERE f.matched_position_id IS DISTINCT FROM {p}.id)
                           AS n_elsewhere,
                       COUNT(*) FILTER (
                           WHERE f.side IS NULL OR f.account IS NULL OR f.instrument IS NULL
                              OR f.quantity IS NULL OR f.price IS NULL OR f.nt_time IS NULL
                              OR f.quantity <= 0
                              OR LOWER(BTRIM(f.side)) <> CASE WHEN {p}.quantity > 0
                                                              THEN 'long' ELSE 'short' END
                              OR LOWER(BTRIM(f.account)) <> LOWER(BTRIM({p}.effective_account))
                              OR {_root_sql("f.instrument")} <> {_root_sql(f"{p}.contract_symbol")}
                       ) AS n_bad,
                       SUM(f.quantity) AS quantity,
                       SUM(f.price * f.quantity) AS notional,
                       MIN(f.nt_time) AS first_fill_at
                  FROM nt_executions f
                 WHERE f.matched_order_id = pe_o.id
              ) pe_f
             WHERE {p}.quantity <> 0
               AND NULLIF(BTRIM({p}.effective_account), '') IS NOT NULL
               AND pe_o.live_strategy_id = {p}.live_strategy_id
               AND pe_o.quantity = ABS({p}.quantity)
               AND LOWER(BTRIM(pe_o.action)) = CASE WHEN {p}.quantity > 0 THEN 'buy' ELSE 'sell' END
               AND LOWER(BTRIM(pe_o.effective_account)) = LOWER(BTRIM({p}.effective_account))
               AND {_root_sql("pe_o.contract_symbol")} = {_root_sql(f"{p}.contract_symbol")}
               AND pe_f.n_fills > 0
               AND pe_f.n_elsewhere = 0
               AND pe_f.n_bad = 0
               AND pe_f.quantity = ABS({p}.quantity)
               AND (pe_f.first_fill_at AT TIME ZONE 'UTC') = {p}.opened_at
               AND ABS(pe_f.notional / pe_f.quantity - {p}.avg_entry_price)
                   <= 1e-8 + 1e-9 * ABS({p}.avg_entry_price)
          ) pe_c
    )"""


def _not_proven_entry_sql(ne: str, proven_order: str) -> str:
    """SQL boolean: ``ne`` is NOT the proven entry leg (NULLs keep counting)."""
    return f"COALESCE({ne}.matched_order_id = {proven_order}, FALSE) = FALSE"


# Exit capacity for position alias ``p``: every linked fill except its proven
# originating entry leg (origin/main counted every linked fill).
def _exit_leg_matched_qty_join_sql(p: str) -> str:
    return f"""LEFT JOIN LATERAL (
        SELECT SUM(ne.quantity) AS matched_qty
          FROM nt_executions ne
          CROSS JOIN LATERAL (SELECT {_proven_entry_order_sql(p)} AS order_id) pe_cap
         WHERE ne.matched_position_id = {p}.id
           AND {_not_proven_entry_sql("ne", "pe_cap.order_id")}
    ) agg ON TRUE"""


def _native_filled_events(cur, account, native_order_id):
    """Return every normalized Filled/Fill lifecycle event for an account/id."""
    cur.execute("""
        SELECT order_id, account, instrument, order_action, order_state,
               quantity, nt_time
          FROM nt_order_events
         WHERE LOWER(BTRIM(account)) = LOWER(BTRIM(%(account)s))
           AND order_id = %(native_order_id)s
           AND LOWER(BTRIM(order_state)) IN ('filled', 'fill')
         ORDER BY nt_time ASC, id ASC
    """, {"account": account, "native_order_id": native_order_id})
    return cur.fetchall()


def _native_entry_lifecycle_is_unique(cur, exec_row, params, order):
    """Require one exact Filled/Fill event across the native ID's full history."""
    events = _native_filled_events(
        cur, exec_row["account"], params["native_order_id"],
    )
    if len(events) != 1:
        return False
    event = events[0]
    try:
        event_quantity = int(event["quantity"])
        order_quantity = int(order["order_quantity"])
        event_time = _utc_naive(event["nt_time"])
        order_time = _utc_naive(order["created_at"])
    except (TypeError, ValueError, OverflowError):
        return False
    event_account = str(event["account"] or "").strip().casefold()
    event_instrument = _normalized_instrument(event["instrument"])
    expected_instrument = _normalized_instrument(exec_row["instrument"])
    allowed_actions = {
        _normalized_action(params["action"]),
        _normalized_action(params["short_action"]),
    }
    return bool(
        event_time is not None
        and order_time is not None
        and abs((event_time - order_time).total_seconds()) <= 120
        and str(event["order_id"] or "").strip() == params["native_order_id"]
        and event_account == str(exec_row["account"] or "").strip().casefold()
        and event_instrument == expected_instrument
        and base_symbol(event_instrument) == str(params["root"]).strip().upper()
        and str(event["order_state"] or "").strip().casefold() in ("filled", "fill")
        and _normalized_action(event["order_action"]) in allowed_actions
        and event["quantity"] == event_quantity
        and event_quantity == order_quantity
    )


def _native_exit_cluster_fits_position(cur, exec_row, position):
    """Validate a saved bracket ID against its complete NT fill/event cluster."""
    native_order_id = str(exec_row.get("order_id") or "").strip()
    if not native_order_id or native_order_id == "0":
        return False
    cur.execute(NATIVE_ORDER_CLUSTER_SQL, {
        "native_order_id": native_order_id,
        "account": exec_row["account"],
    })
    cluster = cur.fetchall()
    if not cluster:
        return False

    expected_account = str(exec_row["account"] or "").strip().casefold()
    expected_instrument = str(exec_row["instrument"] or "").strip().upper()
    expected_root = base_symbol(exec_row["instrument"] or "").upper()
    position_symbol = str(position["contract_symbol"] or "").replace(".v.0", "")
    position_root = base_symbol(position_symbol).upper()
    try:
        position_quantity = int(position["quantity"])
        if position["quantity"] != position_quantity:
            return False
        expected_side = "Short" if position_quantity > 0 else "Long"
        position_capacity = abs(position_quantity)
        cluster_quantity = sum(int(row["linked_quantity"]) for row in cluster)
        already_matched = int(position["already_matched"] or 0)
        if position["already_matched"] != already_matched:
            return False
        already_in_cluster = sum(
            int(row["linked_quantity"])
            for row in cluster
            if row["matched_position_id"] == position["id"]
        )
        event_times = [_utc_naive(row["nt_time"]) for row in cluster]
        event_times = [value for value in event_times if value is not None]
        position_opened = _utc_naive(position["opened_at"])
        position_closed = _utc_naive(position["closed_at"])
    except (TypeError, ValueError, OverflowError):
        return False
    if (
        position_quantity == 0
        or position_root != expected_root
        or str(position["effective_account"] or "").strip().casefold() != expected_account
        or str(exec_row["side"] or "").strip().casefold() != expected_side.casefold()
        or cluster_quantity <= 0
        or not event_times
        or not position_opened
        or position_opened > min(event_times) + timedelta(seconds=120)
        or (
            position_closed is not None
            and abs((position_closed - max(event_times)).total_seconds()) > 120
        )
        or already_matched - already_in_cluster + cluster_quantity > position_capacity
    ):
        return False

    linked_position_ids = {
        row["matched_position_id"] for row in cluster
        if row["matched_position_id"] is not None
    }
    if linked_position_ids - {position["id"]}:
        return False
    for row in cluster:
        row_time = _utc_naive(row["nt_time"])
        try:
            row_quantity = int(row["linked_quantity"])
            price = float(row["price"])
        except (TypeError, ValueError, OverflowError):
            return False
        if (
            str(row["account"] or "").strip().casefold() != expected_account
            or str(row["instrument"] or "").strip().upper() != expected_instrument
            or base_symbol(row["instrument"] or "").upper() != expected_root
            or str(row["side"] or "").strip().casefold() != expected_side.casefold()
            or row["matched_order_id"] is not None
            or row["linked_quantity"] != row_quantity
            or not math.isfinite(price)
            or price <= 0
            or row_quantity <= 0
            or row_time is None
        ):
            return False

    # Preserve the aliases accepted by the ordinary saved-bracket matcher.
    # The narrower prior-exit competitor exemption separately requires the
    # exact closing verb for the prior position's signed direction.
    actions = {"sell", "sellshort"} if position_quantity > 0 else {"buy", "buytocover"}
    events = _native_filled_events(cur, exec_row["account"], native_order_id)
    if len(events) != 1:
        return False
    event = events[0]
    try:
        event_quantity = int(event["quantity"])
        event_time = _utc_naive(event["nt_time"])
    except (TypeError, ValueError, OverflowError):
        return False
    return bool(
        str(event["order_id"] or "").strip() == native_order_id
        and str(event["account"] or "").strip().casefold() == expected_account
        and str(event["instrument"] or "").strip().upper() == expected_instrument
        and base_symbol(event["instrument"] or "").upper() == expected_root
        and str(event["order_state"] or "").strip().casefold() in ("filled", "fill")
        and str(event["order_action"] or "").strip().casefold() in actions
        and event["quantity"] == event_quantity
        and event_quantity == cluster_quantity
        and event_time is not None
        and all(abs((event_time - fill_time).total_seconds()) <= 120 for fill_time in event_times)
    )


def _is_proven_closed_position_exit_competitor(
    cur, current_exec_row, current_order, competing_event,
):
    """Return true only for a fully linked prior exit that predates this entry.

    A same-window Filled event can be the exit of the immediately previous
    position, especially when an exit and a reverse entry share side/action.
    It is safe to remove that event from the *competing-source* set only when
    the whole native-order cluster is already linked to one closed position and
    the ordinary strict exit validator proves its account, contract, lifecycle,
    quantity, side, and timing. An unlinked, partial, mixed, foreign-account,
    or still-open cluster remains ambiguous.

    This function does not find source candidates or widen their time window;
    the caller still requires the existing unique ORDER_MATCH_SQL candidate and
    full entry-cluster/lifecycle validation.
    """
    raw_native_order_id = str(competing_event.get("order_id") or "")
    native_order_id = raw_native_order_id.strip()
    raw_account = str(current_exec_row.get("account") or "")
    account = raw_account.strip(" ")
    if (
        not native_order_id
        or native_order_id == "0"
        or raw_native_order_id != native_order_id
        or any(char.isspace() for char in raw_native_order_id)
        or not account
        or _has_non_sql_account_whitespace(raw_account)
    ):
        return False

    raw_current_native_order_id = str(current_exec_row.get("order_id") or "")
    current_native_order_id = raw_current_native_order_id.strip()
    if (
        not current_native_order_id
        or current_native_order_id == "0"
        or raw_current_native_order_id != current_native_order_id
        or any(char.isspace() for char in raw_current_native_order_id)
    ):
        return False
    cur.execute(NATIVE_ORDER_CLUSTER_SQL, {
        "native_order_id": current_native_order_id,
        "account": account,
    })
    current_cluster = cur.fetchall()
    if not current_cluster:
        return False
    current_entry_times = []
    expected_account = _normalized_account(account)
    expected_instrument = _normalized_instrument(current_exec_row.get("instrument"))
    expected_side = str(current_exec_row.get("side") or "").strip().casefold()
    try:
        for row in current_cluster:
            quantity = int(row["linked_quantity"])
            price = float(row["price"])
            row_time = _utc_naive(row["nt_time"])
            if (
                row["linked_quantity"] != quantity
                or quantity <= 0
                or not math.isfinite(price)
                or price <= 0
                or row_time is None
                or _has_non_sql_account_whitespace(row["account"])
                or _normalized_account(row["account"]) != expected_account
                or _normalized_instrument(row["instrument"]) != expected_instrument
                or str(row["side"] or "").strip().casefold() != expected_side
            ):
                return False
            current_entry_times.append(row_time)
    except (TypeError, ValueError, OverflowError):
        return False
    earliest_current_entry_at = min(current_entry_times)

    # NT order IDs are only unique within their account. Refuse to use an ID as
    # prior-position proof if this same ID appears under a different account.
    cur.execute(
        "SELECT account FROM nt_executions WHERE order_id = %(native_order_id)s",
        {"native_order_id": native_order_id},
    )
    if any(
        _has_non_sql_account_whitespace(row["account"])
        or _normalized_account(row["account"]) != _normalized_account(account)
        for row in cur.fetchall()
    ):
        return False
    cur.execute(
        "SELECT account FROM nt_order_events WHERE order_id = %(native_order_id)s",
        {"native_order_id": native_order_id},
    )
    if any(
        _has_non_sql_account_whitespace(row["account"])
        or _normalized_account(row["account"]) != _normalized_account(account)
        for row in cur.fetchall()
    ):
        return False

    params = {"native_order_id": native_order_id, "account": account}
    cur.execute(NATIVE_ORDER_CLUSTER_SQL, params)
    cluster = cur.fetchall()
    if not cluster:
        return False

    position_ids = {row["matched_position_id"] for row in cluster}
    if (
        len(position_ids) != 1
        or None in position_ids
        or any(row["matched_order_id"] is not None for row in cluster)
    ):
        return False
    position_id = next(iter(position_ids))
    native_exit_ids = {row["execution_row_id"] for row in cluster}

    try:
        cluster_quantity = 0
        cluster_times = []
        for row in cluster:
            quantity = int(row["linked_quantity"])
            price = float(row["price"])
            row_time = _utc_naive(row["nt_time"])
            if (
                row["linked_quantity"] != quantity
                or quantity <= 0
                or not math.isfinite(price)
                or price <= 0
                or row_time is None
                or _has_non_sql_account_whitespace(row["account"])
                or _normalized_account(row["account"]) != _normalized_account(account)
            ):
                return False
            cluster_quantity += quantity
            cluster_times.append(row_time)
    except (TypeError, ValueError, OverflowError):
        return False

    cur.execute("""
        SELECT p.id, p.quantity, p.contract_symbol, p.effective_account,
               p.opened_at, p.closed_at,
               COALESCE(agg.matched_qty, 0) AS already_matched
          FROM live_positions p
          """ + _exit_leg_matched_qty_join_sql("p") + """
         WHERE p.id = %(position_id)s
    """, {"position_id": position_id})
    position = cur.fetchone()
    if position is None:
        return False
    if (
        _has_non_sql_account_whitespace(position["effective_account"])
        or _normalized_account(position["effective_account"]) != _normalized_account(account)
    ):
        return False

    # Aggregate capacity alone is not proof of exclusive ownership: a zero or
    # negative linked sibling can cancel valid quantities in SUM(quantity).
    # Require every execution assigned to this position to be a valid member
    # of this exact native exit cluster. Only the position's PROVEN entry leg
    # (#2174, _proven_entry_order_sql) is exempt — the same expression the
    # exit-capacity aggregate above uses; any other linked row still blocks.
    cur.execute("""
        SELECT ne.id, ne.order_id, ne.account, ne.instrument, ne.side, ne.price,
               ne.quantity, ne.nt_time, ne.matched_order_id
          FROM live_positions lp
          CROSS JOIN LATERAL (SELECT """ + _proven_entry_order_sql("lp") + """ AS order_id) pe_own
          JOIN nt_executions ne ON ne.matched_position_id = lp.id
         WHERE lp.id = %(position_id)s
           AND """ + _not_proven_entry_sql("ne", "pe_own.order_id") + """
         ORDER BY ne.nt_time ASC NULLS LAST, ne.id ASC
    """, {"position_id": position_id})
    linked_executions = cur.fetchall()
    if not linked_executions or {
        row["id"] for row in linked_executions
    } != native_exit_ids:
        return False
    for row in linked_executions:
        try:
            quantity = int(row["quantity"])
            price = float(row["price"])
            row_time = _utc_naive(row["nt_time"])
        except (TypeError, ValueError, OverflowError):
            return False
        if (
            row["quantity"] != quantity
            or quantity <= 0
            or not math.isfinite(price)
            or price <= 0
            or row_time is None
            or str(row["order_id"] or "").strip() != native_order_id
            or _has_non_sql_account_whitespace(row["account"])
            or _normalized_account(row["account"]) != _normalized_account(account)
            or _normalized_instrument(row["instrument"])
                != _normalized_instrument(cluster[0]["instrument"])
            or str(row["side"] or "").strip().casefold()
                != str(cluster[0]["side"] or "").strip().casefold()
            or row["matched_order_id"] is not None
        ):
            return False

    position_contract = _normalized_instrument(
        str(position["contract_symbol"] or "").replace(".v.0", "")
    )
    cluster_contract = _normalized_instrument(cluster[0]["instrument"])
    # Some legacy live_positions rows persist only the root (for example QM),
    # while full-contract rows can prove the expiry too. When the stored
    # position includes an expiry, it must agree exactly with this native exit.
    if not position_contract or (
        len(position_contract.split()) > 1 and position_contract != cluster_contract
    ):
        return False

    try:
        position_quantity = int(position["quantity"])
        position_opened = _utc_naive(position["opened_at"])
        closed_at = _utc_naive(position["closed_at"])
        source_created_at = _utc_naive(current_order["created_at"])
    except (TypeError, ValueError, OverflowError):
        return False
    if (
        position_quantity == 0
        or position["quantity"] != position_quantity
        or position_opened is None
        or closed_at is None
        or source_created_at is None
        or position_opened >= closed_at
        or position_opened >= earliest_current_entry_at
        # One native exit cluster must close the complete old position. This
        # also rejects an otherwise-valid partial exit followed by another
        # linked cluster.
        or cluster_quantity != abs(position_quantity)
        # The entire prior exit (including ledger closure) must be complete
        # before the earliest execution in a split current native entry. The
        # selected row can be a later piece; checking it alone could hide an
        # overlapping earlier entry piece.
        or closed_at < max(cluster_times)
        or closed_at >= source_created_at
        or max(cluster_times) >= earliest_current_entry_at
        or closed_at >= earliest_current_entry_at
    ):
        return False

    # This is an exemption from source-order ambiguity, so the native event
    # must prove a close rather than merely carry an order-side alias. Keep
    # the stricter action rule local to this new exemption: ordinary bracket
    # matching retains its historical accepted aliases above.
    prior_events = _native_filled_events(cur, account, native_order_id)
    if (
        len(prior_events) != 1
        or _normalized_action(prior_events[0]["order_action"])
            != ("sell" if position_quantity > 0 else "buytocover")
    ):
        return False

    prior_exec_row = dict(cluster[0])
    prior_exec_row["order_id"] = native_order_id
    return _native_exit_cluster_fits_position(cur, prior_exec_row, position)


def _native_cluster_fits_order(cur, exec_row, params, order):
    """Prove every observed row for this account/native ID fits one source order."""
    cur.execute(NATIVE_ORDER_CLUSTER_SQL, params)
    cluster = cur.fetchall()
    if not cluster:
        return False
    linked_ids = {
        row["matched_order_id"] for row in cluster
        if row["matched_order_id"] is not None
    }
    if linked_ids - {order["id"]}:
        return False
    try:
        order_quantity = int(order["order_quantity"])
        if order_quantity <= 0:
            return False
        total_quantity = 0
        order_time = _utc_naive(order["created_at"])
        expected_account = str(exec_row["account"] or "").strip().casefold()
        pinned_account = str(order.get("effective_account") or "").strip().casefold()
        expected_instrument = _normalized_instrument(exec_row["instrument"])
        expected_side = exec_row["side"]
        if not expected_account or not pinned_account or pinned_account != expected_account:
            return False
        for row in cluster:
            quantity = int(row["linked_quantity"])
            fill_time = _utc_naive(row["nt_time"])
            if (
                quantity <= 0
                or row["matched_position_id"] is not None
                or fill_time is None
                or order_time is None
                or str(row["account"] or "").strip().casefold() != expected_account
                or _normalized_instrument(row["instrument"]) != expected_instrument
                or row["side"] != expected_side
                or abs((order_time - fill_time).total_seconds()) > 120
            ):
                return False
            total_quantity += quantity
        if total_quantity > order_quantity:
            return False
    except (TypeError, ValueError, OverflowError):
        return False

    return _native_entry_lifecycle_is_unique(cur, exec_row, params, order)


def is_known_sim_account(cur, account: str) -> bool:
    cur.execute(
        "SELECT 1 FROM sim_accounts "
        "WHERE LOWER(name) = LOWER(%s) OR LOWER(broker_account_name) = LOWER(%s) "
        "LIMIT 1",
        (account, account),
    )
    return bool(cur.fetchone())


# Entry fills are assigned only when there is one eligible Ralph order. The
# prior nearest-time LIMIT 1 silently attributed same-side overlapping trips.
# Split executions can follow an earlier partial only by the same native NT
# order ID. Read the complete account-scoped cluster: a time slice can hide a
# reused ID or late partial and make an incomplete cluster look unique.
NATIVE_ORDER_CLUSTER_SQL = """
SELECT ne.id AS execution_row_id, ne.quantity AS linked_quantity,
       ne.matched_order_id, ne.matched_position_id, ne.account, ne.instrument,
       ne.side, ne.price, ne.nt_time
  FROM nt_executions ne
 WHERE ne.order_id = %(native_order_id)s
   AND LOWER(BTRIM(ne.account)) = LOWER(BTRIM(%(account)s))
 ORDER BY ne.nt_time ASC NULLS LAST, ne.id ASC
"""

NATIVE_ORDER_SIBLING_MATCH_SQL = """
SELECT ne.quantity AS linked_quantity, ne.account, ne.instrument, ne.side,
       ne.nt_time, lo.id, lo.quantity AS order_quantity, lo.live_strategy_id,
       lo.effective_account, sa.name AS sim_account_name,
       sa.broker_account_name AS sim_broker_account_name,
       lo.contract_symbol, lo.action, lo.created_at
  FROM nt_executions ne
  LEFT JOIN live_orders lo ON lo.id = ne.matched_order_id
  LEFT JOIN live_strategies ls ON ls.id = lo.live_strategy_id
  LEFT JOIN sim_accounts sa ON sa.id = ls.sim_account_id
 WHERE ne.order_id = %(native_order_id)s
   AND LOWER(BTRIM(ne.account)) = LOWER(BTRIM(%(account)s))
   AND ne.matched_order_id IS NOT NULL
 ORDER BY ne.nt_time ASC NULLS LAST, ne.id ASC
"""

ORDER_MATCH_SQL = """
SELECT o.id, o.created_at, o.quantity AS order_quantity, o.effective_account
  FROM live_orders o
  JOIN live_strategies ls ON ls.id = o.live_strategy_id
  JOIN sim_accounts   sa ON sa.id = ls.sim_account_id
 WHERE NULLIF(BTRIM(o.effective_account), '') IS NOT NULL
   AND LOWER(BTRIM(o.effective_account)) = LOWER(BTRIM(%(account)s))
   AND UPPER(split_part(split_part(BTRIM(o.contract_symbol), '.', 1), ' ', 1)) = UPPER(%(root)s)
   AND o.action = %(action)s
   AND LOWER(o.status) NOT IN ('rejected', 'failed', 'discarded', 'cancelled', 'canceled')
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
   AND NOT EXISTS (
       SELECT 1
         FROM nt_executions ne
        WHERE ne.matched_order_id = o.id
        GROUP BY ne.matched_order_id
       HAVING SUM(ne.quantity) + %(quantity)s > o.quantity
   )
 ORDER BY ABS(EXTRACT(EPOCH FROM (o.created_at - (%(nt_time)s AT TIME ZONE 'UTC')))) ASC
"""

POTENTIAL_EXIT_POSITION_SQL = """
SELECT p.id
 FROM live_positions p
 WHERE LOWER(BTRIM(COALESCE(p.effective_account, ''))) IN
       (LOWER(BTRIM(%(account)s)), '')
   AND UPPER(split_part(split_part(BTRIM(p.contract_symbol), '.', 1), ' ', 1)) = UPPER(%(root)s)
   AND ((UPPER(BTRIM(%(side)s)) = 'SHORT' AND p.quantity > 0)
        OR (UPPER(BTRIM(%(side)s)) = 'LONG' AND p.quantity < 0))
   AND p.opened_at <= ((%(nt_time)s AT TIME ZONE 'UTC') + make_interval(secs => %(window)s))
   AND (p.closed_at IS NULL
        OR p.closed_at >= (%(nt_time)s AT TIME ZONE 'UTC'))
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
  """ + _exit_leg_matched_qty_join_sql("p") + """
 WHERE (
       (NULLIF(BTRIM(p.effective_account), '') IS NOT NULL
        AND LOWER(BTRIM(p.effective_account)) = LOWER(%(account)s))
       OR
       (NULLIF(BTRIM(p.effective_account), '') IS NULL
        AND (LOWER(sa.name) = LOWER(%(account)s)
             OR LOWER(sa.broker_account_name) = LOWER(%(account)s)))
   )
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

# V4.1.23: Direct position match by bracket order ID (fixes #127).
#
# CrossTrade bracket orders place native NT SL/TP orders whose IDs are saved to
# live_positions.stop_order_id / take_profit_order_id by _try_save_bracket_order_ids.
# When NT fires a bracket exit, the fill's order_id matches the saved stop/tp ID.
# This query bypasses the 60s time window — order_id is a definitive match when present.
POSITION_ORDER_ID_MATCH_SQL = """
SELECT p.id, p.quantity, p.contract_symbol, p.effective_account, p.opened_at, p.closed_at,
       COALESCE(agg.matched_qty, 0) AS already_matched
  FROM live_positions p
  """ + _exit_leg_matched_qty_join_sql("p") + """
 WHERE p.stop_order_id = %(order_id)s OR p.take_profit_order_id = %(order_id)s
 ORDER BY p.id
"""

# V4.1.26: Sibling-fill detection — finds already-matched exit fills for the same
# account/instrument/side whose nt_time is within PARTIAL_FILL_WINDOW_SECONDS of this
# fill's nt_time. When NT splits a bracket exit into multiple partial fills, the first
# partial is matched normally and each subsequent one is linked to the same position.
#
# LIMIT 2 (not 1) so the caller can detect ambiguity: if two siblings with DIFFERENT
# matched_position_ids are found, two separate positions exited simultaneously and we
# cannot safely infer which one this fill belongs to — bail rather than guess.
# ORDER BY closest nt_time first for deterministic results.
PARTIAL_FILL_SIBLING_SQL = """
SELECT ne.matched_position_id, ne.id AS sibling_id, ne.nt_time AS sibling_nt_time
  FROM nt_executions ne
  JOIN live_positions sib_p ON sib_p.id = ne.matched_position_id
 WHERE ne.matched_position_id IS NOT NULL
   AND LOWER(ne.account) = LOWER(%(account)s)
   AND ne.instrument LIKE %(instr_like)s
   AND ne.side = %(side)s
   AND ABS(EXTRACT(EPOCH FROM (ne.nt_time - %(nt_time)s::timestamptz))) <= %(window)s
   -- #2174: a position's PROVEN originating entry leg is not a bracket-exit
   -- sibling and must not pull a same-side execution onto that position.
   AND """ + _not_proven_entry_sql("ne", _proven_entry_order_sql("sib_p")) + """
 ORDER BY ABS(EXTRACT(EPOCH FROM (ne.nt_time - %(nt_time)s::timestamptz))) ASC
 LIMIT 2
"""


def try_match_to_order(cur, exec_row):
    """Return a unique source order, or None when attribution is ambiguous.

    A partial execution may re-use an already-linked source only through the
    same native NT order ID within the broker timestamp window. Otherwise all
    eligible source rows are considered and the fill is left unmatched unless
    exactly one exists.
    """
    action = side_to_action(exec_row["side"])
    native_order_id = str(exec_row.get("order_id") or "").strip()
    if exec_row.get("matched_position_id") is not None:
        return ("ambiguous", None)
    if not action:
        return None
    if native_order_id == "0":
        # Ralph's producer uses zero when no native NT order ID is available.
        # It is never an identity, even if malformed lifecycle data contains 0.
        return ("ambiguous", None)
    if native_order_id:
        # A native ID already saved as a bracket ID is exit evidence. Keep it
        # out of source-order attribution even when a same-side reverse order
        # is the only live_orders row inside the entry window.
        cur.execute(POSITION_ORDER_ID_MATCH_SQL, {
            "account": exec_row["account"], "order_id": native_order_id,
        })
        if cur.fetchall():
            return ("ambiguous", None)
        cur.execute(POTENTIAL_EXIT_POSITION_SQL, {
            "account": exec_row["account"],
            "root": base_symbol(exec_row["instrument"]),
            "side": exec_row["side"],
            "nt_time": exec_row["nt_time"],
            "window": 120,
        })
        if cur.fetchone() is not None:
            # A recently open or closed opposite-signed ledger position can
            # explain a liquidation even when its bracket ID was not saved.
            return ("ambiguous", None)
    params = {
        "native_order_id": native_order_id,
        "account": exec_row["account"],
        "root": base_symbol(exec_row["instrument"]),
        "instrument": exec_row["instrument"],
        "action": action,
        "short_action": "Buy" if action == "Buy" else "SellShort",
        "side": exec_row["side"],
        "quantity": exec_row["quantity"],
        "nt_time": exec_row["nt_time"],
        "window": MATCH_WINDOW_SECONDS,
    }
    siblings = []
    if native_order_id:
        cur.execute(NATIVE_ORDER_SIBLING_MATCH_SQL, params)
        siblings = cur.fetchall()
    if siblings:
        linked_order_ids = {row["id"] for row in siblings}
        if len(linked_order_ids) != 1:
            return ("ambiguous", None)
        linked_order_id = next(iter(linked_order_ids))
        first = siblings[0]
        for sibling in siblings:
            order_account = str(sibling["effective_account"] or "").strip().casefold()
            if (
                str(sibling["account"] or "").strip().casefold()
                    != str(exec_row["account"]).strip().casefold()
                or base_symbol(_normalized_instrument(sibling["instrument"]))
                    != base_symbol(_normalized_instrument(exec_row["instrument"]))
                or _normalized_instrument(sibling["instrument"])
                    != _normalized_instrument(exec_row["instrument"])
                or sibling["side"] != exec_row["side"]
                or sibling["action"] != action
                or base_symbol(_normalized_instrument(
                    str(sibling["contract_symbol"] or "").replace(".v.0", "")
                )) != base_symbol(_normalized_instrument(exec_row["instrument"]))
                or not order_account
                or order_account != str(exec_row["account"]).strip().casefold()
                or sibling["order_quantity"] != first["order_quantity"]
                or sibling["created_at"] != first["created_at"]
            ):
                return ("ambiguous", None)
        if not _native_cluster_fits_order(
            cur, exec_row, params,
            {"id": linked_order_id, **first},
        ):
            return ("ambiguous", None)
        return linked_order_id, first["order_quantity"]

    cur.execute(
        ORDER_MATCH_SQL,
        params,
    )
    candidates = cur.fetchall()
    if not candidates:
        # A native execution ID is affirmative evidence of an order fill, but
        # it has no safe source-order owner. Keep it out of the fuzzy position
        # matcher; that matcher may still accept a saved bracket order ID.
        return ("ambiguous", None) if native_order_id else None
    if not native_order_id:
        return ("ambiguous", None)
    if len(candidates) != 1:
        return ("ambiguous", None)
    candidate = candidates[0]
    if not _native_cluster_fits_order(cur, exec_row, params, candidate):
        return ("ambiguous", None)
    cur.execute("""
            SELECT DISTINCT order_id, quantity
          FROM nt_order_events
         WHERE LOWER(BTRIM(account)) = LOWER(BTRIM(%(account)s))
           AND UPPER(regexp_replace(BTRIM(instrument), '[[:space:]]+', ' ', 'g')) =
               UPPER(regexp_replace(BTRIM(%(instrument)s), '[[:space:]]+', ' ', 'g'))
           AND UPPER(split_part(regexp_replace(BTRIM(instrument), '[[:space:]]+', ' ', 'g'), ' ', 1)) = UPPER(%(root)s)
           AND LOWER(REPLACE(REPLACE(BTRIM(order_action), '_', ''), ' ', ''))
               IN (%(normalized_action)s, %(normalized_short_action)s)
           AND LOWER(BTRIM(order_state)) IN ('filled', 'fill')
           AND quantity = %(order_quantity)s
           AND order_id <> %(native_order_id)s
           AND nt_time BETWEEN
               (%(created_at)s AT TIME ZONE 'UTC') - INTERVAL '120 seconds'
               AND (%(created_at)s AT TIME ZONE 'UTC') + INTERVAL '120 seconds'
    """, {
        **params,
        "normalized_action": _normalized_action(params["action"]),
        "normalized_short_action": _normalized_action(params["short_action"]),
        "order_quantity": candidate["order_quantity"],
        "created_at": candidate["created_at"],
    })
    competing_events = cur.fetchall()
    for competing in competing_events:
        if _is_proven_closed_position_exit_competitor(
            cur, exec_row, candidate, competing,
        ):
            # This Filled event is already accounted for by one fully validated
            # prior position close. It is not a competing Ralph entry candidate.
            continue
        # A prior trip can have a legitimate Filled event in the same skew
        # window. A complete, verified position exit was handled above; here,
        # ignore only a native cluster durably and completely linked to one
        # valid, completed Ralph source order. An unlinked or mixed cluster
        # remains ambiguous despite the unique timestamp candidate.
        cur.execute("""
            SELECT ne.matched_order_id, ne.quantity, ne.nt_time,
                   ne.account, ne.instrument, ne.side,
                   lo.quantity AS order_quantity, lo.contract_symbol,
                   lo.action, lo.created_at, lo.status, lo.effective_account,
                   sa.name AS sim_account_name,
                   sa.broker_account_name AS sim_broker_account_name
              FROM nt_executions ne
              LEFT JOIN live_orders lo ON lo.id = ne.matched_order_id
              LEFT JOIN live_strategies ls ON ls.id = lo.live_strategy_id
              LEFT JOIN sim_accounts sa ON sa.id = ls.sim_account_id
             WHERE ne.order_id = %(competing_order_id)s
               AND LOWER(BTRIM(ne.account)) = LOWER(BTRIM(%(account)s))
             ORDER BY ne.nt_time ASC, ne.id ASC
        """, {**params, "competing_order_id": competing["order_id"]})
        old_cluster = cur.fetchall()
        linked_ids = {row["matched_order_id"] for row in old_cluster}
        if (
            len(linked_ids) != 1
            or None in linked_ids
            or not old_cluster
            or any(row["matched_order_id"] is None for row in old_cluster)
        ):
            return ("ambiguous", None)
        old = old_cluster[0]
        old_order = {
            "id": old["matched_order_id"],
            "created_at": old["created_at"],
            "order_quantity": old["order_quantity"],
            "effective_account": old["effective_account"],
        }
        if not _native_cluster_fits_order(
            cur,
            {**exec_row, "order_id": str(competing["order_id"])},
            {**params, "native_order_id": str(competing["order_id"])},
            old_order,
        ):
            return ("ambiguous", None)
        try:
            old_qty = int(old["order_quantity"])
            cluster_qty = sum(int(row["quantity"]) for row in old_cluster)
            exact_complete_prior = (
                old_qty > 0
                and cluster_qty == old_qty
                and int(competing["quantity"]) == old_qty
                and all(
                    int(row["order_quantity"]) == old_qty
                    and row["action"] == action
                    and str(row["status"] or "").strip().casefold() == "filled"
                    and str(row["account"] or "").strip().casefold()
                        == str(exec_row["account"]).strip().casefold()
                    and str(row["effective_account"] or "").strip().casefold()
                        == str(exec_row["account"]).strip().casefold()
                    and base_symbol(_normalized_instrument(row["instrument"]))
                        == base_symbol(_normalized_instrument(exec_row["instrument"]))
                    and _normalized_instrument(row["instrument"])
                        == _normalized_instrument(exec_row["instrument"])
                    and base_symbol(_normalized_instrument(
                        str(row["contract_symbol"] or "").replace(".v.0", "")
                    )) == base_symbol(_normalized_instrument(exec_row["instrument"]))
                    and row["action"] == action
                    and row["side"] == exec_row["side"]
                    and row["nt_time"] is not None
                    and abs(
                        (_utc_naive(row["created_at"])
                         - _utc_naive(row["nt_time"])).total_seconds()
                    ) <= 120
                    for row in old_cluster
                )
            )
        except (TypeError, ValueError):
            exact_complete_prior = False
        if not exact_complete_prior:
            return ("ambiguous", None)
    return candidate["id"], candidate["order_quantity"]


def try_match_to_position(cur, exec_row, *, allow_time_window=True):
    """Returns (position_id, match_type) or (None, None).

    V4.1.23: Tries order_id direct match first (bracket SL/TP exits). Falls
    back to time-window match when order_id is absent or unrecognized.

    match_type="order_id"   — direct match via stop_order_id/take_profit_order_id
    match_type="exact"      — time-window match; fill qty fills all remaining capacity
    match_type="aggregate"  — time-window match; fill is part of a split exit
    """
    nt_order_id = exec_row.get("order_id")
    if nt_order_id:
        # V4.1.25 (issue #141): live_positions.{stop,take_profit}_order_id is now TEXT
        # to hold CrossTrade UUID strings. Cast to str so the WHERE clause type-matches
        # and Postgres does not raise "operator does not exist: text = integer".
        cur.execute(
            POSITION_ORDER_ID_MATCH_SQL,
            {"account": exec_row["account"], "order_id": str(nt_order_id)},
        )
        direct_positions = cur.fetchall()
        if direct_positions:
            if len(direct_positions) != 1:
                return None, "ambiguous_order_id"
            r = direct_positions[0]
            if _native_exit_cluster_fits_position(cur, exec_row, r):
                return r["id"], "order_id"
            # A recognized bracket ID with conflicting lifecycle or fill
            # evidence must not fall through to a nearby unrelated position.
            return None, "ambiguous_order_id"

    if not allow_time_window:
        return None, None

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


def is_possibly_external_fill(cur, exec_row) -> bool:
    """V4.1.23: Returns True when the fill is likely from a non-Ralph NT strategy.

    Heuristic: the NT order_id is present AND does not appear in any Ralph
    live_positions.stop_order_id or take_profit_order_id on this account.
    A fill from Ralph's own bracket order would always have a matching saved ID
    (if _try_save_bracket_order_ids succeeded). A fill from an external NT strategy
    will have an unrecognized order_id.

    Returns False (conservative — treat as orphan) when order_id is NULL or 0,
    since we have no way to distinguish the source without an order_id.
    """
    nt_order_id = exec_row.get("order_id")
    if not nt_order_id:
        return False
    # V4.1.25 (issue #141): TEXT column requires str-typed parameter — see try_match_to_position.
    cur.execute(
        POSITION_ORDER_ID_MATCH_SQL,
        {"account": exec_row["account"], "order_id": str(nt_order_id)},
    )
    return cur.fetchone() is None


# #2069: a source order Ralph itself dispatched on this exact seat/root shortly
# before an unmatched fill. Production 2026-09-25: strategy 321 trades RTY at
# 12:00-12:30 UTC; its unbooked short (live_orders 23834) was flattened by the
# executor's reconcile path at 12:24 UTC and that exit fill (47377) was
# labelled a pre-session connectivity test purely by time of day.
RECENT_SOURCE_ORDER_ON_SEAT_SQL = """
SELECT 1
  FROM live_orders lo
 WHERE LOWER(BTRIM(COALESCE(lo.effective_account, ''))) = LOWER(BTRIM(%(account)s))
   AND UPPER(split_part(split_part(BTRIM(lo.contract_symbol), '.', 1), ' ', 1)) = %(root)s
   AND (lo.created_at AT TIME ZONE 'UTC')
       BETWEEN %(nt_time)s - make_interval(secs => %(lookback_seconds)s) AND %(nt_time)s
 LIMIT 1
"""
PRE_SESSION_SOURCE_LOOKBACK_SECONDS = 30 * 60


def has_recent_source_order_on_seat(cur, exec_row) -> bool:
    """Return whether Ralph dispatched a source order on this seat/root recently."""
    nt_time = exec_row["nt_time"]
    if nt_time.tzinfo is None:
        nt_time = nt_time.replace(tzinfo=timezone.utc)
    cur.execute(RECENT_SOURCE_ORDER_ON_SEAT_SQL, {
        "account": exec_row["account"],
        "root": base_symbol(exec_row["instrument"]),
        "nt_time": nt_time,
        "lookback_seconds": PRE_SESSION_SOURCE_LOOKBACK_SECONDS,
    })
    return cur.fetchone() is not None


def classify_unmatched_fill(cur, exec_row) -> str:
    """Label a sim-account fill that matched no Ralph order/position.

    ``pre_session_test`` (V4.1.24) is a time-of-day heuristic for NinjaTrader's
    connectivity round trips. #2069: it never applies when Ralph itself sent a
    source order on the same account/root within the preceding 30 minutes; such
    a fill is Ralph-seat activity that failed to link and is a genuine
    ``orphan`` (the orphan *alert* stays suppressed before 14:30 UTC).
    """
    nt_time = exec_row["nt_time"]
    if nt_time.tzinfo is None:
        nt_time = nt_time.replace(tzinfo=timezone.utc)
    fill_mins_utc = nt_time.hour * 60 + nt_time.minute
    if fill_mins_utc < 14 * 60 + 30:
        if has_recent_source_order_on_seat(cur, exec_row):
            return "orphan"
        return "pre_session_test"
    if is_possibly_external_fill(cur, exec_row):
        return "possibly_external"
    return "orphan"


def try_match_as_partial_fill(cur, exec_row):
    """V4.1.26: Detect secondary partial fills of a bracket exit already matched.

    When NT splits a bracket SL/TP exit into multiple partial fills, the first
    partial is matched to the position via try_match_to_position. Subsequent partials
    may fail the normal match (capacity consumed, or closed_at window elapsed) and
    would otherwise become permanent orphans.

    This function looks for sibling nt_executions — same account, instrument, and side
    within PARTIAL_FILL_WINDOW_SECONDS — that are already linked to a position.

    Ambiguity guard: if siblings point to two DIFFERENT positions, two independent exits
    occurred within the window and we cannot safely pick one. Returns (None, None).

    Returns (position_id, sibling_id) or (None, None).
    """
    cur.execute(
        PARTIAL_FILL_SIBLING_SQL,
        {
            "account": exec_row["account"],
            "instr_like": base_symbol(exec_row["instrument"]) + "%",
            "side": exec_row["side"],
            "nt_time": exec_row["nt_time"],
            "window": PARTIAL_FILL_WINDOW_SECONDS,
        },
    )
    rows = cur.fetchmany(2)
    if not rows:
        return None, None
    # Ambiguous: two siblings with different position IDs → refuse to guess
    if len(rows) == 2 and rows[0]["matched_position_id"] != rows[1]["matched_position_id"]:
        return None, None
    r = rows[0]
    return r["matched_position_id"], r["sibling_id"]


def reconcile_once():
    stats = {
        "examined": 0,
        "matched_order": 0,
        "matched_position": 0,
        "mirror": 0,
        "pre_session_test": 0,
        "possibly_external": 0,
        "partial_fill": 0,
        "orphan": 0,
        "still_pending": 0,
        "ambiguous_entry": 0,
        "ambiguous_bracket_exit": 0,
    }
    conn = psycopg2.connect(DB_DSN)
    conn.autocommit = False
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "SELECT id, execution_id, order_id, account, instrument, side, "
                "       price, quantity, nt_time, received_at, matched_order_id, "
                "       matched_position_id "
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
                        "UPDATE nt_executions SET reconciled_at = NOW(), "
                        "classification = 'mirror' WHERE id = %s",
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
                if order_match == ("ambiguous", None):
                    # Keep the exact bracket-order-ID exit path available, but
                    # do not let a fuzzy time-window position match consume a
                    # fill whose entry source is ambiguous.
                    position_id, match_type = try_match_to_position(
                        cur, row, allow_time_window=False,
                    )
                    if position_id is not None:
                        cur.execute(
                            "UPDATE nt_executions SET matched_position_id = %s, "
                            "reconciled_at = NOW(), classification = 'matched_position' "
                            "WHERE id = %s",
                            (position_id, row["id"]),
                        )
                        log.info(
                            "matched_position: exec_id=%d -> position_id=%d match_type=%s account=%s instrument=%s",
                            row["id"], position_id, match_type,
                            row["account"], row["instrument"],
                        )
                        stats["matched_position"] += 1
                        log.warning(
                            "ambiguous_entry_exit_resolved: exec_id=%d position_id=%d "
                            "match_type=%s — entry source remains ambiguous; exact exit link persisted",
                            row["id"], position_id, match_type,
                        )
                    else:
                        stats["ambiguous_entry"] += 1
                        stats["still_pending"] += 1
                        log.warning(
                            "ambiguous_entry_fill: exec_id=%d account=%s instrument=%s native_order_id=%s — leaving unreconciled",
                            row["id"], row["account"], row["instrument"], row["order_id"],
                        )
                    conn.commit()
                    continue
                if order_match is not None:
                    order_id, order_quantity = order_match
                    is_partial = row["quantity"] < order_quantity
                    # v5.2.3 / issue #320: copy the entry_timing_mode snapshot
                    # from the matched live_orders row onto this nt_executions
                    # row, so the A/B report can GROUP BY the per-fill column
                    # without joining back through live_strategies (which is
                    # mutable). Sub-query reads live_orders in the same
                    # transaction; matched_order_id is set to the same value
                    # so the read is guaranteed consistent.
                    cur.execute(
                        "UPDATE nt_executions SET matched_order_id = %s, "
                        "reconciled_at = NOW(), classification = 'matched_order', "
                        "entry_timing_mode = ("
                        "  SELECT entry_timing_mode FROM live_orders WHERE id = %s"
                        ") "
                        "WHERE id = %s",
                        (order_id, order_id, row["id"]),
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

                # Try exit-fill match against live_positions (order_id-direct first,
                # then time-window fallback — see try_match_to_position docstring)
                position_id, match_type = try_match_to_position(cur, row)
                if match_type == "ambiguous_order_id":
                    stats["ambiguous_bracket_exit"] += 1
                    stats["still_pending"] += 1
                    log.warning(
                        "ambiguous_bracket_exit: exec_id=%d account=%s instrument=%s native_order_id=%s — saved bracket identity conflicts with full native fill/lifecycle proof; leaving unreconciled",
                        row["id"], row["account"], row["instrument"], row["order_id"],
                    )
                    conn.commit()
                    continue
                if position_id is not None:
                    cur.execute(
                        "UPDATE nt_executions SET matched_position_id = %s, "
                        "reconciled_at = NOW(), classification = 'matched_position' "
                        "WHERE id = %s",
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

                # V4.1.26: Partial-fill sibling detection — catches secondary NT fills
                # from a bracket exit that already has one partial matched normally.
                # Fires on every reconciler run so same-run siblings are caught
                # immediately without waiting for the grace period.
                partial_position_id, sibling_id = try_match_as_partial_fill(cur, row)
                if partial_position_id is not None:
                    cur.execute(
                        "UPDATE nt_executions SET matched_position_id = %s, "
                        "reconciled_at = NOW(), classification = 'partial_fill' "
                        "WHERE id = %s",
                        (partial_position_id, row["id"]),
                    )
                    log.info(
                        "partial_exit_fill: exec_id=%d -> position_id=%d sibling_id=%d "
                        "account=%s instrument=%s side=%s qty=%d px=%s — "
                        "sibling exit fill already matched; linked to same position",
                        row["id"],
                        partial_position_id,
                        sibling_id,
                        row["account"],
                        row["instrument"],
                        row["side"],
                        row["quantity"],
                        row["price"],
                    )
                    stats["partial_fill"] += 1
                    conn.commit()
                    continue

                # Past grace window with no match → classify
                received_at = row["received_at"]
                if received_at.tzinfo is None:
                    received_at = received_at.replace(tzinfo=timezone.utc)
                age_seconds = (now_utc - received_at).total_seconds()
                if age_seconds >= ORPHAN_GRACE_SECONDS:
                    # V4.1.27 (issue #125): Decide classification before the UPDATE
                    # so the label is persisted in the same write that sets
                    # reconciled_at. Audit queries read the column directly; the
                    # reconciler and audit can no longer drift.
                    #
                    # V4.1.24 logic preserved: pre_session_test takes priority over
                    # possibly_external (and both over orphan), keyed off the fill's
                    # nt_time so the classification is stable regardless of when the
                    # reconciler observes it.
                    nt_time = row["nt_time"]
                    if nt_time.tzinfo is None:
                        nt_time = nt_time.replace(tzinfo=timezone.utc)
                    classification = classify_unmatched_fill(cur, row)

                    cur.execute(
                        "UPDATE nt_executions SET reconciled_at = NOW(), "
                        "classification = %s WHERE id = %s",
                        (classification, row["id"]),
                    )

                    if classification == "pre_session_test":
                        log.info(
                            "pre_session_test_fill: id=%d account=%s instrument=%s "
                            "side=%s qty=%d px=%s nt_time=%s — "
                            "fill before 09:30 ET session open; NT connectivity test, not a Ralph miss",
                            row["id"],
                            row["account"],
                            row["instrument"],
                            row["side"],
                            row["quantity"],
                            row["price"],
                            nt_time.isoformat(),
                        )
                        stats["pre_session_test"] += 1
                    elif classification == "possibly_external":
                        log.info(
                            "possibly_external_fill: id=%d account=%s instrument=%s "
                            "side=%s qty=%d px=%s nt_order_id=%s age_s=%.0f — "
                            "NT order_id not in any Ralph bracket position; "
                            "likely a non-Ralph strategy on this account",
                            row["id"],
                            row["account"],
                            row["instrument"],
                            row["side"],
                            row["quantity"],
                            row["price"],
                            row["order_id"],
                            age_seconds,
                        )
                        stats["possibly_external"] += 1
                    else:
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
    # V4.1.23: Only count true orphans (not possibly_external) toward the threshold.
    # V4.1.24: pre_session_test fills are already excluded from orphan counter.
    # V4.1.26: partial_fill fills are already excluded from orphan counter.
    _now_utc = datetime.now(timezone.utc)
    _pre_session = _now_utc.hour * 60 + _now_utc.minute < 14 * 60 + 30
    if stats["orphan"] > ORPHAN_ALERT_THRESHOLD and not _pre_session:
        _notify_orphan_alert(
            stats["orphan"],
            stats["possibly_external"],
            stats["pre_session_test"],
            stats["partial_fill"],
        )


def _notify_orphan_alert(
    orphan_count: int,
    external_count: int = 0,
    pre_session_count: int = 0,
    partial_fill_count: int = 0,
) -> None:
    """Send the orphan-fill alert through the shared notification chokepoint."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "")
    if not token or not chat_id:
        log.debug("orphan_alert_skipped: TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID not set")
        return

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    external_note = f"\nPossibly-external fills (excluded): {external_count}" if external_count else ""
    pre_session_note = f"\nPre-session test fills (excluded): {pre_session_count}" if pre_session_count else ""
    partial_note = f"\nPartial-exit fills resolved: {partial_fill_count}" if partial_fill_count else ""
    msg = (
        "⚠️ <b>Ralph Fill-Miss Alert</b>\n\n"
        f"Date: {today}\n"
        f"Orphaned NT executions: {orphan_count} (threshold: {ORPHAN_ALERT_THRESHOLD})"
        f"{external_note}{pre_session_note}{partial_note}\n"
        f"NT fills with no matching Ralph order/position — check post_market_audit.py for details.\n"
        f"Root cause is likely fast-SL race or partial-fill split."
    )

    scripts_dir = os.path.abspath(
        os.path.join(os.path.dirname(__file__), "../../scripts")
    )
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    from notify import notify

    if notify(
        "nt_webhook_reconcile_mismatch",
        "-",
        "WARNING",
        msg,
        source="services/nt-webhook/reconciler.py",
        parse_mode="HTML",
        timeout=10,
    ):
        log.info(
            "orphan_alert_sent: count=%d external=%d partial=%d",
            orphan_count,
            external_count,
            partial_fill_count,
        )


# ---------------------------------------------------------------------------
# #2113: durable source-intent link for natively rejected entry orders.
#
# CrossTrade gives Ralph no NT-native order ID, so execution_intents.
# native_order_id was never written and #1660 finality could never terminalize a
# native rejection: the source order stayed Uncertain and its seat stayed
# quarantined forever. This linker writes that ID only for a native order that is
# provably the one NinjaTrader order created for one source entry.
#
# Identity follows the #1646 native contract (docs/CAMPAIGN_CAPACITY_PROBE.md,
# "Native contract and identity boundary"): CrossTrade's marker is not retained
# in NT, so identity = exclusive seat + exact contract + exactly ONE new native
# order whose first lifecycle event (Initialized/Submitted) lies inside the
# recorded HTTP dispatch interval [intent.created_at (written pre-dispatch),
# transport_accepted_at + 2s]. Any other native order first seen in that
# interval on the account makes the link ambiguous; an order with any event
# before intent.created_at predates dispatch and is never ours (a manual order
# at created_at-20s cannot be adopted). A symmetric time window is deliberately
# NOT used for admission.
#
# On top of that: same account, exact resolved contract, equal quantity,
# entry-compatible action, Market type, empty OCO, a Rejected lifecycle with no
# fill lifecycle and no nt_executions, no execution on the account/root around
# the interval, no other source order on the account/root, no open/overlapping
# ledger position, the account mapped to exactly one enabled strategy (the
# intent's), and the native order owned by exactly one dispatch interval. It
# never overwrites an existing native_order_id. A native order that filled is
# left entirely to the fill reconciler above.
# ---------------------------------------------------------------------------

_NATIVE_ENTRY_ACTIONS = {"Buy": {"buy"}, "Sell": {"sell", "sellshort"}}
_NATIVE_FILL_STATES = {"filled", "fill", "partfilled", "partfill", "partiallyfilled"}
_NATIVE_REJECT_STATES = {"rejected", "reject"}
_NATIVE_CREATION_STATES = {"initialized", "submitted"}
# #1646: native acceptance may trail the recorded HTTP acceptance by up to 2s.
DISPATCH_ACCEPTANCE_GRACE_SECONDS = 2

# #2134 shared seats. A seat shared by several strategies is linkable only when
# durable pre-dispatch reservations (execution_dispatch_reservations, written
# synchronously before every CrossTrade entry webhook; a failed write blocks the
# send) prove no co-tenant could own the candidate native order:
#
# (a) the intent has reservation(s) whose tuple matches it, all written before
#     the native order's first event;
# (b) dispatcher lease (Sol round 1, F1). Span = [first_seen - lookback -
#     CUTOVER_MARGIN, end]. All of the intent's reservations name ONE registered
#     dispatcher (execution_dispatchers, enforces_reservations) that started
#     before the span and whose append-only heartbeats cover the whole span with
#     no gap above DISPATCHER_MAX_GAP and a beat at/after the span end (current).
#     No OTHER registered dispatcher started, or heartbeated, within the span.
#     The executor refuses to reserve while unregistered or with a heartbeat
#     older than 90s, so every reserved dispatch lies inside a covered span.
#     Unreserved senders are detected by evidence: any live_orders ENTRY row on
#     the account + root created after the dispatcher started (within the 24h
#     horizon) that has no matching reservation refuses (a legacy/rollback
#     dispatcher whose async intent write was lost still writes live_orders);
# (c) no co-tenant activity on the account + root.
#     In-flight window [first_seen - lookback, end]: no other reservation (any
#     strategy; a dropped intent is still reserved), no other live_orders row of
#     ANY kind (entries, exits, flattens; to end + lookback), no nt_executions on
#     the root that is not matched to this strategy, no copy-path canary lease.
#     Exposure horizon [first_seen - POSITION_LOOKBACK, end]: no CO-TENANT
#     reservation, live_orders row, or live_positions row (enabled or disabled
#     strategy; open positions regardless of age) on the root, no execution
#     matched to a co-tenant's order/position on the root. A co-tenant that is
#     currently quarantined or recovery-suppressed refuses if ANY of its roots,
#     attributed over ALL history from live_orders, reservations (canonical and
#     resolved), execution_intents and live_positions, matches — or if it has
#     no attributable root at all (Sol round 1, F2: a crash after quarantine +
#     reservation + send but before live_orders leaves only the reservation).
#     Why this is enough for unreserved exit sends (closeposition, counter-market
#     recovery): an exit can only become the candidate if a co-tenant held a
#     broker position on this root during the window. The executor only flattens
#     from ledger state (positions) or an unresolved-entry quarantine, and every
#     co-tenant entry leaves a reservation and a live_orders row; with none of
#     those on the root for 24h and no quarantined co-tenant on the root, no
#     co-tenant has a reason to emit an order there. Older unmatched executions
#     are therefore NOT a blocker: on prod (2026-10-07/08) every one was the
#     intent's own strategy's exit, unmatched by the fill reconciler. Flatness is
#     never inferred from execution sums (truncated history lies);
# (d) every exclusive-path guard (shape, interval, reverse uniqueness, seat
#     executions/orders/positions) still holds unchanged.
# Root scoping is sound because the candidate's contract comes from NT itself and
# neither CrossTrade nor the production resolver changes a dispatch's root (YM
# and MYM are distinct). An unparseable co-tenant root counts as the same root.
#
# Documented residual (same exposure the exclusive-seat path already accepts): a
# legacy dispatcher that never registers AND loses both its execution_intents
# and live_orders rows, and manual NinjaTrader orders. Known non-executor
# senders: the copy-path canary and the #1100 capacity probe both hold a
# copy_path_canary_leases row (checked); contract preflight and the six-leg
# bracket canary trade only SimRalph-Test (refused outright below); the
# incident responder acts through the executor.
SHARED_SEAT_COTENANT_LOOKBACK_SECONDS = 900
SHARED_SEAT_CUTOVER_MARGIN_SECONDS = 60
SHARED_SEAT_POSITION_LOOKBACK_HOURS = 24
# Heartbeats are written every ~30s; a larger gap means the lease lapsed.
SHARED_SEAT_DISPATCHER_MAX_GAP_SECONDS = 120
# live_orders.created_at is written after the HTTP call returns; the matching
# reservation precedes it by the send duration (throttle + webhook timeout).
SHARED_SEAT_UNRESERVED_MATCH_SECONDS = 300
_NON_EXECUTOR_TEST_ACCOUNTS = {"simralph-test"}

NATIVE_REJECTION_LINK_INTENTS_SQL = """
WITH candidates AS (
SELECT ei.id::text AS intent_id, ei.live_order_id, ei.source_account,
       ei.canonical_contract, ei.requested_action, ei.requested_quantity,
       ei.created_at, ei.native_order_id, lo.live_strategy_id,
       acc.accepted_at,
       (ei.created_at >= %(now)s - make_interval(hours => %(lookback_hours)s)) AS in_lookback
  FROM execution_intents ei
  JOIN live_orders lo ON lo.id = ei.live_order_id
  JOIN LATERAL (
       SELECT COUNT(*) AS accepted_count, MAX(eta.transport_accepted_at) AS accepted_at
         FROM execution_transport_attempts eta
        WHERE eta.execution_intent_id = ei.id AND eta.transport_state = 'accepted'
  ) acc ON TRUE
 WHERE ei.finality_state IN ('pending', 'uncertain')
   AND lo.status IN ('Sent', 'Pending', 'Uncertain')
   AND lo.signal_reason LIKE CASE WHEN ei.requested_action = 'Buy'
                                  THEN 'entry_long%%' ELSE 'entry_short%%' END
   -- Exactly one accepted HTTP dispatch bounds the identity interval.
   AND acc.accepted_count = 1
   AND acc.accepted_at IS NOT NULL
   AND acc.accepted_at >= ei.created_at
   AND (
       ei.created_at >= %(now)s - make_interval(hours => %(lookback_hours)s)
       -- #2069 historical lane: only a source already persisted Uncertain on
       -- both sides and still unlinked. Never a Sent/Pending row past lookback.
       OR (ei.finality_state = 'uncertain' AND lo.status = 'Uncertain'
           AND NULLIF(BTRIM(ei.native_order_id), '') IS NULL)
   )
   -- Decide uniqueness only after the whole interval (+ margin) is observable.
   AND acc.accepted_at <= %(now)s - make_interval(secs => %(settle_seconds)s)
), recent AS (
    SELECT * FROM candidates WHERE in_lookback
     ORDER BY created_at DESC, intent_id DESC
     LIMIT %(limit)s
), historical AS (
    -- Stateless fair rotation (the reconciler runs about once a minute): a
    -- permanently refused old row cannot pin the bounded lane.
    SELECT * FROM candidates WHERE NOT in_lookback
     ORDER BY md5(intent_id || to_char(date_trunc('minute', %(now)s::timestamptz AT TIME ZONE 'UTC'),
                                     'YYYYMMDDHH24MI')), intent_id
     LIMIT %(historical_limit)s
)
SELECT intent_id, live_order_id, source_account, canonical_contract, requested_action,
       requested_quantity, created_at, native_order_id, live_strategy_id, accepted_at
  FROM (
      SELECT *, 0 AS lane FROM recent
      UNION ALL
      SELECT *, 1 AS lane FROM historical
  ) AS selected
 ORDER BY lane ASC,
          CASE WHEN lane = 0 THEN created_at END DESC,
          intent_id ASC
"""

# Every native order with any lifecycle event on the exact account inside the
# window, with its complete lifecycle (a later Filled event must be visible, and
# events before the window under the same ID make that ID non-linkable).
NATIVE_REJECTION_CANDIDATE_EVENTS_SQL = """
SELECT e.order_id, e.account, e.instrument, e.order_type, e.order_action,
       e.order_state, e.oco_id, e.quantity, e.nt_time
  FROM nt_order_events e
 WHERE e.account = %(account)s
   AND e.order_id IN (
       SELECT w.order_id FROM nt_order_events w
        WHERE w.account = %(account)s
          AND w.nt_time BETWEEN %(start)s AND %(end)s
   )
 ORDER BY e.order_id, e.nt_time, e.id
"""

# Reverse uniqueness: every source intent on the account whose dispatch interval
# could contain the native order's first event (in any state, any shape). An
# intent with no accepted attempt yet is treated as open-ended (fail closed).
NATIVE_REJECTION_INTENT_COMPETITORS_SQL = """
SELECT ei.id::text AS intent_id
  FROM execution_intents ei
  LEFT JOIN LATERAL (
       SELECT MAX(eta.transport_accepted_at) AS accepted_at
         FROM execution_transport_attempts eta
        WHERE eta.execution_intent_id = ei.id AND eta.transport_state = 'accepted'
  ) acc ON TRUE
  JOIN live_orders lo ON lo.id = ei.live_order_id
 WHERE LOWER(BTRIM(ei.source_account)) = LOWER(BTRIM(%(account)s))
   AND ei.created_at <= %(first_seen)s
   AND (
       -- Accepted dispatch: its interval end is known, so a bounded lookback
       -- is exact.
       (acc.accepted_at IS NOT NULL
        AND ei.created_at >= %(first_seen)s - make_interval(hours => 1)
        AND acc.accepted_at + make_interval(secs => %(grace_seconds)s) >= %(first_seen)s)
       OR
       -- Open-ended dispatch (no accepted attempt recorded: timed out,
       -- unknown, or never persisted) whose outcome is not terminal: it may
       -- have created a native order at any later time. Included regardless
       -- of age; the 7-day bound only keeps the scan index-friendly.
       (acc.accepted_at IS NULL
        AND ei.created_at >= %(first_seen)s - make_interval(days => 7)
        -- Only PROVEN native finality excludes it. live_orders.status
        -- Rejected/Failed is not proof of non-dispatch: a lost webhook
        -- response (send_webhook -> CrossTradeAPIError) is mapped to Rejected.
        AND ei.finality_state NOT IN ('filled', 'rejected'))
   )
"""

NATIVE_REJECTION_SEAT_GUARD_SQL = """
SELECT
  (SELECT COUNT(*) FROM nt_executions ne
    WHERE ne.order_id = %(native_order_id)s
      AND LOWER(BTRIM(ne.account)) = LOWER(BTRIM(%(account)s))) AS native_executions,
  (SELECT COUNT(*) FROM nt_executions ne
    WHERE LOWER(BTRIM(ne.account)) = LOWER(BTRIM(%(account)s))
      AND UPPER(split_part(BTRIM(ne.instrument), ' ', 1)) = %(root)s
      AND ne.nt_time BETWEEN %(start)s AND %(end)s) AS window_executions,
  (SELECT COUNT(*) FROM live_orders lo
    WHERE lo.id <> %(live_order_id)s
      AND LOWER(BTRIM(COALESCE(lo.effective_account, ''))) = LOWER(BTRIM(%(account)s))
      AND UPPER(split_part(split_part(BTRIM(lo.contract_symbol), '.', 1), ' ', 1)) = %(root)s
      AND (lo.created_at AT TIME ZONE 'UTC') BETWEEN %(start)s AND %(end)s) AS other_source_orders,
  (SELECT COUNT(*) FROM live_positions p
     JOIN live_strategies ls ON ls.id = p.live_strategy_id
     JOIN sim_accounts sa ON sa.id = ls.sim_account_id
    WHERE (p.live_strategy_id = %(strategy_id)s
           OR LOWER(BTRIM(COALESCE(p.effective_account, ''))) = LOWER(BTRIM(%(account)s))
           OR (NULLIF(BTRIM(p.effective_account), '') IS NULL
               AND (LOWER(sa.name) = LOWER(BTRIM(%(account)s))
                    OR LOWER(sa.broker_account_name) = LOWER(BTRIM(%(account)s)))))
      AND (p.stop_order_id = %(native_order_id)s
           OR p.take_profit_order_id = %(native_order_id)s
           OR (UPPER(split_part(split_part(BTRIM(p.contract_symbol), '.', 1), ' ', 1)) = %(root)s
               AND (p.opened_at AT TIME ZONE 'UTC') <= %(end)s
               AND (p.closed_at IS NULL OR (p.closed_at AT TIME ZONE 'UTC') >= %(start)s)))
  ) AS seat_positions,
  (SELECT COUNT(*) FROM execution_intents other
    WHERE other.native_order_id = %(native_order_id)s
      AND other.id <> %(intent_id)s::uuid) AS other_owners,
  -- Seat exclusivity (#1646): the broker account must map to exactly one
  -- enabled strategy, and it must be this intent's. Same account resolution
  -- as engine/scripts/repair_flat_native_positions.py.
  (SELECT COUNT(*) FROM live_strategies ls
     JOIN sim_accounts sa ON sa.id = ls.sim_account_id
    WHERE ls.is_enabled
      AND ls.id <> %(strategy_id)s
      AND LOWER(BTRIM(COALESCE(NULLIF(BTRIM(sa.broker_account_name), ''), sa.name)))
          = LOWER(BTRIM(%(account)s))) AS other_seat_strategies,
  (SELECT COUNT(*) FROM live_strategies ls
     JOIN sim_accounts sa ON sa.id = ls.sim_account_id
    WHERE ls.id = %(strategy_id)s
      AND LOWER(BTRIM(COALESCE(NULLIF(BTRIM(sa.broker_account_name), ''), sa.name)))
          = LOWER(BTRIM(%(account)s))) AS own_seat_mapping
"""

NATIVE_REJECTION_OWN_RESERVATIONS_SQL = """
SELECT r.live_strategy_id, r.source_account, r.canonical_contract, r.resolved_contract,
       r.requested_action, r.requested_quantity, r.dispatcher_started_at, r.reserved_at,
       r.dispatcher_id::text AS dispatcher_id
  FROM execution_dispatch_reservations r
 WHERE r.execution_intent_id = %(intent_id)s::uuid
 ORDER BY r.reserved_at, r.id
"""

# Sol round 1, F1(a): dispatcher lease evidence.
NATIVE_REJECTION_DISPATCHER_SQL = """
SELECT d.started_at, d.enforces_reservations
  FROM execution_dispatchers d
 WHERE d.id = %(dispatcher_id)s::uuid
"""
NATIVE_REJECTION_DISPATCHER_BEATS_SQL = """
SELECT h.beat_at FROM execution_dispatcher_heartbeats h
 WHERE h.dispatcher_id = %(dispatcher_id)s::uuid
   AND h.beat_at BETWEEN %(span_start)s AND %(span_end)s
 ORDER BY h.beat_at
"""
NATIVE_REJECTION_OTHER_DISPATCHERS_SQL = """
SELECT COUNT(*) AS other_dispatchers FROM execution_dispatchers d
 WHERE d.id <> %(dispatcher_id)s::uuid
   AND d.started_at <= %(span_end)s
   AND (d.started_at >= %(span_start)s
        OR d.registered_at >= %(span_start)s
        OR d.heartbeat_at >= %(span_start)s
        OR EXISTS (SELECT 1 FROM execution_dispatcher_heartbeats h
                    WHERE h.dispatcher_id = d.id
                      AND h.beat_at BETWEEN %(span_start)s AND %(span_end)s))
"""

# #2134 (c): co-tenant activity on the account + root. Seat strategies include
# disabled rows; live_orders/positions are matched by strategy mapping OR by
# effective_account so neither attribution gap hides a row.
NATIVE_REJECTION_SHARED_SEAT_ACTIVITY_SQL = """
WITH seat AS (
    SELECT ls.id FROM live_strategies ls
      JOIN sim_accounts sa ON sa.id = ls.sim_account_id
     WHERE LOWER(BTRIM(COALESCE(NULLIF(BTRIM(sa.broker_account_name), ''), sa.name)))
           = LOWER(BTRIM(%(account)s))
)
SELECT
  (SELECT COUNT(*) FROM execution_dispatch_reservations r
    WHERE LOWER(BTRIM(r.source_account)) = LOWER(BTRIM(%(account)s))
      AND r.execution_intent_id IS DISTINCT FROM %(intent_id)s::uuid
      AND r.reserved_at BETWEEN %(lookback_start)s AND %(end)s
      AND (NULLIF(BTRIM(r.resolved_contract), '') IS NULL
           OR UPPER(split_part(BTRIM(r.resolved_contract), ' ', 1)) = %(root)s
           OR UPPER(split_part(split_part(BTRIM(r.canonical_contract), '.', 1), ' ', 1))
              IN (%(root)s, ''))) AS cotenant_reservations,
  (SELECT COUNT(*) FROM execution_dispatch_reservations r
    WHERE LOWER(BTRIM(r.source_account)) = LOWER(BTRIM(%(account)s))
      AND r.live_strategy_id <> %(strategy_id)s
      AND r.reserved_at BETWEEN %(position_start)s AND %(end)s
      AND (NULLIF(BTRIM(r.resolved_contract), '') IS NULL
           OR UPPER(split_part(BTRIM(r.resolved_contract), ' ', 1)) = %(root)s
           OR UPPER(split_part(split_part(BTRIM(r.canonical_contract), '.', 1), ' ', 1))
              IN (%(root)s, ''))) AS cotenant_reservations_horizon,
  (SELECT COUNT(*) FROM live_orders lo
    WHERE lo.id <> %(live_order_id)s
      AND (lo.live_strategy_id IN (SELECT id FROM seat)
           OR LOWER(BTRIM(COALESCE(lo.effective_account, ''))) = LOWER(BTRIM(%(account)s)))
      AND UPPER(split_part(split_part(BTRIM(lo.contract_symbol), '.', 1), ' ', 1)) IN (%(root)s, '')
      AND (lo.created_at AT TIME ZONE 'UTC') BETWEEN %(lookback_start)s AND %(lookahead_end)s
  ) AS cotenant_orders,
  (SELECT COUNT(*) FROM live_orders lo
    WHERE lo.live_strategy_id <> %(strategy_id)s
      AND (lo.live_strategy_id IN (SELECT id FROM seat)
           OR LOWER(BTRIM(COALESCE(lo.effective_account, ''))) = LOWER(BTRIM(%(account)s)))
      AND UPPER(split_part(split_part(BTRIM(lo.contract_symbol), '.', 1), ' ', 1)) IN (%(root)s, '')
      AND (lo.created_at AT TIME ZONE 'UTC') BETWEEN %(position_start)s AND %(lookahead_end)s
  ) AS cotenant_orders_horizon,
  (SELECT COUNT(*) FROM live_strategies cq
    CROSS JOIN LATERAL (
        SELECT COUNT(*) AS attributed, COALESCE(BOOL_OR(qr.root IN (%(root)s, '')), FALSE) AS hit
          FROM (
              SELECT UPPER(split_part(split_part(BTRIM(qo.contract_symbol), '.', 1), ' ', 1)) AS root
                FROM live_orders qo WHERE qo.live_strategy_id = cq.id
              UNION ALL
              SELECT UPPER(split_part(split_part(BTRIM(qr.canonical_contract), '.', 1), ' ', 1))
                FROM execution_dispatch_reservations qr WHERE qr.live_strategy_id = cq.id
              UNION ALL
              SELECT UPPER(split_part(BTRIM(qr.resolved_contract), ' ', 1))
                FROM execution_dispatch_reservations qr
               WHERE qr.live_strategy_id = cq.id AND qr.resolved_contract IS NOT NULL
              UNION ALL
              SELECT UPPER(split_part(split_part(BTRIM(qi.canonical_contract), '.', 1), ' ', 1))
                FROM execution_intents qi JOIN live_orders ql ON ql.id = qi.live_order_id
               WHERE ql.live_strategy_id = cq.id
              UNION ALL
              SELECT UPPER(split_part(split_part(BTRIM(qp.contract_symbol), '.', 1), ' ', 1))
                FROM live_positions qp WHERE qp.live_strategy_id = cq.id
          ) qr
    ) roots
    WHERE cq.id IN (SELECT id FROM seat)
      AND cq.id <> %(strategy_id)s
      AND (cq.orphan_quarantined_at IS NOT NULL OR cq.orphan_recovery_suppressed)
      -- No attributable root is unknown exposure: same root (fail closed).
      AND (roots.attributed = 0 OR roots.hit)
  ) AS cotenant_quarantined,
  -- Sol round 1, F1(b): an entry live_orders row after the dispatcher started
  -- with no matching reservation is evidence of an unreserved sender.
  (SELECT COUNT(*) FROM live_orders lo
    WHERE (lo.live_strategy_id IN (SELECT id FROM seat)
           OR LOWER(BTRIM(COALESCE(lo.effective_account, ''))) = LOWER(BTRIM(%(account)s)))
      AND lo.signal_reason LIKE 'entry%%'
      AND UPPER(split_part(split_part(BTRIM(lo.contract_symbol), '.', 1), ' ', 1)) IN (%(root)s, '')
      AND (lo.created_at AT TIME ZONE 'UTC')
          BETWEEN GREATEST(%(position_start)s, %(cutover)s) AND %(lookahead_end)s
      AND NOT EXISTS (
          SELECT 1 FROM execution_dispatch_reservations ur
           WHERE ur.live_strategy_id = lo.live_strategy_id
             AND (ur.execution_intent_id IN (SELECT ui.id FROM execution_intents ui
                                              WHERE ui.live_order_id = lo.id)
                  OR (ur.requested_action = lo.action
                      AND ur.reserved_at BETWEEN
                          (lo.created_at AT TIME ZONE 'UTC') - make_interval(secs => %(unreserved_match_seconds)s)
                          AND (lo.created_at AT TIME ZONE 'UTC') + interval '5 seconds'))
      )
  ) AS unreserved_entries,
  (SELECT COUNT(*) FROM live_positions p
    WHERE p.live_strategy_id <> %(strategy_id)s
      AND (p.live_strategy_id IN (SELECT id FROM seat)
           OR LOWER(BTRIM(COALESCE(p.effective_account, ''))) = LOWER(BTRIM(%(account)s)))
      AND UPPER(split_part(split_part(BTRIM(p.contract_symbol), '.', 1), ' ', 1)) IN (%(root)s, '')
      AND (p.opened_at AT TIME ZONE 'UTC') <= %(end)s
      AND (p.closed_at IS NULL OR (p.closed_at AT TIME ZONE 'UTC') >= %(position_start)s)
  ) AS cotenant_positions,
  (SELECT COUNT(*) FROM nt_executions ne
    WHERE LOWER(BTRIM(ne.account)) = LOWER(BTRIM(%(account)s))
      AND UPPER(split_part(BTRIM(ne.instrument), ' ', 1)) = %(root)s
      AND ne.nt_time BETWEEN %(lookback_start)s AND %(end)s
      AND NOT EXISTS (SELECT 1 FROM live_orders mo
                       WHERE mo.id = ne.matched_order_id AND mo.live_strategy_id = %(strategy_id)s)
      AND NOT EXISTS (SELECT 1 FROM live_positions mp
                       WHERE mp.id = ne.matched_position_id AND mp.live_strategy_id = %(strategy_id)s)
  ) AS unattributed_executions,
  (SELECT COUNT(*) FROM nt_executions ne
    WHERE LOWER(BTRIM(ne.account)) = LOWER(BTRIM(%(account)s))
      AND UPPER(split_part(BTRIM(ne.instrument), ' ', 1)) = %(root)s
      AND ne.nt_time BETWEEN %(position_start)s AND %(end)s
      AND (EXISTS (SELECT 1 FROM live_orders co
                    WHERE co.id = ne.matched_order_id AND co.live_strategy_id <> %(strategy_id)s)
           OR EXISTS (SELECT 1 FROM live_positions cp
                       WHERE cp.id = ne.matched_position_id AND cp.live_strategy_id <> %(strategy_id)s))
  ) AS cotenant_executions
"""

# The copy-path canary (#1268) dispatches outside the executor; its lease is the
# only durable trace. Any lease on the account overlapping the window refuses.
NATIVE_REJECTION_CANARY_LEASES_SQL = """
SELECT COUNT(*) AS canary_leases FROM copy_path_canary_leases l
 WHERE LOWER(BTRIM(l.account)) = LOWER(BTRIM(%(account)s))
   AND l.acquired_at <= %(end)s
   AND COALESCE(l.released_at, l.expires_at) >= %(lookback_start)s
"""

NATIVE_REJECTION_LINK_UPDATE_SQL = """
UPDATE execution_intents
   SET native_order_id = %(native_order_id)s
 WHERE id = %(intent_id)s::uuid
   AND native_order_id IS NULL
   AND finality_state IN ('pending', 'uncertain')
   AND NOT EXISTS (
       SELECT 1 FROM execution_intents other
        WHERE other.native_order_id = %(native_order_id)s
          AND other.id <> %(intent_id)s::uuid
   )
RETURNING id
"""


def _load_finality_module():
    """Load the sibling #1660 finality module (hyphenated service directory)."""
    module = sys.modules.get("finality")
    if module is not None and hasattr(module, "resolved_contract"):
        return module
    path = Path(__file__).resolve().parent / "finality.py"
    spec = importlib.util.spec_from_file_location("finality", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load finality module: {path}")
    module = importlib.util.module_from_spec(spec)
    # Register before executing: finality's dataclasses resolve their module
    # through sys.modules at class-creation time.
    sys.modules["finality"] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop("finality", None)
        raise
    return module


def _resolved_contract(value):
    return _load_finality_module().resolved_contract(value)


def _intent_contract(intent_row, at=None):
    """Intent-side contract: continuous IDs ('ZF.v.0') resolve through the
    production resolver at the intent's time (or ``at``); None fails closed."""
    when = at if at is not None else intent_row.get("created_at")
    return _load_finality_module().intent_resolved_contract(intent_row.get("canonical_contract"), when)


def _intent_contract_for_link(intent_row, reservations=()):
    """Return (contract, refusal_reason) with roll-boundary safety.

    The continuous ID must resolve to the SAME dated contract at created_at and
    at the recorded transport acceptance; a disagreement means the dispatch
    straddled a roll and the traded contract is ambiguous.

    #2134: when the intent's reservations recorded a write-time dated contract,
    that contract is preferred over read-time resolution (which stays the
    fallback). The read-time roll-boundary check is kept unchanged, and
    reservations (one per dispatch attempt) that disagree, or record an
    unparseable contract, are themselves a roll-boundary ambiguity.
    """
    at_created = _intent_contract(intent_row)
    if at_created is None:
        return None, "contract_unresolved"
    accepted_at = intent_row.get("accepted_at")
    if accepted_at is None:
        return None, "interval_unrecorded"
    if _intent_contract(intent_row, accepted_at) != at_created:
        return None, "roll_boundary_ambiguity"
    recorded = [row.get("resolved_contract") for row in reservations
                if str(row.get("resolved_contract") or "").strip()]
    if recorded:
        reserved = {_resolved_contract(value) for value in recorded}
        if len(reserved) != 1 or None in reserved:
            return None, "roll_boundary_ambiguity"
        reserved_contract = next(iter(reserved))
        if reserved_contract != at_created:
            log.info(
                "native_rejection_link_reserved_contract_preferred: intent_id=%s reserved=%s read_time=%s",
                intent_row.get("intent_id"), reserved_contract, at_created,
            )
        return reserved_contract, None
    return at_created, None


def _table_present(cur, name):
    cur.execute("SELECT to_regclass(%(name)s) IS NOT NULL AS present", {"name": name})
    row = cur.fetchone()
    return bool(row and row["present"])


def _reservation_matches_intent(reservation, intent_row):
    try:
        quantity = int(reservation.get("requested_quantity"))
        requested = int(intent_row["requested_quantity"])
    except (TypeError, ValueError, OverflowError):
        return False
    return bool(
        reservation.get("live_strategy_id") == intent_row.get("live_strategy_id")
        and str(reservation.get("source_account") or "").strip().casefold()
        == str(intent_row.get("source_account") or "").strip().casefold()
        and reservation.get("requested_action") == intent_row.get("requested_action")
        and quantity == requested
    )


def _dispatcher_lease_refusal(cur, reservations, span_start, span_end):
    """Sol round 1, F1(a): prove ONE registered dispatcher covered the span.

    Returns (refusal_reason, detail, dispatcher_started_at). The reservation's
    dispatcher must enforce reservations, have started before ``span_start``,
    and have heartbeats with no gap above the max from at/before ``span_start``
    through at/after ``span_end`` (a missing later beat is "not yet current";
    a later pass re-evaluates). Any other dispatcher alive in the span refuses.
    """
    if not (_table_present(cur, "execution_dispatchers")
            and _table_present(cur, "execution_dispatcher_heartbeats")):
        return "shared_seat_dispatcher_unproven", {"detail": "lease_tables_missing"}, None
    dispatcher_ids = {str(row.get("dispatcher_id") or "") for row in reservations}
    if len(dispatcher_ids) != 1 or "" in dispatcher_ids:
        return "shared_seat_dispatcher_unproven", {"detail": "dispatcher_ids", "count": len(dispatcher_ids)}, None
    dispatcher_id = next(iter(dispatcher_ids))
    cur.execute(NATIVE_REJECTION_DISPATCHER_SQL, {"dispatcher_id": dispatcher_id})
    row = cur.fetchone()
    if row is None or not row["enforces_reservations"]:
        return "shared_seat_dispatcher_unproven", {"detail": "dispatcher_unregistered"}, None
    started_at = _utc_aware(row["started_at"])
    if started_at is None or started_at > span_start:
        return "shared_seat_pre_cutover", {"dispatcher_started_at": str(started_at)}, None
    gap = timedelta(seconds=SHARED_SEAT_DISPATCHER_MAX_GAP_SECONDS)
    bounds = {"dispatcher_id": dispatcher_id, "span_start": span_start - gap, "span_end": span_end + gap}
    cur.execute(NATIVE_REJECTION_DISPATCHER_BEATS_SQL, bounds)
    beats = [_utc_aware(item["beat_at"]) for item in cur.fetchall()]
    if not beats or beats[0] > span_start:
        return "shared_seat_dispatcher_unproven", {"detail": "no_heartbeat_at_span_start"}, None
    if beats[-1] < span_end:
        return "shared_seat_dispatcher_unproven", {"detail": "heartbeat_not_current"}, None
    widest = max((later - earlier for earlier, later in zip(beats, beats[1:])), default=timedelta(0))
    if widest > gap:
        return "shared_seat_dispatcher_unproven", {"detail": "heartbeat_gap",
                                                   "gap_seconds": int(widest.total_seconds())}, None
    cur.execute(NATIVE_REJECTION_OTHER_DISPATCHERS_SQL, bounds)
    others = cur.fetchone()
    if others is None or int(others["other_dispatchers"] or 0):
        return "shared_seat_multiple_dispatchers", {
            "other_dispatchers": None if others is None else int(others["other_dispatchers"]),
        }, None
    return None, {}, started_at


def _shared_seat_refusal(cur, intent_row, summary, reservations, interval, *,
                         reservations_available, canary_available):
    """#2134: return (refusal_reason, detail) for a shared-seat link, or (None, {}).

    See the SHARED_SEAT_* block above for the proof obligations (a)-(c).
    """
    if not reservations_available or not reservations:
        return "reservation_missing", {"table_present": reservations_available}
    if not all(_reservation_matches_intent(row, intent_row) for row in reservations):
        return "reservation_mismatch", {"reservations": len(reservations)}
    first_seen = summary["first_seen"]
    reserved_times = [_utc_aware(row.get("reserved_at")) for row in reservations]
    epochs = [_utc_aware(row.get("dispatcher_started_at")) for row in reservations]
    if any(value is None for value in reserved_times + epochs):
        return "reservation_mismatch", {"detail": "timestamps_missing"}
    if min(reserved_times) > first_seen:
        # Native order created before this dispatch was even reserved: not ours.
        return "reservation_mismatch", {"detail": "reserved_after_native_first_seen"}
    account = str(intent_row["source_account"] or "")
    if account.strip().casefold() in _NON_EXECUTOR_TEST_ACCOUNTS:
        return "shared_seat_cotenant_activity", {"blockers": {"non_executor_test_account": 1}}
    lookback = timedelta(seconds=SHARED_SEAT_COTENANT_LOOKBACK_SECONDS)
    span_start = first_seen - lookback - timedelta(seconds=SHARED_SEAT_CUTOVER_MARGIN_SECONDS)
    end = interval[1] + timedelta(seconds=MATCH_WINDOW_SECONDS)
    lease_refusal, lease_detail, dispatcher_started = _dispatcher_lease_refusal(
        cur, reservations, span_start, end,
    )
    if lease_refusal is not None:
        return lease_refusal, lease_detail
    params = {
        "account": str(intent_row["source_account"] or ""),
        "intent_id": intent_row["intent_id"],
        "live_order_id": intent_row["live_order_id"],
        "strategy_id": intent_row["live_strategy_id"],
        "root": summary["contract"].split(" ", 1)[0],
        "lookback_start": first_seen - lookback,
        "end": end,
        "lookahead_end": end + lookback,
        "position_start": first_seen - timedelta(hours=SHARED_SEAT_POSITION_LOOKBACK_HOURS),
        "cutover": dispatcher_started,
        "unreserved_match_seconds": SHARED_SEAT_UNRESERVED_MATCH_SECONDS,
    }
    cur.execute(NATIVE_REJECTION_SHARED_SEAT_ACTIVITY_SQL, params)
    activity = cur.fetchone()
    if activity is None:
        return "shared_seat_cotenant_activity", {"blockers": {"guard_unavailable": 1}}
    blockers = {
        key: int(activity[key] or 0) for key in (
            "cotenant_reservations", "cotenant_reservations_horizon", "cotenant_orders",
            "cotenant_orders_horizon", "cotenant_quarantined", "unreserved_entries",
            "cotenant_positions", "unattributed_executions", "cotenant_executions",
        ) if int(activity[key] or 0)
    }
    if canary_available:
        cur.execute(NATIVE_REJECTION_CANARY_LEASES_SQL, params)
        lease = cur.fetchone()
        leases = 1 if lease is None else int(lease["canary_leases"] or 0)
        if leases:
            blockers["canary_leases"] = leases
    if blockers:
        return "shared_seat_cotenant_activity", {"blockers": blockers}
    return None, {}


def _log_link_refused(intent_row, reason, **detail):
    log.warning(
        "native_rejection_link_refused: intent_id=%s live_order_id=%s reason=%s%s",
        intent_row.get("intent_id"), intent_row.get("live_order_id"), reason,
        "".join(f" {key}={value}" for key, value in detail.items()),
    )


def _utc_aware(value):
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _summarize_native_order(events):
    """Collapse one native order's lifecycle into a single consistent identity.

    Returns None when the lifecycle disagrees with itself (order ID, account,
    contract, action, type, OCO, or quantity changing across events): an
    inconsistent native identity is never linkable.
    """
    events = list(events)
    if not events:
        return None
    order_ids = {str(event.get("order_id") or "").strip() for event in events}
    accounts = {str(event.get("account") or "") for event in events}
    contracts = {_resolved_contract(event.get("instrument")) for event in events}
    actions = {_normalized_action(event.get("order_action")) for event in events}
    order_types = {str(event.get("order_type") or "").strip().casefold() for event in events}
    oco_ids = {str(event.get("oco_id") or "").strip() for event in events}
    quantities = {event.get("quantity") for event in events if event.get("quantity") is not None}
    if (
        len(order_ids) != 1 or "" in order_ids or "0" in order_ids
        or len(accounts) != 1 or len(contracts) != 1 or None in contracts
        or len(actions) != 1 or "" in actions
        or len(order_types) != 1 or len(oco_ids) != 1 or len(quantities) != 1
    ):
        return None
    try:
        quantity = int(next(iter(quantities)))
    except (TypeError, ValueError, OverflowError):
        return None
    times = [_utc_aware(event.get("nt_time")) for event in events]
    if any(value is None for value in times):
        return None
    first_seen = min(times)
    first_states = {
        str(event.get("order_state") or "").strip().casefold()
        for event, when in zip(events, times) if when == first_seen
    }
    return {
        "order_id": next(iter(order_ids)),
        "account": next(iter(accounts)),
        "contract": next(iter(contracts)),
        "action": next(iter(actions)),
        "order_type": next(iter(order_types)),
        "oco_id": next(iter(oco_ids)),
        "quantity": quantity,
        "first_seen": first_seen,
        "first_states": first_states,
        "states": {str(event.get("order_state") or "").strip().casefold() for event in events},
    }


def _dispatch_interval(intent_row):
    """Return the recorded #1646 identity interval, or None when unrecorded.

    [intent.created_at (written before the HTTP dispatch),
     transport_accepted_at (written after the HTTP call returns) + grace].
    """
    created_at = _utc_aware(intent_row.get("created_at"))
    accepted_at = _utc_aware(intent_row.get("accepted_at"))
    if created_at is None or accepted_at is None or accepted_at < created_at:
        return None
    return created_at, accepted_at + timedelta(seconds=DISPATCH_ACCEPTANCE_GRACE_SECONDS)


def _native_order_shape_matches(intent_row, summary, contract=None):
    """Entry shape only: account, exact contract, entry action, quantity.

    Time admission is the dispatch interval in
    ``_native_order_is_linkable_rejection``, never a symmetric window.
    ``contract`` is the linker's already-decided intent contract (#2134
    reservation-preferred); None resolves at read time as before.
    """
    if summary is None:
        return False
    allowed = _NATIVE_ENTRY_ACTIONS.get(intent_row["requested_action"])
    if contract is None:
        contract = _intent_contract(intent_row)
    try:
        quantity = int(intent_row["requested_quantity"])
    except (TypeError, ValueError, OverflowError):
        return False
    return bool(
        allowed and contract is not None
        and summary["account"] == str(intent_row["source_account"] or "")
        and summary["contract"] == contract
        and summary["action"] in allowed
        and summary["quantity"] == quantity
    )


def _native_order_is_linkable_rejection(intent_row, summary, contract=None):
    """Admission for writing native_order_id from a native rejection lifecycle."""
    interval = _dispatch_interval(intent_row)
    return bool(
        interval is not None
        and _native_order_shape_matches(intent_row, summary, contract)
        # The order's FIRST lifecycle event is its creation, inside dispatch;
        # nothing of this order may predate intent.created_at.
        and interval[0] <= summary["first_seen"] <= interval[1]
        and summary["first_states"]
        and summary["first_states"] <= _NATIVE_CREATION_STATES
        and summary["order_type"] == "market"
        and summary["oco_id"] == ""
        and summary["states"] & _NATIVE_REJECT_STATES
        and not summary["states"] & _NATIVE_FILL_STATES
    )


def _native_orders_created_in_interval(rows, interval):
    """Return [(order_id, summary|None)] for EVERY native order first seen in interval.

    Any type, action, contract, or OCO: under the #1646 contract, any other
    native order created during the dispatch makes identity ambiguous. Orders
    whose first event predates the interval are not this dispatch's orders.
    ``summary`` is None for an inconsistent lifecycle (never linkable).
    """
    grouped = {}
    for row in rows:
        grouped.setdefault(str(row.get("order_id") or "").strip(), []).append(row)
    created = []
    for order_id, events in grouped.items():
        times = [_utc_aware(event.get("nt_time")) for event in events]
        if any(value is None for value in times):
            created.append((order_id, None))  # unreadable lifecycle: fail closed
            continue
        if interval[0] <= min(times) <= interval[1]:
            created.append((order_id, _summarize_native_order(events)))
    return created


def link_native_entry_rejections(cur, now=None):
    """Write execution_intents.native_order_id for proven native entry rejections.

    Runs inside the caller's transaction and never touches a broker. Every
    refusal leaves the source unlinked, so #1660 finality keeps it Uncertain and
    the executor keeps the seat quarantined.
    """
    now = _utc_aware(now or datetime.now(timezone.utc))
    stats = {"examined": 0, "linked": 0, "already_linked": 0, "ambiguous": 0,
             "conflict": 0, "refused": 0, "no_candidate": 0}
    margin = timedelta(seconds=MATCH_WINDOW_SECONDS)
    cur.execute(NATIVE_REJECTION_LINK_INTENTS_SQL, {
        "now": now, "lookback_hours": NATIVE_REJECTION_LINK_LOOKBACK_HOURS,
        "settle_seconds": DISPATCH_ACCEPTANCE_GRACE_SECONDS + 30,
        "limit": NATIVE_REJECTION_LINK_BATCH_SIZE,
        "historical_limit": NATIVE_REJECTION_LINK_HISTORICAL_BATCH_SIZE,
    })
    intent_rows = cur.fetchall()
    # #2134: absent tables (pre-migration) never fail the pass; the shared-seat
    # path then refuses and the exclusive path is unchanged.
    reservations_available = bool(intent_rows) and _table_present(cur, "execution_dispatch_reservations")
    canary_available = bool(intent_rows) and _table_present(cur, "copy_path_canary_leases")
    for intent_row in intent_rows:
        stats["examined"] += 1
        intent_id = intent_row["intent_id"]
        live_order_id = intent_row["live_order_id"]
        account = str(intent_row["source_account"] or "")
        interval = _dispatch_interval(intent_row)
        if interval is None:
            stats["refused"] += 1
            _log_link_refused(intent_row, "interval_unrecorded")
            continue
        reservations = []
        if reservations_available:
            cur.execute(NATIVE_REJECTION_OWN_RESERVATIONS_SQL, {"intent_id": intent_id})
            reservations = cur.fetchall()
        intent_contract, contract_refusal = _intent_contract_for_link(intent_row, reservations)
        if intent_contract is None:
            stats["refused"] += 1
            _log_link_refused(
                intent_row, contract_refusal, canonical_contract=intent_row.get("canonical_contract"),
            )
            continue
        cur.execute(NATIVE_REJECTION_CANDIDATE_EVENTS_SQL, {
            "account": account, "start": interval[0], "end": interval[1],
        })
        created = _native_orders_created_in_interval(cur.fetchall(), interval)
        if not created:
            stats["no_candidate"] += 1
            log.info(
                "native_rejection_link_no_candidate: intent_id=%s live_order_id=%s "
                "reason=no_native_order_in_dispatch_interval",
                intent_id, live_order_id,
            )
            continue
        if len(created) != 1:
            # Any other native order created during this dispatch on the
            # account (any type/action/contract/OCO) breaks #1646 identity.
            stats["ambiguous"] += 1
            log.warning(
                "native_rejection_link_ambiguous: intent_id=%s live_order_id=%s "
                "native_orders_in_dispatch_interval=%s",
                intent_id, live_order_id, sorted(order_id for order_id, _ in created),
            )
            continue
        native_order_id, summary = created[0]
        start, end = interval[0] - margin, interval[1] + margin
        existing = str(intent_row.get("native_order_id") or "").strip()
        if existing:
            if existing == native_order_id:
                stats["already_linked"] += 1
            else:
                stats["conflict"] += 1
                log.warning(
                    "native_rejection_link_conflict: intent_id=%s live_order_id=%s "
                    "existing_native_order_id=%s candidate_native_order_id=%s — not overwritten",
                    intent_id, live_order_id, existing, native_order_id,
                )
            continue
        if summary is None or not _native_order_is_linkable_rejection(intent_row, summary, intent_contract):
            # Filled, non-Market, OCO, not-yet-rejected, or inconsistent: never
            # a rejection link. A filled order belongs to the fill reconciler.
            stats["refused"] += 1
            _log_link_refused(
                intent_row, "shape_or_lifecycle", native_order_id=native_order_id,
                intent_contract=intent_contract,
                native_contract=None if summary is None else summary["contract"],
                native_action=None if summary is None else summary["action"],
                native_type=None if summary is None else summary["order_type"],
                native_states=None if summary is None else sorted(summary["states"]),
            )
            continue
        # Reverse uniqueness: the native order's creation must fall inside
        # exactly one source intent's dispatch interval (any state/shape).
        cur.execute(NATIVE_REJECTION_INTENT_COMPETITORS_SQL, {
            "account": account, "first_seen": summary["first_seen"],
            "grace_seconds": DISPATCH_ACCEPTANCE_GRACE_SECONDS,
        })
        owners = sorted(row["intent_id"] for row in cur.fetchall())
        if owners != [intent_id]:
            stats["ambiguous"] += 1
            log.warning(
                "native_rejection_link_ambiguous: intent_id=%s live_order_id=%s "
                "native_order_id=%s competing_intents=%s",
                intent_id, live_order_id, native_order_id, owners,
            )
            continue
        cur.execute(NATIVE_REJECTION_SEAT_GUARD_SQL, {
            "native_order_id": native_order_id, "account": account,
            "root": summary["contract"].split(" ", 1)[0], "start": start, "end": end,
            "live_order_id": live_order_id, "strategy_id": intent_row["live_strategy_id"],
            "intent_id": intent_id,
        })
        guard = cur.fetchone()
        if guard is None:
            blockers = {"guard_unavailable": 1}
        else:
            blockers = {
                key: int(guard[key] or 0) for key in (
                    "native_executions", "window_executions", "other_source_orders",
                    "seat_positions", "other_owners", "other_seat_strategies",
                ) if int(guard[key] or 0)
            }
            if int(guard["own_seat_mapping"] or 0) != 1:
                blockers["seat_not_owned_by_intent_strategy"] = 1
        if set(blockers) == {"other_seat_strategies"}:
            # #2134: the ONLY blocker is a co-tenant on the seat. Every other
            # exclusive-path guard passed; the shared-seat proof must too.
            reason, detail = _shared_seat_refusal(
                cur, intent_row, summary, reservations, interval,
                reservations_available=reservations_available, canary_available=canary_available,
            )
            if reason is not None:
                stats["refused"] += 1
                _log_link_refused(
                    intent_row, reason, native_order_id=native_order_id,
                    seat_strategies=blockers["other_seat_strategies"], **detail,
                )
                continue
            blockers = {}
        if blockers:
            stats["refused"] += 1
            _log_link_refused(
                intent_row, "seat_guard", native_order_id=native_order_id, blockers=blockers,
            )
            continue
        cur.execute(NATIVE_REJECTION_LINK_UPDATE_SQL, {
            "native_order_id": native_order_id, "intent_id": intent_id,
        })
        if cur.fetchone() is None:
            stats["refused"] += 1
            _log_link_refused(intent_row, "update_not_applied", native_order_id=native_order_id)
            continue
        stats["linked"] += 1
        log.info(
            "native_rejection_linked: intent_id=%s live_order_id=%s account=%s contract=%s "
            "native_order_id=%s",
            intent_id, live_order_id, account, summary["contract"], native_order_id,
        )
    return stats


def link_native_entry_rejections_observe() -> None:
    """Run the #2113 linker isolated from fill reconciliation and finality."""
    try:
        conn = psycopg2.connect(DB_DSN)
        try:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                stats = link_native_entry_rejections(cur)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        log.info("native_rejection_link_done: %s", stats)
    except Exception:
        log.exception(
            "native_rejection_link_failed: no native_order_id written this cycle; "
            "established reconciliation and finality were not interrupted"
        )


def reconcile_entry_finality_observe() -> None:
    """Run #1660's local finalizer without changing fill reconciliation availability.

    The finalizer has no broker/order side effect.  A missing forward migration or
    other finalizer failure is isolated so the established execution reconciler and
    its orphan alert semantics remain unchanged during rollout.
    """
    try:
        from finality import reconcile_entry_finality
        reconcile_entry_finality()
    except Exception:
        # Keep this failure observable at the existing reconciliation log surface.
        # Missing or incompatible #1660 schema is intentionally fail-closed in
        # finality.py, but must not prevent the established fill reconciler from
        # completing before this observer runs.
        log.exception(
            "entry_finality_reconcile_failed: finality unavailable; schema may be "
            "missing or incompatible; established reconciliation was not interrupted"
        )


# Issue #2097 — Filled order events whose execution never reached nt_executions.
# Match by (account, order_id) — verified 1:1 against 3,426 Filled events on
# ralph-live (2026-10-08): order_id formats are identical across both tables and
# SUM(quantity) equals the Filled quantity in every matched case. Detached
# reconnect replays carry order_id='' (#1354). Such a row counts only when it is
# unambiguously attributable to THIS Filled event: same instrument, same side
# (order_action Buy/BuyToCover -> 'Long', Sell/SellShort -> 'Short'; verified
# vocabulary on ralph-live 2026-10-08), inside the window, and inside the window
# of NO other Filled event on the same account/instrument/side. Otherwise one
# replay row could "prove" several fills. `<` (not `<>`) flags a partially-missing
# fill without paging on over-counts. Bounded by lookback so historical gaps do
# not page forever; nt_time bounds on x let idx_nt_executions_account_time work.
_FILL_SIDE_SQL = (
    "CASE {a} WHEN 'Buy' THEN 'Long' WHEN 'BuyToCover' THEN 'Long' "
    "WHEN 'Sell' THEN 'Short' WHEN 'SellShort' THEN 'Short' END"
)
FILL_WEBHOOK_GAP_SQL = """
SELECT o.id, o.account, o.instrument, o.order_id, o.order_name, o.order_action,
       COALESCE(o.quantity, 1)  AS filled_quantity,
       COALESCE(m.quantity, 0)  AS executed_quantity,
       o.nt_time, o.received_at
  FROM nt_order_events o
  LEFT JOIN LATERAL (
        SELECT SUM(x.quantity) AS quantity
          FROM nt_executions x
         WHERE x.account = o.account
           AND x.nt_time BETWEEN o.nt_time - interval '1 hour'
                             AND o.nt_time + interval '1 hour'
           AND (x.order_id = o.order_id
                OR (COALESCE(x.order_id, '') = ''
                    AND x.instrument = o.instrument
                    AND x.side = {o_side}
                    AND x.nt_time BETWEEN o.nt_time - interval '5 seconds'
                                      AND o.nt_time + interval '30 seconds'
                    AND NOT EXISTS (
                        SELECT 1 FROM nt_order_events o2
                         WHERE o2.id <> o.id
                           AND o2.order_state = 'Filled'
                           AND o2.account = o.account
                           AND o2.instrument = o.instrument
                           AND {o2_side} = {o_side}
                           AND x.nt_time BETWEEN o2.nt_time - interval '5 seconds'
                                             AND o2.nt_time + interval '30 seconds')))
  ) m ON TRUE""".format(o_side=_FILL_SIDE_SQL.format(a="o.order_action"),
                        o2_side=_FILL_SIDE_SQL.format(a="o2.order_action")) + """
 WHERE o.order_state = 'Filled'
   AND o.nt_time >= %(now)s - make_interval(hours => %(lookback_hours)s)
   AND o.nt_time <= %(now)s - make_interval(secs => %(grace_seconds)s)
   AND COALESCE(m.quantity, 0) < COALESCE(o.quantity, 1)
 ORDER BY o.nt_time
"""


def find_fill_webhook_gaps(cur, now=None):
    """Return Filled order events older than the grace with no matching execution."""
    cur.execute(FILL_WEBHOOK_GAP_SQL, {
        "now": now or datetime.now(timezone.utc),
        "lookback_hours": FILL_GAP_LOOKBACK_HOURS,
        "grace_seconds": FILL_GAP_GRACE_SECONDS,
    })
    return cur.fetchall()


def _default_notify():
    scripts_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "../../scripts"))
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    from notify import notify
    return notify


def alert_fill_webhook_gaps(gaps, notify_fn=None, now=None):
    """Page each gap once via the notify chokepoint; returns pages attempted.

    Dedup is the chokepoint's alert_dedup table keyed on account:order_id with a
    window longer than the lookback, so a gap pages exactly once while the query
    can still see it. Backfilling the execution closes the gap (the ack).
    """
    if not gaps:
        return 0
    notify_fn = notify_fn or _default_notify()
    now = now or datetime.now(timezone.utc)
    source = "services/nt-webhook/reconciler.py"
    dedup_minutes = FILL_GAP_LOOKBACK_HOURS * 60 + 24 * 60
    for gap in gaps:
        log.warning(
            "fill_webhook_gap: order_event_id=%s account=%s instrument=%s order_id=%s "
            "filled_qty=%s executed_qty=%s nt_time=%s — Filled order event has no "
            "nt_executions row; /fills POST lost (#2097)",
            gap["id"], gap["account"], gap["instrument"], gap["order_id"],
            gap["filled_quantity"], gap["executed_quantity"], gap["nt_time"],
        )
    if len(gaps) > FILL_GAP_INDIVIDUAL_MAX:
        accounts = sorted({g["account"] for g in gaps})
        msg = (
            "🚨 <b>NT fill webhook gap storm</b>\n\n"
            f"{len(gaps)} Filled order events in the last {FILL_GAP_LOOKBACK_HOURS}h have no "
            f"nt_executions row (accounts: {', '.join(accounts[:15])}).\n"
            "The NT webhook is likely shedding or down — check "
            "<code>journalctl --user -u ralph-nt-webhook</code> for ingestion_backlogged, "
            "then backfill with scripts/backfill_nt_fills_from_csv.py (#2097)."
        )
        notify_fn("nt_fill_webhook_gap_storm", "bulk", "CRITICAL", msg,
                  source=source, dedup_minutes=60, parse_mode="HTML", timeout=10)
        return 1
    for gap in gaps:
        nt_time = gap["nt_time"]
        csv_date = nt_time.strftime("%Y%m%d") if hasattr(nt_time, "strftime") else "YYYYMMDD"
        msg = (
            "⚠️ <b>NT fill missing from nt_executions</b>\n\n"
            f"Account: {gap['account']}  Instrument: {gap['instrument']}\n"
            f"Order: <code>{gap['order_id']}</code> Filled at {nt_time} "
            f"(qty {gap['filled_quantity']}, recorded {gap['executed_quantity']})\n"
            "The addon's /fills POST never landed — the executor will see "
            "broker_flat_without_native_exit and quarantine the seat.\n"
            "Backfill (on ralph-live, dry-run first):\n"
            f"<code>scripts/backfill_nt_fills_from_csv.py --date {csv_date} "
            f"--order-id {gap['order_id']}</code> (#2097)"
        )
        notify_fn("nt_fill_webhook_gap", f"{gap['account']}:{gap['order_id']}", "WARNING", msg,
                  source=source, dedup_minutes=dedup_minutes, parse_mode="HTML", timeout=10)
    return len(gaps)


def reconcile_fill_webhook_gaps():
    """Read-only backstop; failures are logged and never break the reconciler."""
    try:
        conn = psycopg2.connect(DB_DSN)
        try:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                gaps = find_fill_webhook_gaps(cur)
            conn.rollback()
        finally:
            conn.close()
        alert_fill_webhook_gaps(gaps)
    except Exception:
        log.exception("fill_webhook_gap_check_failed: #2097 backstop unavailable this pass")


# Issue #2174 — durable entry-fill -> position link for CLOSED positions.
#
# The per-row reconciler above stamps an entry fill with matched_order_id only:
# live_positions has no source-order FK, and while the position is open the
# executor's _lookup_bound_entry_fills() treats an entry fill that already
# carries matched_position_id as `live_order_identity_mismatch` (executor.py
# ~21447), which would break pending-entry / recovery proof. So the order ->
# position link is added here, only after the position has CLOSED and settled
# (same 30-minute margin as scripts/link_roundtrip_fills.py LIVE_SETTLE_MARGIN),
# and only when the source position is proven by exact equality on the same
# evidence the executor uses to book / re-prove it (_create_position,
# _lookup_bound_entry_fills, _pending_entry_open_position_match):
#   * all fills linked to the live_order share ONE non-empty native order id,
#     one instrument, the order's pinned account and entry side, and sit within
#     120 s of the order's created_at; their quantities sum to the order quantity;
#   * the account's native cluster for that id is linked only to this order;
#   * exactly one Filled lifecycle event exists for the native id;
#   * exactly one live_fills receipt matches total quantity, VWAP and the exact
#     minimum native fill time;
#   * exactly one live_positions row of the same strategy and account has
#     opened_at == minimum native fill time (exact, UTC-naive), signed
#     quantity == order quantity, avg_entry_price == VWAP;
#   * no other live_order resolves to that position, and the position has no
#     entry-side fill already linked from a different order.
# Anything else is left NULL and counted. No time-proximity join is used.
# classification stays 'matched_order' and reconciled_at is left as the
# reconciler wrote it: this pass adds a link, it does not re-classify.
ENTRY_POSITION_LINK_LOOKBACK_DAYS = min(
    60, max(1, int(os.environ.get("RECONCILE_ENTRY_POSITION_LINK_LOOKBACK_DAYS", "14")))
)
ENTRY_POSITION_LINK_SETTLE_MINUTES = max(
    5, int(os.environ.get("RECONCILE_ENTRY_POSITION_LINK_SETTLE_MINUTES", "30"))
)
ENTRY_POSITION_LINK_STATEMENT_TIMEOUT_MS = min(
    60_000, max(500, int(os.environ.get("RECONCILE_ENTRY_POSITION_LINK_STATEMENT_TIMEOUT_MS", "5000")))
)
# Parity with _lookup_bound_entry_fills: every native fill must sit within this
# many seconds of the order, and the Filled event within it of the fill interval.
ENTRY_POSITION_LINK_ORDER_TOLERANCE_SECONDS = 120

_ENTRY_LINK_ORDERS_SQL = """
SELECT DISTINCT lo.id, lo.live_strategy_id, lo.action, lo.quantity, lo.created_at,
       lo.effective_account, lo.contract_symbol
  FROM nt_executions ne
  JOIN live_orders lo ON lo.id = ne.matched_order_id
 WHERE ne.classification = 'matched_order'
   AND ne.matched_position_id IS NULL
   AND ne.nt_time >= %(start)s
   AND ne.nt_time < %(end)s
"""

_ENTRY_LINK_POSITIONS_SQL = """
SELECT id, live_strategy_id, quantity, avg_entry_price, opened_at, closed_at,
       contract_symbol, effective_account
  FROM live_positions
 WHERE live_strategy_id = ANY(%(strategy_ids)s)
   AND opened_at >= %(opened_from)s
   AND opened_at < %(opened_to)s
"""

_ENTRY_LINK_NATIVES_SQL = """
SELECT DISTINCT BTRIM(COALESCE(order_id, '')) AS order_id, LOWER(BTRIM(account)) AS account
  FROM nt_executions
 WHERE matched_order_id = ANY(%(order_ids)s)
"""

_ENTRY_LINK_FILLS_SQL = """
SELECT id, order_id, account, instrument, side, price, quantity, nt_time,
       matched_order_id, matched_position_id, classification
  FROM nt_executions
 WHERE matched_order_id = ANY(%(order_ids)s)
    OR matched_position_id = ANY(%(position_ids)s)
    OR (BTRIM(order_id) = ANY(%(native_ids)s) AND LOWER(BTRIM(account)) = ANY(%(accounts)s))
"""

_ENTRY_LINK_LIFECYCLE_SQL = """
SELECT order_id, account, order_action, quantity, nt_time, instrument
  FROM nt_order_events
 WHERE BTRIM(order_id) = ANY(%(native_ids)s)
   AND LOWER(BTRIM(order_state)) IN ('filled', 'fill')
"""

_ENTRY_LINK_RECEIPTS_SQL = """
SELECT live_order_id, quantity, price, filled_at
  FROM live_fills
 WHERE live_order_id = ANY(%(order_ids)s)
"""

_ENTRY_LINK_UPDATE_SQL = """
UPDATE nt_executions
   SET matched_position_id = %(position_id)s
 WHERE id = ANY(%(ids)s)
   AND matched_position_id IS NULL
   AND matched_order_id = %(order_id)s
   AND classification = 'matched_order'
"""


def _entry_link_root(value) -> str:
    """Root of 'MNQ', 'MNQ.v.0' or 'MNQ DEC26' (executor instrument_root parity)."""
    return str(value or "").strip().upper().split(".", 1)[0].split(" ", 1)[0]


def _entry_link_float(value):
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _entry_link_int(value):
    number = _entry_link_float(value)
    if number is None or not number.is_integer():
        return None
    return int(number)


def _prove_entry_order(order, own, cluster, lifecycle, receipts):
    """Executor-parity proof for one live_order's native entry cluster.

    Returns (evidence, None) or (None, reason).
    """
    action = str(order.get("action") or "").strip()
    order_quantity = _entry_link_int(order.get("quantity"))
    account = _normalized_account(order.get("effective_account"))
    order_time = _utc_naive(order.get("created_at"))
    if (
        action not in ("Buy", "Sell") or not order_quantity or order_quantity <= 0
        or not account or order_time is None
    ):
        return None, "order_identity_missing"
    entry_side = "Long" if action == "Buy" else "Short"
    native_ids = {str(f.get("order_id") or "").strip() for f in own}
    if "" in native_ids or "0" in native_ids or len(native_ids) != 1:
        return None, "ambiguous_native_order"
    native_id = next(iter(native_ids))
    instruments = {_normalized_instrument(f.get("instrument")) for f in own}
    if "" in instruments or len(instruments) != 1:
        return None, "ambiguous_native_instrument"
    instrument = next(iter(instruments))
    root = _entry_link_root(order.get("contract_symbol"))
    if not root or _entry_link_root(instrument) != root:
        return None, "instrument_mismatch"
    total_quantity = 0
    total_value = 0.0
    times = []
    for fill in own:
        quantity = _entry_link_int(fill.get("quantity"))
        price = _entry_link_float(fill.get("price"))
        fill_time = _utc_naive(fill.get("nt_time"))
        if quantity is None or quantity <= 0 or price is None or price <= 0 or fill_time is None:
            return None, "invalid_fill"
        if (
            _normalized_account(fill.get("account")) != account
            or str(fill.get("side") or "").strip() != entry_side
            or abs((fill_time - order_time).total_seconds())
                > ENTRY_POSITION_LINK_ORDER_TOLERANCE_SECONDS
        ):
            return None, "fill_identity_mismatch"
        total_quantity += quantity
        total_value += price * quantity
        times.append(fill_time)
    if total_quantity != order_quantity:
        return None, "incomplete_quantity"
    vwap = total_value / total_quantity
    min_time, max_time = min(times), max(times)
    cluster_rows = [
        row for row in cluster
        if str(row.get("order_id") or "").strip() == native_id
        and _normalized_account(row.get("account")) == account
    ]
    cluster_quantities = [_entry_link_int(row.get("quantity")) for row in cluster_rows]
    if (
        not cluster_rows
        or any(row.get("matched_order_id") != order["id"] for row in cluster_rows)
        or any(q is None or q <= 0 for q in cluster_quantities)
        or sum(cluster_quantities) != order_quantity
    ):
        return None, "native_cluster_ambiguous"
    events = [
        event for event in lifecycle
        if str(event.get("order_id") or "").strip() == native_id
        and _normalized_account(event.get("account")) == account
    ]
    if len(events) != 1:
        return None, "native_lifecycle_unverified"
    expected_actions = {_normalized_action(action)}
    if action == "Sell":
        expected_actions.add(_normalized_action("SellShort"))
    event = events[0]
    event_time = _utc_naive(event.get("nt_time"))
    tolerance = timedelta(seconds=ENTRY_POSITION_LINK_ORDER_TOLERANCE_SECONDS)
    if (
        _normalized_action(event.get("order_action")) not in expected_actions
        or _entry_link_int(event.get("quantity")) != order_quantity
        or _normalized_instrument(event.get("instrument")) != instrument
        or event_time is None
        or event_time < min_time - tolerance
        or event_time > max_time + tolerance
    ):
        return None, "native_lifecycle_unverified"
    if len(receipts) != 1:
        return None, "source_receipt_count_mismatch"
    receipt = receipts[0]
    receipt_price = _entry_link_float(receipt.get("price"))
    if (
        _entry_link_int(receipt.get("quantity")) != total_quantity
        or receipt_price is None
        or not math.isclose(receipt_price, vwap, rel_tol=1e-9, abs_tol=1e-8)
        or _utc_naive(receipt.get("filled_at")) != min_time
    ):
        return None, "source_receipt_mismatch"
    return {
        "account": account, "entry_side": entry_side, "quantity": total_quantity,
        "signed_quantity": total_quantity if action == "Buy" else -total_quantity,
        "vwap": vwap, "min_time": min_time, "instrument": instrument, "root": root,
    }, None


def _position_matches_entry(position, order, evidence) -> bool:
    position_account = _normalized_account(position.get("effective_account"))
    contract = " ".join(str(position.get("contract_symbol") or "").strip().split()).upper()
    price = _entry_link_float(position.get("avg_entry_price"))
    return not (
        position.get("live_strategy_id") != order.get("live_strategy_id")
        or not position_account or position_account != evidence["account"]
        or _entry_link_root(contract) != evidence["root"]
        or (" " in contract and not contract.endswith(".V.0")
            and contract != evidence["instrument"])
        or _entry_link_int(position.get("quantity")) != evidence["signed_quantity"]
        or price is None or price <= 0
        or not math.isclose(price, evidence["vwap"], rel_tol=1e-9, abs_tol=1e-8)
        or _utc_naive(position.get("opened_at")) != evidence["min_time"]
    )


def plan_entry_position_links(orders, positions, fills, lifecycle, receipts, *, settled_before):
    """Pure planner. Returns (links, stats); each link is a dict with
    position_id, order_id and fill_ids (that order's not-yet-stamped fills)."""
    stats = {"orders_examined": 0, "linked_orders": 0, "linked_fills": 0,
             "no_match": 0, "ambiguous": 0, "conflict": 0, "not_settled": 0,
             "proof_failed": 0, "reasons": {}}

    def _skip(bucket, reason):
        stats[bucket] += 1
        stats["reasons"][reason] = stats["reasons"].get(reason, 0) + 1

    fills_by_order = {}
    fills_by_position = {}
    for fill in fills:
        if fill.get("matched_order_id") is not None:
            fills_by_order.setdefault(fill["matched_order_id"], []).append(fill)
        if fill.get("matched_position_id") is not None:
            fills_by_position.setdefault(fill["matched_position_id"], []).append(fill)
    receipts_by_order = {}
    for receipt in receipts:
        receipts_by_order.setdefault(receipt.get("live_order_id"), []).append(receipt)
    settled_before = _utc_naive(settled_before)

    proposals = []
    for order in orders:
        stats["orders_examined"] += 1
        own = fills_by_order.get(order["id"], [])
        unstamped = [f for f in own if f.get("matched_position_id") is None]
        if not unstamped:
            continue
        if any(f.get("classification") != "matched_order" for f in unstamped):
            _skip("proof_failed", "unstamped_fill_not_matched_order")
            continue
        evidence, reason = _prove_entry_order(
            order, own, fills, lifecycle, receipts_by_order.get(order["id"], []),
        )
        if evidence is None:
            _skip("proof_failed", reason)
            continue
        candidates = [p for p in positions if _position_matches_entry(p, order, evidence)]
        if not candidates:
            _skip("no_match", "no_exact_position")
            continue
        if len(candidates) > 1:
            _skip("ambiguous", "multiple_exact_positions")
            continue
        position = candidates[0]
        closed_at = _utc_naive(position.get("closed_at"))
        if closed_at is None or settled_before is None or closed_at >= settled_before:
            _skip("not_settled", "position_open_or_unsettled")
            continue
        if {f.get("matched_position_id") for f in own} - {None, position["id"]}:
            _skip("conflict", "order_fill_linked_elsewhere")
            continue
        if any(
            f.get("matched_order_id") != order["id"]
            and str(f.get("side") or "").strip() == evidence["entry_side"]
            for f in fills_by_position.get(position["id"], [])
        ):
            _skip("conflict", "position_entry_linked_from_other_fill")
            continue
        proposals.append({
            "position_id": position["id"], "order_id": order["id"],
            "fill_ids": sorted(f["id"] for f in unstamped),
        })

    orders_by_position = {}
    for proposal in proposals:
        orders_by_position.setdefault(proposal["position_id"], set()).add(proposal["order_id"])
    links = []
    for proposal in proposals:
        if len(orders_by_position[proposal["position_id"]]) != 1:
            _skip("ambiguous", "position_claimed_by_multiple_orders")
            continue
        links.append(proposal)
    return links, stats


def link_entry_fill_positions(cur, *, now=None, start=None, end=None,
                              settle_minutes=None, apply=True):
    """Stamp matched_position_id on proven entry fills of settled CLOSED positions.

    ``start``/``end`` bound the entry fills' nt_time (default: the last
    ENTRY_POSITION_LINK_LOOKBACK_DAYS). The caller owns the transaction; with
    ``apply=False`` nothing is written. Each UPDATE runs under a savepoint and
    must touch exactly the planned rows, otherwise only that link is rolled back.
    Returns (links, stats).
    """
    now = now or datetime.now(timezone.utc)
    end = end or now
    start = start or (now - timedelta(days=ENTRY_POSITION_LINK_LOOKBACK_DAYS))
    settle = ENTRY_POSITION_LINK_SETTLE_MINUTES if settle_minutes is None else settle_minutes
    settled_before = now - timedelta(minutes=settle)
    cur.execute("SET LOCAL statement_timeout = %s", (ENTRY_POSITION_LINK_STATEMENT_TIMEOUT_MS,))
    cur.execute("SET LOCAL lock_timeout = %s",
                (min(2_000, ENTRY_POSITION_LINK_STATEMENT_TIMEOUT_MS),))
    cur.execute(_ENTRY_LINK_ORDERS_SQL, {"start": start, "end": end})
    orders = [dict(row) for row in cur.fetchall()]
    positions, fills, lifecycle, receipts = [], [], [], []
    if orders:
        order_ids = sorted(o["id"] for o in orders)
        cur.execute(_ENTRY_LINK_POSITIONS_SQL, {
            "strategy_ids": sorted({o["live_strategy_id"] for o in orders}),
            "opened_from": _utc_naive(start) - timedelta(days=1),
            "opened_to": _utc_naive(end) + timedelta(days=1),
        })
        positions = [dict(row) for row in cur.fetchall()]
        cur.execute(_ENTRY_LINK_NATIVES_SQL, {"order_ids": order_ids})
        natives = cur.fetchall()
        native_ids = sorted({r["order_id"] for r in natives} - {""}) or [""]
        accounts = sorted({r["account"] for r in natives if r["account"]}) or [""]
        cur.execute(_ENTRY_LINK_FILLS_SQL, {
            "order_ids": order_ids,
            "position_ids": sorted(p["id"] for p in positions) or [0],
            "native_ids": native_ids, "accounts": accounts,
        })
        fills = [dict(row) for row in cur.fetchall()]
        cur.execute(_ENTRY_LINK_LIFECYCLE_SQL, {"native_ids": native_ids})
        lifecycle = [dict(row) for row in cur.fetchall()]
        cur.execute(_ENTRY_LINK_RECEIPTS_SQL, {"order_ids": order_ids})
        receipts = [dict(row) for row in cur.fetchall()]
    links, stats = plan_entry_position_links(
        orders, positions, fills, lifecycle, receipts, settled_before=settled_before,
    )
    stats["applied_fills"] = 0
    stats["update_conflict"] = 0
    applied = []
    for link in links:
        if apply:
            cur.execute("SAVEPOINT entry_position_link")
            cur.execute(_ENTRY_LINK_UPDATE_SQL, {
                "position_id": link["position_id"], "ids": link["fill_ids"],
                "order_id": link["order_id"],
            })
            if cur.rowcount != len(link["fill_ids"]):
                updated = cur.rowcount
                cur.execute("ROLLBACK TO SAVEPOINT entry_position_link")
                stats["update_conflict"] += 1
                log.warning(
                    "entry_position_link_update_conflict: position_id=%s live_order_id=%s "
                    "expected=%d updated=%s — rolled back this link",
                    link["position_id"], link["order_id"], len(link["fill_ids"]), updated,
                )
                continue
            cur.execute("RELEASE SAVEPOINT entry_position_link")
            stats["applied_fills"] += len(link["fill_ids"])
            log.info(
                "entry_position_linked: position_id=%s live_order_id=%s fill_ids=%s",
                link["position_id"], link["order_id"], link["fill_ids"],
            )
        stats["linked_orders"] += 1
        stats["linked_fills"] += len(link["fill_ids"])
        applied.append(link)
    return applied, stats


def link_entry_fill_positions_observe() -> None:
    """Run the #2174 entry->position linker isolated from the other reconciler duties."""
    try:
        conn = psycopg2.connect(DB_DSN)
        try:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                _links, stats = link_entry_fill_positions(cur)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        log.info("entry_position_link_done: %s", stats)
    except Exception:
        log.exception(
            "entry_position_link_failed: no matched_position_id written this cycle; "
            "established reconciliation was not interrupted"
        )


if __name__ == "__main__":
    reconcile_once()
    link_native_entry_rejections_observe()
    link_entry_fill_positions_observe()
    reconcile_entry_finality_observe()
    reconcile_fill_webhook_gaps()
