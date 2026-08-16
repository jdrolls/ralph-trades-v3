"""
Risk Manager

Account-level safety rails only. Does NOT modify strategy behavior.

Per PRD Core Principle: "The #1 goal of live trading is to execute
strategies exactly as they were backtested."

Risk management exists to:
- Prevent account blowup (sim account that Apex copies)
- Enforce position limits
- Emergency shutoff on catastrophic drawdown
"""

import asyncio
import logging
import threading
import time
from dataclasses import dataclass
from typing import Optional

from src.live._alert_audit import (
    ACTION_DROP,
    ACTION_IMMEDIATE,
    SEVERITY_CRITICAL,
    SOURCE_RISK,
    record_fire,
)

log = logging.getLogger(__name__)

# #624: the reason can_trade returns when the max_drawdown circuit breaker
# emergency-disables a seat. Shared constant so the two breaker return sites and
# any consumer cannot drift apart. NOTE: the executor's blowout-event producer
# does NOT match this string — it drives off the authoritative _last_cliff_detail
# stamp (set atomically at the disable site) so an earlier-firing gate can never
# mask the durable record. The string remains for operator-facing _dbg_risk_reasons.
MAX_DRAWDOWN_CIRCUIT_BREAKER_REASON = "max_drawdown_circuit_breaker"

# #829: fallback worst-case single-trade loss (dollars) used ONLY by the
# firm-floor snapshot breaker when the caller could not size a per-contract
# worst case (no sl_ticks). It exists so the fail-CLOSED snapshot breaker still
# keeps a real cushion in front of the firm trailing floor instead of degrading
# to "block only once already at/through the floor" (which would be a residual
# fail-open on a seat with no SL-derived sizing). All current live NULL-DLL
# seats carry sl_ticks, so this is a belt-and-suspenders default, not the norm.
FIRM_FLOOR_FALLBACK_WORST_CASE_DOLLARS = 500.0


def _post_unloaded_persistent_telegram(
    strategy_id: int,
    unmeasurable_for: float,
    loop: "asyncio.AbstractEventLoop | None" = None,
) -> None:
    """#576 ask 3: synchronous body of the persistent unloaded-balance Telegram
    escalation. Follows the engine's existing sync send_telegram pattern
    (engine/src/jobs/eval_threshold_monitor.py / scripts/update_prop_farm_balances.py):
    requests.post with explicit non-200 logging (feedback_curl_silent_telegram_failure)
    and a broad except so a Telegram failure can NEVER break the risk gate; send
    failures log at 🚨 ERROR (one-shot page, no retry — a lost page must clear the
    monitor-grep threshold, SFH review).
    Token/chat come from pydantic settings — os.environ is NOT populated from .env in
    this process (see __init__ note on ralph_live_backtest_faithful).

    #1315: `loop` is the executor's event loop, captured by the caller while it was
    still ON that loop. This body runs on a daemon thread where
    `asyncio.get_running_loop()` raises, so without it every `record_fire` here
    would degrade to a logged no-op and the risk manager would stay an audit blind
    spot — the exact gap wave 5 exists to close."""
    try:
        import requests
        from src.config import get_settings

        settings = get_settings()
        token = getattr(settings, "telegram_bot_token", "")
        chat_id = getattr(settings, "telegram_chat_id", "")
        if not token or not chat_id:
            log.info("telegram_skipped: telegram_bot_token/telegram_chat_id not configured")
            record_fire(
                "unloaded_persistent", str(strategy_id), severity=SEVERITY_CRITICAL,
                delivery_action=ACTION_DROP, delivered=False, source=SOURCE_RISK,
                loop=loop,
            )
            return
        msg = (
            f"\U0001f6a8 Ralph risk gate: strategy_id={strategy_id} real account balance "
            f"NEVER loaded for {unmeasurable_for:.0f}s — seat soft-blocked the whole gap "
            f"(max_drawdown_real_balance_unloaded_persistent). Check the balance-refresh "
            f"pipeline / prop_farm_accounts.current_balance. (#576)"
        )
        resp = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": msg},
            timeout=10,
        )
        if getattr(resp, "status_code", None) != 200:
            # 🚨 + ERROR (SFH review): this is a ONE-SHOT page with no retry —
            # a lost page recreates the exact journal-only failure class #576
            # fixes, so the failure itself must clear the 🚨/ERROR
            # monitor-grep threshold.
            log.error(
                "🚨 telegram_send_non_200: status=%s body=%s — persistent unloaded-balance page LOST for strategy_id=%d",
                getattr(resp, "status_code", "?"),
                str(getattr(resp, "text", ""))[:200],
                strategy_id,
            )
        record_fire(
            "unloaded_persistent", str(strategy_id), severity=SEVERITY_CRITICAL,
            delivery_action=ACTION_IMMEDIATE,
            delivered=getattr(resp, "status_code", None) == 200,
            source=SOURCE_RISK, message=msg, loop=loop,
        )
    except Exception as exc:
        log.error(
            "🚨 telegram_send_exception: %s — persistent unloaded-balance page LOST for strategy_id=%d",
            exc, strategy_id,
        )
        try:
            record_fire(
                "unloaded_persistent", str(strategy_id), severity=SEVERITY_CRITICAL,
                delivery_action=ACTION_IMMEDIATE, delivered=False, source=SOURCE_RISK,
                loop=loop,
            )
        except Exception:
            pass


