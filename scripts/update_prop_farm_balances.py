#!/usr/bin/env python3
"""
Auto-update prop farm account balances from NT broker truth.

V2 (issues #201, #200):
  - Source of truth is nt_account_snapshots (NT AccountItem.CashValue), not
    live_positions.realized_pnl on the sim master. The follower fills via
    a different broker with different slippage (gotcha #83) — sim P&L was
    always inflated, never deflated.
  - Keys on account_name, NOT sim_account_id. PA accounts without a sim
    master (e.g. BX-M103090052061) get balances populated naturally.
  - Stale snapshot (>30 min RTH / 2h off-hours) → row skipped with warning,
    never silently inflated.
  - Auto-blown (issue #200): when balance falls below the firm-specific
    daily-loss-limit floor OR the trailing-DD floor, flips status='blown'
    + blown_date=today AND disables every live_strategies row pointed at
    the PFA's sim_account_id. Refuses + Telegram-alerts on any open
    live_positions for those strategies (gotcha #83).
  - Telegram summary names account, firm, balance delta, and the strategy
    IDs disabled on auto-blown.

This script replicates the UPDATE logic from
`PATCH /api/prop-farm/accounts/:id/balance` (api/src/routes/prop-farm.ts).
If you change one, change the other (CLAUDE.md gotcha #79).

Usage:
  cd ~/live/ralph-trades-v3/engine
  python ../scripts/update_prop_farm_balances.py [--dry-run] [--no-telegram]

Issues: #200, #201 (was #177)
"""

import argparse
import datetime as dt
import logging
import os
import re
import sys
from decimal import Decimal
from typing import Optional

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "engine"))

from notify import notify

from sqlalchemy import text  # noqa: E402

from src.database.connection import get_db  # noqa: E402

logger = logging.getLogger(__name__)

# Telegram config from environment.
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

# Safety guards. The PA-account upper bound (account_size + $10K) catches
# bugs that would otherwise propagate a wildly inflated balance into the
# dashboard / payout logic. The lower bound — distinct from the auto-blown
# floor — is a paranoia rail, not the breach trigger; auto-blown logic
# uses firm-config trailing_drawdown for the actual breach signal.
SANITY_CEILING_DELTA = Decimal("10000")
SANITY_FLOOR_DELTA = Decimal("10000")  # was $5K — relaxed; auto-blown owns breach detection

# Snapshot freshness windows. RTH (US futures regular trading hours, very
# rough) is 13:30–21:00 UTC weekdays. Outside that, NT may be closed and
# AccountItemUpdate stops firing — accept older snapshots so the script
# doesn't bail on Saturdays.
RTH_FRESHNESS_SECONDS = 30 * 60        # 30 min
OFFHOURS_FRESHNESS_SECONDS = 2 * 60 * 60  # 2h

ACCOUNTS_QUERY = text("""
    SELECT
        pfa.id,
        pfa.account_name,
        pfa.firm,
        pfa.account_size,
        pfa.apex_trail_type,
        pfa.current_balance,
        pfa.high_water_mark,
        pfa.sim_account_id,
        pfa.status,
        pfa.pa_activation_date,
        pfa.eval_start_date,
        pfa.created_at,
        snap.cash_value          AS snap_cash_value,
        snap.net_liquidation     AS snap_net_liquidation,
        (SELECT MAX(hist.net_liquidation)
          FROM nt_account_snapshots_all hist
          WHERE hist.account_name = pfa.account_name
            AND hist.observed_at >= pfa.created_at) AS historical_net_liquidation_peak,
        snap.observed_at         AS snap_observed_at,
        snap.received_at         AS snap_received_at,
        COALESCE(
            (SELECT SUM(amount) FROM prop_farm_payouts pfp WHERE pfp.account_id = pfa.id),
            0
        ) AS total_payouts
    FROM prop_farm_accounts pfa
    LEFT JOIN nt_latest_account_snapshots snap
      ON snap.account_name = pfa.account_name
    WHERE pfa.status NOT IN ('blown', 'closed', 'payout_received')
      AND (:account_id IS NULL OR pfa.id = :account_id)
    ORDER BY pfa.id
""")

UPDATE_QUERY = text("""
    UPDATE prop_farm_accounts
    SET current_balance = :new_balance,
        balance_updated_at = NOW(),
        high_water_mark = GREATEST(COALESCE(high_water_mark, 0), :new_high_water_mark),
        updated_at = NOW()
    WHERE id = :account_id
""")

MARK_BLOWN_QUERY = text("""
    UPDATE prop_farm_accounts
    SET status = 'blown',
        blown_date = CURRENT_DATE,
        current_balance = :new_balance,
        high_water_mark = CASE
            WHEN :new_high_water_mark IS NULL THEN high_water_mark
            ELSE GREATEST(COALESCE(high_water_mark, 0), :new_high_water_mark)
        END,
        balance_updated_at = NOW(),
        updated_at = NOW()
    WHERE id = :account_id
""")

