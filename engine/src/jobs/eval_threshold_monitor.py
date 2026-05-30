"""
Eval Account Threshold Monitor — issue #336

Polls every active eval prop_farm_accounts row. When `current_balance`
crosses `account_size + profit_target_amount` on a closed-P&L basis (zero
open positions on the broker account AND zero open live_positions on the
sim master), the account is:

  1. Marked `status='eval_passed'`, `eval_pass_date=NOW()`.
  2. Every `live_strategies.is_enabled=false` on rows joining to the
     PFA's sim master.
  3. CrossTrade `flatten_account` fired against the broker account
     (defense-in-depth; the pre-check should already have confirmed flat).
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
        snap.cash_value      AS snap_cash_value,
        snap.net_liquidation AS snap_net_liquidation,
        snap.observed_at     AS snap_observed_at
    FROM prop_farm_accounts pfa
    LEFT JOIN LATERAL (
        SELECT cash_value, net_liquidation, observed_at
          FROM nt_account_snapshots
         WHERE account_name = pfa.account_name
         ORDER BY observed_at DESC
         LIMIT 1
    ) snap ON TRUE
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
        description="Detect eval prop-farm accounts that crossed their profit target and auto-flatten followers."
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
        help="Skip CrossTrade flatten_account call (use when CrossTrade is down or for unit tests).",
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
    """POST to Telegram with HTTP-code branching.

    feedback_curl_silent_telegram_failure.md — never trust requests.post()
    silently. Capture status_code and log loudly on non-200.

    Issue #340 / M3: do NOT set parse_mode. No message constructed by this
    module uses HTML formatting; a stray `<` from a CrossTrade error body,
    instrument name, or `exc` repr would otherwise cause Telegram to return
    400 and the message would be silently lost (the operator never sees the
    eval-pass / refuse alert that the message was supposed to carry).
    """
    if no_telegram:
        return
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        log.info("telegram_skipped: TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID not configured")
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


async def confirm_broker_flat(trader: CrossTradeTrader, account_name: str) -> tuple[bool, Optional[str]]:
    """Confirm the broker has zero open positions for `account_name`.

    Returns (flat, error). On API failure we return (False, error_str)
    so the caller defers the eval-pass transition to the next run — we
    never assume flat on a CrossTrade error.
    """
    try:
        positions = await trader.get_positions(account_name=account_name)
    except CrossTradeAPIError as e:
        return False, f"crosstrade_get_positions_failed: {e}"
    except Exception as e:
        return False, f"crosstrade_get_positions_unexpected: {type(e).__name__}: {e}"
    if positions:
        details = ", ".join(f"{p.instrument} net={p.net_pos}" for p in positions)
        return False, f"open broker positions: {details}"
    return True, None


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

    # --- Gate B: confirm broker is flat. Required by the issue spec: only
    #     trigger on closed-P&L basis. If we can't confirm (open positions
    #     OR CrossTrade unreachable), defer to next run.
    if trader is not None and not args.no_crosstrade:
        flat, err = asyncio.run(confirm_broker_flat(trader, account_name))
        if not flat:
            outcome = (
                "deferred_broker_error"
                if err and "crosstrade_" in err
                else "deferred_broker_open"
            )
            msg = (
                f"⚠️ EVAL-PASS DEFERRED — broker not flat\n"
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
    else:
        log.info(
            "[NO-CROSSTRADE-CHECK] #%s %s (%s): skipping broker-flat gate (--no-crosstrade or trader unavailable)",
            account_id,
            account_name,
            firm,
        )

    # --- Gates clear: flip status, disable strategies, fire flatten.
    disabled: list[int] = []
    if not args.dry_run:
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
                    session.execute(
                        DISABLE_STRATEGY_QUERY, {"strategy_id": s["id"]}
                    )
                    disabled.append(int(s["id"]))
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

    # Fire CrossTrade flatten_account (defense-in-depth; broker should be flat).
    flatten_summary = ""
    if trader is not None and not args.no_crosstrade and not args.dry_run:
        try:
            flatten_result = asyncio.run(trader.flatten_account(account_name))
            if flatten_result["ok"]:
                if flatten_result["flattened"] == 0:
                    flatten_summary = "flatten: already flat"
                else:
                    flatten_summary = (
                        f"flatten: sent {flatten_result['flattened']} closeposition(s)"
                    )
            else:
                flatten_summary = (
                    f"flatten: PARTIAL ({flatten_result['flattened']} ok, "
                    f"{flatten_result['failed']} failed)"
                )
        except Exception as e:
            log.error(
                "flatten_account_call_failed: account=%s error=%s",
                account_name,
                str(e),
            )
            flatten_summary = f"flatten: ERROR ({type(e).__name__})"
    elif args.dry_run:
        flatten_summary = "flatten: SKIPPED (dry-run)"
    elif args.no_crosstrade:
        flatten_summary = "flatten: SKIPPED (--no-crosstrade)"
    else:
        flatten_summary = "flatten: SKIPPED (no trader)"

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
        f"{flatten_summary}\n"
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
        flatten_summary,
    )
    send_telegram(msg, args.no_telegram)
    return "passed_no_strategies" if not disabled and sim_account is None else "passed"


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
            log.warning(
                "crosstrade_init_failed: %s — broker-flat gate will be skipped",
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
        "errors": 0,
    }

    try:
        with get_db() as session:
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
                log.info("no_eval_accounts_found")
                return 0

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
    sys.exit(main())