def _send_unloaded_persistent_telegram(strategy_id: int, unmeasurable_for: float) -> None:
    """#576 ask 3: fire-and-forget wrapper. can_trade() is sync code running ON the
    executor's event loop, so a blocking 10s HTTP call would stall every strategy's
    tick — the POST runs on a daemon thread instead. One-shot per seat per gap
    (gated by _unloaded_balance_escalated at the call site), so thread volume is
    bounded. Never raises.

    #1315: the executor's loop is captured HERE, on the loop thread, and handed to
    the worker. The worker cannot discover it itself — `get_running_loop()` raises
    off-loop — and a `None` loop makes every `alert_fires` row from this path a
    silent no-op. Capture failure is not fatal: the page still sends, only its
    ledger row is skipped."""
    try:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # can_trade() called from sync test/CLI context — no loop to schedule
            # the audit row onto. The Telegram page below is unaffected.
            loop = None
        threading.Thread(
            target=_post_unloaded_persistent_telegram,
            args=(strategy_id, unmeasurable_for, loop),
            name=f"tg-unloaded-{strategy_id}",
            daemon=True,
        ).start()
    except Exception as exc:
        log.error(
            "🚨 telegram_thread_spawn_failed: %s — persistent unloaded-balance page LOST for strategy_id=%d",
            exc, strategy_id,
        )


@dataclass
class RiskLimits:
    """Risk limits for a live strategy."""

    max_positions: int = 1
    daily_loss_limit: float = 500.0
    max_drawdown: float = 2000.0
    max_global_positions: int = 10
    global_daily_loss_limit: float = 5000.0


