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
import re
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


# #898 gap-5: SI↔SIL prefix collision in the shared instrument matcher.
# The old bidirectional `a.startswith(b) or b.startswith(a)` dragged an SI seat
# onto a SIL position (SIL startswith SI) — a wrong-instrument match. Silver
# (SI/SIL) is dormant so the collision is latent, but the shared matcher is the
# single source of truth for naked-bracket / leftover-leg / flat-verify decisions,
# so it must not conflate two distinct instruments. Fix: extract the collision-safe
# ROOT symbol and compare with EXACT equality.
#
# A trailing futures contract-month suffix is a month code (F G H J K M N Q U V X Z)
# or a 3-letter month abbreviation, followed by a 1-4 digit year — anchored to END so
# an embedded token isn't mistaken for a suffix. Stripping it off "MESU5"/"MESJUN26"
# leaves "MES"; on "SILU26" the trailing "U26" strips to leave "SIL" (NOT "SI"), so
# SIL and SI no longer collide. The year is \d{1,4} (not \d{1,2}) so a glued 4-digit
# year ("ESU2026") still strips to "ES" — CrossTrade emits 2-digit years today, but a
# 2-digit-only bound would fail-OPEN (no match → no strip → no instrument match) if a
# feed ever glues a 4-digit year (#898 Forge re-verify).
_MONTH_SUFFIX_RE = re.compile(
    r"(?:[FGHJKMNQUVXZ]|JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)\d{1,4}$"
)


def instrument_root(instrument: str) -> str:
    """Collision-safe root symbol from a CrossTrade instrument/position string.

    CT instruments arrive space-separated ('MES JUN26'), glued ('MESU5'), or as a
    bare / continuous root ('ES', 'ES.v.0'). Returns the ROOT:
      1. strip a '.v.0' continuous-contract suffix,
      2. take the whitespace-delimited first token,
      3. strip a trailing contract-month suffix (month code/abbrev + 1-2 digit year)
         IFF that leaves a non-empty root — so 'MESU5'->'MES', 'MESJUN26'->'MES',
         but 'SILU26'->'SIL' (its 'U26' strips to 'SIL', not 'SI') and a bare
         month-like token is left intact.
    Callers compare roots with EXACT equality, which does not collide SI with SIL. (#898)
    """
    tokens = (instrument or "").replace(".v.0", "").split()
    if not tokens:
        return ""
    root = tokens[0]
    m = _MONTH_SUFFIX_RE.search(root)
    if m and m.start() > 0:
        return root[: m.start()]
    return root


def instrument_matches(candidate_instrument: str, seat_instrument: str) -> bool:
    """True iff two instrument strings share the same collision-safe root symbol.

    Replaces the old bidirectional prefix match
    (`a.startswith(b) or b.startswith(a)`) at every shared-matcher call site so an
    SI seat is never dragged onto a SIL position (issue #898). Both sides are
    root-normalized, so 'MES' matches 'MES JUN26'/'MESU5'/'MES.v.0' but 'SI' does
    NOT match 'SIL SEP26'.
    """
    root = instrument_root(candidate_instrument)
    return root != "" and root == instrument_root(seat_instrument)


def _verify_flat(positions, base_symbol: str) -> bool:
    """Return True iff CT /positions shows no open position for base_symbol.

    Mirrors the matching logic from executor._flatten_with_verify so the
    recovery loop applies the same "still open?" check as the primary
    flatten path. Caller passes positions (list[PositionInfo]) so we don't
    couple this helper to the CT trader instance.

    #898 gap-5: uses the shared collision-safe instrument_matches so an SI flatten
    check is not falsely held open by a sibling SIL position.
    """
    for p in positions:
        try:
            if instrument_matches(p.instrument or "", base_symbol):
                return False
        except Exception:
            continue
    return True