# Strategies pointed at the blown PFA's sim master. Used for both the
# open-position check (refuse + alert) and the disable cascade (auto-blown).
STRATEGIES_FOR_SIM_QUERY = text("""
    SELECT ls.id, ls.is_enabled,
           COUNT(lp.id) FILTER (WHERE lp.closed_at IS NULL) AS open_positions
      FROM live_strategies ls
      LEFT JOIN live_positions lp ON lp.live_strategy_id = ls.id
     WHERE ls.sim_account_id = :sim_account_id
     GROUP BY ls.id, ls.is_enabled
""")

DISABLE_STRATEGY_QUERY = text("""
    UPDATE live_strategies
    SET is_enabled = false,
        updated_at = NOW()
    WHERE id = :strategy_id
""")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Auto-update prop farm account balances from NT broker truth.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print computed balances and would-be auto-blown actions without writing to DB or sending Telegram messages.",
    )
    parser.add_argument(
        "--no-telegram",
        action="store_true",
        help="Skip Telegram notifications (errors, summary, auto-blown alerts).",
    )
    parser.add_argument(
        "--account-id", type=int, default=None,
        help="Process only this prop_farm_accounts.id (attended reconciliation).",
    )
    return parser.parse_args()


def to_decimal(value) -> Decimal:
    """Coerce a Postgres numeric / int / Decimal / None into Decimal."""
    if value is None:
        return Decimal("0")
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def is_rth(now_utc: dt.datetime) -> bool:
    """Rough RTH check — Mon–Fri 13:30–21:00 UTC (US futures session)."""
    if now_utc.weekday() >= 5:  # Sat/Sun
        return False
    minutes = now_utc.hour * 60 + now_utc.minute
    return 13 * 60 + 30 <= minutes <= 21 * 60


def freshness_window_seconds(now_utc: dt.datetime) -> int:
    return RTH_FRESHNESS_SECONDS if is_rth(now_utc) else OFFHOURS_FRESHNESS_SECONDS


def snapshot_is_fresh(observed_at, now_utc: dt.datetime) -> tuple[bool, Optional[int]]:
    """Return (is_fresh, age_seconds). is_fresh=False when observed_at is None or older than the freshness window."""
    if observed_at is None:
        return False, None
    if observed_at.tzinfo is None:
        observed_at = observed_at.replace(tzinfo=dt.timezone.utc)
    age = (now_utc - observed_at).total_seconds()
    return age <= freshness_window_seconds(now_utc), int(age)


def _get_account_config(firm: str, account_size: int):
    """Return an account-config object exposing .account_size,
    .trailing_drawdown, .daily_loss_limit. Apex lives in APEX_V4_ACCOUNTS
    (it's the native discovery target, not in ALL_FIRM_CONFIGS); every
    other firm goes through firm_configs.get_firm_config(). Returns None
    if firm/size is unknown."""
    try:
        if firm == "apex":
            # Lazy import — APEX_V4_ACCOUNTS is independent of DB.
            from src.core.apex import APEX_V4_ACCOUNTS

            return APEX_V4_ACCOUNTS.get(account_size)
        from src.core.firm_configs import get_firm_config

        return get_firm_config(firm, account_size)
    except Exception:
        return None


def get_firm_drawdown_floor(
    firm: str,
    account_size: int,
    high_water_mark: Optional[Decimal] = None,
) -> Optional[Decimal]:
    """Return the TRAILING-drawdown floor for the given firm/size, or None if
    unknown.

    #398 hardening — this is now trailing-aware and lock-capped, matching the
    #387 real-balance gate (engine/src/live/risk.py) and the #404 Bulenox
    floor-lock semantics. Previously it returned the STATIC initial floor
    `account_size - trailing_drawdown`, which disagreed with the executor's
    risk gate on what "blown" means.

    Floor model (per trade tick, on the EOD balance the script sees):

        raw_floor = high_water_mark - trailing_drawdown

    For firms that LOCK their floor (`lock_drawdown_after > 0`, e.g. Bulenox
    locks at start+$100; TradeDay/BlueGuardian freeze at start with `== 1`),
    the floor never rises above `account_size + lock_drawdown_after`:

        cap   = account_size + lock_drawdown_after
        floor = min(raw_floor, cap)

    For never-lock firms (`lock_drawdown_after == 0`, e.g. Goat, Apex) the
    floor trails the high-water mark uncapped.

    When `high_water_mark` is missing (None) we fall back to `account_size`
    (the floor at account start) — the LOWEST possible trailing floor, so a
    missing HWM can never tighten the floor and false-blow.

    NOTE: this floor is always <= the executor's #387 floor (which omits the
    lock cap), so the auto-blow detector can never fire BEFORE the executor's
    own risk gate would have blocked entries — the safer ordering.
    """
    cfg = _get_account_config(firm, account_size)
    if cfg is None:
        return None

    acct = Decimal(str(cfg.account_size))
    trailing = Decimal(str(cfg.trailing_drawdown))

    # HWM defaults to account_size (start) when unknown — never higher, so the
    # floor can only ever be looser than reality, never tighter.
    hwm = to_decimal(high_water_mark) if high_water_mark is not None else acct
    if hwm < acct:
        hwm = acct  # HWM is a high-water mark; clamp paranoia.

    raw_floor = hwm - trailing

    lock_after = Decimal(str(getattr(cfg, "lock_drawdown_after", 0) or 0))
    if lock_after > 0:
        cap = acct + lock_after
        return min(raw_floor, cap)
    return raw_floor


