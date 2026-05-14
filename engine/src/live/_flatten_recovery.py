"""V4.1.37 (issue #221): Post-quarantine auto-recovery + single-shot alerts for failed session flattens.

Problem (2026-05-13 incident):
    5 strategies (56, 86, 87, 89, 90) had non-zero current_position at
    session close. The session-end flatten gate fired correctly, attempted
    closeposition 3x for each, all retries failed verification, and the
    strategies were quarantined. The Telegram alert then fired on every
    post-session-sweep retry tick (60s, 5m, 15m, 1h, hourly...) — same
    "ORPHANED POSITION" message, repeated for every strategy, every tick.
    Jonathan had to flatten in NT by hand and run clear_orphan.

Three-piece fix in this module:

1.  Structured retry logging to logs/flatten_retry.log. Every flatten
    attempt (primary closeposition path + this module's recovery path)
    writes a one-line JSON record so post-incident diagnosis no longer
    requires parsing journal logs by hand.

2.  Single-shot quarantine alert dedup. The "ORPHANED POSITION" Telegram
    fires exactly once per orphan event. Re-quarantine of the same
    strategy after a clear is treated as a NEW event and alerts again.

3.  Auto-recovery loop. After 3x closeposition retries fail and the
    strategy is quarantined, spawn a background task that tries a
    SECOND-PATH flatten: cancelallorders (clear any wedged TP/SL bracket)
    + counter-direction market place_order with abs(current_position)
    quantity. The counter-trade goes through a different NT order path
    than closeposition and recovers when closeposition is the failing
    surface. Runs for RALPH_FLATTEN_RECOVERY_MINUTES with backoff.

    On success: ONE Telegram "orphan recovered via {method}" + clear
    quarantine. On total failure: ONE Telegram with everything that was
    tried and the manual clear_orphan command. NEVER spams the same
    orphan again from any path while quarantined.

Cross-cut for issue #224 (generalized alert_dedup): the in-memory
_orphan_alerted set keyed by strategy_id is the alert-spam fix this
issue requires. #224 will REPLACE this with a DB-backed alert_dedup
table keyed by (alert_type, entity_id) — leave this here until #224
ships, then strip out the in-memory dict and route through the new
dedup helper.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time as _time_mod
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Optional

log = logging.getLogger(__name__)

# Module-level dedicated file logger for flatten-retry forensic detail.
# Lazily initialized so test environments without a writable logs/ dir
# don't pay startup cost.
_RETRY_LOGGER: Optional[logging.Logger] = None


def _get_retry_logger() -> logging.Logger:
    """Lazily build a file logger for logs/flatten_retry.log.

    Honours RALPH_FLATTEN_RETRY_LOG override (used by tests). Falls back
    to logs/flatten_retry.log relative to CWD (matches systemd
    WorkingDirectory=engine).
    """
    global _RETRY_LOGGER
    if _RETRY_LOGGER is not None:
        return _RETRY_LOGGER

    logger = logging.getLogger("ralph.flatten_retry")
    logger.setLevel(logging.INFO)
    # Prevent retry events from polluting the main executor stream — file only.
    logger.propagate = False

    if not logger.handlers:
        log_path = os.environ.get(
            "RALPH_FLATTEN_RETRY_LOG", "logs/flatten_retry.log",
        )
        try:
            Path(log_path).parent.mkdir(parents=True, exist_ok=True)
            handler = logging.FileHandler(log_path)
            handler.setFormatter(logging.Formatter("%(message)s"))
            logger.addHandler(handler)
        except Exception as e:  # pragma: no cover - filesystem edge case
            # Fall back to a NullHandler so logger calls never raise.
            log.warning(
                "flatten_retry_log_init_failed: path=%s error=%s — using null handler",
                log_path, str(e),
            )
            logger.addHandler(logging.NullHandler())

    _RETRY_LOGGER = logger
    return _RETRY_LOGGER


def log_flatten_attempt(
    *,
    strategy_id: int,
    instrument: str,
    method: str,
    attempt: int,
    success: bool,
    elapsed_ms: int,
    send_error: Optional[str] = None,
    verify_error: Optional[str] = None,
    still_open_after: Optional[bool] = None,
    extra: Optional[dict] = None,
) -> None:
    """Append one JSON line to logs/flatten_retry.log for forensic analysis.

    Fields are stable — downstream audit scripts may grep on them. Keep
    method strings stable: "closeposition" (primary path), "cancelallorders"
    (recovery prep), "counter_market" (recovery counter-trade flatten).
    """
    record = {
        "ts": datetime.utcnow().isoformat(timespec="milliseconds") + "Z",
        "strategy_id": strategy_id,
        "instrument": instrument,
        "method": method,
        "attempt": attempt,
        "success": success,
        "elapsed_ms": elapsed_ms,
    }
    if send_error is not None:
        record["send_error"] = send_error
    if verify_error is not None:
        record["verify_error"] = verify_error
    if still_open_after is not None:
        record["still_open_after"] = still_open_after
    if extra:
        record.update(extra)

    try:
        _get_retry_logger().info(json.dumps(record))
    except Exception as e:  # pragma: no cover
        log.warning("flatten_retry_log_write_failed: error=%s", str(e))


def _verify_flat(positions, base_symbol: str) -> bool:
    """Return True iff CT /positions shows no open position for base_symbol.

    Mirrors the matching logic from executor._flatten_with_verify so the
    recovery loop applies the same "still open?" check as the primary
    flatten path. Caller passes positions (list[PositionInfo]) so we don't
    couple this helper to the CT trader instance.
    """
    for p in positions:
        try:
            instr_first_token = (p.instrument or "").replace(" ", "").split(" ")[0]
            if instr_first_token.startswith(base_symbol):
                return False
        except Exception:
            continue
    return True


async def attempt_second_path_flatten(
    *,
    ct_trader,
    strategy,
    ct_instrument: str,
    counter_action: str,
    counter_qty: int,
    verify_sleep_s: float = 3.0,
) -> tuple[bool, dict]:
    """Run the recovery sequence: cancelallorders + counter-direction market order.

    Returns (success, detail) where detail is a dict for the eventual
    one-shot Telegram summary (what was tried, what the errors were).

    Why this path is different from the primary closeposition path:
        Primary path: ct_trader.flatten_position() sends `closeposition`.
            When NT rejects/loses this (broker-state mismatch, NT session-
            template auto-flatten collision, stale price race), there's
            no other recourse at the closeposition opcode.
        Recovery path:
            (1) cancelallorders to clear any wedged bracket TP/SL that
                may be blocking closeposition acceptance on NT.
            (2) place_order(action=opposite, qty=abs(current_position),
                order_type=MARKET) — a fresh market order in the opposite
                direction. This is a different NT order path than
                closeposition and routes through the standard order-entry
                pipeline rather than the position-flatten opcode.
        If counter-trade also fails verification, the caller treats it as
        a manual-intervention scenario.

    Caveats:
        - cancelallorders is GLOBAL per gotcha #22 — cancels orders on
          ALL accounts, not just this one. Recovery only runs after the
          primary path has already failed 3x + quarantine fired, so the
          tradeoff is acceptable: we'd rather cancel pending entries on
          other accounts than leave an open orphan unprotected. Other
          strategies will re-place on the next signal bar.
        - place_order will be a fresh entry on NT if no position exists,
          but the caller verifies current_position != 0 before invoking.
    """
    detail: dict = {
        "cancel_all_attempted": False,
        "cancel_all_ok": None,
        "cancel_all_error": None,
        "counter_attempted": False,
        "counter_ok": None,
        "counter_error": None,
        "verified_flat": False,
        "verify_error": None,
    }

    base_symbol = ct_instrument.replace(".v.0", "")

    # Step 1: cancel any wedged bracket orders. Best-effort — failure here
    # doesn't block the counter-trade attempt.
    t0 = _time_mod.monotonic()
    detail["cancel_all_attempted"] = True
    try:
        cancel_ok = await ct_trader.cancel_all_orders(
            strategy.broker_account_name, ct_instrument,
        )
        detail["cancel_all_ok"] = bool(cancel_ok)
    except Exception as e:
        detail["cancel_all_error"] = str(e)
    elapsed = int((_time_mod.monotonic() - t0) * 1000)
    log_flatten_attempt(
        strategy_id=strategy.id,
        instrument=ct_instrument,
        method="cancelallorders",
        attempt=1,
        success=bool(detail["cancel_all_ok"]),
        elapsed_ms=elapsed,
        send_error=detail["cancel_all_error"],
    )

    # Short pause to let NT process the cancellation before we send the
    # counter-trade — same magnitude as the primary path's verify sleep.
    await asyncio.sleep(1.0)

    # Step 2: counter-direction market order to neutralize the position.
    t1 = _time_mod.monotonic()
    detail["counter_attempted"] = True
    try:
        result = await ct_trader.place_order(
            account_name=strategy.broker_account_name,
            instrument_id=ct_instrument,
            action=counter_action,  # "Buy" or "Sell"
            order_type="MARKET",
            quantity=counter_qty,
        )
        # OrderResult.status: "Sent" on success, "Rejected" on error
        if result.status == "Rejected":
            detail["counter_ok"] = False
            detail["counter_error"] = result.error or "Rejected"
        else:
            detail["counter_ok"] = True
    except Exception as e:
        detail["counter_ok"] = False
        detail["counter_error"] = str(e)
    elapsed = int((_time_mod.monotonic() - t1) * 1000)
    log_flatten_attempt(
        strategy_id=strategy.id,
        instrument=ct_instrument,
        method="counter_market",
        attempt=1,
        success=bool(detail["counter_ok"]),
        elapsed_ms=elapsed,
        send_error=detail["counter_error"],
        extra={"action": counter_action, "qty": counter_qty},
    )

    if not detail["counter_ok"]:
        return False, detail

    # Step 3: verify with CT /positions — same check the primary path runs.
    await asyncio.sleep(verify_sleep_s)
    try:
        positions = await ct_trader.get_positions(strategy.broker_account_name)
        detail["verified_flat"] = _verify_flat(positions, base_symbol)
    except Exception as e:
        detail["verify_error"] = str(e)
        # Cannot verify — treat as failed, matching the primary path's
        # "never trust the webhook ack alone" doctrine (V4.1.16 lesson).
        return False, detail

    log_flatten_attempt(
        strategy_id=strategy.id,
        instrument=ct_instrument,
        method="counter_market_verify",
        attempt=1,
        success=bool(detail["verified_flat"]),
        elapsed_ms=0,
        still_open_after=not detail["verified_flat"],
        verify_error=detail["verify_error"],
    )

    return bool(detail["verified_flat"]), detail


def build_recovery_backoff(window_minutes: int) -> list[int]:
    """Return retry delays (seconds) that fit inside the recovery window.

    Schedule: 30s, 90s, 180s, 300s, 600s. Truncated so total elapsed
    never exceeds window_minutes * 60.
    """
    base = [30, 90, 180, 300, 600]
    budget = max(0, window_minutes) * 60
    out: list[int] = []
    elapsed = 0
    for d in base:
        if elapsed + d > budget:
            break
        out.append(d)
        elapsed += d
    return out


def format_recovery_success_msg(
    *, strategy_name: str, strategy_id: int, instrument: str, account: str, method: str,
) -> str:
    """Single-shot Telegram body for a successful auto-recovery."""
    ts = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S UTC")
    return (
        "✅ <b>Ralph orphan recovered</b>\n\n"
        f"Strategy: {strategy_name} (id={strategy_id})\n"
        f"Instrument: {instrument}\n"
        f"Account: {account}\n"
        f"Recovered via: <b>{method}</b>\n"
        f"At: {ts}\n"
        "Quarantine cleared. Strategy will resume next session."
    )


def format_recovery_exhausted_msg(
    *,
    strategy_name: str,
    strategy_id: int,
    instrument: str,
    account: str,
    primary_attempts: int,
    recovery_attempts: int,
    last_detail: Optional[dict],
) -> str:
    """Single-shot Telegram body when ALL recovery paths are exhausted.

    Includes what was tried so the human has the diagnostic context up
    front and doesn't have to grep journals.
    """
    lines: list[str] = []
    lines.append("\U0001f6a8 <b>Ralph orphan: auto-recovery exhausted</b>")
    lines.append("")
    lines.append(f"Strategy: {strategy_name} (id={strategy_id})")
    lines.append(f"Instrument: {instrument}")
    lines.append(f"Account: {account}")
    lines.append("")
    lines.append("Tried:")
    lines.append(f"  - Primary closeposition x{primary_attempts} (all verify-failed)")
    lines.append(
        f"  - Recovery cancelallorders + counter-market x{recovery_attempts}"
    )
    if last_detail:
        if last_detail.get("counter_error"):
            lines.append(f"    last counter_error: {last_detail['counter_error']}")
        if last_detail.get("verify_error"):
            lines.append(f"    last verify_error: {last_detail['verify_error']}")
        if last_detail.get("verified_flat") is False and not last_detail.get("verify_error"):
            lines.append("    counter_market sent but position still open per CT /positions")
    lines.append("")
    lines.append("Manual action required:")
    lines.append("  1. Flatten the position in NinjaTrader (Positions tab).")
    lines.append("  2. Then on dora:")
    lines.append(
        f"     python -m src.live.clear_orphan --strategy-id {strategy_id} --confirm"
    )
    lines.append("")
    lines.append(
        "(Forensic detail: logs/flatten_retry.log on the executor host.)"
    )
    return "\n".join(lines)