def match_bracket_orders(
    ct_orders: list, base_symbol: str,
) -> tuple[Optional[str], Optional[str]]:
    """Return (take_profit_order_id, stop_order_id) for base_symbol from CT /orders.

    Single source of truth for "does this seat have a Working protective STOP?"
    — used by executor._try_save_bracket_order_ids (fill-time capture) AND the
    #831 post-cancel sibling re-verify. Keeping ONE matcher guarantees the
    re-verify's naked-detection is byte-identical to the fill-time path (the
    Verifier-Fidelity rule: replicate the real consumer's parse path exactly).

    A CrossTrade /orders row looks like:
        {"orderId": "<32-hex>", "instrument": "MES JUN26", "orderType": "stop"|"limit"|...}
    Order IDs are 32-char hex UUID strings (issue #141) — returned as str.
    Instrument matches on collision-safe ROOT equality (instrument_matches, #898):
    handles ".v.0" stripping and contract-month suffixes without the old
    bidirectional-prefix SI↔SIL collision.
    """
    tp_id: Optional[str] = None
    sl_id: Optional[str] = None
    for o in ct_orders:
        try:
            o_inst = o.get("instrument", "") or ""
        except AttributeError:
            continue
        if not instrument_matches(o_inst, base_symbol):
            continue
        o_type = (o.get("orderType", o.get("type", "")) or "").lower()
        o_id = o.get("orderId") or o.get("id")
        if not o_id:
            continue
        if o_type in ("limit", "take_profit", "takeprofit") and tp_id is None:
            tp_id = str(o_id)
        elif o_type in ("stop", "stopmarket", "stop_market", "stoplimit", "stop_limit") and sl_id is None:
            sl_id = str(o_id)
        if tp_id and sl_id:
            break
    return tp_id, sl_id


def orders_for_instrument(ct_orders: list, base_symbol: str) -> list[str]:
    """Return ALL working-order IDs on CT /orders that match base_symbol.

    Sibling of match_bracket_orders: that returns the FIRST tp + FIRST sl (bracket
    identity); this returns EVERY matching order id — used by the #841
    recovered-seat leftover-leg net, where any resting order (a leftover TP limit
    OR a leftover SL stop) is a phantom-re-entry hazard on a now-flat seat, and the
    operator page needs the full list. Uses the identical instrument-match rule as
    match_bracket_orders (collision-safe ROOT equality, instrument_matches, #898), so
    the two agree on which rows belong to the seat.
    """
    ids: list[str] = []
    for o in ct_orders:
        try:
            o_inst = o.get("instrument", "") or ""
        except AttributeError:
            continue
        if not instrument_matches(o_inst, base_symbol):
            continue
        o_id = o.get("orderId") or o.get("id")
        if o_id:
            ids.append(str(o_id))
    return ids


def working_orders_with_remaining_qty(ct_orders: list, base_symbol: str) -> list[str]:
    """Return working-order IDs on base_symbol that still have quantity left to fill.

    #1475: the auto-flatten gate must distinguish "the broker's protective order is
    mid-execution" (scenario A — a partially-filled SL bracket, gotcha #88) from "the
    stop is genuinely gone" (scenario B). CT `/orders` is a WORKING-orders endpoint, so
    a row's mere presence already means live at the broker; the quantity keys are only
    used to drop a row that explicitly reports nothing left to fill.

    Sibling of ``orders_for_instrument`` — same collision-safe root match
    (``instrument_matches``, #898) so all three matchers agree on seat ownership.
    Fail-OPEN on unknown shapes is deliberate: a row with NO recognizable quantity key
    counts as working, because treating an unparseable order as "not working" would
    let a market flatten race a live bracket.
    """
    ids: list[str] = []
    quantity_keys = (
        "remainingQuantity", "remaining", "leavesQuantity", "leaves", "quantity", "qty",
    )
    for o in ct_orders:
        try:
            o_inst = o.get("instrument", "") or ""
        except AttributeError:
            continue
        if not instrument_matches(o_inst, base_symbol):
            continue
        try:
            o_id = o.get("orderId") or o.get("id")
        except AttributeError:
            continue
        if not o_id:
            # A matching row on a working-orders endpoint is itself a live-order
            # signal. Preserve the fail-open contract even when CrossTrade omits
            # the identifier needed for logging or cancellation.
            ids.append("<unknown-working-order>")
            continue
        remaining_qty = None
        for key in quantity_keys:
            value = o.get(key)
            if value is None:
                continue
            try:
                remaining_qty = float(value)
                break
            except (TypeError, ValueError):
                continue
        if remaining_qty is not None and remaining_qty <= 0:
            continue
        ids.append(str(o_id))
    return ids