# NOTE (#398): the former `get_firm_dll_floor()` /
# `account_size - daily_loss_limit` breach path has been REMOVED from
# auto-blow. A "daily loss limit" is a per-SESSION loss cap, not an absolute
# account-balance floor; treating it as a static floor is what false-blew
# APEX2573690000055 for ~17h (Apex's DLL was wrongly non-zero, but even a
# CORRECT DLL cannot be evaluated as an absolute floor from a single balance
# snapshot). Auto-blow now keys on the trailing-DD floor exclusively — the
# real hard kill condition for every firm we run. The DLL field remains on
# EOD firm configs as metadata/scoring input.


def apply_safety_guards(row: dict, new_balance: Decimal) -> tuple[bool, Optional[str]]:
    """Sanity rails (paranoia) — separate from auto-blown breach detection."""
    account_size = to_decimal(row["account_size"])
    if new_balance > account_size + SANITY_CEILING_DELTA:
        return (
            False,
            f"balance ${new_balance:,.2f} exceeds sanity ceiling "
            f"(${account_size:,.2f} + ${SANITY_CEILING_DELTA:,.0f})",
        )
    if new_balance < account_size - SANITY_FLOOR_DELTA:
        return (
            False,
            f"balance ${new_balance:,.2f} below sanity floor "
            f"(${account_size:,.2f} - ${SANITY_FLOOR_DELTA:,.0f})",
        )
    return True, None


# Auto-blow only fires when the balance is below the trailing floor by more
# than this epsilon. Guards against float/rounding noise tipping a balance
# exactly at the floor into an irreversible disable.
BREACH_EPSILON = Decimal("0.01")


def firm_breach_floor_known(firm: str, account_size: int) -> bool:
    """#839 (H5): True iff we can ground a trailing-DD floor for this firm/size.

    When False the account is EXEMPT from auto-blow (detect_breach can only ever
    return (False, None)) — a typo'd `firm` value or an unmapped `account_size`
    would otherwise permanently and SILENTLY exempt a real account from
    blown-detection. Callers alarm on False (never silently skip)."""
    return get_firm_drawdown_floor(firm, account_size, None) is not None


def detect_breach(
    firm: str,
    account_size: int,
    new_balance: Decimal,
    high_water_mark: Optional[Decimal] = None,
) -> tuple[bool, Optional[str]]:
    """Return (breached, reason).

    #398 hardening: breach = balance < the TRAILING-DD floor (high-water-mark
    based, lock-capped), consistent with the #387 executor risk gate. The old
    `account_size - daily_loss_limit` static "DLL floor" path is GONE — it was
    the false-blow mechanism (see get_firm_drawdown_floor docstring).

    The reason string carries the full breach math (HWM, floor, distance) so a
    future false-blow is diagnosable from the log/alert in seconds, not hours.
    """
    dd_floor = get_firm_drawdown_floor(firm, account_size, high_water_mark)
    if dd_floor is None:
        # Unknown firm/size — never auto-blow on math we can't ground.
        return False, None

    if new_balance < dd_floor - BREACH_EPSILON:
        hwm = to_decimal(high_water_mark) if high_water_mark is not None else Decimal(str(account_size))
        distance = new_balance - dd_floor
        return True, (
            f"balance ${new_balance:,.2f} < trailing-DD floor ${dd_floor:,.2f} "
            f"(HWM ${hwm:,.2f}, distance ${distance:,.2f})"
        )

    return False, None


