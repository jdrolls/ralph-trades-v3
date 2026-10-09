"""
Eval Account Threshold Monitor — issue #336

Polls every active eval prop_farm_accounts row. When `current_balance`
crosses `account_size + profit_target_amount` on a closed-P&L basis (zero
open positions on the broker account AND zero open live_positions on the
sim master), the account is:

  1. Marked `status='eval_passed'`, `eval_pass_date=NOW()`.
  2. Every `live_strategies.is_enabled=false` on rows joining to the
     PFA's sim master.
  3. Broker positions and working orders rechecked read-only after commit;
     any residual exposure is explicitly paged, never auto-flattened.
  4. Telegram alert posted with `%{http_code}` check (silent-failure
     prevention per CLAUDE.md gotcha guidance).

Hard safety rule (CLAUDE.md gotcha #83): if ANY `live_strategies` row
pointed at the sim master has an open `live_positions` row, the workflow
REFUSES to disable that strategy and instead emits a `⚠️ REFUSED`
Telegram alert. Operator must close manually, then the next monitor run
re-evaluates.

Rows where `profit_target_amount IS NULL` are skipped with a Telegram
warning so unfilled accounts are visible. We never auto-act on a NULL
threshold (silent-failure prevention).

The job is intentionally lightweight: read snapshots, compare, write
state, send Telegram. No external market-data calls beyond CrossTrade
position reads at trigger time.

Usage:
    cd ~/live/ralph-trades-v3/engine
    python -m src.jobs.eval_threshold_monitor [--dry-run] [--no-telegram]

Refs: #336, gotcha #83, gotcha #82 (nt_account_snapshots data source).
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import logging
import os
import sys
from decimal import Decimal
from typing import Any, Optional

import requests
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from src.core.firm_configs import get_profit_target
from src.crosstrade.auth import CrossTradeAuth
from src.crosstrade.client import CrossTradeAPIError, CrossTradeClient
from src.crosstrade.trading import CrossTradeTrader
from src.database.connection import get_db
from src.live._alert_dedup import should_fire_sync as _alert_should_fire_sync

log = logging.getLogger(__name__)

# Telegram config from environment.
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
TELEGRAM_HTTP_TIMEOUT = 10

# Snapshot freshness windows. RTH (US futures regular trading hours, very
# rough) is 13:30–21:00 UTC weekdays. Outside that, NT may be closed and
# AccountItemUpdate stops firing — accept older snapshots so the monitor
# doesn't bail overnight / weekends.
RTH_FRESHNESS_SECONDS = 5 * 60        # 5 min — eval pass detection needs to be fast
OFFHOURS_FRESHNESS_SECONDS = 60 * 60  # 1h — slack for off-hours

# SQL — only consider accounts still in eval. We deliberately do NOT
# include eval_passed / pa_active rows (this is a one-shot transition).
ACCOUNTS_QUERY = text(
    """
    SELECT
        pfa.id,
        pfa.account_name,
        pfa.firm,
        pfa.account_size,
        pfa.current_balance,
        pfa.profit_target_amount,
        pfa.sim_account_id,
        pfa.status,
        snap.id              AS snap_id,
        snap.cash_value      AS snap_cash_value,
        snap.net_liquidation AS snap_net_liquidation,
        snap.observed_at     AS snap_observed_at,
        snap.received_at     AS snap_received_at,
        transition.id        AS transition_id,
        transition.pre_trigger_snapshot_id,
        transition.triggered_at AS transition_triggered_at,
        transition.flatten_confirmed_at AS transition_flatten_confirmed_at
    FROM prop_farm_accounts pfa
    LEFT JOIN nt_latest_account_snapshots snap
      ON snap.account_name = pfa.account_name
    LEFT JOIN LATERAL (
        SELECT id, pre_trigger_snapshot_id, triggered_at, flatten_confirmed_at
          FROM eval_auto_transitions
         WHERE account_id = pfa.id
           AND state IN ('flattening', 'awaiting_settlement')
         ORDER BY id DESC
         LIMIT 1
    ) transition ON TRUE
    WHERE pfa.status = 'eval'
    ORDER BY pfa.id
    """
)

# Strategies pointed at the eval-passed PFA's sim master, plus open-position
# count for the gotcha-#83 refuse-if-open gate.
STRATEGIES_FOR_SIM_QUERY = text(
    """
    SELECT ls.id, ls.is_enabled,
           COUNT(lp.id) FILTER (WHERE lp.closed_at IS NULL) AS open_positions
      FROM live_strategies ls
      LEFT JOIN live_positions lp ON lp.live_strategy_id = ls.id
     WHERE ls.sim_account_id = :sim_account_id
     GROUP BY ls.id, ls.is_enabled
    """
)

MARK_EVAL_PASSED_QUERY = text(
    """
    UPDATE prop_farm_accounts
       SET status = 'eval_passed',
           eval_pass_date = CURRENT_DATE,
           current_balance = :new_balance,
           balance_updated_at = NOW(),
           high_water_mark = GREATEST(COALESCE(high_water_mark, 0), :new_balance),
           updated_at = NOW()
     WHERE id = :account_id
       AND status = 'eval'
    """
)

DISABLE_STRATEGY_QUERY = text(
    """
    UPDATE live_strategies
       SET is_enabled = false,
           updated_at = NOW()
     WHERE id = :strategy_id
       AND is_enabled = true
    """
)

RECONCILE_CANDIDATES_QUERY = text(
    """
    SELECT pfa.id, pfa.account_name, pfa.firm, pfa.account_size,
           pfa.profit_target_amount, pfa.sim_account_id, pfa.status,
           transition.id AS transition_id, transition.pass_txid,
           transition.disabled_strategy_ids,
           snap.id AS snap_id, snap.cash_value AS snap_cash_value,
           snap.observed_at AS snap_observed_at,
           snap.received_at AS snap_received_at
      FROM prop_farm_accounts pfa
      JOIN LATERAL (
          SELECT id, pass_txid, disabled_strategy_ids
            FROM eval_auto_transitions
           WHERE account_id = pfa.id AND state = 'passed'
           ORDER BY id DESC LIMIT 1
      ) transition ON TRUE
      LEFT JOIN nt_latest_account_snapshots snap
        ON snap.account_name = pfa.account_name
     WHERE pfa.status = 'eval_passed'
       AND NOT EXISTS (
           SELECT 1 FROM eval_manual_overrides emo WHERE emo.account_id = pfa.id
       )
     ORDER BY pfa.id
    """
)

# Scan passed accounts from the account table so a failed or missing
# best-effort alert_fires insert cannot erase retry work. The indexed latest
# alert limits repeat pages to one per hour after confirmed delivery.
PENDING_POSTPASS_EXPOSURE_PAGES_QUERY = text(
    """
    SELECT pfa.id, pfa.account_name, pfa.firm, pfa.status,
           latest.delivered AS latest_page_delivered,
           latest.fired_at AS latest_page_at,
           COALESCE(latest.delivered AND latest.fired_at >= NOW() - INTERVAL '1 hour', FALSE)
               AS recently_delivered
      FROM prop_farm_accounts pfa
      LEFT JOIN LATERAL (
          SELECT af.delivered, af.fired_at
            FROM alert_fires af
           WHERE af.alert_type = 'eval_pass_postcommit_broker_exposure'
             AND af.subject_id = pfa.id::text
           ORDER BY af.fired_at DESC, af.id DESC
           LIMIT 1
     ) latest ON TRUE
     WHERE pfa.status = 'eval_passed'
        OR (pfa.status = 'pa_pending'
            AND pfa.eval_pass_date >= ((NOW() AT TIME ZONE 'UTC')::date - 1))
        OR (latest.fired_at IS NOT NULL AND NOT latest.delivered)
     ORDER BY pfa.id
    """
)

LEGACY_FALSE_PASS_QUERY = text(
    """
    SELECT pfa.id, pfa.account_name, pfa.firm, pfa.account_size,
           pfa.profit_target_amount, snap.cash_value, snap.observed_at
      FROM prop_farm_accounts pfa
      LEFT JOIN nt_latest_account_snapshots snap
        ON snap.account_name = pfa.account_name
     WHERE pfa.status = 'eval_passed'
       AND NOT EXISTS (
           SELECT 1 FROM eval_auto_transitions eat WHERE eat.account_id = pfa.id
       )
       AND NOT EXISTS (
           SELECT 1 FROM eval_manual_overrides emo WHERE emo.account_id = pfa.id
       )
    """
)

# Issue #401: self-heal a NULL profit_target_amount when the (firm, account_size)
# resolves to a canonical target in firm_configs.py. Scoped to the single row by
# id AND profit_target_amount IS NULL so we never clobber an operator override.
BACKFILL_PROFIT_TARGET_QUERY = text(
    """
    UPDATE prop_farm_accounts
       SET profit_target_amount = :target_amount,
           updated_at = NOW()
     WHERE id = :account_id
       AND profit_target_amount IS NULL
    """
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Detect eval prop-farm accounts that crossed their profit target and verify broker flatness."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print would-be actions without writing to DB, sending CrossTrade signals, or Telegram alerts.",
    )
    parser.add_argument(
        "--no-telegram",
        action="store_true",
        help="Skip Telegram notifications (warnings, eval-pass alerts, refuse-open alerts).",
    )
    parser.add_argument(
        "--no-crosstrade",
        action="store_true",
        help="Skip CrossTrade broker verification (use when CrossTrade is down or for unit tests).",
    )
    return parser.parse_args()


def to_decimal(value: Any) -> Decimal:
    if value is None:
        return Decimal("0")
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def is_rth(now_utc: dt.datetime) -> bool:
    if now_utc.weekday() >= 5:
        return False
    minutes = now_utc.hour * 60 + now_utc.minute
    return 13 * 60 + 30 <= minutes <= 21 * 60


def freshness_window_seconds(now_utc: dt.datetime) -> int:
    return RTH_FRESHNESS_SECONDS if is_rth(now_utc) else OFFHOURS_FRESHNESS_SECONDS


def snapshot_is_fresh(
    observed_at: Optional[dt.datetime], now_utc: dt.datetime
) -> tuple[bool, Optional[int]]:
    if observed_at is None:
        return False, None
    if observed_at.tzinfo is None:
        observed_at = observed_at.replace(tzinfo=dt.timezone.utc)
    age = (now_utc - observed_at).total_seconds()
    return age <= freshness_window_seconds(now_utc), int(age)


def format_money(value: Decimal) -> str:
    return f"${value:,.2f}"


def send_telegram(message: str, no_telegram: bool) -> None:
    """Send eval-monitor alerts through the shared notification chokepoint."""
    if no_telegram:
        return
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        log.info("telegram_skipped: TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID not configured")
        return

    scripts_dir = os.path.abspath(
        os.path.join(os.path.dirname(__file__), "../../../scripts")
    )
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    from notify import notify

    if "POST-PASS BROKER EXPOSURE NEEDS OPERATOR" in message:
        alert_type, severity = "eval_pass_postcommit_broker_exposure", "CRITICAL"
    elif "EVAL PASS —" in message:
        alert_type, severity = "eval_threshold_passed", "INFO"
    elif "FAILED" in message or " error on " in message:
        alert_type, severity = "eval_threshold_monitor_failure", "CRITICAL"
    else:
        alert_type, severity = "eval_threshold_monitor_warning", "WARNING"
    notify(
        alert_type,
        "-",
        severity,
        message,
        source="engine/src/jobs/eval_threshold_monitor.py",
        parse_mode=None,
        timeout=TELEGRAM_HTTP_TIMEOUT,
    )


def send_postpass_exposure_page(account_id: int, message: str, no_telegram: bool) -> bool:
    """Send and audit a retryable critical page, including missing credentials."""
    scripts_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "../../../scripts"))
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    from notify import notify

    delivered = bool(notify(
            "eval_pass_postcommit_broker_exposure",
            str(account_id),
            "CRITICAL",
            message,
            source="engine/src/jobs/eval_threshold_monitor.py",
            parse_mode=None,
            timeout=TELEGRAM_HTTP_TIMEOUT,
            suppress_telegram=no_telegram,
        ))
    if no_telegram:
        log.error("postpass_exposure_page_suppressed: account_id=%s --no-telegram", account_id)
    return delivered


def postpass_broker_nonflat_proven(reason: Optional[str]) -> bool:
    prefixes = ("open broker positions:", "working broker orders:")
    return any(
        segment.strip().startswith(prefix)
        for segment in (reason or "").split(";")
        for prefix in prefixes
    )


def postpass_broker_page(account_name: str, firm: str, reason: Optional[str]) -> str:
    """Describe only what strict broker reads actually established."""
    detail = reason or "broker read returned an unknown state"
    proven_nonflat = postpass_broker_nonflat_proven(detail)
    if proven_nonflat:
        return (
            f"🚨 EVAL PASS APPLIED — POST-PASS BROKER EXPOSURE NEEDS OPERATOR\n"
            f"Account: {account_name} ({firm})\nReason: {detail}\n"
            "Action: no automatic close was sent; inspect the account and its protective orders."
        )
    return (
        f"⚠️ EVAL PASS APPLIED — POST-PASS BROKER STATE COULD NOT BE VERIFIED\n"
        f"Account: {account_name} ({firm})\nReason: {detail}\n"
        "No conclusion about flatness or exposure is implied. No automatic close was sent; "
        "verify positions and protective orders manually."
    )


def retry_pending_postpass_pages(session, trader, no_telegram: bool) -> int:
    """Recheck passed accounts and retry pages whose audit insert may fail.

    All eval-passed accounts are scanned, so account state remains the durable
    retry source even when both Telegram and best-effort audit writes fail.
    Undelivered fires remain selected across status changes; successful pages
    are rate-limited to one per hour while exposure remains. Read-only broker.
    """
    rows = session.execute(PENDING_POSTPASS_EXPOSURE_PAGES_QUERY).fetchall()
    attempts = 0
    for raw in rows:
        row = dict(raw._mapping)
        account_id = int(row["id"])
        account_name = str(row["account_name"])
        firm = str(row["firm"])
        has_undelivered_page = row.get("latest_page_delivered") is False
        attempts += 1
        try:
            try:
                if trader is None:
                    flat, reason = False, "CrossTrade client unavailable; broker state was not reverified"
                else:
                    flat, reason = asyncio.run(confirm_eval_pass_broker_clear(trader, account_name))
            except Exception as exc:
                flat = False
                exception_type = type(exc).__name__
                reason = f"broker verification raised {exception_type}; current state is unknown"
                log.critical(
                    "postpass_broker_verification_exception: account_id=%s exception_type=%s",
                    account_id, exception_type,
                )
            if not has_undelivered_page and (flat or bool(row.get("recently_delivered"))):
                continue

            if has_undelivered_page:
                page_time = row.get("latest_page_at")
                page_time_text = page_time.isoformat() if page_time is not None else "time unavailable"
                if flat:
                    message = (
                        f"⚠️ PRIOR EVAL-PASS SAFETY PAGE WAS NOT DELIVERED — {account_name} ({firm})\n"
                        f"Original alert time: {page_time_text}. Current strict account reads are flat "
                        "with no working orders. This resolves current exposure; review the missed "
                        "historical alert if needed. No automatic close was sent."
                    )
                elif postpass_broker_nonflat_proven(reason):
                    if row.get("status") in ("eval_passed", "pa_pending"):
                        message = (
                            f"🚨 PRIOR EVAL-PASS SAFETY PAGE STILL REQUIRES ACTION — {account_name} ({firm})\n"
                            f"Original alert time: {page_time_text}. Current strict broker reads confirm "
                            f"non-flat state: {reason}. Current account status: {row.get('status')}. "
                            "Treat this as unresolved post-pass exposure and inspect positions/orders now; "
                            "no automatic close was sent."
                        )
                    else:
                        message = (
                            f"⚠️ PRIOR EVAL-PASS SAFETY PAGE WAS NOT DELIVERED — {account_name} ({firm})\n"
                            f"Original alert time: {page_time_text}. Current verification: {reason}. "
                            f"Current account status: {row.get('status')}. Current non-flat state may "
                            "reflect later trading; verify broker orders and position history manually."
                        )
                else:
                    message = (
                        f"⚠️ PRIOR EVAL-PASS SAFETY PAGE WAS NOT DELIVERED — {account_name} ({firm})\n"
                        f"Original alert time: {page_time_text}. Current broker verification is unavailable: "
                        f"{reason}. Current exposure is unknown. Verify positions and protective orders manually."
                    )
            elif trader is None:
                message = postpass_broker_page(
                    account_name,
                    firm,
                    "CrossTrade client unavailable; broker state was not reverified",
                )
            else:
                message = postpass_broker_page(account_name, firm, reason)
            try:
                if not send_postpass_exposure_page(account_id, message, no_telegram):
                    log.critical("postpass_exposure_page_retry_undelivered: account_id=%s", account_id)
            except Exception as exc:
                log.critical(
                    "postpass_exposure_page_delivery_error: account_id=%s error_type=%s",
                    account_id, type(exc).__name__,
                )
        except Exception as exc:
            log.critical(
                "postpass_exposure_account_retry_failed: account_id=%s error_type=%s",
                account_id, type(exc).__name__,
            )
    return attempts


def should_send_null_target_warning(account_id: int, no_telegram: bool) -> bool:
    """Issue #340 / M1: gate NULL-target Telegram warnings to ≤1/day/account.

    The job runs ~96×/RTH-day. Without dedup, every NULL `profit_target_amount`
    row produces 96 redundant Telegrams per day. We piggyback on the existing
    `alert_dedup` infrastructure (#224) with a 24h window keyed by the
    prop_farm_accounts.id. NULL is NOT the intended steady state — every firm
    in firm-rules.ts FIRM_PROFIT_TARGET (#356) has a real target that the API
    INSERT path auto-populates; a NULL row means the account was created
    out-of-band (e.g. direct SQL) and the operator should set the target.

    Uses the SYNC dedup helper (`should_fire_sync`): this function is called
    once per NULL-target account inside a synchronous loop, and the async
    `should_fire` wrapped in `asyncio.run()` per call reused asyncpg pool
    connections across closed event loops ("attached to a different loop"),
    failing the dedup OPEN for every account after the first and spamming
    every run. See `_alert_dedup.should_fire_sync` for the full root cause.

    Returns False on:
      - `--no-telegram` (caller already opted out — save the DB round-trip)
      - alert_dedup says suppress (already fired within 24h)
    Returns True on first fire and after the 24h window elapses.
    Fail-OPEN: any unexpected exception returns True (better duplicate
    Telegram than lose the warning entirely).

    Exposed as a module-level helper so future writers (e.g. #341's
    mark_eval_passed.py CLI) can reuse the same dedup posture.
    """
    if no_telegram:
        return False
    try:
        return _alert_should_fire_sync(
            "eval_monitor_null_target",
            f"pfa:{account_id}",
            window_minutes=24 * 60,
        )
    except Exception as exc:  # noqa: BLE001 — fail-OPEN per alert_dedup contract
        log.warning(
            "null_target_dedup_check_failed: account_id=%s err=%s — failing OPEN",
            account_id,
            exc,
        )
        return True


def fetch_eval_accounts(session) -> list[dict]:
    result = session.execute(ACCOUNTS_QUERY)
    return [dict(row._mapping) for row in result.fetchall()]


def fetch_strategies_for_sim(session, sim_account_id: Optional[int]) -> list[dict]:
    if sim_account_id is None:
        return []
    result = session.execute(STRATEGIES_FOR_SIM_QUERY, {"sim_account_id": sim_account_id})
    return [dict(row._mapping) for row in result.fetchall()]


def snapshot_is_after_transition(row: dict) -> bool:
    """An executor protective take may only graduate from a newer snapshot."""
    transition_id = row.get("transition_id")
    if transition_id is None:
        return True
    snap_id = row.get("snap_id")
    pre_id = row.get("pre_trigger_snapshot_id")
    received_at = row.get("snap_received_at")
    triggered_at = row.get("transition_triggered_at")
    flatten_confirmed_at = row.get("transition_flatten_confirmed_at")
    observed_at = row.get("snap_observed_at")
    if (
        snap_id is None
        or received_at is None
        or observed_at is None
        or triggered_at is None
        or flatten_confirmed_at is None
    ):
        return False
    if pre_id is not None and int(snap_id) <= int(pre_id):
        return False
    return (
        observed_at > flatten_confirmed_at
        and received_at > flatten_confirmed_at
        and received_at > triggered_at
    )


async def confirm_broker_flat(trader: CrossTradeTrader, account_name: str) -> tuple[bool, Optional[str]]:
    """Confirm the broker has zero open positions for `account_name`.

    Returns (flat, error). On API failure we return (False, error_str)
    so the caller defers the eval-pass transition to the next run — we
    never assume flat on a CrossTrade error.
    """
    try:
        positions = await trader.get_positions(
            account_name=account_name, raise_on_degraded=True
        )
    except CrossTradeAPIError as e:
        return False, f"crosstrade_get_positions_failed: {type(e).__name__}"
    except Exception as e:
        return False, f"crosstrade_get_positions_unexpected: {type(e).__name__}"
    if positions:
        details = ", ".join(f"{p.instrument} net={p.net_pos}" for p in positions)
        return False, f"open broker positions: {details}"
    return True, None


async def confirm_broker_orders_clear(
    trader: CrossTradeTrader, account_name: str,
) -> tuple[bool, Optional[str]]:
    """Fail closed unless CrossTrade reports no active orders for this account."""
    try:
        orders = await trader.get_orders(
            account_name=account_name, raise_on_degraded=True,
        )
    except Exception as e:
        return False, f"crosstrade_get_orders_failed: {type(e).__name__}"
    if orders:
        return False, f"working broker orders: {len(orders)}"
    return True, None


async def confirm_eval_pass_broker_clear(
    trader: CrossTradeTrader, account_name: str,
) -> tuple[bool, Optional[str]]:
    """Gate eval graduation on no exact-account positions or active orders."""
    flat, error = await confirm_broker_flat(trader, account_name)
    if not flat:
        return False, error
    return await confirm_broker_orders_clear(trader, account_name)


def handle_eval_pass(
    session,
    row: dict,
    new_balance: Decimal,
    target_balance: Decimal,
    trader: Optional[CrossTradeTrader],
    args: argparse.Namespace,
) -> str:
    """Run the eval-pass workflow for one account.

    Returns outcome string for the summary counter:
      - "passed"       — full eval-pass workflow applied
      - "refused_open" — sim-master open position, refused per gotcha #83
      - "deferred_broker_open"  — broker has open positions; wait for next run
      - "deferred_broker_error" — CrossTrade unreachable; wait for next run
      - "passed_no_strategies"  — no sim master / no enabled strategies; still flipped
    """
    account_id = row["id"]
    account_name = row["account_name"]
    firm = row["firm"]
    sim_account = row["sim_account_id"]

    # --- Gate A: gotcha #83 — never disable a strategy with an open
    #     live_position row. If any pointed-at strategy has open positions,
    #     refuse the whole transition and alert. Next run re-evaluates.
    strategies = fetch_strategies_for_sim(session, sim_account)
    open_strategies = [s for s in strategies if int(s.get("open_positions") or 0) > 0]
    if open_strategies:
        details = ", ".join(
            f"strategy_id={s['id']} open={s['open_positions']}" for s in open_strategies
        )
        msg = (
            f"⚠️ EVAL-PASS REFUSED — open sim-master position\n"
            f"Account: {account_name} ({firm})\n"
            f"Balance: {format_money(new_balance)} (target {format_money(target_balance)})\n"
            f"Open: {details}\n"
            f"Action: status NOT changed; close positions then next run will re-evaluate."
        )
        log.warning(
            "[REFUSE-OPEN-SIM] #%s %s (%s): %s",
            account_id,
            account_name,
            firm,
            details,
        )
        send_telegram(msg, args.no_telegram)
        return "refused_open"

    # --- Gate B: require a position-flat and working-order-flat broker view.
    # A resting entry can fill after this transaction and become unmanaged
    # when the sim strategies are disabled, so order-read failure also defers.
    if trader is not None and not args.no_crosstrade:
        broker_clear, err = asyncio.run(
            confirm_eval_pass_broker_clear(trader, account_name),
        )
        if not broker_clear:
            outcome = (
                "deferred_broker_error"
                if err and "crosstrade_" in err
                else "deferred_broker_open"
            )
            msg = (
                f"⚠️ EVAL-PASS DEFERRED — broker positions/orders not clear\n"
                f"Account: {account_name} ({firm})\n"
                f"Balance: {format_money(new_balance)} (target {format_money(target_balance)})\n"
                f"Reason: {err}\n"
                f"Action: next monitor run will re-evaluate."
            )
            log.warning(
                "[DEFER-NOT-FLAT] #%s %s (%s): %s",
                account_id,
                account_name,
                firm,
                err,
            )
            send_telegram(msg, args.no_telegram)
            return outcome
    elif args.no_crosstrade:
        log.info(
            "[NO-CROSSTRADE-CHECK] #%s %s (%s): explicit --no-crosstrade",
            account_id,
            account_name,
            firm,
        )
    else:
        log.error(
            "[DEFER-NO-TRADER] #%s %s (%s): CrossTrade unavailable; "
            "automatic pass fails closed",
            account_id,
            account_name,
            firm,
        )
        return "deferred_broker_error"

    # --- Gates clear: flip status and disable strategies.
    disabled: list[int] = []
    if not args.dry_run:
        # Serialize final cash truth with the NinjaTrader snapshot writer and
        # re-read after the potentially slow broker-flat probe. The lock stays
        # held through account, strategy, and ledger commit.
        session.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:account_name))"),
            {"account_name": account_name},
        )
        locked_snapshot = session.execute(
            text(
                """
                SELECT id, cash_value, observed_at, received_at
                  FROM nt_latest_account_snapshots
                 WHERE account_name = :account_name
                """
            ),
            {"account_name": account_name},
        ).fetchone()
        locked_fresh, _age = snapshot_is_fresh(
            locked_snapshot.observed_at if locked_snapshot is not None else None,
            dt.datetime.now(dt.timezone.utc),
        )
        locked_row = {
            **row,
            "snap_id": locked_snapshot.id if locked_snapshot is not None else None,
            "snap_observed_at": (
                locked_snapshot.observed_at if locked_snapshot is not None else None
            ),
            "snap_received_at": (
                locked_snapshot.received_at if locked_snapshot is not None else None
            ),
        }
        if (
            locked_snapshot is None
            or not locked_fresh
            or to_decimal(locked_snapshot.cash_value) < target_balance
            or not snapshot_is_after_transition(locked_row)
        ):
            session.rollback()
            return "deferred_broker_error"
        new_balance = to_decimal(locked_snapshot.cash_value)
        row = locked_row

        # Serialize automatic pass/reconcile/manual-pass ownership for every
        # account sharing this sim master. Manual mark_eval_passed updates the
        # same PFA row, so these row locks also serialize that operator path.
        if sim_account is not None:
            session.execute(
                text(
                    """
                    SELECT id FROM prop_farm_accounts
                     WHERE sim_account_id = :sim_account_id
                     ORDER BY id
                     FOR UPDATE
                    """
                ),
                {"sim_account_id": sim_account},
            ).fetchall()
        rowcount = session.execute(
            MARK_EVAL_PASSED_QUERY,
            {"account_id": account_id, "new_balance": new_balance},
        ).rowcount
        if rowcount != 1:
            # Race: someone else flipped the row between our SELECT and our
            # UPDATE. Bail rather than fire flatten + disables on a row
            # we no longer own.
            msg = (
                f"⚠️ EVAL-PASS RACE — UPDATE rowcount={rowcount}\n"
                f"Account: {account_name} ({firm}) — status likely changed mid-run.\n"
                f"Action: investigate, no flatten or disable performed."
            )
            log.error(
                "[RACE] #%s %s (%s): rowcount=%d on MARK_EVAL_PASSED — aborting workflow",
                account_id,
                account_name,
                firm,
                rowcount,
            )
            send_telegram(msg, args.no_telegram)
            session.rollback()
            return "refused_open"  # treat as refused so counter increments visibly

        try:
            for s in strategies:
                if s.get("is_enabled"):
                    result = session.execute(
                        DISABLE_STRATEGY_QUERY, {"strategy_id": s["id"]}
                    )
                    if result.rowcount == 1:
                        disabled.append(int(s["id"]))
            pass_txid = session.execute(text("SELECT txid_current() AS txid")).fetchone().txid
            transition_id = row.get("transition_id")
            if transition_id is None:
                # Re-read under the sim-master lock. A protective executor may
                # have created a flattening transition after ACCOUNTS_QUERY.
                pending = session.execute(
                    text(
                        """
                        SELECT id FROM eval_auto_transitions
                         WHERE account_id = :account_id
                           AND state IN ('flattening', 'awaiting_settlement')
                         ORDER BY id DESC LIMIT 1
                         FOR UPDATE
                        """
                    ),
                    {"account_id": account_id},
                ).fetchone()
                if pending is not None:
                    session.rollback()
                    log.error(
                        "eval_pass_transition_appeared_mid_run: account_id=%s "
                        "transition_id=%s — rolled back pass and disables",
                        account_id,
                        pending.id,
                    )
                    return "deferred_broker_error"
                transition_id = session.execute(
                    text(
                        """
                        INSERT INTO eval_auto_transitions (
                            account_id, sim_account_id, source, state,
                            target_balance, settled_snapshot_id, settled_cash,
                            disabled_strategy_ids, pass_txid, passed_at
                        ) VALUES (
                            :account_id, :sim_account_id, 'eval_threshold_monitor',
                            'passed', :target_balance, :snapshot_id, :settled_cash,
                            :disabled_ids, :pass_txid, NOW()
                        ) RETURNING id
                        """
                    ),
                    {
                        "account_id": account_id,
                        "sim_account_id": sim_account,
                        "target_balance": target_balance,
                        "snapshot_id": row.get("snap_id"),
                        "settled_cash": new_balance,
                        "disabled_ids": disabled,
                        "pass_txid": pass_txid,
                    },
                ).fetchone().id
            else:
                transition_result = session.execute(
                    text(
                        """
                        UPDATE eval_auto_transitions
                           SET state = 'passed', settled_snapshot_id = :snapshot_id,
                               settled_cash = :settled_cash,
                               disabled_strategy_ids = :disabled_ids,
                               pass_txid = :pass_txid, passed_at = NOW(),
                               updated_at = NOW()
                         WHERE id = :transition_id
                           AND state = 'awaiting_settlement'
                        """
                    ),
                    {
                        "transition_id": transition_id,
                        "snapshot_id": row.get("snap_id"),
                        "settled_cash": new_balance,
                        "disabled_ids": disabled,
                        "pass_txid": pass_txid,
                    },
                )
                if transition_result.rowcount != 1:
                    session.rollback()
                    log.error(
                        "eval_pass_transition_race: account_id=%s transition_id=%s "
                        "rowcount=%s — rolled back pass and disables",
                        account_id,
                        transition_id,
                        transition_result.rowcount,
                    )
                    send_telegram(
                        f"🚨 EVAL PASS TRANSITION RACE — {account_name} was not "
                        "graduated; account/strategy writes rolled back.",
                        args.no_telegram,
                    )
                    return "deferred_broker_error"
            session.commit()
        except SQLAlchemyError as exc:
            # Issue #340 / H1: the BEFORE UPDATE trigger
            # `live_strategies_block_disable_with_open_position` raises
            # when an open `live_positions` row exists for the strategy
            # being disabled — exact gotcha-#83 backstop. The trigger fires
            # AFTER L283's Gate A snapshot because a new position can open
            # in the TOCTOU window between Gate A and this UPDATE. The
            # transaction aborts atomically (no half-state), the
            # MARK_EVAL_PASSED UPDATE is rolled back too, and we emit a
            # per-strategy REFUSE Telegram naming the failed strategy.
            session.rollback()
            log.warning(
                "[REFUSE-TRIGGER] #%s %s (%s): trigger blocked disable — %s",
                account_id,
                account_name,
                firm,
                exc,
            )
            msg = (
                f"⚠️ EVAL-PASS REFUSED — gotcha-#83 trigger raised\n"
                f"Account: {account_name} ({firm})\n"
                f"Balance: {format_money(new_balance)} (target {format_money(target_balance)})\n"
                f"Trigger: {exc}\n"
                f"Action: rolled back. Close positions then next run will re-evaluate."
            )
            send_telegram(msg, args.no_telegram)
            return "refused_open"
    else:
        for s in strategies:
            if s.get("is_enabled"):
                disabled.append(int(s["id"]))

    # Verify the exact broker account again after the state transition. This is
    # read-only: a position can open between Gate B and commit, and
    # flatten_account would cancel its protective OCO before closing it.
    broker_summary = ""
    if trader is not None and not args.no_crosstrade and not args.dry_run:
        flat, flat_error = asyncio.run(confirm_broker_flat(trader, account_name))
        orders_clear, orders_error = asyncio.run(
            confirm_broker_orders_clear(trader, account_name),
        )
        residual_error = "; ".join(
            error for error in (flat_error, orders_error) if error
        )
        if not flat or not orders_clear:
            broker_summary = f"🚨 POST-PASS BROKER EXPOSURE — {residual_error}"
            log.critical(
                "eval_pass_postcommit_broker_exposure: account_id=%s account=%s reason=%s",
                account_id, account_name, residual_error,
            )
            page_delivered = send_postpass_exposure_page(
                int(account_id),
                postpass_broker_page(account_name, firm, residual_error),
                args.no_telegram,
            )
            if not page_delivered:
                log.critical("postpass_exposure_page_undelivered: account_id=%s; monitor will retry", account_id)
        else:
            broker_summary = "broker: flat; no working orders (post-pass verified)"
    elif args.dry_run:
        broker_summary = "broker verification: SKIPPED (dry-run)"
    elif args.no_crosstrade:
        broker_summary = "broker verification: SKIPPED (--no-crosstrade)"
    else:
        broker_summary = "broker verification: SKIPPED (no trader)"

    if disabled:
        disabled_text = "Followers disabled: " + ", ".join(str(i) for i in disabled)
    elif sim_account:
        disabled_text = "Followers disabled: none enabled (already off)"
    else:
        disabled_text = "Followers disabled: no sim master attached"

    prefix = "🧪 DRY-RUN " if args.dry_run else ""
    msg = (
        f"{prefix}🎯 EVAL PASS — {firm} {account_name} crossed "
        f"{format_money(target_balance)} target.\n"
        f"Balance: {format_money(new_balance)}\n"
        f"{disabled_text}\n"
        f"{broker_summary}\n"
        f"Activate PA manually."
    )
    log.warning(
        "[%s] #%s %s (%s): balance=%s target=%s | %s | %s",
        "DRY-PASS" if args.dry_run else "PASS",
        account_id,
        account_name,
        firm,
        format_money(new_balance),
        format_money(target_balance),
        disabled_text,
        broker_summary,
    )
    send_telegram(msg, args.no_telegram)
    return "passed_no_strategies" if not disabled and sim_account is None else "passed"


def reconcile_false_auto_pass(
    session,
    row: dict,
    trader: Optional[CrossTradeTrader],
    args: argparse.Namespace,
) -> str:
    """Reverse only a provenance-backed automatic pass proven below target."""
    account_id = int(row["id"])
    account_name = row["account_name"]
    sim_account_id = row.get("sim_account_id")
    transition_id = int(row["transition_id"])
    target_balance = to_decimal(row["account_size"]) + to_decimal(
        row["profit_target_amount"]
    )
    cash_value = to_decimal(row["snap_cash_value"])

    strategies = fetch_strategies_for_sim(session, sim_account_id)
    if any(int(s.get("open_positions") or 0) > 0 for s in strategies):
        log.warning(
            "[RECONCILE-DEFER-OPEN-SIM] account_id=%s transition_id=%s",
            account_id,
            transition_id,
        )
        return "reconcile_deferred_open"

    if trader is not None and not args.no_crosstrade:
        flat, err = asyncio.run(confirm_broker_flat(trader, account_name))
        if not flat:
            log.warning(
                "[RECONCILE-DEFER-BROKER] account_id=%s transition_id=%s reason=%s",
                account_id,
                transition_id,
                err,
            )
            return "reconcile_deferred_open"
    elif not args.no_crosstrade:
        return "reconcile_deferred_open"

    disabled_ids = [int(v) for v in (row.get("disabled_strategy_ids") or [])]
    pass_txid = row.get("pass_txid")
    if not disabled_ids or pass_txid is None:
        detail = (
            f"missing pass provenance: disabled_ids={disabled_ids} "
            f"pass_txid={pass_txid}"
        )
        log.error(
            "eval_false_pass_reconcile_ambiguous: account_id=%s transition_id=%s %s",
            account_id,
            transition_id,
            detail,
        )
        send_telegram(
            f"🚨 FALSE EVAL PASS NEEDS OPERATOR — {account_name}: {detail}. "
            "No state changed.",
            args.no_telegram,
        )
        return "reconcile_ambiguous"

    shared_pass = session.execute(
        text(
            """
            SELECT 1
              FROM eval_auto_transitions eat
              JOIN prop_farm_accounts other ON other.id = eat.account_id
             WHERE eat.state = 'passed'
               AND eat.id <> :transition_id
               AND other.sim_account_id = :sim_account_id
             LIMIT 1
            """
        ),
        {"transition_id": transition_id, "sim_account_id": sim_account_id},
    ).fetchone()
    if shared_pass is not None:
        log.error(
            "eval_false_pass_reconcile_shared_sim: account_id=%s sim_account_id=%s",
            account_id,
            sim_account_id,
        )
        send_telegram(
            f"🚨 FALSE EVAL PASS NEEDS OPERATOR — {account_name}: another "
            f"unreconciled pass shares sim account {sim_account_id}. No state changed.",
            args.no_telegram,
        )
        return "reconcile_ambiguous"

    for strategy_id in disabled_ids:
        audit = session.execute(
            text(
                """
                SELECT txid,
                       (before_state->>'is_enabled')::boolean AS before_enabled,
                       (after_state->>'is_enabled')::boolean AS after_enabled
                  FROM live_strategies_audit
                 WHERE row_id = :strategy_id
                   AND changed_columns @> ARRAY['is_enabled']::text[]
                 ORDER BY id DESC LIMIT 1
                """
            ),
            {"strategy_id": strategy_id},
        ).fetchone()
        if (
            audit is None
            or int(audit.txid) != int(pass_txid)
            or audit.before_enabled is not True
            or audit.after_enabled is not False
        ):
            log.error(
                "eval_false_pass_reconcile_audit_mismatch: account_id=%s "
                "transition_id=%s strategy_id=%s pass_txid=%s audit=%s",
                account_id,
                transition_id,
                strategy_id,
                pass_txid,
                audit,
            )
            send_telegram(
                f"🚨 FALSE EVAL PASS NEEDS OPERATOR — {account_name}: "
                f"strategy {strategy_id} audit no longer matches pass tx {pass_txid}. "
                "No state changed.",
                args.no_telegram,
            )
            return "reconcile_ambiguous"

    if args.dry_run:
        log.warning(
            "[DRY-RECONCILE] account_id=%s transition_id=%s cash=%s target=%s ids=%s",
            account_id,
            transition_id,
            cash_value,
            target_balance,
            disabled_ids,
        )
        return "reconciled"

    try:
        # Serialize final cash truth with the NinjaTrader snapshot writer, then
        # re-read under the lock. No newer snapshot can arrive until this
        # transaction commits or rolls back.
        session.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:account_name))"),
            {"account_name": account_name},
        )
        latest_snapshot = session.execute(
            text(
                """
                SELECT id, cash_value, observed_at, received_at
                  FROM nt_latest_account_snapshots
                 WHERE account_name = :account_name
                """
            ),
            {"account_name": account_name},
        ).fetchone()
        final_fresh, _age = snapshot_is_fresh(
            latest_snapshot.observed_at if latest_snapshot is not None else None,
            dt.datetime.now(dt.timezone.utc),
        )
        if (
            latest_snapshot is None
            or not final_fresh
            or to_decimal(latest_snapshot.cash_value) >= target_balance
        ):
            session.rollback()
            return "reconcile_deferred_open"
        cash_value = to_decimal(latest_snapshot.cash_value)

        # Lock every sibling PFA before deciding whether this sim master may
        # trade again. This serializes automatic and manual pass transitions.
        sibling_accounts = session.execute(
            text(
                """
                SELECT id, status
                  FROM prop_farm_accounts
                 WHERE sim_account_id = :sim_account_id
                 ORDER BY id
                 FOR UPDATE
                """
            ),
            {"sim_account_id": sim_account_id},
        ).fetchall()
        protected_siblings = [
            sibling.id
            for sibling in sibling_accounts
            if int(sibling.id) != account_id and sibling.status == "eval_passed"
        ]
        if protected_siblings:
            session.rollback()
            send_telegram(
                f"🚨 FALSE EVAL PASS NEEDS OPERATOR — {account_name}: sim account "
                f"{sim_account_id} still protects passed account(s) "
                f"{protected_siblings}. No state changed.",
                args.no_telegram,
            )
            return "reconcile_ambiguous"

        locked_strategies = session.execute(
            text(
                """
                SELECT id, sim_account_id, is_enabled
                  FROM live_strategies
                 WHERE id = ANY(:strategy_ids)
                 ORDER BY id
                 FOR UPDATE
                """
            ),
            {"strategy_ids": disabled_ids},
        ).fetchall()
        locked_by_id = {int(strategy.id): strategy for strategy in locked_strategies}
        if set(locked_by_id) != set(disabled_ids) or any(
            strategy.sim_account_id != sim_account_id or strategy.is_enabled is not False
            for strategy in locked_by_id.values()
        ):
            session.rollback()
            send_telegram(
                f"🚨 FALSE EVAL PASS NEEDS OPERATOR — {account_name}: strategy "
                "identity/state changed before restore. No state changed.",
                args.no_telegram,
            )
            return "reconcile_ambiguous"

        # Locks above prevent a newer disable/reassignment from landing between
        # provenance proof and the enabling writes. Re-read the latest audits
        # inside the locked transaction rather than trusting the earlier snapshot.
        for strategy_id in disabled_ids:
            audit = session.execute(
                text(
                    """
                    SELECT txid,
                           (before_state->>'is_enabled')::boolean AS before_enabled,
                           (after_state->>'is_enabled')::boolean AS after_enabled
                      FROM live_strategies_audit
                     WHERE row_id = :strategy_id
                       AND changed_columns @> ARRAY['is_enabled']::text[]
                     ORDER BY id DESC LIMIT 1
                    """
                ),
                {"strategy_id": strategy_id},
            ).fetchone()
            if (
                audit is None
                or int(audit.txid) != int(pass_txid)
                or audit.before_enabled is not True
                or audit.after_enabled is not False
            ):
                session.rollback()
                send_telegram(
                    f"🚨 FALSE EVAL PASS NEEDS OPERATOR — {account_name}: "
                    f"strategy {strategy_id} provenance changed before restore. "
                    "No state changed.",
                    args.no_telegram,
                )
                return "reconcile_ambiguous"

        account_result = session.execute(
            text(
                """
                UPDATE prop_farm_accounts
                   SET status = 'eval', eval_pass_date = NULL,
                       current_balance = :cash_value,
                       balance_updated_at = NOW(), updated_at = NOW()
                 WHERE id = :account_id AND status = 'eval_passed'
                """
            ),
            {"account_id": account_id, "cash_value": cash_value},
        )
        if account_result.rowcount != 1:
            session.rollback()
            return "reconcile_ambiguous"

        reenabled: list[int] = []
        for strategy_id in disabled_ids:
            result = session.execute(
                text(
                    """
                    UPDATE live_strategies ls
                       SET is_enabled = true, updated_at = NOW()
                     WHERE ls.id = :strategy_id
                       AND ls.is_enabled = false
                       AND NOT EXISTS (
                           SELECT 1 FROM live_positions lp
                            WHERE lp.live_strategy_id = ls.id AND lp.closed_at IS NULL
                       )
                    """
                ),
                {"strategy_id": strategy_id},
            )
            if result.rowcount != 1:
                raise SQLAlchemyError(
                    f"strategy {strategy_id} was not safely re-enabled"
                )
            reenabled.append(strategy_id)

        transition_result = session.execute(
            text(
                """
                UPDATE eval_auto_transitions
                   SET state = 'reconciled_below_target',
                       settled_snapshot_id = :snapshot_id,
                       settled_cash = :cash_value,
                       reenabled_strategy_ids = :reenabled,
                       completed_at = NOW(), updated_at = NOW()
                 WHERE id = :transition_id AND state = 'passed'
                """
            ),
            {
                "transition_id": transition_id,
                "snapshot_id": latest_snapshot.id,
                "cash_value": cash_value,
                "reenabled": reenabled,
            },
        )
        if transition_result.rowcount != 1:
            session.rollback()
            send_telegram(
                f"🚨 FALSE EVAL PASS RECONCILE RACE — {account_name}: ledger "
                "ownership changed; account/strategy writes rolled back.",
                args.no_telegram,
            )
            return "reconcile_ambiguous"
        session.commit()
    except SQLAlchemyError:
        session.rollback()
        raise

    log.error(
        "eval_false_pass_reconciled: account_id=%s transition_id=%s cash=%s "
        "target=%s reenabled=%s",
        account_id,
        transition_id,
        cash_value,
        target_balance,
        disabled_ids,
    )
    send_telegram(
        f"🚨 FALSE EVAL PASS RECONCILED — {account_name} returned to eval.\n"
        f"Settled cash: {format_money(cash_value)} below {format_money(target_balance)}.\n"
        f"Strategies restored: {', '.join(str(v) for v in disabled_ids)}",
        args.no_telegram,
    )
    return "reconciled"


def run(args: argparse.Namespace) -> int:
    now_utc = dt.datetime.now(dt.timezone.utc)
    log.info(
        "eval_threshold_monitor_starting: dry_run=%s no_telegram=%s no_crosstrade=%s now=%s",
        args.dry_run,
        args.no_telegram,
        args.no_crosstrade,
        now_utc.isoformat(timespec="seconds"),
    )

    # CrossTrade trader (None when --no-crosstrade or instantiation fails).
    trader: Optional[CrossTradeTrader] = None
    if not args.no_crosstrade:
        try:
            ct_auth = CrossTradeAuth()
            ct_client = CrossTradeClient(ct_auth)
            trader = CrossTradeTrader(ct_client)
        except Exception as e:
            log.error(
                "crosstrade_init_failed: %s — automatic pass/reconcile will defer "
                "(fail-closed)",
                e,
            )
            trader = None

    counters = {
        "checked": 0,
        "skipped_stale": 0,
        "skipped_no_target": 0,
        "backfilled_target": 0,
        "below_target": 0,
        "passed": 0,
        "passed_no_strategies": 0,
        "refused_open": 0,
        "deferred_broker_open": 0,
        "deferred_broker_error": 0,
        "reconciled": 0,
        "reconcile_deferred_open": 0,
        "reconcile_ambiguous": 0,
        "legacy_false_pass": 0,
        "errors": 0,
    }

    try:
        with get_db() as session:
            if not args.dry_run:
                try:
                    retry_pending_postpass_pages(session, trader, args.no_telegram)
                except Exception as exc:
                    counters["errors"] += 1
                    log.error("postpass_exposure_page_retry_failed: %s", type(exc).__name__)
                    try:
                        session.rollback()
                    except Exception as rollback_exc:
                        log.critical(
                            "postpass_retry_query_rollback_failed: %s",
                            type(rollback_exc).__name__,
                        )
            try:
                rows = fetch_eval_accounts(session)
            except Exception as exc:
                log.exception("fetch_eval_accounts_failed: %s", exc)
                send_telegram(
                    f"⚠️ eval_threshold_monitor FAILED at fetch_eval_accounts: {exc}",
                    args.no_telegram,
                )
                return 1

            if not rows:
                log.info("no_eval_accounts_found — continuing reconciliation scan")
            else:
                log.info("fetched_eval_accounts: count=%d", len(rows))

            for row in rows:
                counters["checked"] += 1
                account_id = row["id"]
                account_name = row["account_name"]
                firm = row["firm"]
                try:
                    target_amount = row.get("profit_target_amount")
                    if target_amount is None:
                        # Issue #401: accounts deployed via the direct-SQL path
                        # (FindStrategy / manual atomic 3-row INSERT) skip the
                        # API auto-populate, so profit_target_amount lands NULL.
                        # Before skipping, try to derive the canonical target
                        # from firm_configs.py (single source of truth). If it
                        # resolves, self-heal the row in place and proceed with
                        # the eval-pass check — a NULL target must NOT make an
                        # eval account un-passable (real trading-safety gap).
                        derived = get_profit_target(firm, int(row["account_size"]))
                        if derived is not None:
                            counters["backfilled_target"] += 1
                            log.warning(
                                "[BACKFILL-NULL-TARGET] #%s %s (%s) size=%s → %s "
                                "(deployed via direct-SQL, #401)",
                                account_id,
                                account_name,
                                firm,
                                row["account_size"],
                                derived,
                            )
                            if not args.dry_run:
                                session.execute(
                                    BACKFILL_PROFIT_TARGET_QUERY,
                                    {
                                        "account_id": account_id,
                                        "target_amount": derived,
                                    },
                                )
                                session.commit()
                            target_amount = derived
                            # fall through to the threshold check below
                        else:
                            counters["skipped_no_target"] += 1
                            log.warning(
                                "[SKIP-NULL-TARGET] #%s %s (%s) size=%s — no canonical "
                                "target in firm_configs.py",
                                account_id,
                                account_name,
                                firm,
                                row["account_size"],
                            )
                            # Issue #340 / M1: dedup to ≤1/day/account so a
                            # genuinely-unknown (firm, size) doesn't spam ~96
                            # messages per RTH-day. `alert_dedup` already exists
                            # for exactly this pattern (#224).
                            if should_send_null_target_warning(account_id, args.no_telegram):
                                msg = (
                                    f"⚠️ eval_threshold_monitor: {account_name} ({firm}, "
                                    f"size={row['account_size']}) has profit_target_amount=NULL "
                                    f"and no canonical target in firm_configs.py — set it via "
                                    f"UPDATE prop_farm_accounts."
                                )
                                send_telegram(msg, args.no_telegram)
                            continue

                    snap_observed = row["snap_observed_at"]
                    fresh, age_s = snapshot_is_fresh(snap_observed, now_utc)
                    if not fresh:
                        counters["skipped_stale"] += 1
                        if snap_observed is None:
                            reason = "no NT snapshot found"
                        else:
                            try:
                                obs_iso = snap_observed.isoformat()
                            except AttributeError:
                                obs_iso = str(snap_observed)
                            reason = (
                                f"NT snapshot stale: age={age_s}s "
                                f"> window={freshness_window_seconds(now_utc)}s "
                                f"(observed_at={obs_iso})"
                            )
                        log.info(
                            "[SKIP-STALE] #%s %s (%s): %s",
                            account_id,
                            account_name,
                            firm,
                            reason,
                        )
                        # Stale-snapshot is normal off-hours; don't spam Telegram.
                        continue

                    new_balance = to_decimal(row["snap_cash_value"])
                    target_balance = to_decimal(row["account_size"]) + to_decimal(
                        target_amount
                    )

                    if not snapshot_is_after_transition(row):
                        counters["skipped_stale"] += 1
                        log.info(
                            "[SKIP-PRE-FLATTEN-SNAPSHOT] #%s %s transition_id=%s "
                            "snapshot_id=%s pre_trigger_snapshot_id=%s",
                            account_id,
                            account_name,
                            row.get("transition_id"),
                            row.get("snap_id"),
                            row.get("pre_trigger_snapshot_id"),
                        )
                        continue

                    if new_balance < target_balance:
                        counters["below_target"] += 1
                        log.info(
                            "[BELOW] #%s %s (%s): balance=%s target=%s (Δ%s)",
                            account_id,
                            account_name,
                            firm,
                            format_money(new_balance),
                            format_money(target_balance),
                            format_money(new_balance - target_balance),
                        )
                        continue

                    # Target reached.
                    log.warning(
                        "[REACHED] #%s %s (%s): balance=%s >= target=%s — entering pass workflow",
                        account_id,
                        account_name,
                        firm,
                        format_money(new_balance),
                        format_money(target_balance),
                    )
                    outcome = handle_eval_pass(
                        session,
                        row,
                        new_balance,
                        target_balance,
                        trader,
                        args,
                    )
                    counters[outcome] = counters.get(outcome, 0) + 1
                except Exception as exc:
                    counters["errors"] += 1
                    msg = (
                        f"#{account_id} {account_name} ({firm}): "
                        f"{type(exc).__name__}: {exc}"
                    )
                    log.exception("[ERR] %s", msg)
                    send_telegram(
                        f"⚠️ eval_threshold_monitor error on {account_name} ({firm}): {exc}",
                        args.no_telegram,
                    )
                    continue

            # #1580: only provenance-backed automatic passes are reversible.
            try:
                reconcile_rows = [
                    dict(r._mapping)
                    for r in session.execute(RECONCILE_CANDIDATES_QUERY).fetchall()
                ]
                for row in reconcile_rows:
                    fresh, _age = snapshot_is_fresh(row.get("snap_observed_at"), now_utc)
                    target = to_decimal(row["account_size"]) + to_decimal(
                        row["profit_target_amount"]
                    )
                    if not fresh or to_decimal(row.get("snap_cash_value")) >= target:
                        continue
                    outcome = reconcile_false_auto_pass(
                        session, row, trader, args
                    )
                    counters[outcome] = counters.get(outcome, 0) + 1
                    if outcome == "reconcile_ambiguous":
                        counters["errors"] += 1
            except Exception as exc:
                counters["errors"] += 1
                log.exception("eval_false_pass_reconcile_failed: %s", exc)
                send_telegram(
                    f"🚨 eval false-pass reconciliation FAILED: {exc}",
                    args.no_telegram,
                )

            # Legacy automatic/manual provenance cannot be reconstructed safely.
            try:
                for raw in session.execute(LEGACY_FALSE_PASS_QUERY).fetchall():
                    row = dict(raw._mapping)
                    fresh, _age = snapshot_is_fresh(row.get("observed_at"), now_utc)
                    target = to_decimal(row["account_size"]) + to_decimal(
                        row["profit_target_amount"]
                    )
                    cash = to_decimal(row.get("cash_value"))
                    if fresh and cash < target:
                        counters["legacy_false_pass"] += 1
                        log.error(
                            "legacy_unproven_eval_pass: account_id=%s account=%s "
                            "cash=%s target=%s — alert only",
                            row["id"], row["account_name"], cash, target,
                        )
                        send_telegram(
                            f"🚨 LEGACY UNPROVEN EVAL PASS — {row['account_name']} "
                            f"settled cash {format_money(cash)} is below "
                            f"{format_money(target)} and no automatic/manual provenance exists. "
                            "No state changed; operator review required.",
                            args.no_telegram,
                        )
            except Exception as exc:
                counters["errors"] += 1
                log.exception("legacy_eval_pass_scan_failed: %s", exc)
    except Exception as exc:
        log.exception("fatal_error: %s", exc)
        send_telegram(
            f"⚠️ eval_threshold_monitor FAILED (fatal): {exc}",
            args.no_telegram,
        )
        return 1
    finally:
        if trader is not None:
            try:
                asyncio.run(trader.client.close())
            except Exception:
                pass

    log.info(
        "eval_threshold_monitor_complete: %s",
        " ".join(f"{k}={v}" for k, v in counters.items()),
    )
    return 0 if counters["errors"] == 0 else 1


def main() -> int:
    args = parse_args()
    return run(args)


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )
    from src.utils.log_hygiene import apply_log_hygiene

    apply_log_hygiene()  # #2117: no httpx request URLs at INFO
    sys.exit(main())