async def reverify_siblings_after_global_cancel(
    *,
    siblings,
    get_orders,
    on_naked,
    poll_attempts: int = 3,
    retry_sleep_s: float = 0.5,
) -> list[dict]:
    """#831 pure re-verify core: after a GLOBAL cancelallorders stripped the
    fleet's stops, check each sibling seat and route confirmed-naked ones to the
    #575 naked-bracket handler.

    Dependency-injected so it is unit-testable without importing the executor:
      siblings   : iterable of strategy-like objects exposing .id, .parameters,
                   .live_instrument_id / .instrument_id, .broker_account_name
      get_orders : async callable(account_name) -> list[dict]  (ct_trader.get_orders)
      on_naked   : callable(strategy, instrument, reason, confirmed_naked) — the
                   executor's _handle_naked_bracket (schedules page + gated flatten)

    Rules (mirror _try_save_bracket_order_ids):
      - Only bracket-intent seats (tp_ticks>0 AND sl_ticks>0) can be naked; a
        market-only / signal_close seat legitimately has no Working stop → skip.
      - No Working STOP on CT /orders → confirmed_naked=True (page + gated flatten).
      - Stop present → survived / re-placed → nothing to do.
      - get_orders raises → confirmed_naked=False (page-only; never auto-flatten
        an unconfirmable, possibly-still-bracketed position).

    Poll protocol (must match _try_save_bracket_order_ids, not just its matcher):
      the fill-time path retries the CT /orders query poll_attempts × retry_sleep_s
      to absorb transient CT REST indexing lag / incomplete pages. A single poll
      here would let a momentary partial /orders read report a healthy sibling as
      naked → (if ralph_auto_flatten_on_naked_bracket is on) flatten a HEALTHY
      seat. So the re-verify retries with the SAME schedule: it only concludes
      confirmed_naked after the full window still shows no Working STOP, and a
      get_orders error retries before falling back to unconfirmed (page-only).
      (#831 — Forge cross-vendor review: protocol fidelity, not just matcher.)

    Returns a per-seat outcome list for logging/assertion; never raises.
    """
    attempts = max(1, int(poll_attempts))
    outcomes: list[dict] = []
    for sib in siblings:
        params = getattr(sib, "parameters", None) or {}
        try:
            tp_ticks = int(params.get("tp_ticks", 0) or 0)
            sl_ticks = int(params.get("sl_ticks", 0) or 0)
        except (TypeError, ValueError):
            tp_ticks = sl_ticks = 0
        if not (tp_ticks > 0 and sl_ticks > 0):
            outcomes.append({"strategy_id": getattr(sib, "id", None), "action": "skip_no_bracket"})
            continue

        instrument = getattr(sib, "live_instrument_id", None) or getattr(sib, "instrument_id", "")
        base_symbol = (instrument or "").replace(".v.0", "")

        confirmed_naked: Optional[bool] = None  # None until decided
        reason = ""
        stop_present = False
        for attempt in range(attempts):
            try:
                ct_orders = await get_orders(sib.broker_account_name)
                _tp_id, sl_id = match_bracket_orders(ct_orders, base_symbol)
                if sl_id is not None:
                    stop_present = True
                    break
                # No Working STOP this poll — retry the full window (mirrors the
                # fill-time stop-leg retry) before concluding the seat is naked.
                if attempt < attempts - 1:
                    await asyncio.sleep(retry_sleep_s)
                    continue
                confirmed_naked = True
                reason = (
                    "global cancelallorders (orphan recovery) stripped this seat's "
                    "protective Working STOP; no stop on CT /orders after "
                    f"{attempts} polls (#831)"
                )
            except Exception as e:  # noqa: BLE001
                if attempt < attempts - 1:
                    await asyncio.sleep(retry_sleep_s)
                    continue
                # Cannot confirm after the full window — page-only, never
                # auto-flatten an unconfirmable (possibly-still-bracketed) position.
                confirmed_naked = False
                reason = (
                    f"global cancelallorders (orphan recovery) fired; CT /orders re-verify "
                    f"FAILED for this seat after {attempts} polls ({e}) — bracket state "
                    f"unconfirmed (#831)"
                )

        if stop_present:
            outcomes.append({"strategy_id": sib.id, "action": "stop_present"})
            continue

        try:
            on_naked(sib, instrument, reason=reason, confirmed_naked=confirmed_naked)
        except Exception as e:  # noqa: BLE001 — a routing failure must not abort the sweep
            log.error(
                "reverify_sibling_route_failed: strategy_id=%s error=%s",
                getattr(sib, "id", None), str(e),
            )
            outcomes.append({"strategy_id": sib.id, "action": "route_error", "error": str(e)})
            continue
        outcomes.append(
            {"strategy_id": sib.id, "action": "routed_naked", "confirmed_naked": confirmed_naked}
        )
    return outcomes