def balance_and_hwm_for_snapshot(
    row: dict, cash_balance: Decimal,
) -> tuple[Optional[Decimal], Optional[Decimal]]:
    """Return (breach balance, HWM) for a fresh account snapshot.

    Only Apex intraday eval uses net liquidation. PA has a different locked
    floor and keeps the existing cash path. Missing equity or peak history
    returns (None, None), requiring callers to defer breach handling.
    """
    if not (
        str(row.get("firm") or "").strip().lower() == "apex"
        and str(row.get("status") or "").strip().lower() == "eval"
        and str(row.get("apex_trail_type") or "").strip().lower() == "intraday"
    ):
        return cash_balance, cash_balance
    equity = row.get("snap_net_liquidation")
    peak = row.get("historical_net_liquidation_peak")
    stored_hwm = row.get("high_water_mark")
    size = row.get("account_size")
    if equity is None or peak is None or size is None:
        return None, None
    equity_value = to_decimal(equity)
    peak_value = to_decimal(peak)
    size_value = to_decimal(size)
    # Zero/NULL is an uninitialized HWM, not a broker observation.
    stored_value = to_decimal(stored_hwm) if stored_hwm is not None else size_value
    if stored_value == 0:
        stored_value = size_value
    candidates = [peak_value, equity_value, stored_value]
    if not size_value.is_finite() or size_value <= 0:
        return None, None
    config = _get_account_config("apex", int(size_value))
    if config is None:
        return None, None
    trail = to_decimal(config.trailing_drawdown)
    target = to_decimal(config.profit_target)
    if not trail.is_finite() or trail <= 0 or not target.is_finite() or target <= 0:
        return None, None
    low = size_value - min(SANITY_FLOOR_DELTA, 4 * trail)
    high = size_value + 2 * target
    if any(not value.is_finite() or value < low or value > high for value in candidates):
        return None, None
    return equity_value, max(candidates)


def update_balance_in_db(
    session, account_id: int, new_balance: Decimal,
    new_high_water_mark: Optional[Decimal] = None,
) -> None:
    """Issue the UPDATE statement for one account."""
    session.execute(
        UPDATE_QUERY,
        {"account_id": account_id, "new_balance": new_balance,
         "new_high_water_mark": new_high_water_mark if new_high_water_mark is not None else new_balance},
    )


def mark_account_blown(
    session, account_id: int, new_balance: Decimal,
    new_high_water_mark: Optional[Decimal] = None,
) -> None:
    """Flip status='blown' + blown_date=today + write the breach balance."""
    session.execute(
        MARK_BLOWN_QUERY,
        {"account_id": account_id, "new_balance": new_balance,
         "new_high_water_mark": new_high_water_mark},
    )


def fetch_strategies_for_sim(session, sim_account_id) -> list[dict]:
    """Return live_strategies pointed at the given sim_account_id with
    open-position counts. Empty list if sim_account_id is None."""
    if sim_account_id is None:
        return []
    result = session.execute(
        STRATEGIES_FOR_SIM_QUERY,
        {"sim_account_id": sim_account_id},
    )
    return [dict(row._mapping) for row in result.fetchall()]


def disable_strategy(session, strategy_id: int) -> None:
    session.execute(DISABLE_STRATEGY_QUERY, {"strategy_id": strategy_id})


def send_telegram(message: str, no_telegram: bool) -> None:
    """Send a Telegram message; respect --no-telegram and missing credentials."""
    if no_telegram:
        return
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        logger.info("Telegram not configured (TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID); skipping send")
        return
    if "NULL balance" in message:
        alert_type, severity = "prop_balance_unmeasurable", "CRITICAL"
    elif "UNKNOWN firm/size" in message:
        alert_type, severity = "prop_balance_unknown_firm_exempt", "CRITICAL"
    elif "AUTO-BLOWN REFUSED" in message:
        alert_type, severity = "prop_balance_breach_refused_open", "CRITICAL"
    elif "ACCOUNT BLOWN" in message:
        alert_type, severity = "prop_balance_account_blown", "CRITICAL"
    elif "skipping" in message:
        alert_type = (
            "prop_balance_snapshot_stale"
            if "NT snapshot stale" in message
            else "prop_balance_snapshot_sanity_rejected"
        )
        severity = "WARNING"
    elif "FAILED at fetch_accounts" in message:
        alert_type, severity = "prop_balance_fetch_failure", "CRITICAL"
    elif "FAILED for" in message:
        alert_type, severity = "prop_balance_account_update_failure", "CRITICAL"
    elif "FAILED (fatal)" in message:
        alert_type, severity = "prop_balance_fatal_failure", "CRITICAL"
    else:
        alert_type, severity = "prop_balance_update_notification", "INFO"
    account_match = re.search(
        r"(?:Prop balance: |Account: )([^\n(]+)", message
    )
    subject_id = account_match.group(1).strip() if account_match else "-"
    try:
        notify(
            alert_type,
            subject_id,
            severity,
            message,
            source="scripts/update_prop_farm_balances.py",
            parse_mode="HTML",
            timeout=10,
        )
    except Exception as exc:
        logger.warning("Telegram send failed: %s", exc)