class RiskManager:
    """Account-level safety rails. Does not modify strategy behavior."""

    def __init__(self, global_limits: Optional[RiskLimits] = None):
        self.global_limits = global_limits or RiskLimits()
        self._disabled_strategies: set[int] = set()
        self._global_daily_pnl: float = 0.0
        self._global_position_count: int = 0
        self._last_limit_log: dict[int, float] = {}  # strategy_id -> last log time
        # #550: state for the "real balance not yet loaded" soft-BLOCK gate.
        # _last_unloaded_balance_log throttles the recurring warning so the
        # staleness gap does not spam the log every tick. _first_unloaded_balance_seen
        # stamps when a seat FIRST became unmeasurable so we can escalate if it stays
        # that way past _unloaded_balance_escalate_seconds (the balance feed only
        # runs twice daily, so a NULL-balance eval / failing feed can sit unloaded
        # for HOURS — that is operator-actionable, not a brief session-open blip).
        # _unloaded_balance_escalated dedups the one-shot escalation. All three are
        # cleared for a strategy the moment its real balance loads (use_real path).
        self._last_unloaded_balance_log: dict[int, float] = {}  # strategy_id -> last log time
        self._first_unloaded_balance_seen: dict[int, float] = {}  # strategy_id -> first-unloaded epoch
        self._unloaded_balance_escalated: set[int] = set()  # strategy_ids already escalated
        self._mdd_disabled_real_warned: set[int] = set()  # strategy_ids already warned for disabled real maxDD
        # #553: one-shot alarm for the DLL=0 stale-window residual. A real
        # (funded/eval) seat trading on a STALE balance with NO intraday
        # daily_loss_limit floor (DLL None or 0 — e.g. Apex intraday-trail seats
        # where DLL=0 until #470) has NO intraday maxDD floor during the stale
        # window: the breaker reads a stale real_dd that only refreshes on the
        # twice-daily balance feed. Surface the broken/lagging feed before the
        # floor silently lapses on a live trade. Deduped per strategy; re-armed
        # when the balance comes back fresh (use_real path below).
        self._stale_no_dll_floor_warned: set[int] = set()  # strategy_ids already warned for stale+no-DLL-floor
        self._unloaded_balance_escalate_seconds: float = 900.0  # 15 min past a normal load
        # #624: per-strategy detail of the LAST max_drawdown cliff, stamped
        # ATOMICALLY with disable_strategy() at the exact breaker site (real vs
        # in-memory path) so the executor can write a durable blowout_events row
        # with the authoritative reason / cliff_pnl / max_drawdown_threshold WITHOUT
        # plumbing winner_id/sim_account_id into the hot can_trade signature.
        # consume-once: the executor POPs this whenever it is present (driven off
        # this stamp, NOT off the returned reason string — so an earlier-firing gate
        # like daily_loss_limit can never mask the durable record). It is present
        # ONLY on the single tick a maxDD branch runs (every later tick
        # short-circuits to "emergency_disabled" at the top of can_trade before
        # re-stamping), so the row is written exactly once per cliff episode. A
        # stale, un-consumed entry is simply overwritten on the next genuine cliff.
        self._last_cliff_detail: dict[int, dict] = {}  # strategy_id -> {reason, cliff_pnl, max_drawdown_threshold}
        # Backtest-faithful mode: when true, skip the three LIVE-ONLY gates that
        # the backtest does not model and that therefore cause live↔backtest
        # deviation — (1) the #387 real-balance drawdown-floor gate, (2) the
        # cross-fleet global_position_limit, (3) the cross-fleet
        # global_daily_loss_limit. The per-strategy gates that DO mirror the
        # backtest (max_positions, daily_loss_limit, max_drawdown trailing kill)
        # remain enforced so live still blows accounts exactly as backtested.
        # Default OFF → byte-identical to prior behavior until explicitly enabled.
        # Read through pydantic Settings (config.py has env_file=".env") — the
        # codebase's canonical config path. os.environ is NOT populated from
        # .env here (no load_dotenv / systemd EnvironmentFile), so reading
        # settings is the only reliable source. Lazy import mirrors executor.py's
        # get_settings() usage and avoids any module import-order coupling.
        from src.config import get_settings

        self._backtest_faithful: bool = bool(
            getattr(get_settings(), "ralph_live_backtest_faithful", False)
        )
        if self._backtest_faithful:
            log.warning(
                "risk_backtest_faithful_mode=ON — skipping live-only gates "
                "(real_account_near_drawdown_floor, global_position_limit, "
                "global_daily_loss_limit). Per-strategy gates still enforced."
            )
        # #829: firm-floor snapshot breaker. The composite-critical gap the audit
        # found is that for real seats whose per-seat DLL is NULL/0 (tradeify/
        # bulenox/lucid/mffu/tradeday/blueguardian + Apex-intraday) there is NO
        # effective intraday account-floor protection: the #247 order-time gate was
        # never built, the #387 near-floor gate is SKIPPED in backtest-faithful mode
        # (which prod runs), and the #476 real-balance breaker reads the ~daily
        # balance feed (treated fresh for 4.5 days). This breaker closes that gap by
        # blocking NEW entries for those seats when the FRESH 60s broker-truth
        # snapshot (nt_account_snapshots, PR#209) shows the account at/near its firm
        # trailing floor — and, unlike #387, it FAILS CLOSED: a missing or stale
        # snapshot BLOCKS entries (never skips the gate). It runs in faithful mode
        # too (real seats only), mirroring the #550b posture. The executor feeds it
        # fresh snapshot equity + a freshness verdict computed as NOW − received_at
        # (last confirmed snapshot arrival), read event-driven per entry attempt
        # (≪ the 60s snapshot cadence).
        #
        # `is True` (not bool()) is deliberate: this arms a MONEY-PATH breaker that
        # can halt live entries, so only an explicit real-True settings value may
        # arm it — a stray truthy object (e.g. a MagicMock'd config in tests) must
        # NOT silently enable it. Default OFF → byte-identical to prior behavior;
        # armed via RALPH_FIRM_FLOOR_SNAPSHOT_BREAKER_ENABLED once live snapshot
        # resolution is confirmed for every real NULL-DLL seat.
        self._firm_floor_breaker_enabled: bool = (
            getattr(get_settings(), "ralph_firm_floor_snapshot_breaker_enabled", False)
            is True
        )
        # Throttle for the firm-floor breaker's block logging (per strategy).
        self._last_firm_floor_log: dict[int, float] = {}
        if self._firm_floor_breaker_enabled:
            log.warning(
                "risk_firm_floor_snapshot_breaker=ON — real seats with NULL/0 "
                "daily_loss_limit are fail-CLOSED gated on fresh nt_account_snapshots "
                "broker truth (missing/stale snapshot BLOCKS new entries)."
            )

    def can_trade(
        self,
        strategy_id: int,
        current_position: int,
        daily_pnl: float,
        total_pnl: float,
        max_positions: Optional[int],
        daily_loss_limit: Optional[float],
        max_drawdown: Optional[float],
        *,
        historical_pnl: float = 0.0,
        current_balance: Optional[float] = None,
        high_water_mark: Optional[float] = None,
        account_size: Optional[float] = None,
        firm: Optional[str] = None,
        drawdown_type: Optional[str] = None,
        real_balance_stale: Optional[bool] = None,
        contract_worst_case_loss: Optional[float] = None,
        real_balance_safety_buffer: float = 2.0,
        has_real_account: bool = False,
        snapshot_balance: Optional[float] = None,
        snapshot_stale: Optional[bool] = None,
    ) -> tuple[bool, str]:
        """Check if a strategy is allowed to trade.

        Returns:
            (can_trade, reason) - reason is empty if can_trade is True

        Note: max_positions, daily_loss_limit, and max_drawdown are optional.
        When max_positions is None, its check is skipped. When daily_loss_limit
        or max_drawdown is None or <= 0, that per-seat breaker is disabled to
        allow faithful backtest execution. A real (funded/eval) seat whose
        max_drawdown is disabled emits a one-shot ERROR alarm with token
        "🚨 real_account_max_drawdown_disabled"; the real-account breaker is
        DISARMED for that seat but can_trade does not block it for that reason.

        #387 (real-balance drawdown gate): when the linked prop-firm account's
        live balance data is supplied (current_balance / high_water_mark / firm),
        a NEW ADDITIVE gate blocks new entries when the account is closer to its
        firm trailing-drawdown floor than `real_balance_safety_buffer` ×
        worst-case-single-trade loss. This gate is FAIL-OPEN: any error in its
        computation logs a warning and falls through to the existing gates — a
        bug here must never halt all trading. When real-balance data is absent
        (None), behavior is byte-identical to the prior implementation.

        #388 (historical_pnl carry-forward): `historical_pnl` (default 0.0) is
        added to `total_pnl` for the max_drawdown breaker so that a strategy's
        cumulative P&L survives strategy-switch / data-refresh resets of
        live_strategies.total_pnl. With the default of 0.0, behavior is
        unchanged.

        #476 (real-account max_drawdown breaker): when live real-balance data
        is supplied and faithful mode is off, the max_drawdown breaker uses the
        real account drawdown (`current_balance - high_water_mark`) instead of
        phantom-prone in-memory `total_pnl + historical_pnl`. real_dd does NOT
        add historical_pnl because the real balance already reflects account
        history. `real_balance_stale`: True → the breaker uses the STRICTER of
        real_dd and effective_total as a safety fallback (with a distinct
        warning) so a broken balance-update path cannot leave the breaker blind;
        False → trust real_dd (fresh); None → trust real_dd, but the executor
        only passes None for bench rows (where this input is unused) — for a real
        account it always passes a definite bool and degrades unknown freshness
        to True (stale) rather than silently trusting it.

        #550b (real-account breaker applies in faithful mode too): the
        real-account paths above are gated on `(not faithful) OR has_real_account`,
        not `not faithful` alone. The live executor runs faithful so pure bench
        seats (no real account → has_real_account False) blow exactly as
        backtested, but any seat with a real prop account (funded OR eval — both
        carry follower_accounts) is protected by its actual account drawdown even
        in faithful mode; otherwise faithful mode disables a funded gold seat on
        the phantom .v.0 in-memory total_pnl (243, 2026-06-09) while the real
        account has room. Purely additive: non-faithful mode and
        bench-without-a-real-account in faithful are byte-identical.

        #550 (open-time staleness gap): when the seat IS a real (funded/eval)
        account (`has_real_account=True`) but its in-memory real-balance is NOT
        yet loaded (current_balance / high_water_mark None — the session-open gap
        before the first balance refresh, which can persist for HOURS since the
        feed runs twice daily), the breaker SOFT-BLOCKS (returns False WITHOUT
        disabling) — in either mode — instead of
        falling back to the phantom-prone in-memory effective_total. This neither
        phantom-disables a real account we cannot measure (243, 2026-06-09) NOR
        lets it trade unprotected in a window where the #476 breaker and #387
        floor gate are both inert; the seat auto-recovers the instant its balance
        loads. A seat unmeasurable past `_unloaded_balance_escalate_seconds`
        emits a one-shot ERROR alarm. `has_real_account` defaults False, so every
        existing caller (and bench/paper seats) keeps byte-identical behavior —
        only a seat the executor knows copies to a live prop account opts in.
        """
        # Strategy has been emergency-disabled
        if strategy_id in self._disabled_strategies:
            return False, "emergency_disabled"

        # Strategy daily loss limit (skip if not set or zero — faithful execution).
        # daily_loss_limit=0 means "no limit configured"; treat same as None.
        if daily_loss_limit is not None and daily_loss_limit > 0 and daily_pnl <= -daily_loss_limit:
            now = time.time()
            last = self._last_limit_log.get(strategy_id, 0)
            if now - last >= 300:  # Log at most once per 5 minutes
                log.warning(
                    "daily_loss_limit_hit: strategy_id=%d daily_pnl=%s limit=%s",
                    strategy_id,
                    daily_pnl,
                    -daily_loss_limit,
                )
                self._last_limit_log[strategy_id] = now
            return False, "daily_loss_limit"

        # Strategy position limit (skip if not set — faithful execution)
        if max_positions is not None and abs(current_position) >= max_positions:
            return False, "max_positions"

        # #624/#387: the near-floor soft-block is DEFERRED, not returned inline,
        # so the max_drawdown breaker below runs FIRST. A real seat that has ALSO
        # breached its max_drawdown must emergency-disable (and stamp the durable
        # blowout_events cliff) rather than be soft-blocked forever by the
        # non-latching floor gate (Forge #624 — permanent mask). We set this flag
        # here and honor it only AFTER the breaker chain. The floor gate is
        # LIVE-ONLY (skipped in faithful mode), so this flag is never set in the
        # production faithful executor → behavior there is byte-identical.
        deferred_floor_block = False

        # #387: Real-balance drawdown gate (ADDITIVE, FAIL-OPEN).
        # Blocks NEW entries when the linked prop-firm account's live balance is
        # closer to its firm trailing-drawdown floor than a safety buffer ×
        # worst-case single-trade loss. This is an extra protection layer in
        # FRONT of the existing max_drawdown breaker; it never weakens an
        # existing gate and never blocks when real-balance data is absent.
        #
        # FAIL-OPEN contract: ANY exception (or missing/unsizable data) here
        # logs a warning and falls through to the existing gates below. A bug
        # in this block must NEVER halt all trading.
        try:
            if (
                not self._backtest_faithful  # LIVE-ONLY gate — skipped in faithful mode
                and current_balance is not None
                and high_water_mark is not None
                and firm is not None
                and account_size is not None
            ):
                from src.core.firm_configs import get_firm_config

                cfg = get_firm_config(str(firm), int(account_size))
                # Trailing / EOD drawdown trails the high-water mark.
                floor = float(high_water_mark) - float(cfg.trailing_drawdown)
                distance = float(current_balance) - floor

                # Size the buffer off the worst-case single-trade loss. When the
                # caller did not supply it, fall back to the strategy's
                # daily_loss_limit (if positive). If neither is available we
                # cannot size the buffer → skip the gate (fail-open).
                if contract_worst_case_loss is not None and contract_worst_case_loss > 0:
                    worst_case = float(contract_worst_case_loss)
                elif daily_loss_limit is not None and daily_loss_limit > 0:
                    worst_case = float(daily_loss_limit)
                else:
                    worst_case = 0.0

                if worst_case > 0:
                    required = real_balance_safety_buffer * worst_case
                    if distance < required:
                        log.error(
                            "real_account_near_drawdown_floor: strategy_id=%d firm=%s "
                            "current_balance=%.2f floor=%.2f distance=%.2f "
                            "buffer=%.2fx worst_case=%.2f required=%.2f",
                            strategy_id,
                            firm,
                            float(current_balance),
                            floor,
                            distance,
                            real_balance_safety_buffer,
                            worst_case,
                            required,
                        )
                        # #624/#387: DEFER (do not return) — let the max_drawdown
                        # breaker below run first so a breached seat disables+records.
                        deferred_floor_block = True
        except Exception as exc:  # noqa: BLE001 — fail-open by design
            log.warning(
                "real_balance_gate_error: strategy_id=%d firm=%s — "
                "falling through to existing gates (NOT blocking): %s",
                strategy_id,
                firm,
                exc,
            )

        # Catastrophic drawdown - emergency disable.
        # #388: include carried historical_pnl so a strategy-switch / data-refresh
        # reset of live_strategies.total_pnl does not erase cumulative drawdown.
        # historical_pnl defaults to 0.0 → behavior unchanged when not supplied.
        effective_total = total_pnl + historical_pnl
        mdd_enabled = max_drawdown is not None and max_drawdown > 0
        if mdd_enabled:
            # Re-arm the disarm alarm per episode: if the seat's maxDD comes back
            # (hot-reload fixed the row), a LATER disarm alarms again.
            self._mdd_disabled_real_warned.discard(strategy_id)
        # One-shot disarm alarm (#565 / Forge H4): fire for ANY real seat with a
        # disabled max_drawdown, BEFORE the use_real split — the unloaded-balance
        # gap (`elif has_real_account` below) can persist for HOURS, and a real
        # seat must never sit in that window silently disarmed. Deduped per
        # strategy via _mdd_disabled_real_warned.
        if (
            has_real_account
            and not mdd_enabled
            and strategy_id not in self._mdd_disabled_real_warned
        ):
            log.error(
                "🚨 real_account_max_drawdown_disabled: strategy_id=%d — real seat has NULL/0 max_drawdown; real-account breaker DISARMED. Set a max_drawdown for funded/eval seats.",
                strategy_id,
            )
            self._mdd_disabled_real_warned.add(strategy_id)
        # #476: for a real (funded) account, trust the real drawdown when FRESH and
        # only fall back to the phantom-prone effective_total when the balance is
        # STALE. We deliberately do NOT keep effective_total as an always-on OR-gate
        # alongside real_dd: that is exactly the phantom this fix removes (243 was
        # disabled on a −3540 in-memory total_pnl while real_dd was −957). Intraday
        # drawdown that the daily-cadence balance feed has not yet caught is covered
        # by the per-strategy daily_loss_limit gate above, which the executor feeds
        # real-time `daily_pnl + unrealized_pnl`.
        # #550b: the real-account breaker is gated on `(not faithful) OR
        # has_real_account`, NOT `not faithful` alone. The live executor runs in
        # backtest-faithful mode (RALPH_LIVE_BACKTEST_FAITHFUL=true) so bench/eval
        # seats blow exactly as backtested — but a REAL funded seat's actual account
        # drawdown is ground truth that must protect it even in faithful mode. With
        # the old `not faithful` gate, faithful mode disabled funded gold seat 243 on
        # the phantom in-memory total_pnl (the .v.0 opening mark) instead of the real
        # account — the #476 protection was dormant in prod (2026-06-09). This clause
        # is purely ADDITIVE to faithful mode (real seats only); non-faithful mode is
        # byte-identical (the `not faithful` disjunct already covers every seat), and
        # bench seats in faithful mode keep effective_total (has_real_account False).
        use_real = (
            (not self._backtest_faithful or has_real_account)
            and current_balance is not None
            and high_water_mark is not None
        )
        if use_real:
            # #550: the balance loaded → forget any prior unloaded-gap tracking so
            # a future gap escalates fresh.
            self._clear_unloaded_tracking(strategy_id)
            real_dd = float(current_balance) - float(high_water_mark)
            # #553 (DLL=0 stale-window residual): a REAL seat trading on a STALE
            # balance whose only intraday floor would be daily_loss_limit, but DLL
            # is None or 0 (e.g. Apex intraday-trail pre-#470), has NO intraday
            # maxDD floor in this window — the breaker_value below is a stale
            # real_dd that the twice-daily balance feed has not refreshed. This is
            # strictly safer than the phantom-disable it replaces, but it is
            # otherwise unmonitored; emit a one-shot operator alarm so a broken /
            # lagging balance-refresh feed is fixed before the floor lapses on a
            # live trade. Gated on has_real_account so non-real bench-with-balance
            # seats (non-faithful) never alarm. Re-arms below when the balance is
            # fresh again, so a later stale window alarms anew.
            _no_dll_floor = daily_loss_limit is None or daily_loss_limit <= 0
            if has_real_account and real_balance_stale is True and _no_dll_floor:
                if strategy_id not in self._stale_no_dll_floor_warned:
                    log.error(
                        "🚨 real_account_stale_balance_no_intraday_floor: strategy_id=%d real_dd=%.2f daily_loss_limit=%s — real seat trading on a STALE balance with NO intraday floor (DLL None/0); check the balance-refresh feed.",
                        strategy_id, real_dd, daily_loss_limit,
                    )
                    self._stale_no_dll_floor_warned.add(strategy_id)
            elif has_real_account and real_balance_stale is False:
                # Balance fresh again → re-arm so a future stale window re-alarms.
                self._stale_no_dll_floor_warned.discard(strategy_id)
            if real_balance_stale is True and not has_real_account:
                # #476 strict-fallback for a NON-real seat (the non-faithful
                # bench-with-balance edge): effective_total is a valid live signal,
                # so take the STRICTER of it and the stale real_dd.
                breaker_value = min(real_dd, effective_total)
                if effective_total < real_dd:
                    log.warning(
                        "real_balance_stale_using_strict_fallback: strategy_id=%d real_dd=%.2f effective_total=%.2f balance_updated_stale=True",
                        strategy_id, real_dd, effective_total,
                    )
            else:
                # Fresh balance, OR a REAL seat with a stale balance. For a real seat
                # we deliberately do NOT fold effective_total into the breaker even
                # when stale (#550b / Forge HIGH): effective_total can be the gold
                # .v.0 in-memory phantom (#472), so `min(real_dd, effective_total)`
                # would pick the phantom (−3297 vs a healthy real_dd −957) and
                # phantom-disable a real funded account on a stale window — the exact
                # bug #476/#550 exist to kill. The real account drawdown is ground
                # truth; intraday drawdown the stale balance has not yet caught is
                # covered by the real-time daily_loss_limit gate above. A stale
                # real_dd that itself breaches still disables below.
                breaker_value = real_dd
                if real_balance_stale is True:  # ⇒ has_real_account here
                    log.warning(
                        "real_balance_stale_real_account_trusting_real_dd: strategy_id=%d real_dd=%.2f effective_total=%.2f — NOT folding phantom-prone effective_total; daily_loss_limit covers the gap",
                        strategy_id, real_dd, effective_total,
                    )

            if mdd_enabled and breaker_value <= -max_drawdown:
                log.error(
                    "max_drawdown_hit_disabling_real: strategy_id=%d real_dd=%.2f current_balance=%.2f high_water_mark=%.2f stale=%s breaker_value=%.2f max_drawdown=%s",
                    strategy_id, real_dd, float(current_balance), float(high_water_mark), bool(real_balance_stale), breaker_value, -max_drawdown,
                )
                # #624: stash the authoritative cliff detail for the executor's
                # durable blowout_events write (real-account drawdown path).
                self._last_cliff_detail[strategy_id] = {
                    "reason": "max_drawdown_hit_disabling_real",
                    "cliff_pnl": float(breaker_value),
                    "max_drawdown_threshold": float(max_drawdown),
                }
                self.disable_strategy(strategy_id)
                return False, MAX_DRAWDOWN_CIRCUIT_BREAKER_REASON
        elif has_real_account:
            # #550 / #550b: a real (funded/eval) seat whose in-memory real-balance is
            # NOT yet populated (current_balance / high_water_mark are None — or,
            # rarely, only one of the two). Reached in EITHER mode (the #550b gate is
            # has_real_account, not `not faithful`), so a real seat is soft-blocked
            # rather than phantom-disabled even under backtest-faithful mode. This is
            # the session-open staleness gap before the executor's first real-balance
            # refresh, and because the balance feed runs only twice daily it can
            # persist for HOURS on a NULL-balance eval or a failing feed.
            #
            # We must NOT fall back to the phantom-prone in-memory effective_total
            # here: that is exactly the #461/#473 gold .v.0 opening-mark phantom (243
            # was emergency-disabled on a −3297 in-memory total_pnl one second after
            # open while the real Apex account had ~$1,510 of room, 2026-06-09).
            #
            # SOFT-BLOCK (return False WITHOUT disable_strategy) — NOT allow, NOT
            # phantom-disable:
            #   • never persists a disable → the seat auto-recovers the moment its
            #     balance loads and the real-dd path engages (no manual re-enable);
            #   • never lets an UNMEASURABLE real account open new entries in the gap,
            #     where BOTH the #476 breaker AND the #387 floor gate are inert (both
            #     require a loaded balance) and only daily_loss_limit would remain
            #     (which is $0 for Apex intraday-trail). Blocking entry for the gap is
            #     strictly safer than trading an account that may already be past its
            #     trailing floor.
            # has_real_account is derived from a balance-INDEPENDENT union (#553):
            # has_real_prop_account (EXISTS of any non-terminal prop row, account_name-
            # independent) OR bool(follower_accounts), so it stays True for 243 even
            # when current_balance is None — including a funded row with a NULL
            # account_name that follower_accounts alone would miss. status-blown
            # accounts are excluded from BOTH signals and fall to the phantom-disable
            # path below (correct — terminal accounts disable).
            mdd_display = -max_drawdown if max_drawdown is not None else None
            now = time.time()
            first = self._first_unloaded_balance_seen.setdefault(strategy_id, now)
            if (
                now - first >= self._unloaded_balance_escalate_seconds
                and strategy_id not in self._unloaded_balance_escalated
            ):
                # One-shot escalation: a real seat unmeasurable well past a normal
                # load is an operator-actionable feed fault (greppable ALARM token
                # the post-market / live-trading monitors surface).
                log.error(
                    "🚨 max_drawdown_real_balance_unloaded_persistent: strategy_id=%d "
                    "unmeasurable_for=%.0fs max_drawdown=%s — real balance never loaded; seat soft-blocked "
                    "the whole gap. Check the balance-refresh pipeline.",
                    strategy_id, now - first, mdd_display,
                )
                self._unloaded_balance_escalated.add(strategy_id)
                # #576 ask 3: page the operator — on 2026-06-11 this alarm reached
                # only the journal and seat 278 stayed dark all session (76 blocks).
                _send_unloaded_persistent_telegram(strategy_id, now - first)
            else:
                last = self._last_unloaded_balance_log.get(strategy_id, 0)
                if now - last >= 300:  # Log at most once per 5 minutes
                    log.warning(
                        "max_drawdown_real_balance_unloaded: strategy_id=%d "
                        "effective_total=%.2f max_drawdown=%s — real account balance not "
                        "yet loaded; soft-blocking (NOT disabling) until it loads",
                        strategy_id, effective_total, mdd_display,
                    )
                    self._last_unloaded_balance_log[strategy_id] = now
            return False, "max_drawdown_real_balance_unloaded"
        elif mdd_enabled and effective_total <= -max_drawdown:
            log.error(
                "max_drawdown_hit_disabling: strategy_id=%d total_pnl=%s "
                "historical_pnl=%s effective_total=%s max_drawdown=%s",
                strategy_id,
                total_pnl,
                historical_pnl,
                effective_total,
                -max_drawdown,
            )
            # #624: stash the authoritative cliff detail for the executor's durable
            # blowout_events write (in-memory effective_total path).
            self._last_cliff_detail[strategy_id] = {
                "reason": "max_drawdown_hit_disabling",
                "cliff_pnl": float(effective_total),
                "max_drawdown_threshold": float(max_drawdown),
            }
            self.disable_strategy(strategy_id)
            return False, MAX_DRAWDOWN_CIRCUIT_BREAKER_REASON

        # #624/#387: the max_drawdown breaker above did NOT trip (no breach) — now
        # honor a deferred near-floor soft-block. Reaching here means the seat is
        # near its trailing floor but has not breached max_drawdown, so the softer
        # new-entry block is the correct outcome (identical to the original
        # behavior for the non-breached case). A breached seat already returned
        # (and recorded) above; faithful mode never sets the flag.
        if deferred_floor_block:
            return False, "real_account_near_drawdown_floor"

        # #829: firm-floor snapshot breaker (fail-CLOSED, faithful-mode-active).
        # Placed AFTER the max_drawdown breaker chain so a genuine maxDD breach
        # still disables + records the durable blowout_events cliff first; this
        # softer new-entry block only applies to a seat that survived the chain.
        # Targets real seats whose per-seat DLL floor is inert (NULL/0) — exactly
        # the composite-critical gap. A fresh broker snapshot showing the account
        # at/near its firm trailing floor blocks new entries; a missing or stale
        # snapshot ALSO blocks (fail closed — we never trade a real account whose
        # live equity we cannot currently measure). Non-latching soft block: the
        # seat auto-recovers the instant a fresh, safe snapshot arrives.
        if self._firm_floor_breaker_enabled and has_real_account:
            _firm_floor_reason = self._firm_floor_snapshot_decision(
                strategy_id=strategy_id,
                daily_loss_limit=daily_loss_limit,
                snapshot_balance=snapshot_balance,
                snapshot_stale=snapshot_stale,
                high_water_mark=high_water_mark,
                firm=firm,
                account_size=account_size,
                contract_worst_case_loss=contract_worst_case_loss,
                real_balance_safety_buffer=real_balance_safety_buffer,
            )
            if _firm_floor_reason:
                return False, _firm_floor_reason

        # Global position limit (LIVE-ONLY — cross-fleet cap the backtest does
        # not model; skipped in backtest-faithful mode).
        if (
            not self._backtest_faithful
            and self._global_position_count >= self.global_limits.max_global_positions
        ):
            return False, "global_position_limit"

        # Global daily loss limit (LIVE-ONLY — cross-fleet P&L sum the backtest
        # does not model; skipped in backtest-faithful mode).
        if (
            not self._backtest_faithful
            and self._global_daily_pnl <= -self.global_limits.global_daily_loss_limit
        ):
            log.error(
                "global_daily_loss_limit_hit: global_pnl=%s limit=%s",
                self._global_daily_pnl,
                -self.global_limits.global_daily_loss_limit,
            )
            return False, "global_daily_loss_limit"

        return True, ""

    def _firm_floor_snapshot_decision(
        self,
        *,
        strategy_id: int,
        daily_loss_limit: Optional[float],
        snapshot_balance: Optional[float],
        snapshot_stale: Optional[bool],
        high_water_mark: Optional[float],
        firm: Optional[str],
        account_size: Optional[float],
        contract_worst_case_loss: Optional[float],
        real_balance_safety_buffer: float,
    ) -> str:
        """#829: decide whether the firm-floor snapshot breaker blocks a NEW entry.

        Returns a non-empty block reason string to BLOCK, or "" to allow (fall
        through to the remaining gates). Only ever called for a real seat with the
        breaker armed. Pure w.r.t. I/O (all inputs are supplied by the executor);
        the DB read of the snapshot happens in the executor, and freshness is
        computed there as NOW − nt_account_snapshots.received_at (last confirmed
        snapshot arrival).

        FAIL-CLOSED contract (the whole point of #829 — the fleet's documented
        bias is fail-OPEN: #387, #652, HFT-policy leg — this gate must not add
        another fail-open path):
          • DLL is a real positive floor  → return "" (a working per-seat DLL gate
            already provides intraday protection; this breaker targets ONLY the
            NULL/0-DLL gap, and staying out keeps DLL seats byte-identical).
          • floor basis missing (hwm/firm/account_size None) → BLOCK. A real seat
            reaches here only via use_real (balance + hwm both loaded), so a
            missing firm/account_size is a genuine config hole on a real seat →
            we do not trade an account whose floor we cannot size.
          • no fresh snapshot (snapshot_balance None, or snapshot_stale is not
            exactly False) → BLOCK. We never trade a real account whose live equity
            we cannot currently measure.
          • firm config lookup fails → BLOCK (opposite of #387's fail-open).
          • fresh equity within `buffer × worst_case` of the firm trailing floor
            (or at/through it) → BLOCK.
          • otherwise → "" (allow).

        Floor math: floor = high_water_mark − firm.trailing_drawdown. high_water_mark
        is the prop_farm_accounts EOD high-water mark; every current NULL-DLL firm
        is EOD-trailing (drawdown_type='eod'), so the floor is intraday-CONSTANT and
        ratchets only at the firm's EOD boundary via the (separate) daily balance
        pipeline — this intraday breaker therefore needs no within-day reset, and a
        cross-day-stale snapshot is already blocked by the executor's freshness
        threshold (≪ one trading day). That is how the #472/#629 daily-reset-boundary
        caution is honored here: the reset boundary lives in the EOD HWM ratchet, and
        the intraday gate only ever trusts current, fresh broker truth.
        """
        # A working per-seat DLL already provides an intraday floor — this breaker
        # exists only to cover the NULL/0-DLL gap. Leave DLL seats byte-identical.
        if daily_loss_limit is not None and daily_loss_limit > 0:
            return ""

        def _throttled_log(level_fn, msg: str, *args) -> None:
            now = time.time()
            last = self._last_firm_floor_log.get(strategy_id, 0)
            if now - last >= 300:  # at most once per 5 minutes per strategy
                level_fn(msg, *args)
                self._last_firm_floor_log[strategy_id] = now

        # Floor basis must be present. On a real seat that reached this point the
        # balance/hwm loaded (use_real), so a missing firm/account_size/hwm is a
        # config hole — fail CLOSED rather than skip.
        if high_water_mark is None or firm is None or account_size is None:
            _throttled_log(
                log.error,
                "🚨 firm_floor_config_missing: strategy_id=%d firm=%s account_size=%s hwm=%s "
                "— real NULL-DLL seat missing firm-floor config; BLOCKING (fail-closed).",
                strategy_id, firm, account_size, high_water_mark,
            )
            return "firm_floor_config_missing"

        # Fresh broker equity is mandatory. Missing OR stale → BLOCK (fail closed).
        if snapshot_balance is None:
            _throttled_log(
                log.error,
                "🚨 firm_floor_no_snapshot: strategy_id=%d firm=%s — no fresh nt_account_snapshots "
                "broker truth for a real NULL-DLL seat; BLOCKING new entries (fail-closed).",
                strategy_id, firm,
            )
            return "firm_floor_no_snapshot"
        if snapshot_stale is not False:
            _throttled_log(
                log.error,
                "🚨 firm_floor_stale_snapshot: strategy_id=%d firm=%s snapshot_stale=%s — "
                "stale/unknown-freshness broker snapshot for a real NULL-DLL seat; BLOCKING (fail-closed).",
                strategy_id, firm, snapshot_stale,
            )
            return "firm_floor_stale_snapshot"

        try:
            from src.core.firm_configs import get_firm_config

            cfg = get_firm_config(str(firm), int(account_size))
            floor = float(high_water_mark) - float(cfg.trailing_drawdown)
            # #1501: Firms with lock_drawdown_after > 0 freeze the trailing
            # floor once the balance exceeds start + trailing_dd + lock_after.
            # After that, floor = account_size + lock_after (e.g. Bulenox $50K
            # locks at $50,100; Trade Day locks at $50,001). Without this cap,
            # the raw hwm - trailing_dd formula gives a floor ABOVE the real
            # locked floor, producing false CRITICALs.
            if cfg.lock_drawdown_after > 0:
                locked_floor = float(account_size) + float(cfg.lock_drawdown_after)
                floor = min(floor, locked_floor)
        except Exception as exc:  # noqa: BLE001 — fail CLOSED (opposite of #387)
            _throttled_log(
                log.error,
                "🚨 firm_floor_config_error: strategy_id=%d firm=%s account_size=%s — "
                "firm-config lookup failed; BLOCKING (fail-closed): %s",
                strategy_id, firm, account_size, exc,
            )
            return "firm_floor_config_error"

        # Size the cushion off the worst-case single-trade loss; fall back to a
        # fixed dollar minimum so we never degrade to a zero-buffer (fail-open)
        # "block only once already at the floor" check.
        if contract_worst_case_loss is not None and contract_worst_case_loss > 0:
            worst_case = float(contract_worst_case_loss)
        else:
            worst_case = FIRM_FLOOR_FALLBACK_WORST_CASE_DOLLARS
        required = real_balance_safety_buffer * worst_case
        distance = float(snapshot_balance) - floor

        if distance <= required:
            _throttled_log(
                log.error,
                "🚨 firm_floor_snapshot_breaker: strategy_id=%d firm=%s snapshot_balance=%.2f "
                "floor=%.2f distance=%.2f buffer=%.2fx worst_case=%.2f required=%.2f "
                "— real NULL-DLL seat at/near firm trailing floor on FRESH broker truth; "
                "BLOCKING new entries.",
                strategy_id, firm, float(snapshot_balance), floor, distance,
                real_balance_safety_buffer, worst_case, required,
            )
            return "firm_floor_snapshot_breaker"

        return ""

    def _clear_unloaded_tracking(self, strategy_id: int) -> None:
        """#550: forget a seat's unloaded-balance tracking once its real balance
        loads, so a later fresh gap (e.g. the next session open) escalates from
        scratch rather than against a stale first-seen timestamp."""
        self._first_unloaded_balance_seen.pop(strategy_id, None)
        self._unloaded_balance_escalated.discard(strategy_id)
        self._last_unloaded_balance_log.pop(strategy_id, None)

    def disable_strategy(self, strategy_id: int) -> None:
        """Emergency-disable a strategy."""
        self._disabled_strategies.add(strategy_id)
        log.warning("strategy_disabled: strategy_id=%d", strategy_id)

    def enable_strategy(self, strategy_id: int) -> None:
        """Re-enable a previously disabled strategy."""
        self._disabled_strategies.discard(strategy_id)
        log.info("strategy_re_enabled: strategy_id=%d", strategy_id)

    def update_global_state(
        self, total_positions: int, total_daily_pnl: float
    ) -> None:
        """Update global tracking state."""
        self._global_position_count = total_positions
        self._global_daily_pnl = total_daily_pnl

    def reset_daily(self) -> None:
        """Reset daily counters (call at start of new trading day)."""
        self._global_daily_pnl = 0.0
        log.info("risk_daily_reset")

    def is_disabled(self, strategy_id: int) -> bool:
        """Check if a strategy has been emergency-disabled."""
        return strategy_id in self._disabled_strategies

    @property
    def backtest_faithful(self) -> bool:
        """Public accessor for backtest-faithful mode (computed once at init).

        Exposed so the executor can gate its own LIVE-ONLY entry gates
        (#511: max_entries_per_day, session-close window, trade cooldown) on
        the same flag risk.py reads, without a second get_settings() path or
        touching the private attribute. Default False → byte-identical behavior.
        """
        return self._backtest_faithful

    @property
    def firm_floor_breaker_enabled(self) -> bool:
        """#829: public accessor for the firm-floor snapshot breaker arm state
        (computed once at init). The executor reads this to decide whether to do
        the per-entry-attempt nt_account_snapshots read at all — when OFF, no
        snapshot read fires and behavior is byte-identical to the prior code."""
        return self._firm_floor_breaker_enabled