async def clear_recovered_seat_leftover_legs(
    *,
    strategy,
    ct_instrument: str,
    get_orders,
    siblings_exposed,
    cancel_all_orders,
    on_unclearable,
    on_naked_reverify=None,
    poll_attempts: int = 3,
    retry_sleep_s: float = 0.5,
) -> dict:
    """#841 pure core: after a recovered seat's flatten where the GLOBAL cancel was
    SKIPPED (to protect the fleet, #831), the recovering seat's OWN wedged TP/SL
    legs may still be resting. On a now-flat quarantined seat a later fill of a
    leftover leg = phantom re-entry. CrossTrade exposes no per-order/per-account
    cancel — only the global cancelallorders — so this net:

      1. reads the recovering seat's own working orders and detects leftover legs
         (orders_for_instrument on its own CT /orders);
      2. no leftover → clean, nothing to do;
      3. leftover present AND a sibling is STILL exposed (DB or broker) NOW → cannot
         safely global-cancel (it would strip the sibling's protective stop); PAGE
         the operator with the leftover order IDs + a manual-cancel instruction
         (the capability-honest degrade);
      4. leftover present AND no sibling exposed NOW → the global cancel is safe
         (nothing to strip): fire it, run the fleet re-verify net (a sibling could
         open in the race), then re-verify the seat's legs cleared; if they persist
         after the poll window, page.

    Dependency-injected so it is unit-testable without the executor:
      strategy         : LiveStrategy-like (.id, .broker_account_name)
      get_orders       : async callable(account_name) -> list[dict]
      siblings_exposed : async callable() -> int  (re-check DB+broker sibling-open NOW)
      cancel_all_orders: async callable(account_name, instrument_id) -> bool
      on_unclearable   : callable(strategy, instrument, order_ids, reason) — page
      on_naked_reverify: optional async callable() — fleet re-verify after a fired cancel

    Returns an outcome dict (for logging/assertion); never raises.
    """
    account = strategy.broker_account_name
    base_symbol = ct_instrument.replace(".v.0", "")
    outcome: dict = {
        "checked": False,
        "leftover_order_ids": [],
        "action": None,
        "error": None,
    }

    # 1. Read the recovering seat's OWN working orders. A read failure must not be
    #    treated as "clean" — page for visibility (never assume a flat seat has no
    #    dangling entry-capable order).
    try:
        ct_orders = await get_orders(account)
    except Exception as e:  # noqa: BLE001
        outcome["error"] = str(e)
        outcome["action"] = "paged_unconfirmed"
        reason = (
            f"could not read own CT /orders after recovery ({e}); leftover bracket "
            f"legs on {account} UNCONFIRMED — a resting leg could re-enter the flat seat (#841)"
        )
        try:
            on_unclearable(strategy, ct_instrument, [], reason=reason)
        except Exception as ce:  # noqa: BLE001
            log.error("leftover_leg_page_failed: strategy_id=%s error=%s",
                      getattr(strategy, "id", None), str(ce))
        return outcome

    outcome["checked"] = True
    leftover = orders_for_instrument(ct_orders, base_symbol)
    outcome["leftover_order_ids"] = leftover
    if not leftover:
        outcome["action"] = "clean"
        return outcome

    # 2. Leftover legs present. Can we safely clear them via the GLOBAL cancel?
    #    Re-check sibling exposure NOW (DB + broker). Fail-safe: any error →
    #    assume exposed → do NOT fire the fleet-stripping cancel.
    try:
        exposed = int(await siblings_exposed())
    except Exception as e:  # noqa: BLE001
        log.warning("leftover_leg_sibling_recheck_failed: strategy_id=%s error=%s — "
                    "assuming exposed, will not global-cancel (#841)",
                    getattr(strategy, "id", None), str(e))
        exposed = 1

    if exposed > 0:
        # Cannot global-cancel without stripping a sibling's stop. Page the
        # operator with the specific leftover order IDs — capability-honest degrade.
        outcome["action"] = "paged_unclearable"
        reason = (
            f"recovered seat has leftover bracket leg(s) {leftover} that could re-enter "
            f"the now-flat seat, but {exposed} sibling seat(s) still hold an open position "
            f"— a global cancelallorders would strip their protective stops, so it is NOT "
            f"safe to clear automatically. Manually cancel these orders in NinjaTrader (#841)."
        )
        log.error(
            "recovered_seat_leftover_legs_unclearable: strategy_id=%s account=%s "
            "instrument=%s leftover=%s sibling_exposed=%d (#841)",
            getattr(strategy, "id", None), account, ct_instrument, leftover, exposed,
        )
        try:
            on_unclearable(strategy, ct_instrument, leftover, reason=reason)
        except Exception as ce:  # noqa: BLE001
            log.error("leftover_leg_page_failed: strategy_id=%s error=%s",
                      getattr(strategy, "id", None), str(ce))
        return outcome

    # 3. No sibling exposed → the global cancel is safe (no open sibling position =
    #    no protective stop to strip; at worst it drops pending entry orders, which
    #    re-arm next signal). Fire it to clear the recovering seat's leftover legs.
    log.warning(
        "recovered_seat_leftover_legs_clearing: strategy_id=%s account=%s instrument=%s "
        "leftover=%s no sibling exposed → firing (now-safe) global cancelallorders (#841)",
        getattr(strategy, "id", None), account, ct_instrument, leftover,
    )
    try:
        await cancel_all_orders(account, ct_instrument)
    except Exception as e:  # noqa: BLE001
        outcome["error"] = str(e)
        # The webhook may still have reached NT (fire-and-forget) — fall through to
        # the re-verify poll to learn whether the legs actually cleared.

    # 3b. Fleet re-verify net: a sibling could have opened between the exposure
    #     re-check and the fired cancel (the same concurrent race #831 guards).
    if on_naked_reverify is not None:
        try:
            await on_naked_reverify()
        except Exception as e:  # noqa: BLE001
            log.error("leftover_leg_fleet_reverify_failed: strategy_id=%s error=%s",
                      getattr(strategy, "id", None), str(e))

    # 4. Re-verify the recovering seat's legs actually cleared. Poll the same
    #    window shape the fill-time / sibling re-verify uses to absorb CT REST lag.
    attempts = max(1, int(poll_attempts))
    still: list[str] = leftover
    for attempt in range(attempts):
        try:
            ct_orders = await get_orders(account)
            still = orders_for_instrument(ct_orders, base_symbol)
        except Exception as e:  # noqa: BLE001
            outcome["error"] = str(e)
            still = leftover  # unconfirmed — keep last known
        if not still:
            break
        if attempt < attempts - 1:
            await asyncio.sleep(retry_sleep_s)

    if still:
        outcome["action"] = "still_present_after_cancel"
        outcome["leftover_order_ids"] = still
        reason = (
            f"fired global cancelallorders to clear leftover leg(s) on the recovered "
            f"seat, but {still} still show on CT /orders after {attempts} polls — a "
            f"resting leg could re-enter the flat seat. Manually cancel in NinjaTrader (#841)."
        )
        log.error(
            "recovered_seat_leftover_legs_persist: strategy_id=%s account=%s "
            "instrument=%s still=%s (#841)",
            getattr(strategy, "id", None), account, ct_instrument, still,
        )
        try:
            on_unclearable(strategy, ct_instrument, still, reason=reason)
        except Exception as ce:  # noqa: BLE001
            log.error("leftover_leg_page_failed: strategy_id=%s error=%s",
                      getattr(strategy, "id", None), str(ce))
    else:
        outcome["action"] = "cleared_via_global_cancel"
        log.warning(
            "recovered_seat_leftover_legs_cleared: strategy_id=%s account=%s instrument=%s (#841)",
            getattr(strategy, "id", None), account, ct_instrument,
        )
    return outcome