def alarm_unmeasurable_account(row: dict, skip_reason: str, args: argparse.Namespace) -> None:
    """#576 backstop: a non-terminal account with NULL current_balance that this
    run cannot populate is UNMEASURABLE. Under #2022, RiskManager.can_trade
    records missing real-balance telemetry observationally. Missing balance
    alone is not an entry veto; a positive configured per-seat DLL and all other
    authorization, lifecycle, session/position, and broker controls still apply.
    Seat 278 (APEX2573690000057, created with NULL balance and zero
    nt_account_snapshots rows) sat out its entire first session, 2026-06-11.

    This is deliberately ALARM-ONLY — it does NOT write a balance (Forge
    cross-vendor HIGH-1): "no snapshot + NULL balance" on an arbitrary-age row
    does NOT imply "freshly created at account_size". The account could be
    dead/blown firm-side — exactly the case where NT stops publishing AND
    auto-blow can never fire (mark_account_blown requires a fresh snapshot).
    account_size is only ground truth AT CREATION, which the BEFORE INSERT
    trigger (scripts/migrate_2026-06-11_seed_pfa_balance_on_insert.sql) owns.

    So: 🚨 ERROR log + 🚨 Telegram, every run, until an operator verifies firm
    status and restores the NT AccountItem feed or operator-manages a close/seed
    after that verification. The message is DISTINCT from the routine
    ⚠️ [SKIP-STALE] noise.
    """
    account_id = row["id"]
    account_name = row["account_name"]
    firm = row["firm"]

    logger.error(
        "🚨 [NULL-BALANCE-UNMEASURABLE] #%s %s (%s): current_balance is NULL and %s — "
        "balance unavailable; missing balance alone is not an entry veto. Positive "
        "configured per-seat DLL and all other authorization, lifecycle, session/position, "
        "and broker controls still apply. NOT auto-seeding (account may be "
        "dead/blown firm-side).",
        account_id, account_name, firm, skip_reason,
    )
    send_telegram(
        f"🚨 Prop balance: {account_name} ({firm}) has NULL balance and "
        f"{skip_reason} — account is UNMEASURABLE (#576): balance unavailable; configured "
        f"entry is not vetoed by missing balance alone. Positive configured per-seat DLL and "
        f"all other authorization, lifecycle, session/position, and broker controls "
        f"still apply. NOT auto-seeded (a feedless account may be dead/blown). Verify firm "
        f"status and restore NT AccountItem publishing for this account, or "
        f"operator-manage close/seed only after firm verification.",
        args.no_telegram,
    )


def alarm_unknown_firm_exempt(row: dict, args: argparse.Namespace) -> None:
    """#839 (H5): a non-terminal account whose firm/size we cannot map to a
    trailing-DD floor is EXEMPT from auto-blow — detect_breach can never fire for
    it. Pre-#839 this was a SILENT `return (False, None)`: a typo'd `firm`
    (e.g. 'apx' for 'apex') or an unmapped `account_size` permanently exempted a
    real account from blown-detection with zero signal.

    This escalates LOUD (🚨 log + Telegram) every run until an operator fixes the
    firm/size, so a dead account can no longer hide behind an unrecognized firm.
    DISTINCT token from the routine ⚠️ [SKIP-STALE] and the #576
    NULL-BALANCE-UNMEASURABLE alarm."""
    account_id = row["id"]
    account_name = row["account_name"]
    firm = row["firm"]
    account_size = row["account_size"]

    logger.error(
        "🚨 [UNKNOWN-FIRM-EXEMPT] #%s %s (firm=%r size=%s): firm/size does not map "
        "to any trailing-DD floor — account is EXEMPT from auto-blow (blown-detection "
        "cannot fire). Fix prop_farm_accounts.firm / account_size. (#839 H5)",
        account_id, account_name, firm, account_size,
    )
    send_telegram(
        f"🚨 Prop balance: {account_name} (firm={firm!r}, size={account_size}) has an "
        f"UNKNOWN firm/size — it is EXEMPT from auto-blow (a typo'd firm silently "
        f"disables blown-detection). Fix prop_farm_accounts.firm/account_size. (#839)",
        args.no_telegram,
    )


def fetch_accounts(session, account_id: Optional[int] = None) -> list[dict]:
    result = session.execute(ACCOUNTS_QUERY, {"account_id": account_id})
    return [dict(row._mapping) for row in result.fetchall()]


def format_money(value: Decimal) -> str:
    return f"${value:,.2f}"


def handle_breach(
    session,
    row: dict,
    new_balance: Decimal,
    breach_reason: str,
    args: argparse.Namespace,
    current_balance: Optional[Decimal] = None,
    high_water_mark: Optional[Decimal] = None,
) -> tuple[str, list[int]]:
    """Auto-blown handling (issue #200).

    Returns (outcome, disabled_strategy_ids).
    outcome is one of:
      - "blown"        — account flipped, strategies disabled (or none attached)
      - "refused_open" — open positions present; account NOT flipped, alert sent
    """
    account_id   = row["id"]
    account_name = row["account_name"]
    firm         = row["firm"]
    sim_account  = row["sim_account_id"]

    strategies = fetch_strategies_for_sim(session, sim_account)
    open_strategies = [s for s in strategies if int(s.get("open_positions") or 0) > 0]

    if open_strategies:
        # Gotcha #83 — never auto-disable a strategy WITH an open position (the
        # executor would stop monitoring it → orphaned position). The account
        # status is NOT flipped to 'blown' either, so pre-#839 the breached (dead)
        # account kept RECEIVING NEW COPIES on its FLAT seats until an operator
        # intervened (audit H5 / `refused_open` hole).
        #
        # #839 (H5): disable the FLAT seats on this breached master NOW — they
        # have no open position, so disabling them is safe under gotcha #83 and
        # stops fresh copies into a dead account immediately. Only the
        # open-position seats are deferred for manual flatten. On the next run,
        # once the open positions close, the full blown path flips the account.
        flat_disabled: list[int] = []
        if not args.dry_run:
            for s in strategies:
                if s.get("is_enabled") and int(s.get("open_positions") or 0) == 0:
                    disable_strategy(session, s["id"])
                    flat_disabled.append(int(s["id"]))
        else:
            for s in strategies:
                if s.get("is_enabled") and int(s.get("open_positions") or 0) == 0:
                    flat_disabled.append(int(s["id"]))

        details = ", ".join(
            f"strategy_id={s['id']} open={s['open_positions']}" for s in open_strategies
        )
        if flat_disabled:
            flat_text = "flat seats disabled now (stop new copies): " + ", ".join(
                str(i) for i in flat_disabled
            )
        else:
            flat_text = "no flat seats to disable"
        prefix = "🧪 DRY-RUN " if args.dry_run else ""
        msg = (
            f"{prefix}⚠️ AUTO-BLOWN REFUSED — open positions on sim master\n"
            f"Account: {account_name} ({firm})\n"
            f"Balance: {format_money(new_balance)}\n"
            f"Reason: {breach_reason}\n"
            f"Open: {details}\n"
            f"{flat_text}\n"
            f"Action: status NOT changed; flatten/close the open seats manually, then re-run to blow."
        )
        logger.warning(
            "[REFUSE-BLOWN] #%s %s (%s): %s | open_strategies=%s | %s",
            account_id, account_name, firm, breach_reason, details, flat_text,
        )
        send_telegram(msg, args.no_telegram)
        return "refused_open", flat_disabled

    # Safe to flip + disable.
    disabled: list[int] = []
    if not args.dry_run:
        written_balance = current_balance if current_balance is not None else new_balance
        if current_balance is None and high_water_mark is None:
            # Preserve the legacy EOD/other-account call shape and HWM semantics.
            mark_account_blown(session, account_id, written_balance)
        else:
            mark_account_blown(
                session, account_id, written_balance,
                new_high_water_mark=high_water_mark,
            )
        for s in strategies:
            if s.get("is_enabled"):
                disable_strategy(session, s["id"])
                disabled.append(int(s["id"]))
    else:
        for s in strategies:
            if s.get("is_enabled"):
                disabled.append(int(s["id"]))

    if disabled:
        disabled_text = "strategies disabled: " + ", ".join(str(i) for i in disabled)
    else:
        disabled_text = "no enabled strategies attached" if sim_account else "no sim master attached"

    prefix = "🧪 DRY-RUN " if args.dry_run else ""
    msg = (
        f"{prefix}🩸 ACCOUNT BLOWN\n"
        f"Account: {account_name} ({firm})\n"
        f"Balance: {format_money(new_balance)}\n"
        f"Reason: {breach_reason}\n"
        f"{disabled_text}"
    )
    logger.warning(
        "[%s] #%s %s (%s): %s | %s",
        "DRY-BLOWN" if args.dry_run else "BLOWN",
        account_id, account_name, firm, breach_reason, disabled_text,
    )
    send_telegram(msg, args.no_telegram)
    return "blown", disabled