async def attempt_second_path_flatten(
    *,
    ct_trader,
    strategy,
    ct_instrument: str,
    counter_action: str,
    counter_qty: int,
    verify_sleep_s: float = 3.0,
    sibling_open_positions: int = 0,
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

    #831 — cancelallorders is GLOBAL and strips the FLEET's stops:
        CrossTrade's cancelallorders cancels orders on ALL accounts (gotcha
        #22; trading.py:416), and it is the only cancel command CT exposes —
        there is no per-order / per-account cancel. Firing it here to prep
        ONE quarantined seat's flatten strips every OTHER open seat's
        protective Working TP/SL — funded PA followers included — with no
        re-arm and no liveness check, so siblings ride naked until the next
        session flatten (the #575 catastrophe, fleet-wide).

        Prevention: when ``sibling_open_positions > 0`` (another seat holds
        an open position that a global cancel would strip), SKIP the cancel
        entirely. The counter-market step is a FRESH opposite MARKET order
        through the standard order-entry pipeline — it does NOT depend on
        the wedged bracket being cancelled (that rationale applies to the
        primary ``closeposition`` opcode, not to a market entry), so skipping
        the cancel costs the recovery nothing while protecting the fleet.

        When ``sibling_open_positions == 0`` the cancel fires as before
        (nothing to strip); ``detail["cancel_all_fired"]`` tells the caller
        whether it fired so it can run the post-cancel sibling re-verify net
        (covers the concurrent race where a sibling opens mid-sequence).

    Caveats:
        - place_order will be a fresh entry on NT if no position exists,
          but the caller verifies current_position != 0 before invoking.
    """
    detail: dict = {
        "cancel_all_attempted": False,
        "cancel_all_ok": None,
        "cancel_all_error": None,
        "cancel_all_fired": False,
        "cancel_all_skipped_reason": None,
        "counter_attempted": False,
        "counter_ok": None,
        "counter_error": None,
        "verified_flat": False,
        "verify_error": None,
    }

    base_symbol = ct_instrument.replace(".v.0", "")

    # Step 1: clear this seat's wedged bracket orders — but ONLY when no other
    # seat is exposed. cancelallorders is GLOBAL (#831): firing it strips the
    # whole fleet's protective stops. Skip it when a sibling holds an open
    # position; the counter-market below is a fresh MARKET order that does not
    # need the cancel. Best-effort — a cancel failure doesn't block the counter.
    if sibling_open_positions > 0:
        detail["cancel_all_skipped_reason"] = (
            f"global cancelallorders skipped to protect {sibling_open_positions} "
            f"sibling seat(s) with open positions (#831)"
        )
        log.warning(
            "orphan_recovery_cancel_skipped: strategy_id=%d account=%s instrument=%s "
            "sibling_open_positions=%d — global cancelallorders would strip the fleet's stops; "
            "proceeding with counter-market only (#831)",
            strategy.id, strategy.broker_account_name, ct_instrument,
            sibling_open_positions,
        )
        log_flatten_attempt(
            strategy_id=strategy.id,
            instrument=ct_instrument,
            method="cancelallorders",
            attempt=1,
            success=False,
            elapsed_ms=0,
            send_error="skipped_to_protect_fleet",
            extra={"sibling_open_positions": sibling_open_positions},
        )
    else:
        t0 = _time_mod.monotonic()
        detail["cancel_all_attempted"] = True
        try:
            cancel_ok = await ct_trader.cancel_all_orders(
                strategy.broker_account_name, ct_instrument,
            )
            detail["cancel_all_ok"] = bool(cancel_ok)
            detail["cancel_all_fired"] = True
        except Exception as e:
            detail["cancel_all_error"] = str(e)
            # The webhook may have reached NT before the exception (fire-and-
            # forget): treat the global cancel as fired so the caller still runs
            # the sibling re-verify net rather than assuming nothing was stripped.
            detail["cancel_all_fired"] = True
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
        result = await ct_trader.place_exit_order(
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


def format_recovered_seat_leftover_msg(
    *,
    strategy_name,
    strategy_id: int,
    instrument: str,
    account: str,
    order_ids: list,
    reason: str,
) -> str:
    """#841 single-shot Telegram body when a recovered seat's leftover bracket
    legs could not be auto-cleared — either a sibling was still exposed (so a
    global cancel would strip its stop), the /orders read failed, or the legs
    persisted after a fired global cancel. CrossTrade exposes no per-order cancel,
    so this asks the operator to cancel the specific orders in NinjaTrader.
    """
    ts = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S UTC")
    ids = ", ".join(str(o) for o in order_ids) if order_ids else "(unconfirmed)"
    return (
        "⚠️ <b>Ralph recovered-seat leftover legs</b>\n\n"
        f"Strategy: {strategy_name} (id={strategy_id})\n"
        f"Instrument: {instrument}\n"
        f"Account: {account}\n"
        f"Leftover order IDs: {ids}\n"
        f"At: {ts}\n\n"
        f"{reason}\n\n"
        "The seat is FLAT and quarantine cleared, but a resting leg could re-enter "
        "it. CrossTrade has no per-order cancel — manually cancel the listed orders "
        "in NinjaTrader (Orders tab)."
    )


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