def main() -> int:
    args = parse_args()

    logger.info(
        "Prop balance update starting (dry_run=%s, no_telegram=%s)",
        args.dry_run,
        args.no_telegram,
    )

    now_utc = dt.datetime.now(dt.timezone.utc)
    rth = is_rth(now_utc)
    fresh_window = freshness_window_seconds(now_utc)
    logger.info(
        "Now=%s rth=%s freshness_window=%ds",
        now_utc.isoformat(timespec="seconds"),
        rth,
        fresh_window,
    )

    updated = 0
    unmeasurable = 0  # #576: NULL-balance rows this run could not populate (alarm-only)
    unknown_firm = 0  # #839 (H5): rows exempt from auto-blow (unknown firm/size)
    skipped = 0
    blown = 0
    refused_open = 0
    errors = 0
    error_messages: list[str] = []

    try:
        with get_db() as session:
            try:
                account_id_filter = getattr(args, "account_id", None)
                rows = (
                    fetch_accounts(session, account_id_filter)
                    if account_id_filter is not None
                    else fetch_accounts(session)
                )
            except Exception as exc:
                logger.exception("Failed to fetch prop farm accounts: %s", exc)
                send_telegram(
                    f"⚠️ Prop balance update FAILED at fetch_accounts: {exc}",
                    args.no_telegram,
                )
                return 1

            if not rows:
                logger.info("No active prop farm accounts found; nothing to update.")
                return 0

            logger.info("Fetched %d active prop farm account(s)", len(rows))

            for row in rows:
                account_id   = row["id"]
                account_name = row["account_name"]
                firm         = row["firm"]
                old_balance  = to_decimal(row["current_balance"])
                try:
                    snap_observed = row["snap_observed_at"]
                    fresh, age_s = snapshot_is_fresh(snap_observed, now_utc)
                    if not fresh:
                        if snap_observed is None:
                            reason = "no NT snapshot found"
                        else:
                            try:
                                obs_iso = snap_observed.isoformat()
                            except AttributeError:
                                obs_iso = str(snap_observed)
                            reason = (
                                f"NT snapshot stale: age={age_s}s "
                                f"> window={fresh_window}s "
                                f"(observed_at={obs_iso})"
                            )
                        if row["current_balance"] is None:
                            # #576: NULL balance + no usable snapshot leaves balance
                            # telemetry unmeasurable. Escalate LOUD — deliberately no
                            # auto-seed (see docstring).
                            alarm_unmeasurable_account(row, reason, args)
                            unmeasurable += 1
                            continue
                        skipped += 1
                        logger.warning(
                            "[SKIP-STALE] #%s %s (%s): %s",
                            account_id, account_name, firm, reason,
                        )
                        send_telegram(
                            f"⚠️ Prop balance: skipping {account_name} ({firm}) — {reason}",
                            args.no_telegram,
                        )
                        continue

                    if row["snap_cash_value"] is None:
                        skipped += 1
                        logger.warning(
                            "[SKIP-NO-CASH] #%s %s (%s): latest NT cash_value is NULL; balance update and breach check deferred",
                            account_id, account_name, firm,
                        )
                        send_telegram(
                            f"⚠️ Prop balance: skipping {account_name} ({firm}) — latest NT cash_value is NULL",
                            args.no_telegram,
                        )
                        continue
                    new_balance = to_decimal(row["snap_cash_value"])
                    apex_intraday = (
                        str(firm).strip().lower() == "apex"
                        and str(row.get("status") or "").strip().lower() == "eval"
                        and str(row.get("apex_trail_type") or "").strip().lower() == "intraday"
                    )
                    breach_balance, new_high_water_mark = balance_and_hwm_for_snapshot(row, new_balance)
                    if apex_intraday:
                        # Apex intraday eval trailing drawdown follows account equity,
                        # while the dashboard/current_balance remains cash.
                        # Require a fresh, populated equity sample before making
                        # any breach decision; never turn missing data into a blow.
                        if row.get("snap_net_liquidation") is None:
                            skipped += 1
                            logger.warning(
                                "[SKIP-NO-EQUITY] #%s %s (Apex intraday): latest NT net_liquidation is NULL; breach check deferred",
                                account_id, account_name,
                            )
                            send_telegram(
                                f"⚠️ Prop balance: skipping Apex intraday breach check for {account_name} — latest NT net_liquidation is NULL",
                                args.no_telegram,
                            )
                            continue
                        if row.get("historical_net_liquidation_peak") is None:
                            skipped += 1
                            logger.warning(
                                "[SKIP-NO-EQUITY-HISTORY] #%s %s (Apex intraday): no historical NT net_liquidation peak; breach check deferred",
                                account_id, account_name,
                            )
                            send_telegram(
                                f"⚠️ Prop balance: skipping Apex intraday breach check for {account_name} — historical NT net_liquidation peak is unavailable",
                                args.no_telegram,
                            )
                            continue
                        if breach_balance is None or new_high_water_mark is None:
                            skipped += 1
                            logger.error(
                                "[SKIP-IMPLAUSIBLE-EQUITY] #%s %s (Apex intraday eval): equity or peak outside account sanity bounds; refusing balance update and blow",
                                account_id, account_name,
                            )
                            send_telegram(
                                f"🚨 Prop balance: skipping Apex intraday eval {account_name} — equity or peak outside account sanity bounds",
                                args.no_telegram,
                            )
                            continue

                    # #839 (H5): if firm/size doesn't map to a trailing-DD floor,
                    # this account is EXEMPT from auto-blow. Alarm LOUD rather than
                    # silently exempting (a typo'd firm would otherwise permanently
                    # hide a real account from blown-detection). Balance still
                    # updates below — this is a detection alarm, not a skip.
                    if not firm_breach_floor_known(firm, int(row["account_size"])):
                        alarm_unknown_firm_exempt(row, args)
                        unknown_firm += 1

                    # #398: trailing-aware breach — pass the stored high-water
                    # mark so the floor trails the account's peak (lock-capped),
                    # matching the #387 executor risk gate. On a falling balance
                    # (the breach case) the stored HWM is the correct peak since
                    # the UPDATE only raises it via GREATEST.
                    hwm = new_high_water_mark if apex_intraday else row.get("high_water_mark")
                    breached, breach_reason = detect_breach(
                        firm, int(row["account_size"]), breach_balance,
                        high_water_mark=to_decimal(hwm) if hwm is not None else None,
                    )
                    if breached:
                        outcome, _disabled = handle_breach(
                            session, row, breach_balance, breach_reason, args,
                            current_balance=new_balance if apex_intraday else None,
                            high_water_mark=new_high_water_mark if apex_intraday else None,
                        )
                        if outcome == "refused_open":
                            refused_open += 1
                        else:
                            blown += 1
                        continue

                    ok, skip_reason = apply_safety_guards(row, new_balance)
                    if not ok:
                        if row["current_balance"] is None:
                            # #576 (SFH finding 3): a NULL-balance row whose fresh
                            # snapshot fails the sanity rails (e.g. NT CashValue
                            # garbage at provisioning) stays unmeasurable too —
                            # same 🚨 escalation, not the routine ⚠️ skip.
                            alarm_unmeasurable_account(row, f"snapshot rejected: {skip_reason}", args)
                            unmeasurable += 1
                            continue
                        skipped += 1
                        logger.warning(
                            "[SKIP] #%s %s (%s): %s",
                            account_id, account_name, firm, skip_reason,
                        )
                        send_telegram(
                            f"⚠️ Prop balance: skipping {account_name} ({firm}) — {skip_reason}",
                            args.no_telegram,
                        )
                        continue

                    delta = new_balance - old_balance

                    if args.dry_run:
                        logger.info(
                            "[DRY] #%s %s (%s): %s -> %s (Δ%s)",
                            account_id, account_name, firm,
                            format_money(old_balance), format_money(new_balance), format_money(delta),
                        )
                    else:
                        update_balance_in_db(session, account_id, new_balance, new_high_water_mark)
                        logger.info(
                            "[OK] #%s %s (%s): %s -> %s (Δ%s)",
                            account_id, account_name, firm,
                            format_money(old_balance), format_money(new_balance), format_money(delta),
                        )

                    updated += 1
                except Exception as exc:
                    errors += 1
                    msg = (
                        f"#{account_id} {account_name} ({firm}): "
                        f"{type(exc).__name__}: {exc}"
                    )
                    error_messages.append(msg)
                    logger.exception("[ERR] %s", msg)
                    send_telegram(
                        f"⚠️ Prop balance update FAILED for {account_name} ({firm}): {exc}",
                        args.no_telegram,
                    )
                    continue

            # Commit the batch only if we actually wrote anything. #839 (H5):
            # refused_open now disables the FLAT seats on a breached master, so a
            # run that ONLY refused-open (no balance updates, no full blow) still
            # has pending writes to persist.
            if not args.dry_run and (updated > 0 or blown > 0 or refused_open > 0):
                session.commit()
    except Exception as exc:
        logger.exception("Fatal error during prop balance update: %s", exc)
        send_telegram(
            f"⚠️ Prop balance update FAILED (fatal): {exc}",
            args.no_telegram,
        )
        return 1

    logger.info(
        "Done: %d updated, %d unmeasurable, %d unknown-firm-exempt, %d blown, "
        "%d refused-open, %d skipped, %d errors%s",
        updated, unmeasurable, unknown_firm, blown, refused_open, skipped, errors,
        " (dry-run)" if args.dry_run else "",
    )

    return 0 if errors == 0 else 1


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )
    sys.exit(main())
